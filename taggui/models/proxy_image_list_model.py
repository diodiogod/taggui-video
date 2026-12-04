import operator
import re
import time
from typing import List, Dict, Any, Optional, TYPE_CHECKING
from fnmatch import fnmatchcase

from PySide6.QtCore import QModelIndex, QSortFilterProxyModel, Qt, QTimer, Signal

if TYPE_CHECKING:
    from transformers import PreTrainedTokenizerBase
else:
    PreTrainedTokenizerBase = object

from models.image_list_model import ImageListModel
from utils.image import Image
from utils.ideogram_caption import (
    IdeogramCaptionError, discover_ideogram_caption, discover_ideogram_search_text,
    ideogram_caption_chips,
)
from utils.search_text import (
    contains_pattern, tag_pattern, palette_pattern, matches_like, matches_tag_search,
)
from utils.review_marks import parse_review_flag_token
import utils.target_dimension as target_dimension

comparison_operators = {
    '=': operator.eq,
    '==': operator.eq,
    '!=': operator.ne,
    '<': operator.lt,
    '>': operator.gt,
    '<=': operator.le,
    '>=': operator.ge
}

MARKING_CONFIDENCE_PATTERN = re.compile(r'^(<=|>=|==|<|>|=)\s*(0?[.,][0-9]+)')


class ProxyImageListModel(QSortFilterProxyModel):
    filter_changed = Signal()
    pages_updated = Signal(list)  # Forward from source model for buffered mode

    def __init__(self, image_list_model: ImageListModel,
                 tokenizer: PreTrainedTokenizerBase, tag_separator: str):
        super().__init__()
        self.setSourceModel(image_list_model)
        self.tokenizer = tokenizer
        self.tag_separator = tag_separator
        self.filter: list | None = None
        self._media_type_filter = 'All'
        self._pending_pages_payload: list[int] = []
        self._last_proxy_invalidate_ts = 0.0
        self._last_page_mapping_signature = None
        self._pages_update_timer = QTimer(self)
        self._pages_update_timer.setSingleShot(True)
        self._pages_update_timer.timeout.connect(self._flush_pages_updated)
        image_list_model.pages_updated.connect(self._on_source_pages_updated)

    def _on_source_pages_updated(self, pages):
        """Handle page updates from source model in buffered mode."""
        # Coalesce bursts; deferred flush applies throttled proxy remap.
        self._pending_pages_payload = list(pages) if pages else []
        source_model = self.sourceModel()
        is_scrolling = bool(getattr(source_model, '_is_scrolling', False))
        if not self._pages_update_timer.isActive():
            self._pages_update_timer.start(120 if is_scrolling else 40)

    @staticmethod
    def _page_mapping_signature(source_model):
        if not getattr(source_model, '_paginated_mode', False) or not hasattr(source_model, '_pages'):
            return None
        with source_model._page_load_lock:
            return (
                id(source_model),
                int(getattr(source_model, '_page_load_generation', 0)),
                tuple((page, id(images), len(images))
                      for page, images in sorted(source_model._pages.items())),
            )

    def has_current_page_mapping(self):
        signature = self._page_mapping_signature(self.sourceModel())
        return signature is None or signature == self._last_page_mapping_signature

    def _flush_pages_updated(self):
        """Apply throttled proxy remap and forward latest loaded-page payload."""
        source_model = self.sourceModel()
        if bool(getattr(source_model, '_native_qt_drag_active', False)):
            self._pages_update_timer.start(50)
            return
        is_scrolling = bool(getattr(source_model, '_is_scrolling', False))
        now = time.monotonic()
        if is_scrolling:
            # invalidate() rebuilds the native proxy mapping for every
            # resident row and can take hundreds of milliseconds. Pages may
            # wait briefly while wheel input is active; the final mapping is
            # still applied after the view's scroll-idle callback.
            self._pages_update_timer.start(220)
            return
        min_interval = 0.25 if is_scrolling else 0.08
        remaining = min_interval - (now - self._last_proxy_invalidate_ts)
        if remaining > 0:
            # Throttle by postponing, never by dropping the final remap.
            self._pages_update_timer.start(max(1, int(remaining * 1000) + 1))
            return
        if source_model is not None:
            # Keep proxy/source row mapping in sync to avoid boundary voids.
            # Buffered pages change source rows without Qt insert/remove
            # signals, so paginated mode also requires this deferred remap.
            signature = ProxyImageListModel._page_mapping_signature(source_model)
            # Repeated window notifications need a viewport update, but not
            # another native row remap/selection churn when storage is unchanged.
            if signature is None or signature != self._last_page_mapping_signature:
                self.invalidate()
                self._last_proxy_invalidate_ts = now
            self._last_page_mapping_signature = signature
        self.pages_updated.emit(list(self._pending_pages_payload))

    def get_filtered_aspect_ratios(self) -> list[tuple[int, float]]:
        """Get (row, aspect_ratio) pairs for filtered items without iterating Qt model.

        Returns list of (proxy_row, aspect_ratio) tuples. This is MUCH faster than
        calling .index() and .data() in a loop on the UI thread.

        In paginated mode with buffered masonry, returns only loaded pages.
        """
        source_model = self.sourceModel()
        if not source_model:
            return []

        # Check if using buffered masonry (paginated mode)
        if hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
            # Buffered masonry: get only loaded pages
            items_data, first_idx, last_idx = source_model.get_buffered_aspect_ratios()

            # items_data is [(global_idx, aspect_ratio), ...]
            # But we need [(row, aspect_ratio), ...] where row is the index in the loaded items list
            # Since source rowCount() returns only loaded items, row 0 = first loaded item

            # Since source model now handles filtering via SQL in paginated mode,
            # items_data already reflects the filtered dataset.
            # We must NOT re-filter here (avoids mismatches).
            return items_data
        else:
            # Normal mode: get all aspect ratios
            all_aspect_ratios = source_model.get_aspect_ratios()

            # Build filtered list by mapping proxy rows to source rows
            result = []
            for proxy_row in range(self.rowCount()):
                proxy_index = self.index(proxy_row, 0)
                source_index = self.mapToSource(proxy_index)
                if source_index.isValid():
                    source_row = source_index.row()
                    if source_row < len(all_aspect_ratios):
                        result.append((proxy_row, all_aspect_ratios[source_row]))

            return result

    def set_media_type_filter(self, media_type: str):
        """Set media type filter ('All', 'Images', or 'Videos')."""
        if media_type == self._media_type_filter:
            return
        self._media_type_filter = media_type

        # In paginated mode, delegate to source model (applied via SQL in set_filter)
        source_model = self.sourceModel()
        if source_model and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
            if hasattr(source_model, 'set_media_type_filter'):
                source_model.set_media_type_filter(media_type)
            return

        # Normal mode: invalidate to re-run filterAcceptsRow
        self.invalidateFilter()
        self.filter_changed.emit()

    def set_filter(self, new_filter: list | None, *, restore_path=None):
        self.filter = new_filter
        
        # Check source model capabilities
        source_model = self.sourceModel()
        
        # Delegate SQL filtering to source model in paginated mode
        if source_model and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
            if hasattr(source_model, 'apply_filter'):
                source_model.apply_filter(new_filter, restore_path=restore_path)
                self.filter_changed.emit()
                return

        # Suppress enrichment signals while filtering to prevent layout issues
        if source_model and hasattr(source_model, '_suppress_enrichment_signals'):
            # Enable suppression if filter is active, disable if cleared
            source_model._suppress_enrichment_signals = (new_filter is not None)
            if new_filter:
                print("[FILTER] Suppressing enrichment layout updates during filtering")
            else:
                print("[FILTER] Re-enabling enrichment layout updates")

        self.invalidateFilter()
        self.filter_changed.emit()

    @staticmethod
    def _real_tags(image: Image) -> list[str]:
        """Return user-visible tags, excluding the empty-image DB sentinel."""
        return [
            str(tag)
            for tag in (getattr(image, 'tags', None) or [])
            if tag and str(tag) != '__no_tags__'
        ]

    def _relative_search_path(self, image):
        directory = getattr(self.sourceModel(), '_directory_path', None)
        if directory is not None:
            try:
                return str(image.path.relative_to(directory))
            except ValueError:
                pass
        return str(image.path)

    @staticmethod
    def _ideogram_text_matches(image, text, pattern):
        if not matches_like(text, pattern):
            return False
        if text:
            return True
        # SQL has no structured-caption row when both sibling files are
        # absent. An existing invalid/empty sidecar does have an empty row.
        return (image.path.with_suffix('.ideogram.json').exists()
                or image.path.with_suffix('.json').exists())

    def does_image_match_filter(self, image: Image,
                                filter_: list | str | None) -> bool:
        if filter_ is None:
            return True
        if isinstance(filter_, str):
            pattern = contains_pattern(filter_)
            ideogram_text = discover_ideogram_search_text(image.path)
            return (any(matches_like(tag, pattern) for tag in self._real_tags(image))
                    or self._ideogram_text_matches(image, ideogram_text, pattern)
                    or matches_like(self._relative_search_path(image), pattern))
        if len(filter_) == 1:
            return self.does_image_match_filter(image, filter_[0])
        if len(filter_) == 2:
            op = str(filter_[0]).strip().lower()
            if op == 'not':
                return not self.does_image_match_filter(image, filter_[1])
            if op == 'tag':
                pattern = tag_pattern(filter_[1])
                return any((tag == filter_[1] if pattern is None else matches_like(tag, pattern))
                           for tag in self._real_tags(image))
            if op == 'search':
                return any(matches_tag_search(tag, filter_[1]) for tag in self._real_tags(image))
            if op == 'caption':
                ideogram_text = discover_ideogram_search_text(image.path)
                pattern = contains_pattern(filter_[1])
                return (any(matches_like(tag, pattern) for tag in self._real_tags(image))
                        or self._ideogram_text_matches(image, ideogram_text, pattern))
            if op == 'ideogram':
                text = discover_ideogram_search_text(image.path)
                return self._ideogram_text_matches(image, text, contains_pattern(filter_[1]))
            if op == 'ideogram_color':
                try:
                    caption = discover_ideogram_caption(image.path)
                except IdeogramCaptionError:
                    return False
                if caption is None:
                    return False
                pattern = palette_pattern(filter_[1])
                return any(matches_like(chip.text.upper(), pattern)
                           for chip in ideogram_caption_chips(caption, include_palette=True)
                           if chip.kind == 'palette')
            if op == 'marking':
                last_colon_index = filter_[1].rfind(':')
                if last_colon_index < 0:
                    return any(fnmatchcase(marking.label, filter_[1])
                               for marking in image.markings)
                else:
                    label = filter_[1][:last_colon_index]
                    confidence = filter_[1][last_colon_index + 1:]
                    match = MARKING_CONFIDENCE_PATTERN.match(confidence)
                    if not match or len(match.group(2)) == 0:
                        return False
                    comparison_operator = comparison_operators[match.group(1)]
                    confidence_target = float(match.group(2).replace(',', '.'))
                    return any((fnmatchcase(marking.label, label) and
                               comparison_operator(marking.confidence,
                                                   confidence_target))
                               for marking in image.markings)
            if op == 'marking_type':
                target_type = str(filter_[1]).strip().lower()
                return any(fnmatchcase(marking.type.name.lower(), target_type)
                           for marking in image.markings)
            if op == 'crops':
                crop = image.crop if image.crop is not None else image.dimensions_qrect()
                return any(fnmatchcase(marking.label, filter_[1]) and
                           marking.rect.intersects(crop) and not crop.contains(marking.rect)
                           for marking in image.markings)
            if op == 'visible':
                crop = image.crop if image.crop is not None else image.dimensions_qrect()
                return any(fnmatchcase(marking.label, filter_[1]) and
                           marking.rect.intersects(crop)
                           for marking in image.markings)
            if op == 'name':
                return fnmatchcase(image.path.name, f'*{filter_[1]}*')
            if op == 'path':
                return fnmatchcase(str(image.path), f'*{filter_[1]}*')
            if op == 'size':
                # accept any dimension separator of [x:]
                dimension = (filter_[1]).replace(':', 'x').split('x')
                valid_dimensions = image.valid_dimensions()
                return (len(dimension) == 2
                        and valid_dimensions is not None
                        and dimension[0] == str(valid_dimensions[0])
                        and dimension[1] == str(valid_dimensions[1]))
            if op == 'target':
                # accept any dimension separator of [x:]
                dimension = (filter_[1]).replace(':', 'x').split('x')
                if image.target_dimension is None:
                    image_size = image.dimensions_qsize()
                    if image_size is None:
                        return False
                    image.target_dimension = target_dimension.get(image_size)
                return (len(dimension) == 2
                        and dimension[0] == str(image.target_dimension.width())
                        and dimension[1] == str(image.target_dimension.height()))
            if op == 'love':
                normalized = str(filter_[1]).strip().lower()
                if normalized in {'1', 'true', 'yes', 'on'}:
                    return bool(getattr(image, 'love', False))
                if normalized in {'0', 'false', 'no', 'off'}:
                    return not bool(getattr(image, 'love', False))
                return False
            if op == 'bomb':
                normalized = str(filter_[1]).strip().lower()
                if normalized in {'1', 'true', 'yes', 'on'}:
                    return bool(getattr(image, 'bomb', False))
                if normalized in {'0', 'false', 'no', 'off'}:
                    return not bool(getattr(image, 'bomb', False))
                return False
            if op == 'review':
                normalized = str(filter_[1]).strip().lower()
                review_rank = int(getattr(image, 'review_rank', 0) or 0)
                review_flags = int(getattr(image, 'review_flags', 0) or 0)
                if normalized in {'1', '2', '3', '4', '5'}:
                    return review_rank == int(normalized)
                if normalized in {'0', 'none', 'false', 'no', 'off'}:
                    return review_rank == 0 and review_flags == 0
                if normalized in {'true', 'yes', 'on', 'any'}:
                    return review_rank > 0 or review_flags != 0
                if normalized == 'ranked':
                    return review_rank > 0
                if normalized == 'flagged':
                    return review_flags != 0
                review_flag = parse_review_flag_token(normalized)
                if review_flag is not None:
                    return (review_flags & int(review_flag)) != 0
                return False
            if op in {'caption_review', 'caption_excluded', 'caption_attention'}:
                normalized = str(filter_[1]).strip().lower()
                if normalized not in {
                    '0', '1', 'true', 'false', 'yes', 'no', 'on', 'off', 'any', 'none'
                }:
                    return False
                review_count = int(getattr(image, 'caption_needs_review_count', 0) or 0)
                excluded_count = int(getattr(image, 'caption_excluded_count', 0) or 0)
                if op == 'caption_review':
                    matched = review_count > 0
                elif op == 'caption_excluded':
                    matched = excluded_count > 0
                else:
                    matched = review_count > 0 or excluded_count > 0
                return matched if normalized in {'1', 'true', 'yes', 'on', 'any'} else not matched
        if str(filter_[1]).strip().upper() == 'AND':
            if len(filter_) < 3:
                return self.does_image_match_filter(image, filter_[0])
            return (self.does_image_match_filter(image, filter_[0])
                    and self.does_image_match_filter(image, filter_[2:]))
        if str(filter_[1]).strip().upper() == 'OR':
            if len(filter_) < 3:
                return self.does_image_match_filter(image, filter_[0])
            return (self.does_image_match_filter(image, filter_[0])
                    or self.does_image_match_filter(image, filter_[2:]))
        comparison_operator = comparison_operators.get(str(filter_[1]).strip())
        if comparison_operator is None or len(filter_) < 3:
            return False
        number_to_compare = None
        number_key = str(filter_[0]).strip().lower()
        if number_key == 'tags':
            number_to_compare = len(self._real_tags(image))
        elif number_key == 'chars':
            caption = self.tag_separator.join(self._real_tags(image))
            number_to_compare = len(caption)
        elif number_key == 'tokens':
            caption = self.tag_separator.join(self._real_tags(image))
            # Subtract 2 for the `<|startoftext|>` and `<|endoftext|>` tokens.
            if self.tokenizer is None:
                return False
            number_to_compare = len(self.tokenizer(caption).input_ids) - 2
        elif number_key == 'stars':
            number_to_compare = image.rating * 5.0
        elif number_key == 'review_rank':
            number_to_compare = int(getattr(image, 'review_rank', 0) or 0)
        elif number_key == 'caption_review_count':
            number_to_compare = int(getattr(image, 'caption_needs_review_count', 0) or 0)
        elif number_key == 'caption_excluded_count':
            number_to_compare = int(getattr(image, 'caption_excluded_count', 0) or 0)
        elif number_key == 'width':
            number_to_compare = image.dimensions[0]
        elif number_key == 'height':
            number_to_compare = image.dimensions[1]
        elif number_key == 'area':
            number_to_compare =  image.dimensions[0] * image.dimensions[1]
        if number_to_compare is None:
            return False
        try:
            return comparison_operator(number_to_compare, float(filter_[2]))
        except (TypeError, ValueError):
            return False

    def filterAcceptsRow(self, source_row: int,
                         source_parent: QModelIndex) -> bool:
        # In Paginated Mode, source already filters via SQL.
        source_model = self.sourceModel()
        if source_model and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
             return True

        # Show all images when there is no filter and no media type filter.
        if self.filter is None and self._media_type_filter == 'All':
            return True

        image_index = self.sourceModel().index(source_row, 0)
        image: Image = self.sourceModel().data(image_index,
                                               Qt.ItemDataRole.UserRole)

        # Accept unloaded images (None) to avoid hiding them.
        if image is None:
            return True

        # Check media type filter
        if self._media_type_filter == 'Images' and image.is_video:
            return False
        if self._media_type_filter == 'Videos' and not image.is_video:
            return False

        return self.does_image_match_filter(image, self.filter)

    def is_image_in_filtered_images(self, image: Image) -> bool:
        if self._media_type_filter == 'Images' and image.is_video:
            return False
        if self._media_type_filter == 'Videos' and not image.is_video:
            return False
        return (self.filter is None
                or self.does_image_match_filter(image, self.filter))

    def get_list(self) -> list[Image]:
        """Get filtered image list, skipping None entries (unloaded pages in pagination mode)."""
        images = []
        for row in range(self.rowCount()):
            image = self.data(self.index(row, 0, QModelIndex()), Qt.UserRole)
            if image is not None:
                images.append(image)
        return images

    def get_all_aspect_ratios(self) -> list[float]:
        """Pass-through to source model."""
        source = self.sourceModel()
        if hasattr(source, 'get_all_aspect_ratios'):
            return source.get_all_aspect_ratios()
        return []
