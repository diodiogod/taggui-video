import random
import re
import hashlib
import heapq
import shutil
import sqlite3
from contextlib import ExitStack, closing
import subprocess
import sys
import os
import time
from typing import List, Dict, Any, Optional
from collections import Counter, deque
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from math import floor, ceil
from pathlib import Path
import json

from PySide6.QtCore import (QAbstractListModel, QItemSelectionModel, QModelIndex,
                            QMimeData, QPoint, QRect, QSize, Qt, QUrl, Signal,
                            Slot, QEvent, QMetaObject, Q_ARG, QTimer)
from PySide6.QtGui import QIcon, QImage, QImageIOHandler, QImageReader, QPixmap
from PySide6.QtWidgets import QMessageBox, QApplication, QProgressDialog
from PIL import Image as pilimage  # Import Pillow's Image class
from concurrent.futures import CancelledError, ThreadPoolExecutor
from utils.demand_executor import DemandExecutor
from utils.thumbnail_save_queue import ThumbnailSaveQueue
from utils.sidecar_metadata_cache import SidecarMetadataCache
import threading


from utils.image import Image, ImageMarking, Marking
from utils.caption_annotations import (
    caption_attention_counts,
    included_caption_tags,
    load_caption_workspace,
    merge_caption_entries_with_disk_tags,
    normalize_caption_entries,
    save_caption_workspace,
)
from utils.image_index_db import (
    ImageIndexDB,
    build_sidecar_reaction_recovery,
    build_sidecar_review_recovery,
    extract_sidecar_reaction_state,
    extract_sidecar_review_state,
)
from utils.jxlutil import get_jxl_size
from utils.review_marks import (
    ReviewSticker,
    normalize_review_state,
    parse_review_flag_token,
    serialize_review_flags,
)
from utils.sidecar import (
    is_taggui_metadata_dict,
    legacy_json_sidecar_path,
    preferred_taggui_sidecar_read_path,
    read_taggui_metadata,
    taggui_sidecar_path,
)
from utils.ideogram_caption import (
    ideogram_caption_path,
    is_ideogram_caption_dict,
    legacy_ideogram_caption_path,
)
from utils.diagnostic_logging import append_crash_context, diagnostic_print, diagnostic_time_prefix, should_emit_trace_log
from utils.pillow_plugins import ensure_pillow_plugins_registered
from utils.settings import DEFAULT_SETTINGS, settings, parse_image_list_formats
from utils.text_transform import TextTransformOptions, transform_text
from utils.thumbnail_cache import get_thumbnail_cache
from utils.media_file_lock import get_media_file_lock, synchronized_media_file
from utils.latest_task import LatestTask
from utils.background_progress import (
    BackgroundOperationCancelled, check_cancelled, run_background_operation,
)
from utils.load_options import LimitedLoadOptions
from utils.search_text import contains_pattern, tag_pattern, palette_pattern
from utils.utils import get_confirmation_dialog_reply, pluralize
import utils.target_dimension as target_dimension

ensure_pillow_plugins_registered()

UNDO_STACK_SIZE = 32


def _absolute_path_no_follow(path: Path | str) -> Path:
    """Return an absolute path while preserving a filesystem symlink itself."""
    return Path(os.path.abspath(os.fspath(Path(path).expanduser())))


@lru_cache(maxsize=1)
def _get_exifread_module():
    """Load EXIF parsing only when uncached image metadata needs it."""
    import exifread

    return exifread


@lru_cache(maxsize=1)
def _get_imagesize_module():
    """Load header-based dimension parsing only when a directory is loaded."""
    import imagesize

    return imagesize

# Global lock for video operations (OpenCV/ffmpeg is not thread-safe)
_video_lock = threading.Lock()
# Global lock for thumbnail cache writes (limits I/O contention during scroll).
_thumbnail_save_lock = threading.Lock()


def _thumbnail_crop_key(crop) -> tuple[int, int, int, int] | None:
    if crop is None:
        return None
    try:
        return tuple(int(value) for value in crop.getRect())
    except Exception:
        return None


def _relative_image_path_key(image, directory: Path) -> str:
    """Cache lexical path normalization without filesystem access."""
    identity = (directory, image.path)
    cached = getattr(image, '_dimension_update_relative_path', None)
    if cached is not None and cached[0] == identity:
        return cached[1]
    path = image.path if isinstance(image.path, Path) else Path(image.path)
    try:
        path = path.relative_to(directory)
    except ValueError:
        pass
    key = str(path).replace('\\', '/').casefold()
    image._dimension_update_relative_path = (identity, key)
    return key


_extensionless_repair_log_lock = threading.Lock()
_extensionless_repair_log_counts: dict[str, int] = {}
_mismatched_repair_lock = threading.Lock()
_mismatched_repair_blocked_cache: dict[str, dict[str, float | int | str]] = {}
MARKING_CONFIDENCE_PATTERN = re.compile(r'^(<=|>=|==|<|>|=)\s*(0?[.,][0-9]+)')

# Formats that can be identified from a still-image header.  This is kept
# separate from the user's configured image list because extension repair must
# also be able to recognize a file whose current suffix is garbage (for
# example, ``photo.jpg.v1699743618``).
_REPAIRABLE_IMAGE_SUFFIXES = frozenset({
    '.avif', '.bmp', '.gif', '.heic', '.heif', '.jpg', '.jpeg', '.jxl',
    '.png', '.tif', '.tiff', '.webp',
})
_EMBEDDED_IMAGE_SUFFIX_RE = re.compile(
    r'^(?P<base>.*?)(?P<suffix>\.(?:avif|bmp|gif|heic|heif|jpe?g|jxl|png|tiff?|webp))'
    r'(?:\((?P<copy>\d+)\))?$',
    re.IGNORECASE,
)

# Custom event for background load completion
class BackgroundLoadCompleteEvent(QEvent):
    EVENT_TYPE = QEvent.Type(QEvent.registerEventType())

    def __init__(self, images):
        super().__init__(self.EVENT_TYPE)
        self.images = images

# Custom event for background dimension enrichment progress
class BackgroundEnrichmentProgressEvent(QEvent):
    EVENT_TYPE = QEvent.Type(QEvent.registerEventType())

    def __init__(self, count):
        super().__init__(self.EVENT_TYPE)
        self.count = count

# Custom event for page loaded in paginated mode
class PageLoadedEvent(QEvent):
    EVENT_TYPE = QEvent.Type(QEvent.registerEventType())

    def __init__(self, page_num):
        super().__init__(self.EVENT_TYPE)
        self.page_num = page_num

def pil_to_qimage(pil_image):
    """Convert PIL image to QImage properly"""
    pil_image = pil_image.convert("RGBA")
    data = pil_image.tobytes("raw", "RGBA")
    qimage = QImage(data, pil_image.width, pil_image.height, QImage.Format_RGBA8888)
    return qimage


def cv2_to_qimage(image_array) -> QImage | None:
    """Convert an OpenCV image array to a detached QImage."""
    if image_array is None:
        return None
    try:
        import cv2

        if len(image_array.shape) == 2:
            height, width = image_array.shape
            bytes_per_line = width
            qimage = QImage(
                image_array.data,
                width,
                height,
                bytes_per_line,
                QImage.Format_Grayscale8,
            )
            return qimage.copy()

        height, width, channels = image_array.shape
        if channels == 3:
            rgb = cv2.cvtColor(image_array, cv2.COLOR_BGR2RGB)
            bytes_per_line = 3 * width
            qimage = QImage(
                rgb.data,
                width,
                height,
                bytes_per_line,
                QImage.Format_RGB888,
            )
            return qimage.copy()

        if channels == 4:
            rgba = cv2.cvtColor(image_array, cv2.COLOR_BGRA2RGBA)
            bytes_per_line = 4 * width
            qimage = QImage(
                rgba.data,
                width,
                height,
                bytes_per_line,
                QImage.Format_RGBA8888,
            )
            return qimage.copy()
    except Exception:
        return None
    return None


def _unique_converted_image_path(path: Path, suffix: str) -> Path:
    """Return a unique sibling path for one converted fallback image."""
    candidate = path.with_suffix(str(suffix))
    if candidate == path:
        candidate = path.with_name(f"{path.stem}_converted{suffix}")
    if not candidate.exists():
        return candidate

    counter = 2
    while True:
        candidate = path.with_name(f"{path.stem}_converted_{counter}{suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def _repair_media_cache_dir(path: Path) -> Path:
    """Return one scanner-ignored cache directory for repaired/converted media."""
    return ImageIndexDB.db_dir_path(path.parent) / 'repaired_media'


def _cached_repair_basename(path: Path) -> str:
    """Build a stable cache basename for one original file path."""
    digest = hashlib.sha1(str(path).encode('utf-8', errors='ignore')).hexdigest()[:12]
    return f"{path.stem}__{digest}"


def _cached_repair_target_path(path: Path, suffix: str) -> Path:
    """Return a stable repaired-media cache path under `.taggui`."""
    cache_dir = _repair_media_cache_dir(path)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return cache_dir / f"{_cached_repair_basename(path)}{suffix}"


def _cache_repaired_candidate(path: Path, candidate: Path) -> Path:
    """Copy one legacy repaired sibling into the internal cache and return the cached path."""
    cached_target = _cached_repair_target_path(path, candidate.suffix)
    if cached_target == candidate:
        return candidate
    try:
        if cached_target.exists():
            detected = _detect_image_suffix_from_header(cached_target)
            if str(detected or '').lower() == str(candidate.suffix).lower():
                return cached_target
        shutil.copy2(candidate, cached_target)
        return cached_target
    except OSError:
        return candidate


def _repaired_variant_sort_key(path: Path) -> tuple[float, int]:
    """Order repaired siblings by freshness, then by numeric suffix when present."""
    mtime = 0.0
    try:
        mtime = float(path.stat().st_mtime)
    except OSError:
        pass
    match = re.search(r'_(\d+)$', path.stem)
    suffix_num = int(match.group(1)) if match else 0
    return (mtime, suffix_num)


def _iter_repaired_sibling_candidates(path: Path, suffixes: tuple[str, ...], cancelled=None):
    """Yield sibling files created from one original path by repair/conversion flows."""
    suffixes = tuple(str(sfx).lower() for sfx in suffixes)
    stem = path.stem
    with os.scandir(path.parent) as entries:
        for entry in entries:
            if cancelled is not None and cancelled.is_set():
                return
            if not entry.name.startswith(stem):
                continue
            candidate = Path(entry.path)
            if candidate.suffix.lower() not in suffixes:
                continue
            if candidate.stem != stem and not candidate.stem.startswith(f"{stem}_"):
                continue
            try:
                if entry.is_file():
                    yield candidate
            except OSError:
                continue


def _find_existing_repaired_sibling(path: Path, suffixes: tuple[str, ...], cancelled=None) -> Path | None:
    """Return the newest valid repaired sibling matching one of the requested suffixes."""
    candidates = []
    for suffix in suffixes:
        cached_candidate = _cached_repair_target_path(path, suffix)
        if cached_candidate.exists():
            candidates.append(cached_candidate)
    candidates.extend(
        _iter_repaired_sibling_candidates(path, suffixes, cancelled)
    )
    candidates = sorted(
        candidates,
        key=_repaired_variant_sort_key,
        reverse=True,
    )
    for candidate in candidates:
        if cancelled is not None and cancelled.is_set():
            return None
        detected = _detect_image_suffix_from_header(candidate)
        if detected is None:
            continue
        if str(candidate.suffix).lower() == str(detected).lower():
            return _cache_repaired_candidate(path, candidate)
    return None


def _is_legacy_repair_artifact(path: Path) -> bool:
    """Return True when a sibling file matches the app's old repair naming scheme."""
    suffix = str(path.suffix).lower()
    if not suffix:
        return False

    repair_suffixes = (
        '.avif', '.png', '.jpg', '.jpeg', '.webp', '.jxl',
        '.heic', '.heif', '.bmp', '.gif', '.tif', '.tiff',
    )

    numbered_match = re.match(r'^(?P<base>.+)_(?P<num>\d+)$', path.stem)
    copy_match = re.match(r'^(?P<base>.+)_copy(?P<num>\d+)?$', path.stem, re.IGNORECASE)

    base_stem = None
    if copy_match:
        base_stem = copy_match.group('base')
    elif numbered_match:
        base_stem = numbered_match.group('base')
    else:
        return False

    # Old repair artifacts used numbered/copy sibling names next to the original.
    # Avoid globbing the whole directory here; validation hits this path for many files.
    if copy_match:
        return True

    if suffix not in repair_suffixes:
        return False

    for candidate_suffix in repair_suffixes:
        if candidate_suffix == suffix:
            continue
        original = path.with_name(f"{base_stem}{candidate_suffix}")
        try:
            if original.exists() and original.is_file():
                return True
        except OSError:
            continue
    return False


def _is_transient_media_artifact(path: Path) -> bool:
    """Return whether a file is an app-created backup or temporary output."""
    name = str(path.name).casefold()
    return name.endswith('.backup') or Path(name).stem.endswith('.temp')


def convert_image_with_ffmpeg(path: Path) -> Path:
    """Convert one unsupported still image to PNG as a last-resort fallback."""
    existing_png = _find_existing_repaired_sibling(path, ('.png',))
    if existing_png is not None:
        print(f"[REPAIR] Reusing existing ffmpeg fallback image: {path.name} -> {existing_png.name}")
        return existing_png

    target_path = _cached_repair_target_path(path, '.png')
    cmd = [
        'ffmpeg',
        '-y',
        '-i',
        str(path),
        str(target_path),
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[REPAIR] ffmpeg conversion failed for {path}: {e}")
        return path

    if result.returncode != 0 or not target_path.exists():
        stderr_tail = (result.stderr or '').strip().splitlines()
        stderr_tail = stderr_tail[-3:] if stderr_tail else []
        print(
            f"[REPAIR] ffmpeg could not convert {path.name}: "
            f"{' | '.join(stderr_tail) if stderr_tail else f'exit {result.returncode}'}"
        )
        return path

    print(f"[REPAIR] Converted unsupported image via ffmpeg: {path.name} -> {target_path.name}")
    return target_path


def fallback_decode_qimage(path: Path) -> tuple[QImage | None, tuple[int, int] | None, Path]:
    """Decode one still image through secondary libraries when Qt fails."""
    if not path.exists():
        sibling_suffixes = (
            '.avif', '.png', '.jpg', '.jpeg', '.webp', '.jxl',
            '.heic', '.heif', '.bmp', '.gif', '.tif', '.tiff',
        )
        repaired_path = _find_existing_repaired_sibling(path, sibling_suffixes)
        if repaired_path is not None and repaired_path.exists():
            path = repaired_path

    try:
        with pilimage.open(path) as pil_image:
            pil_image.load()
            return pil_to_qimage(pil_image), pil_image.size, path
    except Exception:
        pass

    try:
        import cv2

        image_array = cv2.imread(str(path), cv2.IMREAD_UNCHANGED)
        qimage = cv2_to_qimage(image_array)
        if qimage is not None and not qimage.isNull():
            return qimage, (qimage.width(), qimage.height()), path
    except Exception:
        pass

    converted_path = convert_image_with_ffmpeg(path)
    if converted_path != path:
        qimage = QImage(str(converted_path))
        if qimage is not None and not qimage.isNull():
            return qimage, (qimage.width(), qimage.height()), converted_path

    return None, None, path

def _thumbnail_clip_rect(crop: QRect | None, size: QSize) -> QRect:
    """Make a private, centered thumbnail crop without editing image state."""
    clip = QRect(crop) if crop else QRect(QPoint(0, 0), size)
    max_height = clip.width() * 3
    if clip.height() > max_height:
        clip.moveTop(clip.top() + (clip.height() - max_height) // 2)
        clip.setHeight(max_height)
    return clip


def _needs_thumbnail_dimensions(image: Image) -> bool:
    dimensions = image.valid_dimensions()
    return dimensions is None or dimensions == (512, 512)


def _displayed_reader_size(reader: QImageReader) -> tuple[int, int]:
    size = reader.size()
    if reader.transformation().value & QImageIOHandler.Transformation.TransformationRotate90.value:
        size.transpose()
    return size.toTuple()


def _read_cached_thumbnail_source_size(path: Path) -> tuple[int, int] | None:
    """Recover source dimensions from the header of an already cached still."""
    try:
        if path.suffix.lower() == '.jxl':
            return get_jxl_size(path)
        reader = QImageReader(str(path))
        reader.setDecideFormatFromContent(True)
        return _displayed_reader_size(reader)
    except (OSError, ValueError):
        return None


@synchronized_media_file
def load_thumbnail_data(
    image_path: Path, crop: QRect, thumbnail_width: int, is_video: bool, *, need_dimensions=False
) -> tuple[QImage | None, bool, tuple[int, int] | None, Path]:
    """Keep decoded pixels tied to the source version, including deferred saves."""
    try:
        source = image_path.stat()
    except OSError:
        source = None
    result = _decode_thumbnail_data(image_path, crop, thumbnail_width, is_video, need_dimensions=need_dimensions)
    qimage, cached, dimensions, resolved_path = result
    if source is not None and not cached and qimage is not None and not qimage.isNull():
        try:
            current = image_path.stat()
            if (source.st_mtime_ns, source.st_size) != (current.st_mtime_ns, current.st_size):
                return None, False, None, resolved_path
            # Path repair has separate ownership. Never stamp original pixels
            # with metadata obtained from a replacement or derived file.
            if resolved_path == image_path:
                qimage.setText('taggui_source', json.dumps(
                    [str(image_path), source.st_mtime_ns, source.st_size, source.st_mtime]))
        except OSError:
            return None, False, None, resolved_path
    return result


def _decode_thumbnail_data(
    image_path: Path, crop: QRect, thumbnail_width: int, is_video: bool, *, need_dimensions=False
) -> tuple[QImage | None, bool, tuple[int, int] | None, Path]:
    """
    Load thumbnail data (can run in background thread - uses QImage which IS thread-safe).

    Args:
        image_path: Path to the image/video file
        crop: Crop rectangle (or None for full image)
        thumbnail_width: Width to scale thumbnail to
        is_video: Whether this is a video file

    Returns:
        (qimage, was_cached, original_size, resolved_path): QImage, cache-hit
        flag, original dimensions when available, and the final file path used.
    """
    from utils.thumbnail_cache import get_thumbnail_cache

    # Check disk cache FIRST (thread-safe: we load as QImage, not QIcon)
    try:
        cache = get_thumbnail_cache()
        if cache.enabled:
            mtime = image_path.stat().st_mtime
            # Get cache path directly and load as QImage (thread-safe)
            cache_key = cache._get_cache_key(
                image_path,
                mtime,
                thumbnail_width,
                crop,
            )
            cache_path = cache._get_cache_path(cache_key)

            cached_qimage = None
            if cache_path.exists():
                # Load directly as QImage (thread-safe, no QIcon/QPixmap needed)
                cached_qimage = QImage(str(cache_path))
            if cached_qimage is not None and not cached_qimage.isNull():
                dimensions = None
                if need_dimensions and not is_video:
                    dimensions = _read_cached_thumbnail_source_size(image_path)
                return cached_qimage, True, dimensions, image_path
    except Exception:
        pass  # Cache check failed, fall through to generation

    # Generate new thumbnail using QImage (thread-safe for creation)
    original_size = None
    resolved_path = image_path
    try:
        if is_video:
            # For videos, extract first frame as thumbnail (returns QImage, thread-safe)
            dims, _, first_frame_image = extract_video_info(image_path)
            original_size = dims
            if first_frame_image and not first_frame_image.isNull():
                qimage = first_frame_image.scaledToWidth(
                    thumbnail_width,
                    Qt.TransformationMode.SmoothTransformation)
            else:
                # Fallback to a placeholder
                qimage = QImage(thumbnail_width, thumbnail_width, QImage.Format_RGB888)
                qimage.fill(Qt.gray)
        elif image_path.suffix.lower() == ".jxl":
            with pilimage.open(image_path) as pil_image:  # Uses pillow-jxl
                pil_image.load()
                original_size = pil_image.size
                qimage = pil_to_qimage(pil_image)
            crop = _thumbnail_clip_rect(crop, qimage.size())
            qimage = qimage.copy(crop)
            qimage = qimage.scaledToWidth(
                thumbnail_width,
                Qt.TransformationMode.SmoothTransformation)
        else:
            image_reader = QImageReader(str(resolved_path))
            # Rotate the image based on the orientation tag.
            image_reader.setAutoTransform(True)
            original_size = _displayed_reader_size(image_reader)
            crop = _thumbnail_clip_rect(crop, image_reader.size())
            image_reader.setClipRect(crop)
            # Read as QImage (thread-safe)
            qimage = image_reader.read()
            if qimage.isNull():
                qimage, fallback_size, fallback_path = fallback_decode_qimage(resolved_path)
                if qimage is not None and not qimage.isNull():
                    resolved_path = fallback_path
                    original_size = fallback_size
                    if crop:
                        safe_crop = crop.intersected(QRect(QPoint(0, 0), qimage.size()))
                        if safe_crop.isValid() and not safe_crop.isEmpty():
                            qimage = qimage.copy(safe_crop)
                else:
                    repaired_path = repair_mismatched_image_extension_path(resolved_path)
                    if repaired_path != resolved_path:
                        resolved_path = repaired_path
                        image_reader = QImageReader(str(resolved_path))
                        image_reader.setAutoTransform(True)
                        original_size = _displayed_reader_size(image_reader)
                        if not crop:
                            crop = QRect(QPoint(0, 0), image_reader.size())
                        image_reader.setClipRect(crop)
                        qimage = image_reader.read()
                    if qimage.isNull():
                        qimage, fallback_size, fallback_path = fallback_decode_qimage(resolved_path)
                        if qimage is None or qimage.isNull():
                            raise Exception("Failed to read image")
                        resolved_path = fallback_path
                        original_size = fallback_size
                        if crop:
                            safe_crop = crop.intersected(QRect(QPoint(0, 0), qimage.size()))
                            if safe_crop.isValid() and not safe_crop.isEmpty():
                                qimage = qimage.copy(safe_crop)
            qimage = qimage.scaledToWidth(
                thumbnail_width,
                Qt.TransformationMode.SmoothTransformation)

        # Return QImage - caller will convert to QPixmap/QIcon on main thread
        return qimage, False, original_size, resolved_path
    except Exception as e:
        print(f"Error loading image/video {resolved_path}: {e}")
        return None, False, None, resolved_path


def natural_sort_key(path: Path):
    """
    Generate a key for natural/alphanumeric sorting.
    Converts 'file1', 'file2', 'file11' to sort naturally instead of lexicographically.
    """
    import re
    parts = []
    for part in re.split(r'(\d+)', str(path)):
        if part.isdigit():
            parts.append(int(part))
        else:
            parts.append(part.lower())
    return parts


def _normalize_limited_load_options(
    load_options: LimitedLoadOptions | None,
) -> LimitedLoadOptions | None:
    if not isinstance(load_options, LimitedLoadOptions):
        return None
    return load_options.normalized()


def _select_limited_paths_from_files(
    directory_path: Path,
    file_paths: set[Path],
    image_suffixes: set[str],
    load_options: LimitedLoadOptions | None,
) -> list[str]:
    """Choose one limited subset directly from filesystem paths."""
    normalized = _normalize_limited_load_options(load_options)
    if normalized is None:
        return []

    candidate_paths = [
        path for path in file_paths
        if path.suffix.lower() in image_suffixes
    ]
    if not candidate_paths:
        return []

    limit_value = max(1, int(normalized.limit))
    sort_by = normalized.sort_by
    reverse = normalized.sort_dir == 'DESC'

    if sort_by == 'name':
        candidate_paths.sort(
            key=lambda path: str(path.relative_to(directory_path)).lower(),
            reverse=reverse,
        )
        return [str(path.relative_to(directory_path)) for path in candidate_paths[:limit_value]]

    if sort_by == 'rating':
        print("[LIMIT] Rating-limited scan requires an existing folder DB; falling back to modified time")
        sort_by = 'mtime'

    if sort_by == 'mtime':
        ranked_paths: list[tuple[float, str]] = []
        for path in candidate_paths:
            try:
                mtime = float(path.stat().st_mtime)
            except OSError:
                continue
            rel_path = str(path.relative_to(directory_path))
            ranked_paths.append((mtime, rel_path))
        if not ranked_paths:
            return []
        top_ranked = (
            heapq.nlargest(limit_value, ranked_paths, key=lambda item: (item[0], item[1]))
            if reverse
            else heapq.nsmallest(limit_value, ranked_paths, key=lambda item: (item[0], item[1]))
        )
        return [rel_path for _mtime, rel_path in top_ranked]

    return []


def _limited_background_validation_delay_ms(
    *,
    has_directory_signatures: bool = False,
    cached_count: int = 0,
) -> int:
    """Delay limited-mode validation just long enough for the first UI frame to settle."""
    raw_value = os.getenv('TAGGUI_LIMITED_VALIDATION_DELAY_MS')
    if raw_value is not None:
        try:
            return max(0, int(raw_value))
        except (TypeError, ValueError):
            pass

    if has_directory_signatures and int(cached_count) > 0:
        return 1500
    return 5000


def _background_validation_delay_ms() -> int:
    """Delay normal validation briefly so the first usable UI frame wins."""
    raw_value = os.getenv('TAGGUI_BACKGROUND_VALIDATION_DELAY_MS', '5000')
    try:
        return max(0, int(raw_value))
    except (TypeError, ValueError):
        return 5000

def get_file_paths(directory_path: Path, progress_callback=None) -> set[Path]:
    """
    Recursively get all file paths in a directory, including
    subdirectories. Includes symlinks.
    """
    file_paths = set()
    print(f"[SCAN] Scanning directory: {directory_path}")
    count = 0
    for path in directory_path.rglob("*"):  # Use rglob for recursive search
        try:
            rel_parts = path.relative_to(directory_path).parts
        except ValueError:
            rel_parts = path.parts
        if any(_should_skip_internal_dir_name(part) for part in rel_parts):
            continue
        # Accept regular files or symlinks (for organized workflows and test datasets)
        if path.is_file() or path.is_symlink():
            if _is_transient_media_artifact(path) or _is_legacy_repair_artifact(path):
                continue
            file_paths.add(path)
            count += 1
            if progress_callback and count % 20000 == 0:
                try:
                    progress_callback(count)
                except Exception:
                    pass
            # Progress feedback for large directories
            if count % 100000 == 0:
                print(f"[SCAN] Found {count:,} files...")
    if progress_callback:
        try:
            progress_callback(count)
        except Exception:
            pass
    print(f"[SCAN] Scan complete: {len(file_paths):,} total files found")
    return file_paths


def get_directory_tree_stats(directory_path: Path, progress_callback=None, *, cancelled=None) -> tuple[int, float]:
    """
    Fast recursive filesystem stats for cache freshness checks.

    Returns:
        (file_count, max_mtime_seen) where max_mtime_seen is the latest mtime of
        any directory entry in the tree.
    """
    import os

    file_count = 0
    max_mtime = 0.0
    stack = [directory_path]

    try:
        root_stat = directory_path.stat()
        max_mtime = float(root_stat.st_mtime)
    except OSError:
        pass

    while stack:
        check_cancelled(cancelled)
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    check_cancelled(cancelled)
                    if _should_skip_internal_dir_name(entry.name) and entry.is_dir(follow_symlinks=False):
                        continue
                    try:
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue

                    mtime = float(getattr(stat, "st_mtime", 0.0) or 0.0)
                    if mtime > max_mtime:
                        max_mtime = mtime

                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False) or entry.is_symlink():
                        file_count += 1
                        if progress_callback and file_count % 20000 == 0:
                            try:
                                progress_callback(file_count)
                            except Exception:
                                pass
        except OSError:
            continue

    if progress_callback:
        try:
            progress_callback(file_count)
        except Exception:
            pass

    return file_count, max_mtime


def _relative_child_path(parent_rel: str, child_name: str) -> str:
    """Build a normalized relative path for a child entry."""
    return child_name if not parent_rel else f"{parent_rel}/{child_name}"


def _trace_new_media_refresh(model, generation, stage):
    if os.getenv('TAGGUI_ENABLE_FAULTHANDLER') != '1':
        return
    append_crash_context(
        f"[REFRESH_NEW] pid={os.getpid()} tid={threading.get_native_id()} "
        f"model={id(model):x} generation={generation} stage={stage}"
    )


def _normalize_relative_path(rel_path: str) -> str:
    """Normalize stored relative paths for internal comparisons."""
    return str(rel_path).replace("\\", "/")


def _to_native_relative_path(rel_path: str) -> str:
    """Convert an internal normalized relative path back to the host OS style."""
    return str(Path(_normalize_relative_path(rel_path)))


def _should_skip_internal_dir_name(name: str) -> bool:
    """Return True for TagGUI-managed internal directories inside datasets."""
    return str(name) in ImageIndexDB.INTERNAL_DIR_NAMES


def _detect_image_suffix_from_header(path: Path) -> str | None:
    """Detect common image formats directly from the file header."""
    try:
        with path.open('rb') as file:
            header = file.read(64)
    except OSError:
        return None

    if header.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if header.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if header.startswith((b'GIF87a', b'GIF89a')):
        return '.gif'
    if header.startswith(b'BM'):
        return '.bmp'
    if header.startswith((b'II*\x00', b'MM\x00*')):
        return '.tif'
    if len(header) >= 12 and header.startswith(b'RIFF') and header[8:12] == b'WEBP':
        return '.webp'
    if len(header) >= 12 and header[4:12] in (b'ftypavif', b'ftypavis'):
        return '.avif'
    if header.startswith(b'\xff\x0a') or (
        len(header) >= 12 and header[4:12] == b'JXL \r\n\x87\n'
    ):
        return '.jxl'
    return None


def _detect_extensionless_image_suffix(path: Path) -> str | None:
    """Detect an image format when the current suffix is missing or invalid."""
    if str(path.suffix).lower() in _REPAIRABLE_IMAGE_SUFFIXES:
        return None
    return _detect_image_suffix_from_header(path)


def _needs_image_extension_repair(path: Path) -> bool:
    """Return whether ``path`` has no usable still-image suffix."""
    return str(path.suffix).lower() not in _REPAIRABLE_IMAGE_SUFFIXES


def _extensionless_repair_cache_path(directory_path: Path) -> Path:
    return ImageIndexDB.db_dir_path(directory_path) / 'extensionless_repair_cache.json'


def _normalize_extensionless_cache_bucket(raw_bucket) -> dict[str, dict[str, float | int | str]]:
    if not isinstance(raw_bucket, dict):
        return {}
    return {
        str(rel_path): value
        for rel_path, value in raw_bucket.items()
        if isinstance(value, dict)
    }


def _load_extensionless_repair_cache(
    directory_path: Path,
) -> dict[str, dict[str, dict[str, float | int | str]]]:
    cache_path = _extensionless_repair_cache_path(directory_path)
    try:
        data = json.loads(cache_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return {'non_images': {}, 'rename_failed_images': {}}
    if not isinstance(data, dict) or data.get('version') != 1:
        return {'non_images': {}, 'rename_failed_images': {}}
    return {
        'non_images': _normalize_extensionless_cache_bucket(data.get('non_images')),
        'rename_failed_images': _normalize_extensionless_cache_bucket(
            data.get('rename_failed_images')
        ),
    }


def _save_extensionless_repair_cache(
    directory_path: Path,
    repair_cache: dict[str, dict[str, dict[str, float | int | str]]],
):
    cache_path = _extensionless_repair_cache_path(directory_path)
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_suffix(cache_path.suffix + '.tmp')
        tmp_path.write_text(
            json.dumps(
                {
                    'version': 1,
                    'non_images': repair_cache.get('non_images', {}),
                    'rename_failed_images': repair_cache.get('rename_failed_images', {}),
                },
                separators=(',', ':'),
            ),
            encoding='utf-8',
        )
        tmp_path.replace(cache_path)
    except OSError:
        pass


def _extensionless_cache_entry_matches(
    entry: dict[str, float | int | str] | None,
    stat_result,
) -> bool:
    if not isinstance(entry, dict):
        return False
    try:
        cached_size = int(entry.get('size', -1))
        cached_mtime = float(entry.get('mtime', -1.0))
        current_size = int(getattr(stat_result, 'st_size', -2))
        current_mtime = float(getattr(stat_result, 'st_mtime', -2.0))
    except (TypeError, ValueError):
        return False
    return cached_size == current_size and abs(cached_mtime - current_mtime) <= 0.001


def _unique_detected_image_path(path: Path, suffix: str) -> Path:
    candidate = _preferred_repaired_image_path(path, suffix)
    if not candidate.exists():
        return candidate

    counter = 2
    while True:
        # Parenthesized copy markers are not mistaken for TagGUI's legacy
        # numbered repair artifacts and keep the repaired extension singular.
        candidate = candidate.with_name(f"{candidate.stem}({counter}){suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def _preferred_repaired_image_path(path: Path, suffix: str) -> Path:
    """Build a clean target name for a file with a missing/bogus suffix.

    Download/cache-buster names commonly look like ``name.jpg.v123``.  The
    actual format is in the header, so remove the trailing cache-buster and
    replace an embedded claimed image extension when it disagrees with that
    header.  Copy markers such as ``name.jpg(1).v123`` are moved before the
    repaired extension to keep the result usable by normal path handling.
    """
    suffix = str(suffix).lower()
    stem = path.stem
    if stem.lower().endswith(suffix):
        # The bad suffix was appended after the correct extension.
        candidate_name = stem
    else:
        embedded_match = _EMBEDDED_IMAGE_SUFFIX_RE.match(stem)
        if embedded_match:
            base = embedded_match.group('base')
            copy_marker = embedded_match.group('copy')
            if copy_marker:
                base = f"{base}({copy_marker})"
            candidate_name = f"{base}{suffix}"
        else:
            candidate_name = f"{stem}{suffix}"
    return path.with_name(candidate_name)


def _unique_repaired_image_path(path: Path, suffix: str) -> Path:
    """Return a unique renamed path that uses the detected suffix."""
    candidate = _preferred_repaired_image_path(path, suffix)
    if candidate == path:
        return path
    if not candidate.exists():
        return candidate

    counter = 2
    while True:
        candidate = candidate.with_name(f"{candidate.stem}({counter}){suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def _record_extensionless_image_repair(directory_path: Path, repaired_count: int = 1):
    if repaired_count <= 0:
        return
    key = str(Path(directory_path).resolve())
    with _extensionless_repair_log_lock:
        _extensionless_repair_log_counts[key] = (
            _extensionless_repair_log_counts.get(key, 0) + int(repaired_count)
        )


def _pop_extensionless_image_repair_count(directory_path: Path) -> int:
    key = str(Path(directory_path).resolve())
    with _extensionless_repair_log_lock:
        return int(_extensionless_repair_log_counts.pop(key, 0) or 0)


def _print_extensionless_image_repair_summary(directory_path: Path):
    repaired_count = _pop_extensionless_image_repair_count(directory_path)
    if repaired_count > 0:
        print(f"[SCAN] Repaired {repaired_count:,} image file extension(s)")


def repair_extensionless_image_path(
    path: Path,
    scan_root: Path | None = None,
    rel_path: str | None = None,
    stat_result=None,
    repair_cache: dict[str, dict[str, dict[str, float | int | str]]] | None = None,
    *, cancelled=None,
) -> Path:
    """Rename an image with a missing/bogus suffix to its detected suffix."""
    cache_key = _normalize_relative_path(rel_path) if rel_path else None
    non_image_cache = repair_cache.get('non_images', {}) if repair_cache is not None else None
    rename_failed_cache = (
        repair_cache.get('rename_failed_images', {})
        if repair_cache is not None
        else None
    )
    if (
        cache_key
        and stat_result is not None
        and (
            (
                non_image_cache is not None
                and _extensionless_cache_entry_matches(non_image_cache.get(cache_key), stat_result)
            )
            or (
                rename_failed_cache is not None
                and _extensionless_cache_entry_matches(rename_failed_cache.get(cache_key), stat_result)
            )
        )
    ):
        return path

    check_cancelled(cancelled)
    detected_suffix = _detect_extensionless_image_suffix(path)
    check_cancelled(cancelled)
    if detected_suffix is None:
        if cache_key and stat_result is not None and non_image_cache is not None:
            try:
                non_image_cache[cache_key] = {
                    'size': int(getattr(stat_result, 'st_size')),
                    'mtime': float(getattr(stat_result, 'st_mtime')),
                }
            except (TypeError, ValueError):
                pass
        return path

    repaired_path = _unique_detected_image_path(path, detected_suffix)
    try:
        path.rename(repaired_path)
        if cache_key:
            if non_image_cache is not None:
                non_image_cache.pop(cache_key, None)
            if rename_failed_cache is not None:
                rename_failed_cache.pop(cache_key, None)
        _record_extensionless_image_repair(scan_root or path.parent)
        return repaired_path
    except OSError as e:
        if cache_key and stat_result is not None and rename_failed_cache is not None:
            try:
                rename_failed_cache[cache_key] = {
                    'size': int(getattr(stat_result, 'st_size')),
                    'mtime': float(getattr(stat_result, 'st_mtime')),
                    'suffix': detected_suffix,
                }
            except (TypeError, ValueError):
                pass
        print(f"[SCAN] Failed to repair image extension {path}: {e}")
        return path


@dataclass(frozen=True)
class ImageExtensionRepair:
    path: Path
    suffix: str
    source_stat: os.stat_result
    existing_repaired: Path | None


def prepare_image_extension_repair(path: Path, cancelled=None) -> ImageExtensionRepair | None:
    """Inspect the source and discover existing repair variants on a worker."""
    if cancelled is not None and cancelled.is_set():
        return None
    try:
        stat_result = path.stat()
    except OSError:
        return None
    detected_suffix = _detect_image_suffix_from_header(path)
    suffix = path.suffix.lower()
    canonical_suffix = {'.jpeg': '.jpg', '.tiff': '.tif'}.get(suffix, suffix)
    if detected_suffix is None or canonical_suffix == detected_suffix:
        return None
    with _mismatched_repair_lock:
        blocked_entry = _mismatched_repair_blocked_cache.get(str(path))
        if (blocked_entry and blocked_entry.get('size') == stat_result.st_size
                and blocked_entry.get('mtime') == stat_result.st_mtime
                and blocked_entry.get('suffix') == detected_suffix):
            return None

    existing_repaired = _find_existing_repaired_sibling(path, (detected_suffix,), cancelled)
    if cancelled is not None and cancelled.is_set():
        return None
    return ImageExtensionRepair(path, detected_suffix, stat_result, existing_repaired)


def repair_mismatched_image_extension_path(path: Path, *, allow_cached_copy: bool = True) -> Path:
    repair = prepare_image_extension_repair(path)
    if repair is None:
        return path
    return apply_image_extension_repair(repair, allow_cached_copy=allow_cached_copy)


def apply_image_extension_repair(repair: ImageExtensionRepair, *, allow_cached_copy: bool) -> Path:
    path, detected_suffix = repair.path, repair.suffix
    stat_result = repair.source_stat
    try:
        current = path.stat()
    except OSError:
        return path
    if ((current.st_ino, current.st_mtime_ns, current.st_size) !=
            (stat_result.st_ino, stat_result.st_mtime_ns, stat_result.st_size)):
        return path
    cache_key = str(path)
    existing_repaired = repair.existing_repaired
    if existing_repaired is not None and existing_repaired.is_file():
        print(
            f"[REPAIR] Reusing existing repaired image extension: "
            f"{path.name} -> {existing_repaired.name}"
        )
        return existing_repaired

    repaired_path = _unique_repaired_image_path(path, detected_suffix)
    try:
        path.rename(repaired_path)
        with _mismatched_repair_lock:
            _mismatched_repair_blocked_cache.pop(cache_key, None)
        print(f"[REPAIR] Renamed mismatched image extension: {path.name} -> {repaired_path.name}")
        return repaired_path
    except OSError as e:
        if stat_result is not None:
            with _mismatched_repair_lock:
                _mismatched_repair_blocked_cache[cache_key] = {
                    'size': int(getattr(stat_result, 'st_size')),
                    'mtime': float(getattr(stat_result, 'st_mtime')),
                    'suffix': str(detected_suffix),
                }
        try:
            if repaired_path.exists():
                detected_repaired_suffix = _detect_image_suffix_from_header(repaired_path)
                if str(detected_repaired_suffix or '').lower() == str(detected_suffix).lower():
                    print(
                        f"[REPAIR] Using existing repaired image extension: "
                        f"{path.name} -> {repaired_path.name}"
                    )
                    return repaired_path
        except OSError:
            pass

        if not allow_cached_copy:
            print(
                f"[REPAIR] Rename blocked for mismatched image extension {path}: {e}"
            )
            return path

        try:
            cached_repaired_path = _cached_repair_target_path(path, detected_suffix)
            shutil.copy2(path, cached_repaired_path)
            print(
                f"[REPAIR] Copied locked mismatched image extension to cache: "
                f"{path.name} -> {cached_repaired_path.name}"
            )
            return cached_repaired_path
        except OSError as copy_error:
            print(
                f"[REPAIR] Failed to repair mismatched image extension {path}: "
                f"rename={e}; copy={copy_error}"
            )
            return path


def commit_image_extension_repair(repair, directory, db_path, cancelled):
    """Commit a prepared rename and its index update on one background worker."""
    original = repair.path
    repaired = original
    with get_media_file_lock(original):
        try:
            with ExitStack() as resources:
                conn = None
                if cancelled.is_set():
                    return original
                if db_path is not None and db_path.is_file():
                    conn = resources.enter_context(closing(sqlite3.connect(
                        db_path.resolve().as_uri() + '?mode=rw', uri=True, timeout=5
                    )))
                    resources.enter_context(conn)
                    conn.execute('BEGIN IMMEDIATE')
                if cancelled.is_set():
                    return original
                repaired = apply_image_extension_repair(repair, allow_cached_copy=False)
                if repaired == original:
                    return original
                if conn is not None:
                    stat = repaired.stat()
                    ImageIndexDB.update_indexed_media_path(
                        conn.cursor(), str(original.relative_to(directory)),
                        str(repaired.relative_to(directory)), stat.st_mtime, stat.st_ctime,
                        stat.st_size, repaired.suffix.lower().lstrip('.')
                    )
            return repaired
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(f"[REPAIR] Could not commit extension repair for {original}: {exc}")
            if repaired != original and not original.exists() and repair.existing_repaired is None:
                try:
                    repaired.rename(original)
                except OSError as rollback_error:
                    print(f"[REPAIR] Could not restore {original}: {rollback_error}")
                    return repaired
            return original


def _path_is_within_subtree(rel_path: str, subtree_rel: str) -> bool:
    """Return True when rel_path belongs to subtree_rel (or subtree_rel is root)."""
    rel_path = _normalize_relative_path(rel_path)
    subtree_rel = _normalize_relative_path(subtree_rel)
    if not subtree_rel:
        return True
    return rel_path == subtree_rel or rel_path.startswith(f"{subtree_rel}/")


def scan_directory_snapshot(
    directory_path: Path,
    progress_callback=None,
    repair_extensionless_images: bool = False,
    *, cancelled=None,
) -> tuple[set[Path], tuple[int, float], dict[str, float]]:
    """
    Scan the full tree once and return:
    - all file paths
    - (file_count, max_mtime_seen)
    - directory mtimes keyed by relative directory path
    """
    import os
    import stat as stat_module

    file_paths: set[Path] = set()
    dir_mtimes: dict[str, float] = {}
    file_count = 0
    max_mtime = 0.0
    stack = [(directory_path, "")]
    extensionless_repair_cache = (
        _load_extensionless_repair_cache(directory_path)
        if repair_extensionless_images
        else None
    )

    print(f"[SCAN] Scanning directory: {directory_path}")

    while stack:
        check_cancelled(cancelled)
        current_path, rel_dir = stack.pop()

        try:
            dir_stat = current_path.stat()
            dir_mtime = float(getattr(dir_stat, "st_mtime", 0.0) or 0.0)
        except OSError:
            continue

        dir_mtimes[rel_dir] = dir_mtime
        if dir_mtime > max_mtime:
            max_mtime = dir_mtime

        child_dirs: list[tuple[Path, str]] = []
        try:
            with os.scandir(current_path) as entries:
                for entry in entries:
                    check_cancelled(cancelled)
                    if _should_skip_internal_dir_name(entry.name) and entry.is_dir(follow_symlinks=False):
                        continue
                    try:
                        entry_stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue

                    entry_mtime = float(getattr(entry_stat, "st_mtime", 0.0) or 0.0)
                    if entry_mtime > max_mtime:
                        max_mtime = entry_mtime

                    mode = getattr(entry_stat, "st_mode", 0)
                    if stat_module.S_ISDIR(mode):
                        child_dirs.append(
                            (Path(entry.path), _relative_child_path(rel_dir, entry.name))
                        )
                        continue

                    if stat_module.S_ISREG(mode) or entry.is_symlink():
                        file_path = Path(entry.path)
                        if _is_transient_media_artifact(file_path):
                            continue
                        if repair_extensionless_images and _needs_image_extension_repair(file_path):
                            file_path = repair_extensionless_image_path(
                                file_path,
                                scan_root=directory_path,
                                rel_path=_relative_child_path(rel_dir, entry.name),
                                stat_result=entry_stat,
                                repair_cache=extensionless_repair_cache,
                                cancelled=cancelled,
                            )
                        if _is_legacy_repair_artifact(file_path):
                            continue
                        file_paths.add(file_path)
                        file_count += 1
                        if progress_callback and file_count % 256 == 0:
                            try:
                                progress_callback(file_count)
                            except Exception:
                                pass
                        if file_count % 100000 == 0:
                            print(f"[SCAN] Found {file_count:,} files...")
        except OSError:
            continue

        stack.extend(reversed(child_dirs))

    if progress_callback:
        try:
            progress_callback(file_count)
        except Exception:
            pass

    check_cancelled(cancelled)
    if repair_extensionless_images:
        _save_extensionless_repair_cache(
            directory_path,
            extensionless_repair_cache or {'non_images': {}, 'rename_failed_images': {}},
        )
        _print_extensionless_image_repair_summary(directory_path)
    print(f"[SCAN] Scan complete: {file_count:,} total files found")
    return file_paths, (file_count, max_mtime), dir_mtimes


def _prepare_directory_files(directory_path, cached_count, image_suffixes,
                             repair_extensions, pagination_threshold,
                             update, cancelled):
    """Discover files and populate the index using a private worker connection."""
    db = ImageIndexDB(directory_path)
    try:
        file_paths = None
        cache_stats = dir_mtimes = None
        if cached_count > 1000:
            update('Checking folder changes...')
            fs_count, fs_mtime = get_directory_tree_stats(
                directory_path,
                progress_callback=lambda count: update('Checking folder changes...', count),
                cancelled=cancelled,
            )
            try:
                saved_count = int(db.get_meta_value('path_cache_file_count'))
                saved_mtime = float(db.get_meta_value('path_cache_tree_mtime'))
            except (TypeError, ValueError):
                saved_count = saved_mtime = None
            if saved_count == fs_count and saved_mtime is not None and fs_mtime <= saved_mtime + .001:
                file_paths = {directory_path / path for path in db.get_all_paths()}
        if file_paths is None:
            update('Scanning folder files...')
            file_paths, cache_stats, dir_mtimes = scan_directory_snapshot(
                directory_path,
                progress_callback=lambda count: update('Scanning folder files...', count),
                repair_extensionless_images=repair_extensions,
                cancelled=cancelled,
            )
        check_cancelled(cancelled)
        image_paths = [path for path in file_paths if path.suffix.lower() in image_suffixes]
        indexed = len(image_paths) >= pagination_threshold
        if indexed:
            update('Indexing media...', 0, len(image_paths))
            db.bulk_insert_files(
                image_paths, directory_path,
                progress_callback=lambda count, total: update('Indexing media...', count, total),
                cancelled=cancelled,
            )
        check_cancelled(cancelled)
        if cache_stats is not None:
            db.set_meta_value('path_cache_file_count', str(int(cache_stats[0])))
            db.set_meta_value('path_cache_tree_mtime', f'{float(cache_stats[1]):.6f}')
            db.set_meta_value('path_cache_updated_at', f'{time.time():.6f}')
            db.replace_directory_signatures(dir_mtimes)
        return file_paths, indexed
    finally:
        db.close()


def get_changed_directory_roots(
    directory_path: Path,
    stored_dir_mtimes: dict[str, float],
) -> list[str]:
    """Return the minimal set of changed directory roots using stored directory mtimes."""
    if not stored_dir_mtimes:
        return [""]

    changed_roots: list[str] = []
    ordered_dirs = sorted(
        stored_dir_mtimes.keys(),
        key=lambda rel_dir: (rel_dir.count("/") if rel_dir else -1, rel_dir),
    )

    for rel_dir in ordered_dirs:
        if changed_roots and any(
            _path_is_within_subtree(rel_dir, changed_root)
            for changed_root in changed_roots
        ):
            continue

        current_path = directory_path if not rel_dir else directory_path / rel_dir
        try:
            current_mtime = float(getattr(current_path.stat(), "st_mtime", 0.0) or 0.0)
        except OSError:
            changed_roots.append(rel_dir)
            if not rel_dir:
                break
            continue

        stored_mtime = float(stored_dir_mtimes.get(rel_dir, 0.0) or 0.0)
        if abs(current_mtime - stored_mtime) > 0.001:
            changed_roots.append(rel_dir)
            if not rel_dir:
                break

    return changed_roots


def scan_image_paths_in_subtrees(
    directory_path: Path,
    subtree_roots: list[str],
    image_suffixes: AbstractSet[str],
    progress_callback=None,
    cooperative_yield: bool = False,
    repair_extensionless_images: bool = False,
) -> tuple[set[str], dict[str, float]]:
    """Scan image files and directory mtimes for the specified subtree roots."""
    import os
    import stat as stat_module
    import time as time_module

    image_rel_paths: set[str] = set()
    dir_mtimes: dict[str, float] = {}
    image_count = 0
    entry_count = 0
    yield_check_interval = 128
    yield_interval_seconds = 0.004
    yield_sleep_seconds = 0.001
    last_yield_ts = time_module.monotonic()
    extensionless_repair_cache = (
        _load_extensionless_repair_cache(directory_path)
        if repair_extensionless_images
        else None
    )

    if not subtree_roots:
        return image_rel_paths, dir_mtimes

    print(f"[SCAN] Refreshing {len(subtree_roots)} changed directory subtree(s)...")

    stack = []
    for subtree_rel in sorted(set(subtree_roots)):
        subtree_path = directory_path if not subtree_rel else directory_path / subtree_rel
        stack.append((subtree_path, subtree_rel))

    while stack:
        current_path, rel_dir = stack.pop()

        try:
            dir_stat = current_path.stat()
            dir_mtimes[rel_dir] = float(getattr(dir_stat, "st_mtime", 0.0) or 0.0)
        except OSError:
            continue

        child_dirs: list[tuple[Path, str]] = []
        try:
            with os.scandir(current_path) as entries:
                for entry in entries:
                    entry_count += 1
                    if cooperative_yield and entry_count % yield_check_interval == 0:
                        now = time_module.monotonic()
                        if now - last_yield_ts >= yield_interval_seconds:
                            time_module.sleep(yield_sleep_seconds)
                            last_yield_ts = time_module.monotonic()
                    if _should_skip_internal_dir_name(entry.name) and entry.is_dir(follow_symlinks=False):
                        continue
                    try:
                        entry_stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue

                    mode = getattr(entry_stat, "st_mode", 0)
                    if stat_module.S_ISDIR(mode):
                        child_dirs.append(
                            (Path(entry.path), _relative_child_path(rel_dir, entry.name))
                        )
                        continue

                    if not (stat_module.S_ISREG(mode) or entry.is_symlink()):
                        continue

                    file_path = Path(entry.path)
                    if _is_transient_media_artifact(file_path):
                        continue
                    if repair_extensionless_images and _needs_image_extension_repair(file_path):
                        file_path = repair_extensionless_image_path(
                            file_path,
                            scan_root=directory_path,
                            rel_path=_relative_child_path(rel_dir, entry.name),
                            stat_result=entry_stat,
                            repair_cache=extensionless_repair_cache,
                        )

                    suffix = file_path.suffix.lower()
                    if suffix not in image_suffixes:
                        continue
                    if _is_legacy_repair_artifact(file_path):
                        continue

                    image_rel_paths.add(_relative_child_path(rel_dir, file_path.name))
                    image_count += 1

                    if progress_callback and image_count % 20000 == 0:
                        try:
                            progress_callback(image_count)
                        except Exception:
                            pass

                    if image_count % 100000 == 0:
                        print(f"[SCAN] Found {image_count:,} image files...")
        except OSError:
            continue

        stack.extend(reversed(child_dirs))

    if progress_callback:
        try:
            progress_callback(image_count)
        except Exception:
            pass

    if repair_extensionless_images:
        _save_extensionless_repair_cache(
            directory_path,
            extensionless_repair_cache or {'non_images': {}, 'rename_failed_images': {}},
        )
        _print_extensionless_image_repair_summary(directory_path)
    print(f"[SCAN] Refresh complete: {image_count:,} image files found")
    return image_rel_paths, dir_mtimes


def repair_extensionless_images_in_directory(
    directory_path: Path,
    progress_callback=None,
) -> dict[str, Any]:
    """Scan a directory tree for missing/bogus image extensions and repair them."""
    import os
    import stat as stat_module

    directory_path = Path(directory_path)
    repair_cache = _load_extensionless_repair_cache(directory_path)
    repaired_paths: list[Path] = []
    extensionless_count = 0
    file_count = 0
    skipped_cached_count = 0
    failed_before = set(repair_cache.get('rename_failed_images', {}).keys())
    stack = [(directory_path, "")]
    cancelled = False

    while stack:
        if cancelled:
            break
        current_path, rel_dir = stack.pop()
        child_dirs: list[tuple[Path, str]] = []

        try:
            with os.scandir(current_path) as entries:
                for entry in entries:
                    if _should_skip_internal_dir_name(entry.name) and entry.is_dir(follow_symlinks=False):
                        continue
                    try:
                        entry_stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue

                    mode = getattr(entry_stat, "st_mode", 0)
                    if stat_module.S_ISDIR(mode):
                        child_dirs.append(
                            (Path(entry.path), _relative_child_path(rel_dir, entry.name))
                        )
                        continue

                    if not (stat_module.S_ISREG(mode) or entry.is_symlink()):
                        continue

                    file_count += 1
                    if progress_callback and file_count % 2000 == 0:
                        try:
                            if progress_callback(file_count, extensionless_count):
                                cancelled = True
                                break
                        except Exception:
                            pass

                    file_path = Path(entry.path)
                    if _is_transient_media_artifact(file_path):
                        continue
                    if not _needs_image_extension_repair(file_path):
                        continue

                    extensionless_count += 1
                    rel_path = _relative_child_path(rel_dir, entry.name)
                    cache_key = _normalize_relative_path(rel_path)
                    cached_non_image = _extensionless_cache_entry_matches(
                        repair_cache.get('non_images', {}).get(cache_key),
                        entry_stat,
                    )
                    cached_failed = _extensionless_cache_entry_matches(
                        repair_cache.get('rename_failed_images', {}).get(cache_key),
                        entry_stat,
                    )
                    if cached_non_image or cached_failed:
                        skipped_cached_count += 1
                        continue

                    repaired_path = repair_extensionless_image_path(
                        file_path,
                        scan_root=directory_path,
                        rel_path=rel_path,
                        stat_result=entry_stat,
                        repair_cache=repair_cache,
                    )
                    if repaired_path != file_path:
                        repaired_paths.append(repaired_path)
        except OSError:
            continue

        if cancelled:
            break
        stack.extend(reversed(child_dirs))

    if progress_callback:
        try:
            progress_callback(file_count, extensionless_count)
        except Exception:
            pass

    failed_after = set(repair_cache.get('rename_failed_images', {}).keys())
    _save_extensionless_repair_cache(directory_path, repair_cache)
    _print_extensionless_image_repair_summary(directory_path)

    return {
        'file_count': file_count,
        'extensionless_count': extensionless_count,
        'repaired_count': len(repaired_paths),
        'repaired_paths': repaired_paths,
        'skipped_cached_count': skipped_cached_count,
        'rename_failed_count': len(failed_after - failed_before),
        'cancelled': cancelled,
    }


def _set_low_priority_worker_process():
    """Best-effort low priority for a background helper process."""
    try:
        if sys.platform == 'win32':
            import ctypes
            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            ctypes.windll.kernel32.SetPriorityClass(
                ctypes.windll.kernel32.GetCurrentProcess(),
                BELOW_NORMAL_PRIORITY_CLASS,
            )
        else:
            import os
            os.nice(19)
    except Exception:
        pass


def _scan_image_paths_in_subtrees_worker(
    directory_path_str: str,
    subtree_roots: tuple[str, ...],
    image_suffixes: tuple[str, ...],
    repair_extensionless_images: bool = False,
) -> tuple[set[str], dict[str, float]]:
    """Process-safe wrapper for additions-only subtree discovery."""
    return scan_image_paths_in_subtrees(
        Path(directory_path_str),
        list(subtree_roots),
        set(image_suffixes),
        repair_extensionless_images=repair_extensionless_images,
        cooperative_yield=False,
    )


def extract_video_info(video_path: Path) -> tuple[tuple[int, int] | None, dict | None, QImage | None]:
    """
    Extract metadata and first frame from a video file.
    Returns: (dimensions, video_metadata, first_frame_image)

    Thread-safe: Uses global lock to prevent OpenCV/ffmpeg crashes.
    Returns QImage (thread-safe) instead of QPixmap (main-thread only).
    """
    with _video_lock:
        try:
            # Reject missing/truncated containers out of process before handing
            # them to OpenCV's in-process FFmpeg backend. Native decoder faults
            # cannot be caught by Python and would otherwise terminate TagGUI.
            probe = subprocess.run(
                [
                    'ffprobe', '-v', 'error', '-select_streams', 'v:0',
                    '-show_entries', 'stream=codec_type', '-of', 'json',
                    '--', str(video_path),
                ],
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=(
                    subprocess.CREATE_NO_WINDOW
                    if sys.platform.startswith('win') else 0
                ),
            )
            if probe.returncode != 0:
                print(
                    f"Skipping unreadable video metadata for {video_path}: "
                    f"{probe.stderr.strip() or 'ffprobe rejected the file'}"
                )
                return None, None, None

            import cv2

            # Force software decoding (CAP_FFMPEG backend, no DXVA/D3D11 HW accel).
            # OpenCV is built with DXVA + NVD3D11 support — if hw accel is active while
            # MPV's D3D11 renderer is running, both fight over the D3D11 device and trigger
            # exception 0xe24c4a02 in the GPU driver. SW decode avoids the conflict entirely.
            cap = cv2.VideoCapture(str(video_path), cv2.CAP_FFMPEG)
            cap.set(cv2.CAP_PROP_HW_ACCELERATION, cv2.VIDEO_ACCELERATION_NONE)
            if not cap.isOpened():
                return None, None, None

            # Get video properties
            fps = cap.get(cv2.CAP_PROP_FPS)
            frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            duration = frame_count / fps if fps > 0 else 0

            # Get SAR (Sample Aspect Ratio)
            sar_num = cap.get(cv2.CAP_PROP_SAR_NUM)
            sar_den = cap.get(cv2.CAP_PROP_SAR_DEN)

            video_metadata = {
                'fps': fps,
                'duration': duration,
                'frame_count': frame_count,
                'current_frame': 0,
                'sar_num': sar_num if sar_num > 0 else 1,
                'sar_den': sar_den if sar_den > 0 else 1
            }

            # Read first frame
            ret, frame = cap.read()
            cap.release()

            if not ret:
                return (width, height), video_metadata, None

            # Convert BGR to RGB — return QImage (thread-safe; caller converts to QPixmap if needed)
            frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            h, w, ch = frame_rgb.shape
            bytes_per_line = ch * w
            qt_image = QImage(frame_rgb.data.tobytes(), w, h, bytes_per_line, QImage.Format_RGB888)

            return (width, height), video_metadata, qt_image
        except (OSError, subprocess.SubprocessError) as e:
            print(f"Error probing video info from {video_path}: {e}")
            return None, None, None
        except Exception as e:
            print(f"Error extracting video info from {video_path}: {e}")
            return None, None, None


@dataclass
class HistoryItem:
    action_name: str
    tags: list[dict[str, list[str] | QRect | None | list[Marking]]]
    should_ask_for_confirmation: bool
    paginated_snapshot: dict[str, list[str]] | None = None
    paginated_review_snapshot: dict[str, dict[str, Any]] | None = None
    image_snapshots: list[dict[str, Any]] | None = None
    ideogram_sidecar_snapshots: list[dict[str, Any]] | None = None
    created_at_ns: int = field(default_factory=time.monotonic_ns)
    data_change_roles: tuple[int, ...] | None = None


class Scope(str, Enum):
    ALL_IMAGES = 'All images'
    FILTERED_IMAGES = 'Filtered images'
    SELECTED_IMAGES = 'Selected images'


class ImageListModel(QAbstractListModel):
    update_undo_and_redo_actions_requested = Signal()
    ideogram_sidecars_restored = Signal(list)
    image_history_restored = Signal(list)
    review_time_changed = Signal()

    @staticmethod
    def _parse_viewer_loop_markers(raw_markers) -> dict[str, dict[str, int | None]]:
        """Normalize viewer-specific loop markers loaded from metadata."""
        markers: dict[str, dict[str, int | None]] = {}
        if not isinstance(raw_markers, dict):
            return markers

        for scope, values in raw_markers.items():
            if not isinstance(scope, str) or not isinstance(values, dict):
                continue
            loop_start = values.get('loop_start_frame')
            loop_end = values.get('loop_end_frame')
            start_value = loop_start if isinstance(loop_start, int) else None
            end_value = loop_end if isinstance(loop_end, int) else None
            if start_value is None and end_value is None:
                continue
            markers[scope] = {
                'loop_start_frame': start_value,
                'loop_end_frame': end_value,
            }
        return markers

    @staticmethod
    def _serialize_viewer_loop_markers(image: Image) -> dict[str, dict[str, int | None]]:
        """Prepare viewer-specific loop markers for JSON persistence."""
        raw_markers = getattr(image, 'viewer_loop_markers', None)
        if not isinstance(raw_markers, dict):
            return {}

        serialized: dict[str, dict[str, int | None]] = {}
        for scope, values in raw_markers.items():
            if not isinstance(scope, str) or not isinstance(values, dict):
                continue
            loop_start = values.get('loop_start_frame')
            loop_end = values.get('loop_end_frame')
            start_value = loop_start if isinstance(loop_start, int) else None
            end_value = loop_end if isinstance(loop_end, int) else None
            if start_value is None and end_value is None:
                continue
            serialized[scope] = {
                'loop_start_frame': start_value,
                'loop_end_frame': end_value,
            }
        return serialized

    def _apply_loop_metadata_from_meta(self, image: Image, meta: dict):
        """Apply loop-related metadata from parsed JSON meta dict."""
        loop_start = meta.get('loop_start_frame')
        image.loop_start_frame = loop_start if isinstance(loop_start, int) else None
        loop_end = meta.get('loop_end_frame')
        image.loop_end_frame = loop_end if isinstance(loop_end, int) else None
        image.viewer_loop_markers = self._parse_viewer_loop_markers(
            meta.get('viewer_loop_markers')
        )
        floating_last_start = meta.get('floating_last_loop_start_frame')
        floating_last_end = meta.get('floating_last_loop_end_frame')
        if isinstance(floating_last_start, int) and isinstance(floating_last_end, int):
            if not isinstance(image.viewer_loop_markers, dict):
                image.viewer_loop_markers = {}
            image.viewer_loop_markers.setdefault(
                'floating_last',
                {
                    'loop_start_frame': floating_last_start,
                    'loop_end_frame': floating_last_end,
                },
            )

    def _apply_image_metadata_from_meta(self, image: Image, meta: dict):
        """Apply supported image/video metadata from a parsed sidecar JSON dict."""
        if not isinstance(meta, dict) or meta.get('version') != 1:
            return
        image.review_stickers = ReviewSticker.parse_many(meta.get('review_stickers'))
        owned_flags = meta.get('sticker_owned_flags', 0)
        image.sticker_owned_flags = owned_flags if isinstance(owned_flags, int) else 0
        crop = meta.get('crop')
        if isinstance(crop, list) and len(crop) == 4:
            try:
                image.crop = QRect(*crop)
            except Exception:
                pass

        sidecar_reaction_state = extract_sidecar_reaction_state(meta)
        if sidecar_reaction_state is not None:
            rating = sidecar_reaction_state.get('rating')
            love = sidecar_reaction_state.get('love')
            bomb = sidecar_reaction_state.get('bomb')
            reaction_updated_at = sidecar_reaction_state.get('reaction_updated_at')
            if isinstance(rating, float):
                image.rating = rating
            if love is not None:
                image.love = bool(love)
            if bomb is not None:
                image.bomb = bool(bomb)
            if reaction_updated_at is not None:
                image.reaction_updated_at = reaction_updated_at

        sidecar_review_state = extract_sidecar_review_state(meta)
        if sidecar_review_state is not None:
            review_rank = sidecar_review_state.get('review_rank')
            review_flags = sidecar_review_state.get('review_flags')
            review_updated_at = sidecar_review_state.get('review_updated_at')
            next_rank, next_flags = normalize_review_state(
                review_rank if review_rank is not None else getattr(image, 'review_rank', 0),
                review_flags if review_flags is not None else getattr(image, 'review_flags', 0),
            )
            image.review_rank = int(next_rank)
            image.review_flags = int(next_flags)
            if review_updated_at is not None:
                image.review_updated_at = review_updated_at

        workspace = meta.get('caption_workspace')
        if isinstance(workspace, dict) and workspace.get('version') == 1:
            needs_review, excluded = caption_attention_counts(
                normalize_caption_entries(workspace.get('entries'))
            )
            image.caption_needs_review_count = needs_review
            image.caption_excluded_count = excluded

        markings = meta.get('markings')
        if isinstance(markings, list):
            parsed_markings = []
            seen_markings = set()
            for marking_data in markings:
                if not isinstance(marking_data, dict):
                    continue
                rect = marking_data.get('rect')
                rect_type_name = marking_data.get('type')
                if not (isinstance(rect, list) and len(rect) == 4 and isinstance(rect_type_name, str)):
                    continue
                try:
                    marking = Marking(
                        label=marking_data.get('label'),
                        type=ImageMarking[rect_type_name],
                        rect=QRect(*rect).normalized(),
                        confidence=float(marking_data.get('confidence', 1.0) or 1.0),
                    )
                except Exception:
                    continue
                key = (
                    str(marking.label or ''),
                    marking.type,
                    round(float(marking.confidence), 6),
                    marking.rect.getRect(),
                )
                if key in seen_markings:
                    continue
                seen_markings.add(key)
                parsed_markings.append(marking)
            image.markings = parsed_markings

        self._apply_loop_metadata_from_meta(image, meta)

    def _read_cached_sidecar_meta(self, json_file_path: Path | None) -> dict | None:
        """Read a JSON sidecar once per path/mtime/size tuple within this session."""
        if json_file_path is None:
            return None
        try:
            stat = json_file_path.stat()
        except OSError:
            return None

        if stat.st_size <= 0:
            return None

        cache_key = str(json_file_path)
        with self._sidecar_meta_cache_lock:
            cached = self._sidecar_meta_cache.get(cache_key)
            if cached and cached[0] == float(stat.st_mtime) and cached[1] == int(stat.st_size):
                return cached[2]

        meta: dict | None
        try:
            # Foreign legacy workflows are negative cache entries, not retained
            # object graphs: cyclic GC can otherwise pause every Python thread.
            meta = read_taggui_metadata(json_file_path)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError):
            meta = None

        with self._sidecar_meta_cache_lock:
            self._sidecar_meta_cache[cache_key] = (
                float(stat.st_mtime),
                int(stat.st_size),
                meta,
            )

        return meta

    def reload_image_metadata_from_sidecar(self, image: Image) -> bool:
        """Rehydrate one loaded image after its sidecar was restored externally."""
        sidecar_path = self._preferred_sidecar_meta_path(image.path)
        if sidecar_path is None:
            return False
        with self._sidecar_meta_cache_lock:
            self._sidecar_meta_cache.pop(str(sidecar_path), None)
        meta = self._read_cached_sidecar_meta(sidecar_path)
        if not isinstance(meta, dict) or meta.get('version') != 1:
            return False
        self._apply_image_metadata_from_meta(image, meta)
        return True

    def _preferred_sidecar_meta_path(
        self,
        media_path: Path,
        available_json_path_strings: set[str] | None = None,
    ) -> Path | None:
        """Return the preferred metadata sidecar path for one media file."""
        if available_json_path_strings is not None:
            preferred_path = taggui_sidecar_path(media_path)
            legacy_path = legacy_json_sidecar_path(media_path)
            if str(preferred_path) in available_json_path_strings:
                return preferred_path
            if str(legacy_path) in available_json_path_strings:
                return legacy_path
            return None
        return preferred_taggui_sidecar_read_path(media_path)

    def _restore_rel_path_candidates(self, path: Path) -> list[str]:
        """Build normalized DB lookup candidates for a file path."""
        rel_candidates = []
        dir_path = Path(self._directory_path)
        for candidate_path in (path,):
            try:
                rel = str(candidate_path.relative_to(dir_path))
                rel_candidates.append(rel)
            except Exception:
                pass
        try:
            rel = str(path.resolve().relative_to(dir_path.resolve()))
            rel_candidates.append(rel)
        except Exception:
            pass

        normalized = []
        seen = set()
        for rel in rel_candidates:
            for var in (rel, rel.replace('\\', '/'), rel.replace('/', '\\')):
                if var not in seen:
                    seen.add(var)
                    normalized.append(var)

        if not normalized:
            normalized.append(path.name)
        return normalized

    def get_global_rank_for_path(self, path: Path) -> int:
        """Return the current paginated/global rank for a file path, or -1."""
        try:
            if not self._paginated_mode:
                for i, img in enumerate(self.images):
                    if img.path == path:
                        return i
                return -1

            if self._db is None:
                return -1

            if self._active_load_options is not None:
                try:
                    base_dir = Path(self._directory_path)

                    def _norm_rel(candidate_path: Path) -> str:
                        try:
                            rel = candidate_path.relative_to(base_dir)
                        except Exception:
                            rel = candidate_path
                        return str(rel).replace('\\', '/').casefold()

                    target_norm = _norm_rel(path)
                    target_name = path.name.casefold()
                    with self._page_load_lock:
                        row = 0
                        for page_num in sorted(self._pages.keys()):
                            for image in self._pages.get(page_num, []):
                                image_path = getattr(image, 'path', None)
                                if image_path is None:
                                    row += 1
                                    continue
                                if (
                                    _norm_rel(Path(image_path)) == target_norm
                                    or Path(image_path).name.casefold() == target_name
                                ):
                                    global_index = self.get_global_index_for_row(row)
                                    return int(global_index) if global_index >= 0 else row
                                row += 1
                except Exception:
                    pass

            normalized = self._restore_rel_path_candidates(path)
            print(f"[RESTORE] Checking rank for rel_path candidates: {normalized[:3]}")

            sort_field = getattr(self, '_sort_field', 'file_name')
            sort_dir = getattr(self, '_sort_dir', 'ASC')
            random_seed = getattr(self, '_random_seed', 1234567)
            filter_sql = getattr(self, '_filter_sql', '') or ''
            filter_bindings = getattr(self, '_filter_bindings', ()) or ()

            rank = -1
            for rel_path in normalized:
                rank = self._db.get_rank_of_image(
                    rel_path,
                    sort_field,
                    sort_dir,
                    filter_sql=filter_sql,
                    bindings=filter_bindings,
                    random_seed=random_seed,
                )
                if rank != -1:
                    break
            print(f"[RESTORE] DB returned rank: {rank}")
            return int(rank) if isinstance(rank, int) and rank >= 0 else -1
        except Exception as e:
            print(f"[RESTORE] get_global_rank_for_path error: {e}")
            return -1

    def resolve_restore_target(self, path: Path) -> dict[str, int] | None:
        """Resolve a stable global restore target without forcing page materialization."""
        try:
            target_global = int(self.get_global_rank_for_path(path))
        except Exception:
            return None
        if target_global < 0:
            return None

        try:
            page_size = int(getattr(self, 'PAGE_SIZE', 1000) or 1000)
        except Exception:
            page_size = 1000

        total_items = int(getattr(self, '_total_count', 0) or 0)
        if total_items <= 0 and not self._paginated_mode:
            total_items = len(self.images)
        if total_items <= 0:
            total_items = max(1, target_global + 1)

        target_page = max(0, int(target_global) // max(1, page_size))
        return {
            'target_global': int(target_global),
            'target_page': int(target_page),
            'page_size': int(page_size),
            'total_items': int(total_items),
        }

    def _get_target_window_pages(
        self,
        target_global: int,
        *,
        include_buffer: bool = True,
        prefer_forward: bool = False,
    ) -> tuple[int, int, int, int]:
        """Return target/visible page window for a global index."""
        total_items = int(getattr(self, '_total_count', 0) or 0)
        page_size = int(getattr(self, 'PAGE_SIZE', 1000) or 1000)
        last_page = max(0, (max(0, total_items) - 1) // max(1, page_size)) if total_items > 0 else 0
        target_page = max(0, min(last_page, int(target_global) // max(1, page_size)))

        if include_buffer:
            try:
                buffer_pages = int(settings.value('thumbnail_eviction_pages', 3, type=int))
            except Exception:
                buffer_pages = 3
            buffer_pages = max(1, min(buffer_pages, 6))
        else:
            buffer_pages = 0

        if prefer_forward:
            start_page = int(target_page)
            end_page = min(last_page, target_page + buffer_pages)
        else:
            start_page = max(0, target_page - buffer_pages)
            end_page = min(last_page, target_page + buffer_pages)
        return int(target_page), int(start_page), int(end_page), int(last_page)

    @staticmethod
    def _order_window_pages(start_page: int, end_page: int, target_page: int,
                            prefer_forward: bool = False) -> list[int]:
        """Visit the target, then alternating neighbors at increasing distance."""
        return sorted(
            range(start_page, end_page + 1),
            key=lambda page: (abs(page - target_page),
                              -page if prefer_forward else page),
        )

    def prepare_target_window(
        self,
        target_global: int,
        *,
        sync_target_page: bool = True,
        include_buffer: bool = True,
        adjacent_only: bool = False,
        target_first: bool = False,
        prefer_forward: bool = False,
        emit_update: bool = True,
        request_async_window: bool = True,
        restart_enrichment: bool = True,
        prune_to_window: bool = False,
    ) -> dict[str, int]:
        """Materialize the target page first, then request the surrounding window."""
        state = {
            'target_global': -1,
            'target_page': -1,
            'start_page': -1,
            'end_page': -1,
            'page_size': int(getattr(self, 'PAGE_SIZE', 1000) or 1000),
            'total_items': int(getattr(self, '_total_count', 0) or 0),
            'loaded_sync': 0,
            'loaded_row': -1,
        }
        if not self._paginated_mode:
            return state

        total_items = int(getattr(self, '_total_count', 0) or 0)
        if total_items <= 0:
            return state

        try:
            target_global = max(0, min(total_items - 1, int(target_global)))
        except Exception:
            return state

        page_size = int(getattr(self, 'PAGE_SIZE', 1000) or 1000)
        target_page, start_page, end_page, _last_page = self._get_target_window_pages(
            int(target_global),
            include_buffer=include_buffer,
            prefer_forward=prefer_forward,
        )
        if adjacent_only and include_buffer:
            # Limit the initial cold window to the immediate neighbors.
            # target_first can defer those neighbors until the destination lands.
            start_page = max(0, target_page - 1)
            end_page = min(_last_page, target_page + 1)

        state.update({
            'target_global': int(target_global),
            'target_page': int(target_page),
            'start_page': int(start_page),
            'end_page': int(end_page),
            'page_size': int(page_size),
            'total_items': int(total_items),
        })

        cold_target_first = bool(
            target_first and not sync_target_page and not self._pages.get(target_page)
        )
        self._target_page_first = (
            (int(self._page_load_generation), int(target_page))
            if cold_target_first else None
        )

        self.set_page_protection_window(start_page, end_page)
        # Supersede the old debounced window before it can enqueue work ahead
        # of this target. Stop obsolete reads cooperatively; retain useful
        # neighbors unless this cold destination owns the available workers.
        self._page_debouncer.stop()
        self._pending_page_range = None
        self.cancel_pending_loads_except(
            {int(target_page)}, running_keep_pages=(
                {int(target_page)} if cold_target_first
                else set(range(start_page, end_page + 1))
            ),
        )
        self._cancel_queued_thumbnails_outside_window(start_page, end_page)
        try:
            self._page_load_priority_page = int(target_page)
            self._page_load_priority_until = time.time() + 20.0
        except Exception:
            self._page_load_priority_page = None
            self._page_load_priority_until = 0.0

        if prune_to_window:
            try:
                self._prune_loaded_pages_to_window(int(start_page), int(end_page))
            except Exception:
                pass

        if sync_target_page:
            with self._page_load_lock:
                page_loaded = int(target_page) in self._pages
            if not page_loaded:
                self._load_page_sync(int(target_page))
                state['loaded_sync'] = 1
                self._bootstrap_complete = bool(getattr(self, '_pages', {}))
                if emit_update:
                    self._emit_pages_updated()

        if request_async_window:
            requested_pages = self._order_window_pages(
                int(start_page), int(end_page), int(target_page), prefer_forward,
            )
            if cold_target_first:
                # Metadata parsing is Python-heavy. A parallel neighbor can
                # delay the destination; the view requests both sides again
                # after installing its target geometry.
                requested_pages = [int(target_page)]
            for page_num in requested_pages:
                if state['loaded_sync'] and page_num == target_page:
                    continue
                self._request_page_load(int(page_num))

        if restart_enrichment and hasattr(self, '_start_paginated_enrichment'):
            try:
                self._start_paginated_enrichment(
                    window_pages={int(target_page)},
                    scope='window',
                )
            except Exception:
                pass

        if hasattr(self, 'get_loaded_row_for_global_index'):
            try:
                state['loaded_row'] = int(self.get_loaded_row_for_global_index(int(target_global)))
            except Exception:
                state['loaded_row'] = -1
        return state

    def _prune_loaded_pages_to_window(self, start_page: int, end_page: int):
        """Drop far loaded pages immediately so deep jumps isolate to the target band."""
        try:
            keep_start = int(start_page)
            keep_end = int(end_page)
        except Exception:
            return
        if keep_start > keep_end:
            keep_start, keep_end = keep_end, keep_start

        evicted_pages: list[int] = []
        with self._page_load_lock:
            stale_pages = [
                int(page_num)
                for page_num in list(self._pages.keys())
                if not (keep_start <= int(page_num) <= keep_end)
            ]
            if not stale_pages:
                return
            stale_set = set(stale_pages)
            for page_num in stale_pages:
                if page_num in self._pages:
                    del self._pages[page_num]
                    evicted_pages.append(page_num)
            if evicted_pages:
                self._page_load_order = [
                    int(page_num)
                    for page_num in self._page_load_order
                    if int(page_num) not in stale_set
                ]

        for page_num in evicted_pages:
            try:
                self._cancel_page_thumbnails(int(page_num))
            except Exception:
                pass

        if evicted_pages:
            self._emit_pages_updated()

    def get_index_for_path(self, path: Path) -> int:
        """Find the source row index for a given file path. Returns -1 if not found."""
        try:
             # Normal Mode
             if not self._paginated_mode:
                 for i, img in enumerate(self.images):
                     if img.path == path:
                         return i
             else:
                 rank = self.get_global_rank_for_path(path)
                 if rank == -1:
                     return -1

                 # Map Global Rank to Local Row (and load page if needed)
                 page_size = getattr(self, 'PAGE_SIZE', 1000)
                 target_page_num = rank // page_size
                 offset = rank % page_size

                 page_needed_loading = False
                 with self._page_load_lock:
                     if target_page_num not in self._pages:
                         print(f"[RESTORE] Loading target page {target_page_num} for restore")
                         self._load_page_sync(target_page_num)
                         page_needed_loading = True

                 if page_needed_loading:
                     # Notify view to update rowCount
                     self._emit_pages_updated()

                 # Calculate Local Row
                 # Iterate loaded pages in order to find where our target page sits.
                 # Important: loaded pages may be shorter than PAGE_SIZE because
                 # missing files are skipped when building Image objects.
                 with self._page_load_lock:
                     base_dir = Path(self._directory_path)

                     def _norm_rel(p: Path) -> str:
                         try:
                             rel = p.relative_to(base_dir)
                         except Exception:
                             rel = p
                         return str(rel).replace('\\', '/').casefold()

                     target_norm = _norm_rel(path)
                     target_name = path.name.casefold()
                     sorted_pages = sorted(self._pages.keys())
                     row_offset = 0
                     found_page = False
                     for p_num in sorted_pages:
                         if p_num == target_page_num:
                             found_page = True
                             break
                         # Add full length of preceding loaded pages
                         row_offset += len(self._pages[p_num])

                     if found_page:
                         page_images = self._pages.get(target_page_num, [])

                         # Fast-path if offset still maps to the exact requested path.
                         if 0 <= offset < len(page_images):
                             try:
                                 candidate = page_images[offset]
                                 if candidate and (
                                     _norm_rel(candidate.path) == target_norm
                                     or candidate.path.name.casefold() == target_name
                                 ):
                                     local_row = row_offset + offset
                                     print(f"[RESTORE] Mapped Global Rank {rank} to Local Row {local_row}")
                                     return local_row
                             except Exception:
                                 pass

                         # Robust fallback: resolve by exact path inside the loaded page.
                         for i, img in enumerate(page_images):
                             try:
                                 if img and (
                                     _norm_rel(img.path) == target_norm
                                     or img.path.name.casefold() == target_name
                                 ):
                                     local_row = row_offset + i
                                     print(
                                         f"[RESTORE] Remapped path within page {target_page_num}: "
                                         f"rank {rank} -> Local Row {local_row}"
                                     )
                                     return local_row
                             except Exception:
                                 continue

                         # If the exact image isn't present in the loaded page
                         # (stale DB / file moved), fail safely instead of returning
                         # a potentially wrong row.
                         print(
                             f"[RESTORE] Target path not found in loaded page {target_page_num}; "
                             f"aborting row map for rank {rank}"
                         )
                         return -1

                 return -1

        except Exception as e:
            print(f"[RESTORE] get_index_for_path error: {e}")
            pass
        return -1

    def get_image_at_row(self, row: int):
        """Get Image object at specific row, handling both normal and paginated modes."""
        try:
             # Normal Mode
             if not self._paginated_mode:
                 if 0 <= row < len(self.images):
                     return self.images[row]
                 return None
             
             # Paginated Mode
             if not hasattr(self, '_pages'):
                 return None

             # In buffered pagination, `row` is the position in the concatenated
             # loaded-pages list (sorted by page number), not a global rank.
             if row < 0:
                 return None

             with self._page_load_lock:
                 cumulative = 0
                 for page_num in sorted(self._pages.keys()):
                     page = self._pages.get(page_num) or []
                     page_size = len(page)
                     if row < cumulative + page_size:
                         idx_in_page = row - cumulative
                         if 0 <= idx_in_page < page_size:
                             return page[idx_in_page]
                         return None
                     cumulative += page_size
        except Exception:
            pass
        return None

    # Signals for pagination
    page_loaded = Signal(int, int)  # page_num, page-load generation
    ordered_view_ready = Signal(object)
    ordered_view_failed = Signal(str)
    initial_page_load_started = Signal()
    initial_page_load_finished = Signal()
    total_count_changed = Signal(int)  # Emitted when total image count changes
    indexing_progress = Signal(int, int)  # (current, total) during initial indexing
    # DISABLED: Cache warming causes UI blocking
    # cache_warm_progress = Signal(int, int)  # (cached_count, total_count) for background cache warming
    enrichment_complete = Signal()  # Emitted when background enrichment finishes
    enrichment_tags_updated = Signal()  # Dimension-only repairs do not change tags.
    paginated_enrichment_finished = Signal(object)  # Identity checked on UI delivery.
    dimensions_updated = Signal()  # Emitted when aspect ratios change (no layout invalidation)
    background_validation_progress = Signal(str, int, int, bool)  # label, current, maximum, done
    background_validation_applied = Signal(dict)  # applied background index refresh metadata
    extension_repair_committed = Signal(object)
    new_media_refresh_finished = Signal(dict)  # Async additions-only refresh result
    sidecar_reaction_migration_applied = Signal(int)  # imported curator-state count
    sidecar_review_migration_applied = Signal(int)  # imported review-state count
    sidecar_tag_migration_applied = Signal(int)  # reconciled txt-sidecar tag count
    paginated_maintenance_applied = Signal(dict)  # generation-scoped maintenance result
    # NEW: Signal for buffered mode page updates (avoids layoutChanged which crashes Qt)
    pages_updated = Signal(list)  # Emits list of currently loaded page numbers
    thumbnail_updates_ready = Signal()  # Batched visual refresh for paginated thumbnails
    stale_index_paths_detected = Signal(list, int, int)  # rel_paths, page_num, generation

    # Default threshold for enabling pagination mode (overridden by settings)
    PAGINATION_THRESHOLD = 0  # Will be loaded from settings
    PAGE_SIZE = 1000
    MAX_PAGES_IN_MEMORY = 20  # Increased from 5 to reduce evictions and crashes

    @staticmethod
    def _set_low_priority_thread():
        """Set low OS priority for worker threads to never interfere with UI."""
        import sys
        try:
            if sys.platform == 'win32':
                # Windows: Set thread priority to lowest
                import ctypes
                ctypes.windll.kernel32.SetThreadPriority(
                    ctypes.windll.kernel32.GetCurrentThread(),
                    -2  # THREAD_PRIORITY_LOWEST
                )
            else:
                # Unix/Linux: Set nice value to lowest priority
                import os
                os.nice(19)  # Lowest priority
        except Exception as e:
            # Silently ignore if setting priority fails
            pass

    def _ensure_scan_process_executor(self):
        """Create the process pool used for subtree discovery on demand."""
        if self._scan_process_disabled or self._scan_process_executor is not None:
            return
        try:
            import multiprocessing
            from concurrent.futures import ProcessPoolExecutor

            spawn_context = multiprocessing.get_context("spawn")
            self._scan_process_executor = ProcessPoolExecutor(
                max_workers=1,
                mp_context=spawn_context,
                initializer=_set_low_priority_worker_process,
            )
        except Exception as e:
            self._scan_process_disabled = True
            print(f"[REFRESH_NEW] Process scan disabled; falling back to thread scan: {e}")

    def _scan_changed_subtrees(
        self,
        directory_path: Path,
        changed_roots: list[str],
        image_suffixes: AbstractSet[str],
        repair_extensionless_images: bool = False,
    ) -> tuple[set[str], dict[str, float]]:
        """Discover media paths for changed subtrees, preferring a helper process."""
        if not self._scan_process_disabled:
            self._ensure_scan_process_executor()
            executor = self._scan_process_executor
            if executor is not None:
                try:
                    future = executor.submit(
                        _scan_image_paths_in_subtrees_worker,
                        str(directory_path),
                        tuple(changed_roots),
                        tuple(sorted(image_suffixes)),
                        repair_extensionless_images,
                    )
                    return future.result()
                except Exception as e:
                    print(
                        "[REFRESH_NEW] Process scan failed; falling back to "
                        f"thread scan: {e}"
                    )
                    try:
                        executor.shutdown(wait=False, cancel_futures=True)
                    except TypeError:
                        executor.shutdown(wait=False)
                    except Exception:
                        pass
                    self._scan_process_executor = None
                    self._scan_process_disabled = True

        return scan_image_paths_in_subtrees(
            directory_path,
            changed_roots,
            image_suffixes,
            cooperative_yield=True,
            repair_extensionless_images=repair_extensionless_images,
        )

    def __init__(self, image_list_image_width: int, tag_separator: str):
        super().__init__()
        # Always generate thumbnails at max size (512px) for best quality and performance
        # The view will scale them down/up as needed based on zoom level via setIconSize()
        # This decouples thumbnail generation size from display size
        self.thumbnail_generation_width = 512  # Max thumbnail size for generation
        self.image_list_image_width = image_list_image_width  # For layout sizing (SizeHintRole)
        self.tag_separator = tag_separator
        self.images: list[Image] = []
        self.undo_stack = deque(maxlen=UNDO_STACK_SIZE)
        self.redo_stack = []
        self._streaming_paginated_tag_history = None
        self._streaming_paginated_review_history = None
        self.proxy_image_list_model = None
        self.image_list_selection_model = None

        # Pagination mode state
        self._paginated_mode = False
        self._directory_load_in_progress = False
        self._total_count = 0  # Total images in paginated mode
        self._pages: dict = {}  # page_num -> list[Image]
        self._page_load_order: list = []  # LRU tracking
        self._loading_pages: set = set()  # Pages currently being loaded
        self._pending_page_results: dict[tuple[int, int], tuple[list[Image], list[str]]] = {}
        self._page_load_futures = {}
        self._page_load_cancellations = {}
        self._page_load_lock = threading.RLock()
        self._page_load_generation = 0
        self._view_prepare_task = LatestTask(self, name='ordered-view')
        self._view_prepare_task.completed.connect(self._accept_prepared_view)
        self._view_prepare_owner = None
        self._protected_page_window: tuple[int, int] | None = None
        self._db: ImageIndexDB = None
        self._directory_path: Path = None
        self._path_validation_generation = 0
        self._path_validation_satisfied_generation = -1
        self._pending_path_validation_result = None
        self._path_validation_lock = threading.Lock()
        self._native_qt_drag_active = False
        self._path_validation_drag_retry_pending = False
        self._background_validation_dialog = None
        self._sidecar_meta_cache = SidecarMetadataCache()
        self._sidecar_meta_cache_lock = threading.Lock()
        self._paginated_maintenance_lock = threading.Lock()
        self._paginated_maintenance_running = False
        self._new_media_refresh_running = False
        self._new_media_refresh_generation = 0
        self._scan_process_executor = None
        self._scan_process_disabled = False
        self._sort_field = 'mtime'
        self._sort_dir = 'DESC'
        self._active_load_options: LimitedLoadOptions | None = None
        self._scope_sql = ""
        self._scope_bindings = ()
        self._scope_rel_paths: tuple[str, ...] = ()
        self._filter_sql = ""       # Combined SQL passed to DB calls
        self._filter_bindings = ()  # Combined bindings
        self._text_filter_sql = ""  # Text filter portion only
        self._text_filter_bindings = ()
        self._media_type_sql = ""   # Media type portion only
        self._random_seed = 0
        self._pause_thumbnail_loading = False  # Pause during scrollbar drag for smooth dragging

        # Aspect ratio cache for masonry layout (avoids Qt model iteration on UI thread)
        self._aspect_ratio_cache: list[float] = []
        self._aspect_ratio_cache_lock = threading.Lock()  # Protect cache from race conditions

        # Separate ThreadPoolExecutors for loading vs saving (prioritize loads)
        # Load executor: 6 workers for fast thumbnail generation (UI blocking fixed with async queues + paint throttling)
        self._load_executor = DemandExecutor(max_workers=6, thread_name_prefix="thumb_load")
        self._enrichment_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="page_enrich",
            initializer=self._set_low_priority_thread,
        )
        self._refresh_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="folder_refresh",
            initializer=self._set_low_priority_thread,
        )
        # Save executor: single worker keeps disk pressure predictable during scroll.
        self._save_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="thumb_save",
            initializer=self._set_low_priority_thread
        )
        # Page loader executor for paginated mode
        self._page_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="page_load")
        
        # Debouncer for page requests during scrolling (avoids flooding executor)
        self._page_debouncer = QTimer(self)
        self._page_debouncer.setSingleShot(True)
        self._page_debouncer.setInterval(50)  # 50ms delay
        self._page_debouncer.timeout.connect(self._process_pending_page_requests)
        self._pending_page_range = None
        self._page_load_priority_page = None
        self._page_load_priority_until = 0.0
        self._target_page_first: tuple[int, int] | None = None
        self._metadata_filter_refresh_pending = False
        self._review_time_refresh_pending = False
        self._metadata_filter_refresh_in_progress = False
        # DISABLED: Cache warming causes UI blocking
        # Cache warming executor: 2 workers for proactive cache building when idle (low priority)
        # Reduced to 1 worker to minimize resource usage during idle warming
        # self._cache_warm_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cache_warm")

        self._thumbnail_futures = {}  # Normal rows or paginated paths -> thumbnail jobs
        self._thumbnail_lock = threading.RLock()  # Future.cancel can invoke cleanup inline.
        self._images_lock = threading.RLock()  # Protects images list and image objects from race conditions

        # Batch thumbnail updates to reduce Qt repaint overhead
        self._pending_thumbnail_updates = set()  # Indices with loaded thumbnails pending UI update
        self._thumbnail_batch_timer = QTimer(self)
        self._thumbnail_batch_timer.setSingleShot(True)
        self._thumbnail_batch_timer.setInterval(50)  # Batch updates every 50ms
        self._thumbnail_batch_timer.timeout.connect(self._flush_thumbnail_updates)

        # Track cache saves for reporting
        self._cache_saves_count = 0
        self._cache_saves_lock = threading.Lock()
        self._last_reported_saves = 0

        # Track REAL cache status per image (scan once, update incrementally)
        self._cache_status = {}  # Maps image index -> True if cached on disk
        self._cache_status_lock = threading.Lock()
        self._initial_cache_scan_done = False

        # DISABLED: Cache warming causes UI blocking
        # Track background cache warming (proactive cache building when idle)
        # self._cache_warm_cancelled = threading.Event()
        # self._cache_warm_futures = []  # List of futures for cache warming tasks
        # self._cache_warm_lock = threading.Lock()
        # self._cache_warm_progress = 0  # How many images have been cache-warmed
        # self._cache_warm_total = 0  # Total images to warm
        # self._cache_warm_running = False  # Is warming currently active?

        # Defer cache writes during scrolling to avoid I/O blocking
        self._is_scrolling = False  # Set by view during active scrolling
        self._pending_cache_saves = ThumbnailSaveQueue()
        self._pending_cache_saves_lock = threading.Lock()
        self._cache_flush_lock = threading.Lock()
        self._cache_flush_scheduled = False
        self._cache_writes_paused = False
        self._pending_db_cache_flags = []  # (owning DB, relative file name, source mtime)
        self._pending_db_cache_flags_lock = threading.Lock()

        # Timer for deferred DB flush (only when truly idle)
        self._db_flush_timer = QTimer(self)
        self._db_flush_timer.setSingleShot(True)
        self._db_flush_timer.timeout.connect(self._resume_thumbnail_cache_writes)
        self._db_flush_timer.setInterval(5000)  # 5 seconds idle before DB flush
        self._shutdown_requested = False

        # Track background enrichment
        self._enrichment_cancelled = threading.Event()
        self._enrichment_paused = threading.Event()  # Pause enrichment during masonry recalc
        self._suppress_enrichment_signals = False  # Suppress dataChanged during filtering
        self._enrichment_completed_flag = False  # Flag to trigger masonry recalc after enrichment
        self._final_recalc_timer = None  # Timer for final masonry recalc (only one should be active)
        self._enrichment_log_signature = None
        self._enrichment_log_batches = 0
        self._enrichment_log_total = 0
        self._enrichment_generation = 0

        # Queue for thread-safe dimension updates from background enrichment
        from queue import Queue
        self._enrichment_queue = Queue()
        self._enrichment_timer = None  # Timer to process queue on main thread

        # Queue for QImages waiting to be converted to QPixmap on main thread
        self._qimage_queue = []  # List of (idx, qimage, was_cached) tuples
        self._qimage_queue_lock = threading.Lock()
        self._qimage_timer = None  # QTimer for processing queue gradually

        # Connect page_loaded signal to handler (for pagination mode)
        self.page_loaded.connect(self._on_page_loaded_signal)
        self.extension_repair_committed.connect(self._install_extension_repair)
        self.paginated_enrichment_finished.connect(self._on_paginated_enrichment_finished)
        self.stale_index_paths_detected.connect(self._on_stale_index_paths_detected)
        self.background_validation_progress.connect(self._on_background_validation_progress)
        self.sidecar_tag_migration_applied.connect(self._on_sidecar_tag_migration_applied)
        self.sidecar_review_migration_applied.connect(self._on_sidecar_review_migration_applied)
        self.sidecar_reaction_migration_applied.connect(self.request_review_time_refresh)
        self.paginated_maintenance_applied.connect(self._on_paginated_maintenance_applied)
        self._flow_log_last: dict[str, float] = {}
        self._dimensions_update_timer = QTimer(self)
        self._dimensions_update_timer.setSingleShot(True)
        self._dimensions_update_timer.setInterval(300)
        self._dimensions_update_timer.timeout.connect(self._emit_dimensions_updated_debounced)
        self._last_dimensions_emit_at = 0.0
        self._recent_dimension_update_pages: set[int] = set()
        self._pending_paginated_dimension_updates = []
        self._paginated_dimension_updates_lock = threading.Lock()

    def _log_flow(self, component: str, message: str, *, level: str = "DEBUG",
                  throttle_key: str | None = None, every_s: float | None = None):
        """Timestamped, optionally throttled flow logging for pagination/masonry diagnostics."""
        if not should_emit_trace_log(component, message, level=level):
            return

        now = time.time()
        if throttle_key and every_s is not None:
            last = self._flow_log_last.get(throttle_key, 0.0)
            if (now - last) < every_s:
                return
            self._flow_log_last[throttle_key] = now
        ts = time.strftime("%H:%M:%S", time.localtime(now)) + f".{int((now % 1) * 1000):03d}"
        print(f"[{ts}][TRACE][{component}][{level}] {message}")

    def _close_background_validation_progress(self):
        """Close the non-modal validation progress dialog if it exists."""
        dialog = self._background_validation_dialog
        if dialog is None:
            return
        self._background_validation_dialog = None
        dialog.close()
        dialog.deleteLater()

    @Slot(str, int, int, bool)
    def _on_background_validation_progress(self, label: str, current: int,
                                           maximum: int, done: bool):
        """Update a non-modal progress window for background cache validation."""
        from PySide6.QtWidgets import QProgressDialog

        if done:
            self._close_background_validation_progress()
            return

        dialog = self._background_validation_dialog
        if dialog is None:
            dialog = QProgressDialog(label, "", 0, 0)
            dialog.setWindowTitle("Validating Folder")
            dialog.setWindowModality(Qt.NonModal)
            dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            dialog.setWindowFlag(Qt.WindowType.Tool, True)
            dialog.setCancelButton(None)
            dialog.setMinimumDuration(0)
            dialog.setAutoClose(False)
            dialog.setAutoReset(False)
            dialog.show()
            dialog.raise_()
            self._background_validation_dialog = dialog

        if maximum > 0:
            dialog.setRange(0, max(1, int(maximum)))
            dialog.setValue(max(0, min(int(current), dialog.maximum())))
        else:
            dialog.setRange(0, 0)

        if current >= 0:
            dialog.setLabelText(f"{label}\nFiles: {int(current):,}")
        else:
            dialog.setLabelText(label)
        if dialog.isVisible():
            dialog.raise_()

    def _schedule_dimensions_updated(self):
        """Coalesce frequent dimension updates into one masonry refresh signal."""
        now = time.time()
        if self._dimensions_update_timer.isActive():
            return
        delay_ms = 300
        # Throttle without dropping the last update in a burst. Otherwise a
        # repaired thumbnail can retain placeholder geometry until another event.
        if self._paginated_mode:
            remaining_ms = int((1.0 - (now - self._last_dimensions_emit_at)) * 1000)
            delay_ms = max(delay_ms, remaining_ms + 1)
        self._dimensions_update_timer.start(delay_ms)

    def _emit_dimensions_updated_debounced(self):
        self._last_dimensions_emit_at = time.time()
        self.dimensions_updated.emit()

    def consume_recent_dimension_update_pages(self) -> list[int]:
        """Return and clear pages whose dimensions changed since the last emit."""
        if not self._recent_dimension_update_pages:
            return []
        pages = sorted(int(page) for page in self._recent_dimension_update_pages if isinstance(page, int) and page >= 0)
        self._recent_dimension_update_pages.clear()
        return pages

    def _queue_paginated_dimension_updates(self, updates: list[tuple[str, tuple[int, int], object]], *, dataset_identity=None):
        """Queue DB-enriched page dimension updates for main-thread application."""
        if not updates:
            return
        if dataset_identity is None:
            dataset_identity = (self._page_load_generation, self._directory_path)
        with self._paginated_dimension_updates_lock:
            self._pending_paginated_dimension_updates.append((dataset_identity, list(updates)))
        QMetaObject.invokeMethod(
            self,
            "_apply_pending_paginated_dimension_updates",
            Qt.ConnectionType.QueuedConnection,
        )

    @Slot()
    def _apply_pending_paginated_dimension_updates(self):
        """Apply paginated window-repair dimensions to loaded in-memory pages."""
        with self._paginated_dimension_updates_lock:
            pending = list(self._pending_paginated_dimension_updates)
            self._pending_paginated_dimension_updates.clear()

        if not pending or not self._paginated_mode or not self._directory_path:
            return

        update_map = {}
        current_identity = (self._page_load_generation, self._directory_path)
        for dataset_identity, updates in pending:
            if dataset_identity != current_identity:
                continue
            for rel_path, dimensions, video_metadata in updates:
                if not rel_path or not dimensions:
                    continue
                update_map[str(rel_path).replace("\\", "/").casefold()] = (dimensions, video_metadata)
        if not update_map:
            return

        changed_pages = set()
        with self._page_load_lock:
            for page_num, page_images in self._pages.items():
                page_changed = False
                for image in page_images:
                    if not image:
                        continue
                    rel_path = _relative_image_path_key(image, self._directory_path)
                    update = update_map.get(rel_path)
                    if not update:
                        continue
                    dimensions, video_metadata = update
                    try:
                        old_dims = getattr(image, 'dimensions', None)
                        new_dims = (int(dimensions[0]), int(dimensions[1]))
                    except Exception:
                        continue
                    page_entry_changed = False
                    if old_dims != new_dims:
                        image.dimensions = new_dims
                        page_entry_changed = True
                    if (
                        video_metadata is not None
                        and getattr(image, 'video_metadata', None) != video_metadata
                    ):
                        image.video_metadata = video_metadata
                        page_entry_changed = True
                    if page_entry_changed:
                        page_changed = True
                if page_changed:
                    changed_pages.add(int(page_num))

        if changed_pages:
            self._recent_dimension_update_pages.update(changed_pages)
            self._schedule_dimensions_updated()

    @property
    def is_paginated(self) -> bool:
        """Check if model is in paginated mode."""
        return self._paginated_mode

    def get_all_loaded_images(self) -> list[Image]:
        """Get all currently loaded images (handles both modes).

        Both modes use self.images now (pagination just lazy-loads thumbnails).
        """
        return self.images

    def iter_all_images(self):
        """Iterate through all images that are currently loaded.

        Both modes use self.images now (pagination just lazy-loads thumbnails).
        """
        yield from self.images

    def get_aspect_ratios(self) -> list[float]:
        """Get cached aspect ratios for all images (fast, no Qt calls)."""
        with self._aspect_ratio_cache_lock:
            return self._aspect_ratio_cache.copy()  # Return copy to prevent concurrent modification

    def get_buffered_aspect_ratios(self) -> tuple[list[tuple[int, float]], int, int]:
        """Get aspect ratios for ONLY loaded pages (buffered masonry).

        Returns:
            tuple of (items_data, first_index, last_index) where:
            - items_data: list of (global_index, aspect_ratio) for loaded pages only
            - first_index: global index of first loaded item
            - last_index: global index of last loaded item
        """
        if not self._paginated_mode:
            # Normal mode - return all
            return ([(i, ar) for i, ar in enumerate(self.get_aspect_ratios())], 0, len(self.images) - 1)
        
        if not self._pages:
            # Paginated mode but no pages loaded yet - return empty
            # DONT fallback to get_aspect_ratios() as it's expensive and breaks buffered logic
            return ([], 0, 0)

        # Get sorted page numbers (with lock to avoid race conditions)
        # CRITICAL: Hold lock while building data to prevent concurrent modifications
        with self._page_load_lock:
            if not self._pages:
                return ([], 0, 0)

            # Snapshot page numbers to avoid changes during iteration
            loaded_pages = sorted(self._pages.keys())
            if not loaded_pages:
                return ([], 0, 0)

            items_data = []
            first_index = loaded_pages[0] * self.PAGE_SIZE
            last_index = (loaded_pages[-1] + 1) * self.PAGE_SIZE - 1
            last_index = min(last_index, self._total_count - 1)

            # Build aspect ratio list from loaded pages
            # Create a deep snapshot to avoid concurrent modification
            if loaded_pages:
                summary = f"{loaded_pages[0]}-{loaded_pages[-1]} ({len(loaded_pages)} pages)"
            else:
                summary = "none"
            self._log_flow("ASPECT_RATIOS", f"Iterating loaded pages: {summary}",
                           throttle_key="aspect_iter", every_s=2.0)
            for page_num in loaded_pages:
                if page_num not in self._pages:
                    continue  # Page was evicted during iteration

                page = self._pages[page_num]
                page_start_idx = page_num * self.PAGE_SIZE

                # Snapshot the page to avoid modifications during iteration
                try:
                    for offset, image in enumerate(list(page)):
                        if image is not None:
                            global_idx = page_start_idx + offset
                            ar = image.thumbnail_aspect_ratio
                            if ar < 1/3:
                                ar = 1/3  # Cap at 3:1 tall to match thumbnail crop
                            items_data.append((global_idx, ar))
                except Exception as e:
                    # Page was modified during iteration, skip it
                    print(f"[MASONRY] Page {page_num} modified during snapshot: {e}")
                    continue

        # DEBUG: Log index range
        if items_data:
            min_idx = min(item[0] for item in items_data)
            max_idx = max(item[0] for item in items_data)
            self._log_flow("ASPECT_RATIOS", f"Returning {len(items_data)} items, indices {min_idx}-{max_idx}",
                           throttle_key="aspect_return", every_s=2.0)

        return (items_data, first_index, last_index)

    def get_all_aspect_ratios(self) -> List[float]:
        """
        Get ALL aspect ratios from DB in current sort order.
        Used for Global Masonry Layout (stable alignment).
        """
        if self._db and self._paginated_mode:
            return self._db.get_ordered_aspect_ratios(
                sort_field=self._sort_field,
                sort_dir=self._sort_dir,
                filter_sql=self._filter_sql,
                bindings=self._filter_bindings,
                random_seed=self._random_seed
            )
        # Fallback for non-paginated mode (just use loaded images)
        return [img.aspect_ratio for img in self.images]

    def _rebuild_aspect_ratio_cache(self):
        """Rebuild aspect ratio cache when images change (thread-safe)."""
        # Both modes use self.images now
        try:
            import time
            start_time = time.time()
            images_snapshot = self.images[:]
            # Build cache with validation to prevent crashes from corrupted data
            new_cache = []
            corrupted_count = 0
            for img in images_snapshot:
                try:
                    ar = img.thumbnail_aspect_ratio
                    # Validate aspect ratio
                    if ar is None or ar != ar or ar <= 0:  # None or NaN or invalid
                        corrupted_count += 1
                        ar = 1.0
                    if ar > 100:
                        corrupted_count += 1
                        ar = 100
                    if ar < 1/3:
                        # Cap at 3:1 tall to match thumbnail crop limit
                        ar = 1/3
                    new_cache.append(ar)
                except Exception as e:
                    # Corrupted image object - use fallback
                    print(f"[CACHE] Corrupted aspect ratio for image, using 1.0: {e}")
                    corrupted_count += 1
                    new_cache.append(1.0)

            # Update cache atomically under lock
            with self._aspect_ratio_cache_lock:
                self._aspect_ratio_cache = new_cache

            elapsed = time.time() - start_time
            print(f"[CACHE] Rebuilt aspect ratio cache: {len(new_cache)} items in {elapsed:.2f}s ({corrupted_count} corrupted)")
        except Exception as e:
            print(f"[CACHE] Error rebuilding aspect ratio cache: {e}")
            import traceback
            traceback.print_exc()
            # Keep old cache if rebuild fails
            pass

    def get_masonry_data_for_range(self, start_idx: int, end_idx: int) -> list[tuple[int, float]]:
        """Get aspect ratios for a global index range in buffered mode.
        
        For loaded pages, returns actual aspect ratios. For unloaded pages, returns
        estimated aspect ratios (1.0) to enable virtual masonry calculation.
        
        Args:
            start_idx: Starting global index
            end_idx: Ending global index (inclusive)
            
        Returns:
            List of (global_index, aspect_ratio) tuples
        """
        if not self._paginated_mode:
            # Normal mode: just return from cache
            with self._aspect_ratio_cache_lock:
                return [(i, self._aspect_ratio_cache[i]) 
                        for i in range(start_idx, min(end_idx + 1, len(self._aspect_ratio_cache)))]
        
        items_data = []
        with self._page_load_lock:
            for idx in range(start_idx, min(end_idx + 1, self._total_count)):
                page_num = idx // self.PAGE_SIZE
                if page_num in self._pages:
                    page = self._pages[page_num]
                    offset = idx % self.PAGE_SIZE
                    if offset < len(page) and page[offset]:
                        items_data.append((idx, page[offset].thumbnail_aspect_ratio))
                    else:
                        items_data.append((idx, 1.0))  # Fallback for invalid offset
                else:
                    # Page not loaded - use estimated aspect ratio
                    items_data.append((idx, 1.0))
        
        return items_data


    # ========== Pagination Methods ==========

    def _get_page_for_index(self, index: int) -> int:
        """Get page number containing a given image index."""
        return index // self.PAGE_SIZE

    def _get_image_at_index(self, index: int) -> Image | None:
        """Get image at index in paginated mode, loading page if necessary."""
        if not self._paginated_mode:
            return self.images[index] if index < len(self.images) else None

        page_num = self._get_page_for_index(index)
        index_in_page = index % self.PAGE_SIZE

        # Check if page is loaded
        if page_num in self._pages:
            page_images = self._pages[page_num]
            if index_in_page < len(page_images):
                self._touch_page(page_num)
                return page_images[index_in_page]
            return None
        
        # Determine strict loading during scrolling
        return None

    def get_loaded_row_for_global_index(self, global_index: int) -> int:
        """Get the row number (0..loaded_count-1) for a global index. Returns -1 if not loaded.
        
        This is crucial for mapping virtual masonry global indices to valid Qt model indices
        for painting.
        """
        if not self._paginated_mode:
            return global_index if global_index < len(self.images) else -1
        
        target_page = global_index // self.PAGE_SIZE
        target_offset = global_index % self.PAGE_SIZE
        
        with self._page_load_lock:
            if target_page not in self._pages:
                return -1
            
            # Calculate row by summing lengths of all loaded pages before target
            row_offset = 0
            # Note: We must iterate in the same order as data() and rowCount()
            for page_num in sorted(self._pages.keys()):
                if page_num == target_page:
                    page_images = self._pages.get(page_num, [])
                    if 0 <= target_offset < len(page_images):
                        return row_offset + target_offset
                    return -1
                row_offset += len(self._pages[page_num])
        
        return -1

    def submit_extension_repair(self, repair, image, index, cancelled, notify_viewer):
        """Keep committed repairs owned by the folder even when the viewer moves on."""
        directory = self._directory_path
        db = self._db
        db_path = ImageIndexDB.db_base_path(directory) if directory is not None else None
        if db is not None and db._directory_path == directory:
            db_path = db.db_path if db.enabled and not db.schema_error else None

        def work():
            repaired = commit_image_extension_repair(repair, directory, db_path, cancelled)
            if repaired != repair.path:
                self.extension_repair_committed.emit(
                    (directory, image, index, repair.path, repaired, notify_viewer)
                )

        if self._refresh_executor is not None and not self._shutdown_requested:
            self._refresh_executor.submit(work)

    def _install_extension_repair(self, result):
        directory, image, index, old_path, repaired, notify_viewer = result
        if self._directory_path != directory or self._shutdown_requested:
            return
        row = index.row() if index.isValid() else -1
        resident = self.get_image_at_row(row) if row >= 0 else None
        if resident is None or resident.path != old_path:
            row = self.get_loaded_row_for_path(old_path)
            resident = self.get_image_at_row(row) if row >= 0 else None
        for record in (image, resident):
            if record is not None and record.path == old_path:
                record.path = repaired
                record.file_type = repaired.suffix.lower().lstrip('.')
                record.thumbnail = None
                record.thumbnail_qimage = None
        if resident is not None:
            changed = self.index(row, 0)
            self.dataChanged.emit(changed, changed, [Qt.ItemDataRole.DecorationRole])
        callback = notify_viewer()
        if callback is not None:
            callback(self, image, resident, repaired)

    def get_loaded_row_for_path(self, path: Path) -> int:
        """Return the loaded row for a path without triggering DB rank lookup or page loads."""
        try:
            if not self._paginated_mode:
                for i, img in enumerate(self.images):
                    if getattr(img, 'path', None) == path:
                        return i
                return -1

            base_dir = Path(self._directory_path)

            def _norm_rel(candidate_path: Path) -> str:
                try:
                    rel = candidate_path.relative_to(base_dir)
                except Exception:
                    rel = candidate_path
                return str(rel).replace('\\', '/').casefold()

            target_norm = _norm_rel(path)
            with self._page_load_lock:
                row = 0
                for page_num in sorted(self._pages.keys()):
                    for image in self._pages.get(page_num, []):
                        image_path = getattr(image, 'path', None)
                        if image_path is None:
                            row += 1
                            continue
                        if _relative_image_path_key(image, base_dir) == target_norm:
                            return int(row)
                        row += 1
        except Exception:
            pass
        return -1

    def _touch_page(self, page_num: int):
        """Update LRU order for a page."""
        if page_num in self._page_load_order:
            self._page_load_order.remove(page_num)
        self._page_load_order.append(page_num)

    def _request_page_load(self, page_num: int):
        """Request a page to be loaded in background."""
        if getattr(self, '_view_prepare_owner', None) is not None:
            return
        if self._shutdown_requested or self._page_executor is None:
            return
        with self._page_load_lock:
            generation = int(self._page_load_generation)
            target_first = getattr(self, '_target_page_first', None)
            if target_first is not None and target_first[0] == generation:
                target_page = target_first[1]
                target_pending = (
                    target_page in self._loading_pages
                    or (generation, target_page) in self._pending_page_results
                )
                bootstrap_page = bool(
                    page_num == 0 and getattr(self, '_initial_page_load_pending', False)
                )
                if (page_num != target_page and target_pending
                        and not self._pages.get(target_page) and not bootstrap_page):
                    return
            if self._pages.get(page_num) or page_num in self._loading_pages:
                return  # Already loaded or loading
            if (generation, int(page_num)) in self._pending_page_results:
                return  # Worker finished; its UI-thread delivery is pending.
            if page_num < 0 or page_num * self.PAGE_SIZE >= self._total_count:
                return
            if page_num in self._pages:
                # An empty result is not a ready target window. Allow recovery
                # after index reconciliation, without retrying on every paint.
                retry_times = getattr(self, '_empty_page_retry_times', None)
                if retry_times is None:
                    retry_times = self._empty_page_retry_times = {}
                now = time.monotonic()
                if now < retry_times.get(page_num, 0.0):
                    return
                retry_times[page_num] = now + 2.0
            self._loading_pages.add(page_num)
            cancel_event = threading.Event()
            self._page_load_cancellations[(generation, int(page_num))] = cancel_event
            load_snapshot = {
                'cancel_event': cancel_event,
                'db': self._db,
                'directory_path': self._directory_path,
                'sort_field': self._sort_field,
                'sort_dir': self._sort_dir,
                'filter_sql': self._filter_sql,
                'filter_bindings': tuple(self._filter_bindings or ()),
                'random_seed': self._random_seed,
            }

        # Submit background load
        # print(f"[PAGE request] Requesting Page {page_num}")
        with self._page_load_lock:
            if generation != self._page_load_generation:
                return
            try:
                load_snapshot['queued_at'] = time.monotonic()
                load_snapshot['priority'] = page_num == self._page_load_priority_page
                future = self._page_executor.submit(
                    self._load_page_async, page_num, generation, load_snapshot,
                )
                self._page_load_futures[(generation, int(page_num))] = future
            except Exception:
                self._loading_pages.discard(page_num)
                self._page_load_cancellations.pop((generation, int(page_num)), None)
                raise

    def _advance_page_load_generation(self) -> int:
        """Invalidate page workers owned by the previous model state."""
        task = getattr(self, '_view_prepare_task', None)
        if task is not None:
            task.cancel()
            self._view_prepare_owner = None
        # A page number means a different set of files after sort/filter/reset.
        # Neither an in-flight repair nor a cached "nothing to repair" result
        # can be reused across that change.
        cancel_event = getattr(self, '_enrichment_cancelled', None)
        if cancel_event is not None:
            cancel_event.set()
        self._enrichment_generation = int(getattr(self, '_enrichment_generation', 0)) + 1
        self._enrichment_running = False
        self._enrichment_zero_scope = None
        self._enrichment_zero_target_pages = None
        with self._page_load_lock:
            for cancel_event in self._page_load_cancellations.values():
                cancel_event.set()
            self._page_load_cancellations.clear()
            for future in self._page_load_futures.values():
                future.cancel()
            self._page_load_futures.clear()
            self._page_load_generation += 1
            self._loading_pages.clear()
            self._pending_page_results.clear()
            self._empty_page_retry_times = {}
            self._target_page_first = None
            return int(self._page_load_generation)

    def set_page_protection_window(self, start_page: int, end_page: int):
        """Protect active page window from LRU eviction churn."""
        try:
            s = int(start_page)
            e = int(end_page)
        except Exception:
            return
        if s > e:
            s, e = e, s
        with self._page_load_lock:
            self._protected_page_window = (s, e)

    def _prune_stale_index_paths(self, rel_paths: list[str]) -> tuple[int, int]:
        """Remove missing indexed files and refresh the current filtered total."""
        if not self._directory_path:
            return 0, int(getattr(self, "_total_count", 0) or 0)

        normalized_paths = sorted({str(path) for path in rel_paths if path})
        if not normalized_paths:
            return 0, int(getattr(self, "_total_count", 0) or 0)

        db = ImageIndexDB(self._directory_path)
        self._configure_filter_db(db)
        try:
            removed_count = int(db.remove_images_by_paths(normalized_paths) or 0)
            new_total = int(db.count(
                filter_sql=self._filter_sql,
                bindings=self._filter_bindings,
            ) or 0)
        finally:
            db.close()

        if self._paginated_mode:
            self._total_count = new_total

        return removed_count, new_total

    def _load_page_sync(self, page_num: int):
        """Load a page synchronously (for initial load)."""
        if not self._db:
            return

        images, missing_rel_paths = self._load_images_from_db(page_num)
        if missing_rel_paths:
            removed_count, _ = self._prune_stale_index_paths(missing_rel_paths)
            if removed_count > 0:
                images, _ = self._load_images_from_db(page_num)
        self._store_page(page_num, images)

    def cancel_pending_loads_except(self, keep_pages: set[int], *, running_keep_pages=None):
        """Cancel queued work and cooperatively stop obsolete running page reads."""
        keep_pages = set(keep_pages)
        running_keep_pages = set(keep_pages if running_keep_pages is None else running_keep_pages)
        if getattr(self, '_initial_page_load_pending', False):
            keep_pages.add(0)  # Bootstrap completion owns the initial activity signal.
            running_keep_pages.add(0)
        with self._page_load_lock:
            for key, future in list(self._page_load_futures.items()):
                generation, page_num = key
                cancelled = False
                if not future.done() and page_num not in keep_pages:
                    cancelled = future.cancel()
                    if not cancelled and page_num not in running_keep_pages:
                        cancel_event = self._page_load_cancellations.get(key)
                        if cancel_event is not None:
                            cancel_event.set()
                            cancelled = True
                if future.done() or cancelled:
                    self._page_load_futures.pop(key, None)
                    self._page_load_cancellations.pop(key, None)
                    if cancelled and generation == self._page_load_generation:
                        self._loading_pages.discard(page_num)

    def _load_page_async(
        self,
        page_num: int,
        generation: int,
        load_snapshot: dict,
    ):
        """Load a page in background thread."""
        started_at = time.monotonic()
        cancel_event = load_snapshot.get('cancel_event')
        try:
            with self._page_load_lock:
                if (
                    generation != self._page_load_generation
                    or page_num not in self._loading_pages
                    or (cancel_event is not None and cancel_event.is_set())
                ):
                    return

            active_db = load_snapshot.get('db')
            if not active_db:
                return

            images, missing_rel_paths = self._load_images_from_db(
                page_num,
                db=active_db,
                directory_path=load_snapshot.get('directory_path'),
                sort_field=load_snapshot.get('sort_field'),
                sort_dir=load_snapshot.get('sort_dir'),
                filter_sql=load_snapshot.get('filter_sql'),
                filter_bindings=load_snapshot.get('filter_bindings'),
                random_seed=load_snapshot.get('random_seed'),
                cancel_event=cancel_event,
            )
            # Never mutate Qt model-visible page state from a worker thread.
            # Transfer the result to the model's UI-thread signal handler.
            with self._page_load_lock:
                if generation != self._page_load_generation or (cancel_event is not None and cancel_event.is_set()):
                    return
                self._pending_page_results[(int(generation), int(page_num))] = (
                    images,
                    list(missing_rel_paths or []),
                )

            # Emit signal (will be handled on main thread via signal/slot mechanism)
            self.page_loaded.emit(int(page_num), int(generation))
            if load_snapshot.get('priority'):
                queue_ms = (started_at - load_snapshot.get('queued_at', started_at)) * 1000
                load_ms = (time.monotonic() - started_at) * 1000
                print(f"[NAV] Page {page_num + 1} ready: queue={queue_ms:.0f}ms load={load_ms:.0f}ms")
            # print(f"[ASYNC_LOAD] Signal emitted for Page {page_num}")

        except CancelledError:
            pass  # Superseded navigation; never deliver a partial page.
        except Exception as e:
            print(f"[PAGE] Error loading page {page_num}: {e}")
            import traceback
            traceback.print_exc()
        finally:
            with self._page_load_lock:
                key = (int(generation), int(page_num))
                if generation == self._page_load_generation and (
                    cancel_event is None or self._page_load_cancellations.get(key) is cancel_event
                ):
                    self._loading_pages.discard(page_num)
                    self._page_load_cancellations.pop(key, None)

    def _load_images_from_db(
        self,
        page_num: int,
        *,
        db: ImageIndexDB | None = None,
        directory_path: Path | None = None,
        sort_field: str | None = None,
        sort_dir: str | None = None,
        filter_sql: str | None = None,
        filter_bindings: tuple | None = None,
        random_seed: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[Image], list[str]]:
        """Load images from database for a specific page."""
        active_db = db or self._db
        base_dir = directory_path or self._directory_path
        if not active_db or not base_dir:
            return [], []

        if cancel_event is not None and cancel_event.is_set():
            raise CancelledError()
        rows = active_db.get_page(
            page=page_num,
            page_size=self.PAGE_SIZE,
            sort_field=sort_field if sort_field is not None else self._sort_field,
            sort_dir=sort_dir if sort_dir is not None else self._sort_dir,
            filter_sql=filter_sql if filter_sql is not None else self._filter_sql,
            bindings=filter_bindings if filter_bindings is not None else self._filter_bindings,
            random_seed=random_seed if random_seed is not None else self._random_seed,
        )
        return self._images_from_db_rows(rows, active_db, base_dir, cancel_event=cancel_event)

    def _load_images_from_db_ids(
        self,
        image_ids: list[int],
        *,
        db: ImageIndexDB | None = None,
        directory_path: Path | None = None,
    ) -> tuple[list[Image], list[str]]:
        """Load a stable ordered batch of images by database ID."""
        active_db = db or self._db
        base_dir = directory_path or self._directory_path
        if not active_db or not base_dir or not image_ids:
            return [], []
        rows = active_db.get_images_by_ids(image_ids)
        return self._images_from_db_rows(rows, active_db, base_dir)

    def _images_from_db_rows(
        self,
        rows: list[dict],
        active_db: ImageIndexDB,
        base_dir: Path,
        *,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[Image], list[str]]:
        """Build Image objects from DB rows for pages and background batches."""
        def check_cancelled():
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()

        check_cancelled()
        images = []
        missing_rel_paths: list[str] = []
        sidecar_reaction_updates: list[tuple[float, bool, bool, float | None, int]] = []
        sidecar_review_updates: list[tuple[int, int, float | None, int]] = []
        image_ids = [row['id'] for row in rows]
        tags_map = active_db.get_tags_for_images(image_ids)

        for row in rows:
            check_cancelled()
            file_path = base_dir / row['file_name']
            img_id = row['id']
            tags = self._filter_internal_db_tags(tags_map.get(img_id, []))

            # Skip files that no longer exist on disk (deleted outside app
            # or between sessions).  Lightweight stat check avoids showing
            # gray placeholders for stale DB entries.
            if not file_path.exists():
                missing_rel_paths.append(str(row['file_name']))
                continue

            image = Image(
                path=file_path,
                dimensions=(row['width'], row['height']),
                tags=tags,
                is_video=bool(row['is_video']),
                rating=row.get('rating', 0.0),
                love=bool(row.get('love', 0)),
                bomb=bool(row.get('bomb', 0)),
                reaction_updated_at=row.get('reaction_updated_at'),
                review_rank=int(row.get('review_rank', 0) or 0),
                review_flags=int(row.get('review_flags', 0) or 0),
                review_updated_at=row.get('review_updated_at'),
                caption_needs_review_count=int(row.get('caption_needs_review_count', 0) or 0),
                caption_excluded_count=int(row.get('caption_excluded_count', 0) or 0),
            )
            # Page construction runs in the loader worker. Prepare the key
            # there so applying one repaired dimension on the UI thread does
            # not rebuild relative paths for every resident image.
            _relative_image_path_key(image, base_dir)

            # Populate metadata
            image.file_size = row.get('file_size')
            image.file_type = row.get('file_type')
            image.ctime = row.get('ctime')
            image.mtime = row.get('mtime')

            if row['is_video']:
                image.video_metadata = {
                    'fps': row.get('video_fps'),
                    'duration': row.get('video_duration'),
                    'frame_count': row.get('video_frame_count')
                }

            # In paginated mode we still need sidecar loop metadata for playback loop markers.
            json_file_path = self._preferred_sidecar_meta_path(file_path)
            meta = self._read_cached_sidecar_meta(json_file_path)
            if meta is not None:
                merged_review_state = build_sidecar_review_recovery(row, meta)
                self._apply_image_metadata_from_meta(image, meta)
                merged_state = build_sidecar_reaction_recovery(row, meta)
                if merged_state:
                    sidecar_reaction_updates.append(
                        (
                            float(merged_state.get('rating', 0.0) or 0.0),
                            bool(merged_state.get('love', False)),
                            bool(merged_state.get('bomb', False)),
                            merged_state.get('reaction_updated_at'),
                            int(img_id),
                        )
                    )
                # Filtering reads the indexed state while badges paint the
                # materialized Image. Keep both views identical: use a newer
                # sidecar recovery when one exists, otherwise retain the DB
                # state (which may be newer than a stale/failed sidecar write).
                display_review_state = merged_review_state or row
                display_rank, display_flags = normalize_review_state(
                    display_review_state.get('review_rank', 0),
                    display_review_state.get('review_flags', 0),
                )
                image.review_rank = int(display_rank)
                image.review_flags = int(display_flags)
                image.review_updated_at = display_review_state.get('review_updated_at')
                if merged_review_state:
                    sidecar_review_updates.append(
                        (
                            int(merged_review_state.get('review_rank', 0) or 0),
                            int(merged_review_state.get('review_flags', 0) or 0),
                            merged_review_state.get('review_updated_at'),
                            int(img_id),
                        )
                    )

            images.append(image)

        check_cancelled()
        if sidecar_reaction_updates and hasattr(active_db, 'import_sidecar_reactions'):
            try:
                imported = int(active_db.import_sidecar_reactions(sidecar_reaction_updates) or 0)
                if imported > 0:
                    self.sidecar_reaction_migration_applied.emit(imported)
            except Exception:
                pass
        if sidecar_review_updates and hasattr(active_db, 'import_sidecar_review_state'):
            try:
                imported = int(active_db.import_sidecar_review_state(sidecar_review_updates) or 0)
                if imported > 0:
                    self.sidecar_review_migration_applied.emit(imported)
            except Exception:
                pass

        return images, missing_rel_paths

    def create_paginated_image_batch(
        self,
        *,
        selection_mode: str = 'all_except',
        selection_paths: tuple[str, ...] = (),
        filter_sql: str | None = None,
        filter_bindings: tuple | None = None,
        domain_count: int | None = None,
    ):
        """Create a repeatable batch for a paginated database domain."""
        if not self._paginated_mode or not self._db or not self._directory_path:
            return None
        from models.image_batch import PaginatedImageBatch

        effective_filter_sql = (
            str(self._filter_sql or '')
            if filter_sql is None
            else str(filter_sql or '')
        )
        effective_bindings = (
            tuple(self._filter_bindings or ())
            if filter_bindings is None
            else tuple(filter_bindings or ())
        )
        if domain_count is None:
            if (
                effective_filter_sql == str(self._filter_sql or '')
                and effective_bindings == tuple(self._filter_bindings or ())
            ):
                domain_count = int(self._total_count or 0)
            else:
                domain_count = int(self._db.count(
                    filter_sql=effective_filter_sql,
                    bindings=effective_bindings,
                ) or 0)

        relative_paths = []
        for selection_path in selection_paths:
            path = Path(selection_path)
            try:
                path = path.relative_to(self._directory_path)
            except ValueError:
                pass
            relative_paths.append(str(path))
        selected_path_count = len(set(relative_paths))
        count = (
            selected_path_count
            if selection_mode == 'only'
            else max(0, int(domain_count) - selected_path_count)
        )

        return PaginatedImageBatch(
            model=self,
            directory_path=Path(self._directory_path),
            count=count,
            sort_field=str(self._sort_field),
            sort_dir=str(self._sort_dir),
            filter_sql=effective_filter_sql,
            filter_bindings=effective_bindings,
            random_seed=int(self._random_seed or 0),
            selection_mode=selection_mode,
            selection_paths=tuple(relative_paths),
        )

    def create_paginated_domain_batch(self, *, filtered: bool = True):
        """Create a batch for the filtered view or its unfiltered folder scope."""
        if filtered:
            return self.create_paginated_image_batch()
        return self.create_paginated_image_batch(
            filter_sql=str(self._scope_sql or ''),
            filter_bindings=tuple(self._scope_bindings or ()),
        )

    @staticmethod
    def _filter_internal_db_tags(tags: list[str] | None) -> list[str]:
        if not tags:
            return []
        return [tag for tag in tags if tag and tag != '__no_tags__']

    def _rebuild_combined_filter(self):
        """Rebuild _filter_sql/_filter_bindings from text + media type parts."""
        parts = []
        bindings = ()
        if self._scope_sql:
            parts.append(f"({self._scope_sql})")
            bindings = tuple(self._scope_bindings)
        if self._media_type_sql:
            parts.append(self._media_type_sql)
        if self._text_filter_sql:
            parts.append(f"({self._text_filter_sql})")
            bindings = tuple(bindings) + tuple(self._text_filter_bindings)
        self._filter_sql = " AND ".join(parts)
        self._filter_bindings = bindings

    @staticmethod
    def _prepare_path_scope(db, rel_paths):
        """Build the same immutable membership for GUI setup or owned workers."""
        normalized_paths = []
        seen_paths = set()
        for rel_path in list(rel_paths or []):
            normalized = _normalize_relative_path(str(rel_path))
            if not normalized or normalized in seen_paths:
                continue
            seen_paths.add(normalized)
            normalized_paths.append(normalized)

        if not normalized_paths:
            sql, bindings = '', ()
        else:
            if len(normalized_paths) > 500:
                scope_id = db.register_path_scope(normalized_paths)
                sql = ("EXISTS(SELECT 1 FROM image_scopes s WHERE s.scope_id=? "
                       "AND s.file_name=replace(images.file_name, '\\', '/'))")
                bindings = (scope_id,)
            else:
                placeholders = ",".join("?" for _ in normalized_paths)
                sql = f"replace(file_name, '\\', '/') IN ({placeholders})"
                bindings = tuple(normalized_paths)
        return tuple(normalized_paths), sql, bindings

    def _set_scope_from_rel_paths(self, rel_paths: list[str] | set[str] | tuple[str, ...] | None):
        """Restrict the visible model to one explicit set of relative paths."""
        self._scope_rel_paths, self._scope_sql, self._scope_bindings = ImageListModel._prepare_path_scope(self._db, rel_paths)
        self._rebuild_combined_filter()

    def set_media_type_filter(self, media_type: str):
        """Set media type filter for paginated mode."""
        if media_type == 'Images':
            new_sql = "is_video = 0"
        elif media_type == 'Videos':
            new_sql = "is_video = 1"
        else:
            new_sql = ""

        if new_sql == self._media_type_sql:
            return
        self._media_type_sql = new_sql
        # Don't reload here — apply_filter will be called right after by the proxy

    def apply_filter(self, filter_struct: list | str | None, *, restore_path: Path | None = None):
        """Apply a filter to the paginated database view."""
        if not self._paginated_mode or not self._db:
            return
        old_text = (self._text_filter_sql, self._text_filter_bindings)

        try:
            text_sql, text_bindings = self._build_filter_sql(filter_struct)
        except Exception as e:
            print(f"Filter build error: {e}")
            text_sql, text_bindings = "", ()

        # Store text filter parts, then rebuild combined
        self._text_filter_sql = text_sql
        self._text_filter_bindings = text_bindings
        old_combined = (self._filter_sql, self._filter_bindings)
        self._rebuild_combined_filter()

        # Only reload if combined result changed
        if (self._filter_sql, self._filter_bindings) == old_combined:
            return

        clearing_text = bool(old_text[0]) and not text_sql
        self.prepare_ordered_view(
            reason='filter_clear' if clearing_text else 'filter',
            selected_path=restore_path if clearing_text else None,
            previous_query=old_combined,
            previous_text=old_text,
        )

    def prepare_ordered_view(self, *, reason='refresh', selected_path=None, previous_query=None,
                             stale_paths=(), previous_text=None, previous_order=None,
                             restore_selection=True, refresh_scope=False, target_global=None,
                             target_end=False):
        """Prepare count/rank/target records off-thread and accept one owned view."""
        if not self._paginated_mode or not self._db or self._shutdown_requested:
            return
        selection = self._capture_selected_image_paths()
        if (restore_selection and selected_path is None and target_global is None
                and reason != 'filter'):
            selected_path = selection[0]
        pending = self._view_prepare_owner
        if pending is not None and pending['previous_query'] is not None:
            previous_query = pending['previous_query']
            previous_text = pending['previous_text']
        if pending is not None and pending['previous_order'] is not None:
            previous_order = pending['previous_order']
        generation = self._advance_page_load_generation()
        protected = self._protected_page_window
        fallback_page = ((protected[0]+protected[1])//2 if protected is not None
                         else min(self._pages, default=0))
        scope_options = self._active_load_options if refresh_scope else None
        if (scope_options is None and pending is not None
                and pending.get('scope_options') == self._active_load_options):
            scope_options = pending.get('scope_options')
        snapshot = dict(db=self._db, directory=self._directory_path, generation=generation,
                        sort_field=self._sort_field, sort_dir=self._sort_dir,
                        filter_sql=self._filter_sql, bindings=tuple(self._filter_bindings),
                        random_seed=self._random_seed, reason=reason, selection=selection,
                        selected_path=selected_path,
                        previous_query=previous_query,
                        previous_text=previous_text,
                        previous_order=previous_order, restore_selection=restore_selection,
                        stale_paths=tuple(stale_paths),
                        resident_pages=tuple(sorted(self._pages)) if reason in ('metadata','refresh','delete') else (),
                         target_hint=(max(0, int(target_global)) if target_global is not None
                                      else 0 if reason in ('filter', 'filter_clear')
                                      else fallback_page*self.PAGE_SIZE),
                        target_end=bool(target_end),
                        scope_options=scope_options,
                        validation_generation=self._path_validation_generation,
                        media_sql=self._media_type_sql, text_sql=self._text_filter_sql,
                        text_bindings=tuple(self._text_filter_bindings),
                        tokenizer=getattr(getattr(self,'proxy_image_list_model',None),'tokenizer',None))
        self._view_prepare_owner = snapshot
        self._view_prepare_task.submit(self._prepare_ordered_view_worker, snapshot)

    def _prepare_ordered_view_worker(self, request, cancelled):
        started = time.monotonic()
        db = ImageIndexDB(request['directory'])
        try:
            db.configure_filter_tokenizer(request['tokenizer'])
            db.conn.set_progress_handler(lambda: int(cancelled.is_set()), 1000)
            if cancelled.is_set():
                raise CancelledError()
            if request['stale_paths']:
                db.remove_images_by_paths(list(request['stale_paths']))
            while True:
                if cancelled.is_set():
                    raise CancelledError()
                revision = db._order_revision()
                filter_sql, bindings = request['filter_sql'], request['bindings']
                scope = None
                if request.get('scope_options') is not None:
                    scope = ImageListModel._prepare_path_scope(db, db.get_limited_paths(request['scope_options']))
                    parts = [f'({scope[1]})'] if scope[1] else []
                    if request['media_sql']:
                        parts.append(request['media_sql'])
                    if request['text_sql']:
                        parts.append(f"({request['text_sql']})")
                    filter_sql = ' AND '.join(parts)
                    bindings = tuple(scope[2]) + request['text_bindings']
                query = dict(sort_field=request['sort_field'], sort_dir=request['sort_dir'],
                             filter_sql=filter_sql, bindings=bindings, random_seed=request['random_seed'])
                total = db.count_or_raise(filter_sql, bindings)
                target = (max(0, total - 1) if request.get('target_end')
                          else min(request.get('target_hint', 0), max(0, total - 1)))
                if request['selected_path'] is not None:
                    try:
                        relative = str(request['selected_path'].relative_to(request['directory']))
                        target = max(0, db.get_rank_of_image(relative, **query))
                    except ValueError:
                        pass
                page = target // self.PAGE_SIZE
                pages = [page] + [resident for resident in request['resident_pages']
                                 if resident != page and resident*self.PAGE_SIZE < total]
                prepared, missing = {}, []
                for resident in pages:
                    prepared[resident], absent = self._load_images_from_db(
                        resident, db=db, directory_path=request['directory'],
                        sort_field=request['sort_field'], sort_dir=request['sort_dir'],
                        filter_sql=filter_sql,filter_bindings=bindings,
                        random_seed=request['random_seed'],cancel_event=cancelled)
                    missing.extend(absent)
                    if cancelled.is_set():
                        raise CancelledError()
                if missing:
                    # Retry every affected rank after deletion, including further
                    # missing pages and retained metadata selections.
                    db.remove_images_by_paths(missing)
                    if db._order_revision() == revision:
                        raise RuntimeError('Missing index entries could not be removed')
                    continue
                if db._order_revision() != revision:
                    continue  # Hydration or another writer changed the order.
                for resident, records in prepared.items():
                    expected = max(0, min(self.PAGE_SIZE, total-resident*self.PAGE_SIZE))
                    if len(records) != expected:
                        raise RuntimeError('Page preparation failed; the existing view was retained')
                images = prepared[page]
                break
            return dict(request=request,total=total,target=target,page=page,images=images,pages=prepared,
                        refreshed_scope=scope, refreshed_filter=(filter_sql,bindings),
                        missing=missing,prepare_ms=(time.monotonic()-started)*1000)
        finally:
            db.close()

    def _accept_prepared_view(self, token, result, error):
        owner = self._view_prepare_owner
        if (owner is None or owner['db'] is not self._db
                or owner['directory'] != self._directory_path
                or owner['generation'] != self._page_load_generation):
            return
        self._view_prepare_owner = None
        if error is not None:
            if not isinstance(error, CancelledError):
                self._restore_prepared_view_configuration(owner)
                self.ordered_view_failed.emit(str(error))
                print(f'[VIEW] Preparation failed; existing view retained: {error}')
            return
        if result is None or result['request'] is not owner:
            return
        self._metadata_filter_refresh_in_progress = owner['reason'] == 'metadata'
        self.beginResetModel()
        try:
            if result.get('refreshed_scope') is not None:
                self._scope_rel_paths,self._scope_sql,self._scope_bindings = result['refreshed_scope']
                self._filter_sql,self._filter_bindings = result['refreshed_filter']
                if owner['validation_generation'] == self._path_validation_generation:
                    self._path_validation_satisfied_generation = owner['validation_generation']
            self._total_count = result['total']
            with self._page_load_lock:
                self._pages.clear()
                self._page_load_order.clear()
            for page,images in result['pages'].items():
                if images:
                    self._store_page(page,images,generation=owner['generation'])
        finally:
            self.endResetModel()
            QTimer.singleShot(0,lambda: setattr(self,'_metadata_filter_refresh_in_progress',False))
        self.total_count_changed.emit(self._total_count)
        self._emit_pages_updated()
        self.ordered_view_ready.emit(result)
        if getattr(self, '_initial_page_load_pending', False):
            self._initial_page_load_pending = False
            self._initial_warm_pages = ()
            self.initial_page_load_finished.emit()
            QTimer.singleShot(0,self._finalize_paginated_bootstrap_refresh)
        if owner['reason'] in ('metadata','refresh') and owner['restore_selection']:
            self._restore_selected_image_paths(owner['selection'])
        if self._total_count:
            center = result['page']
            self.set_page_protection_window(max(0,center-1),center+1)
            # Accepted target first; upper/lower neighbors retain balanced order.
            for neighbor in (center-1,center+1):
                if neighbor >= 0:
                    self._request_page_load(neighbor)
            self._start_paginated_enrichment(window_pages={center},scope='window')
        print(f"[VIEW] {owner['reason']} prepared={result['prepare_ms']:.0f}ms target={result['target']}")

    def _restore_prepared_view_configuration(self, owner):
        if owner['previous_order'] is not None:
            self._sort_field,self._sort_dir,self._random_seed = owner['previous_order']
        if owner['previous_query'] is not None:
            self._filter_sql,self._filter_bindings = owner['previous_query']
            if owner['previous_text'] is not None:
                self._text_filter_sql,self._text_filter_bindings = owner['previous_text']

    def quiesce_ordered_view(self):
        """Cancel preparation and keep the accepted view usable after rename failure."""
        owner = self._view_prepare_owner
        self._view_prepare_task.drain()
        if owner is not None:
            self._restore_prepared_view_configuration(owner)
        self._view_prepare_owner = None

    def _build_filter_sql(self, filter_node) -> tuple[str, tuple]:
        """Convert filter structure to SQL WHERE clause and bindings."""
        if filter_node is None:
            return "", ()

        # The token predicate is evaluated by a SQLite function so it uses the
        # same shared tokenizer as the non-paginated proxy.  Configure the
        # active connection before SQLite starts evaluating the expression.
        active_db = getattr(self, '_db', None)
        proxy_model = getattr(self, 'proxy_image_list_model', None)
        if active_db is not None and hasattr(active_db, 'configure_filter_tokenizer'):
            active_db.configure_filter_tokenizer(
                getattr(proxy_model, 'tokenizer', None),
            )

        real_tag_sql = (
            "tag IS NOT NULL AND tag != '' AND tag != '__no_tags__'"
        )
        
        if isinstance(filter_node, str):
            # Simple string search: tag OR filename
            pattern = contains_pattern(filter_node)
            return (
                "(file_name LIKE ? "
                "OR EXISTS(SELECT 1 FROM image_tags WHERE image_id=images.id AND "
                + real_tag_sql + " AND tag LIKE ?) "
                "OR EXISTS(SELECT 1 FROM image_ideogram_captions WHERE image_id=images.id AND search_text LIKE ?))",
                (pattern, pattern, pattern)
            )
            
        if isinstance(filter_node, list):
            if len(filter_node) == 0:
                return "", ()

            # Numeric triplet filters like ['stars', '>=', '4'].
            if len(filter_node) == 3 and isinstance(filter_node[0], str):
                key = str(filter_node[0]).strip().lower()
                cmp_op = str(filter_node[1]).strip()
                value_raw = filter_node[2]
                cmp_sql = {
                    '=': '=',
                    '==': '=',
                    '!=': '!=',
                    '<': '<',
                    '>': '>',
                    '<=': '<=',
                    '>=': '>=',
                }.get(cmp_op)
                if cmp_sql is not None:
                    if key == 'stars':
                        try:
                            stars_value = float(value_raw)
                        except Exception:
                            return "0", ()
                        # Ratings are stored as 0.0..1.0 floats.
                        return "(COALESCE(rating, 0) * 5.0) " + cmp_sql + " ?", (stars_value,)
                    if key == 'tags':
                        try:
                            tags_value = float(value_raw)
                        except Exception:
                            return "0", ()
                        return (
                            "(SELECT COUNT(*) FROM image_tags "
                            "WHERE image_id=images.id AND " + real_tag_sql + ") "
                            + cmp_sql + " ?",
                            (tags_value,),
                        )
                    if key == 'chars':
                        try:
                            chars_value = float(value_raw)
                        except Exception:
                            return "0", ()
                        # GROUP_CONCAT reproduces the caption string formed
                        # by joining real tags with the configured separator.
                        return (
                            "LENGTH(COALESCE((SELECT GROUP_CONCAT(tag, ?) "
                            "FROM image_tags WHERE image_id=images.id AND "
                            + real_tag_sql + "), '')) "
                            + cmp_sql + " ?",
                            (self.tag_separator, chars_value),
                        )
                    if key == 'tokens':
                        try:
                            tokens_value = float(value_raw)
                        except Exception:
                            return "0", ()
                        return (
                            "TAGGUI_TOKEN_COUNT(COALESCE((SELECT GROUP_CONCAT(tag, ?) "
                            "FROM image_tags WHERE image_id=images.id AND "
                            + real_tag_sql + "), '')) "
                            + cmp_sql + " ?",
                            (self.tag_separator, tokens_value),
                        )
                    if key == 'width':
                        try:
                            width_value = int(value_raw)
                        except Exception:
                            return "0", ()
                        return "COALESCE(width, 0) " + cmp_sql + " ?", (width_value,)
                    if key == 'height':
                        try:
                            height_value = int(value_raw)
                        except Exception:
                            return "0", ()
                        return "COALESCE(height, 0) " + cmp_sql + " ?", (height_value,)
                    if key == 'area':
                        try:
                            area_value = int(value_raw)
                        except Exception:
                            return "0", ()
                        return "(COALESCE(width, 0) * COALESCE(height, 0)) " + cmp_sql + " ?", (area_value,)
                    if key == 'review_rank':
                        try:
                            review_rank_value = float(value_raw)
                        except Exception:
                            return "0", ()
                        return "COALESCE(review_rank, 0) " + cmp_sql + " ?", (review_rank_value,)
                    if key in {'caption_review_count', 'caption_excluded_count'}:
                        try:
                            count_value = float(value_raw)
                        except Exception:
                            return "0", ()
                        column = (
                            'caption_needs_review_count'
                            if key == 'caption_review_count'
                            else 'caption_excluded_count'
                        )
                        return f"COALESCE({column}, 0) {cmp_sql} ?", (count_value,)
                
            # Handle infix notation [A, 'AND', B] or prefix ['tag', 'val']
            # Determine type by inspection
            if len(filter_node) == 2:
                # Binary operator like ['tag', 'val']
                op = str(filter_node[0]).strip().lower()
                val = filter_node[1]

                if op == 'not':
                    child_sql, child_bindings = self._build_filter_sql(val)
                    if not child_sql:
                        return "", ()
                    return f"NOT ({child_sql})", child_bindings
                
                if op == 'tag':
                    pattern = tag_pattern(val)
                    if pattern is not None:
                        return (
                            "EXISTS(SELECT 1 FROM image_tags WHERE image_id=images.id AND "
                            + real_tag_sql + " AND tag LIKE ?)",
                            (pattern,),
                        )
                    else:
                        return (
                            "EXISTS(SELECT 1 FROM image_tags WHERE image_id=images.id AND "
                            + real_tag_sql + " AND tag = ?)",
                            (val,),
                        )

                if op == 'search':
                    return (
                        "EXISTS(SELECT 1 FROM image_tags WHERE image_id=images.id AND "
                        + real_tag_sql + " AND TAGGUI_TAG_SEARCH(tag, ?))",
                        (val,),
                    )

                if op == 'caption':
                    pattern = contains_pattern(val)
                    return (
                        "(EXISTS(SELECT 1 FROM image_tags WHERE image_id=images.id AND "
                        + real_tag_sql + " AND tag LIKE ?) "
                        "OR EXISTS(SELECT 1 FROM image_ideogram_captions WHERE image_id=images.id AND search_text LIKE ?))",
                        (pattern, pattern),
                    )

                if op == 'ideogram':
                    pattern = contains_pattern(val)
                    return (
                        "EXISTS(SELECT 1 FROM image_ideogram_captions "
                        "WHERE image_id=images.id AND search_text LIKE ?)",
                        (pattern,),
                    )

                if op == 'ideogram_color':
                    color_value = palette_pattern(val)
                    return (
                        "EXISTS(SELECT 1 FROM image_ideogram_terms "
                        "WHERE image_id=images.id "
                        "AND kind = 'palette' "
                        "AND UPPER(value) LIKE ?)",
                        (color_value,),
                    )
                
                if op == 'name':
                     return "TAGGUI_NAME_MATCH(file_name, ?) = 1", (str(val),)

                if op == 'marking':
                    label_value = str(val)
                    confidence_sql = ''
                    confidence_bindings = ()
                    last_colon_index = label_value.rfind(':')
                    if last_colon_index >= 0:
                        candidate_label = label_value[:last_colon_index]
                        candidate_confidence = label_value[last_colon_index + 1:]
                        match = MARKING_CONFIDENCE_PATTERN.match(candidate_confidence)
                        if match and len(match.group(2)) > 0:
                            confidence_operator = {
                                '=': '=',
                                '==': '=',
                                '!=': '!=',
                                '<': '<',
                                '>': '>',
                                '<=': '<=',
                                '>=': '>=',
                            }.get(match.group(1))
                            if confidence_operator is None:
                                return "0", ()
                            label_value = candidate_label
                            confidence_value = float(match.group(2).replace(',', '.'))
                            confidence_sql = f" AND confidence {confidence_operator} ?"
                            confidence_bindings = (confidence_value,)

                    return (
                        "EXISTS(SELECT 1 FROM image_markings "
                        "WHERE image_id=images.id AND "
                        "TAGGUI_LABEL_MATCH(label, ?) = 1" + confidence_sql + ")",
                        (label_value,) + confidence_bindings
                    )

                if op == 'marking_type':
                    val = str(val).strip().lower()
                    return (
                        "EXISTS(SELECT 1 FROM image_markings "
                        "WHERE image_id=images.id AND "
                        "TAGGUI_LABEL_MATCH(LOWER(type), ?) = 1)",
                        (val,)
                    )
                if op in ('crops', 'visible'):
                    return (
                        "EXISTS(SELECT 1 FROM image_markings AS marking "
                        "WHERE marking.image_id = images.id AND "
                        "TAGGUI_MARKING_VIEW_MATCH("
                        "images.file_name, marking.x, marking.y, marking.width, "
                        "marking.height, images.width, images.height, marking.label, ?, ?) = 1)",
                        (str(val), op),
                    )
                if op == 'path':
                    directory_prefix = str(getattr(self, '_directory_path', '') or '')
                    return (
                        "TAGGUI_PATH_MATCH(file_name, ?, ?) = 1",
                        (directory_prefix, str(val)),
                    )
                if op == 'size':
                    dimensions = str(val).replace(':', 'x').split('x')
                    if len(dimensions) != 2:
                        return "0", ()
                    try:
                        width_value, height_value = (int(value) for value in dimensions)
                    except (TypeError, ValueError):
                        return "0", ()
                    if width_value <= 0 or height_value <= 0:
                        return "0", ()
                    return (
                        "(COALESCE(width, 0) = ? AND COALESCE(height, 0) = ?)",
                        (width_value, height_value),
                    )
                if op == 'target':
                    dimensions = str(val).replace(':', 'x').split('x')
                    if len(dimensions) != 2:
                        return "0", ()
                    try:
                        if any(int(value) <= 0 for value in dimensions):
                            return "0", ()
                    except (TypeError, ValueError):
                        return "0", ()
                    return (
                        "TAGGUI_TARGET_MATCH(file_name, COALESCE(width, 0), "
                        "COALESCE(height, 0), ?) = 1",
                        (str(val),),
                    )
                if op == 'review':
                    normalized = str(val).strip().lower()
                    if normalized in {'1', '2', '3', '4', '5'}:
                        return "COALESCE(review_rank, 0) = ?", (int(normalized),)
                    if normalized in {'0', 'none', 'false', 'no', 'off'}:
                        return "(COALESCE(review_rank, 0) = 0 AND COALESCE(review_flags, 0) = 0)", ()
                    if normalized in {'true', 'yes', 'on', 'any'}:
                        return "(COALESCE(review_rank, 0) > 0 OR COALESCE(review_flags, 0) != 0)", ()
                    if normalized == 'ranked':
                        return "COALESCE(review_rank, 0) > 0", ()
                    if normalized == 'flagged':
                        return "COALESCE(review_flags, 0) != 0", ()
                    review_flag = parse_review_flag_token(normalized)
                    if review_flag is not None:
                        return "(COALESCE(review_flags, 0) & ?) != 0", (int(review_flag),)
                    return "", ()
                if op in {'caption_review', 'caption_excluded', 'caption_attention'}:
                    normalized = str(val).strip().lower()
                    positive = normalized in {'1', 'true', 'yes', 'on', 'any'}
                    negative = normalized in {'0', 'false', 'no', 'off', 'none'}
                    if not positive and not negative:
                        return "", ()
                    if op == 'caption_review':
                        expression = "COALESCE(caption_needs_review_count, 0) > 0"
                    elif op == 'caption_excluded':
                        expression = "COALESCE(caption_excluded_count, 0) > 0"
                    else:
                        expression = (
                            "(COALESCE(caption_needs_review_count, 0) > 0 OR "
                            "COALESCE(caption_excluded_count, 0) > 0)"
                        )
                    return (expression if positive else f"NOT ({expression})"), ()
                if op in ('love', 'bomb'):
                    normalized = str(val).strip().lower()
                    if normalized in {'1', 'true', 'yes', 'on'}:
                        return f"COALESCE({op}, 0) = 1", ()
                    if normalized in {'0', 'false', 'no', 'off'}:
                        return f"COALESCE({op}, 0) = 0", ()
                    return "", ()
                
                # Default case for other prefixes? like 'path'
                
            # Handle Infix AND/OR/NOT if length >= 3 and middle is OP
            if len(filter_node) >= 3:
                # Check for [A, 'AND', B]
                op = filter_node[1]
                if op in ('AND', 'OR'):
                     s1, p1 = self._build_filter_sql(filter_node[0])
                     s2, p2 = self._build_filter_sql(filter_node[2:] if len(filter_node) > 3 else filter_node[2])
                     
                     clauses = []
                     if s1: clauses.append(f"({s1})")
                     if s2: clauses.append(f"({s2})")
                     return f" {op} ".join(clauses), p1 + p2
            
            # Fallback recursion for simple list?
            return "", ()

        return "", ()

    def _configure_filter_db(self, db):
        """Give any auxiliary DB connection the shared filter tokenizer."""
        if db is None or not hasattr(db, 'configure_filter_tokenizer'):
            return
        proxy_model = getattr(self, 'proxy_image_list_model', None)
        db.configure_filter_tokenizer(getattr(proxy_model, 'tokenizer', None))

    def _store_page(
        self,
        page_num: int,
        images: list[Image],
        *,
        generation: int | None = None,
    ) -> bool:
        """Store a loaded page and evict old pages if needed."""
        with self._page_load_lock:
            if generation is not None and generation != self._page_load_generation:
                return False
            self._pages[page_num] = images
            if page_num not in self._page_load_order:
                self._page_load_order.append(page_num)

            # Check if we need to evict pages (but don't do it here - background thread unsafe)
            if len(self._pages) > self.MAX_PAGES_IN_MEMORY:
                # Schedule eviction on model's thread (main/UI thread).
                # QTimer.singleShot from worker context can miss/dispatch inconsistently.
                QMetaObject.invokeMethod(
                    self,
                    "_evict_old_pages",
                    Qt.ConnectionType.QueuedConnection
                )
        return True

    @Slot()
    def _evict_old_pages(self):
        """Evict old pages (called on main thread via QTimer)."""
        evicted_any = False
        with self._page_load_lock:
            protected = getattr(self, "_protected_page_window", None)
            if (
                not isinstance(protected, tuple)
                or len(protected) != 2
                or not isinstance(protected[0], int)
                or not isinstance(protected[1], int)
            ):
                protected = None
            while len(self._pages) > self.MAX_PAGES_IN_MEMORY:
                victim_order_idx = None
                if protected is not None:
                    p_start, p_end = protected
                    for i, page_num in enumerate(self._page_load_order):
                        if page_num in self._pages and not (p_start <= int(page_num) <= p_end):
                            victim_order_idx = i
                            break

                if victim_order_idx is None:
                    # Fallback: evict oldest valid page if all are protected or no hint exists.
                    for i, page_num in enumerate(self._page_load_order):
                        if page_num in self._pages:
                            victim_order_idx = i
                            break

                if victim_order_idx is None:
                    break

                victim_page = self._page_load_order.pop(victim_order_idx)
                if victim_page in self._pages:
                    # Cancel pending thumbnail loads for evicted page
                    self._cancel_page_thumbnails(victim_page)
                    del self._pages[victim_page]
                    # print(f"[PAGE] Evicted page {victim_page}, {len(self._pages)} pages remain")
                    evicted_any = True

        # If pages were evicted, notify masonry that pages changed (avoid layoutChanged crash!)
        if evicted_any:
            self._emit_pages_updated()

    def _cancel_page_thumbnails(self, page_num: int):
        """Cancel pending thumbnail loading futures for an evicted page."""
        # Paginated jobs use paths so prepending a page cannot invalidate them.
        # Keep inspecting entries for compatibility with normal row-keyed jobs.
        page_paths = {image.path for image in self._pages.get(page_num, []) if image}
        futures = []
        with self._thumbnail_lock:
            for idx, entry in list(self._thumbnail_futures.items()):
                if not isinstance(entry, tuple) or len(entry) < 2 or entry[1] not in page_paths:
                    continue
                futures.append(entry[0])
                del self._thumbnail_futures[idx]
        # cancel() invokes completion callbacks synchronously; those callbacks
        # may acquire _thumbnail_lock themselves.
        cancelled_count = sum(future.cancel() for future in futures)
        if cancelled_count > 0:
            print(f"[PAGE] Cancelled {cancelled_count} pending thumbnails for evicted page {page_num}")

    def _cancel_queued_thumbnails_outside_window(self, start_page: int, end_page: int):
        """Let newly visible thumbnails bypass queued work from a previous jump."""
        with self._page_load_lock:
            keep_paths = {
                image.path
                for page_num, images in self._pages.items()
                if start_page <= page_num <= end_page
                for image in images if image
            }
        with self._thumbnail_lock:
            candidates = list(self._thumbnail_futures.items())
        for row, entry in candidates:
            if not isinstance(entry, tuple) or len(entry) < 2 or entry[1] in keep_paths:
                continue
            # Running decoders finish normally; never wait on them here.
            if entry[0].cancel():
                with self._thumbnail_lock:
                    if self._thumbnail_futures.get(row) is entry:
                        del self._thumbnail_futures[row]

    def ensure_pages_for_range(self, start_idx: int, end_idx: int):
        """Ensure pages covering the given index range are loaded (throttled for smooth scrolling)."""
        if not self._paginated_mode:
            return
        total_items = int(getattr(self, "_total_count", 0) or 0)
        if total_items <= 0:
            return
        try:
            s = int(start_idx)
            e = int(end_idx)
        except Exception:
            return
        if s > e:
            s, e = e, s
        s = max(0, min(s, total_items - 1))
        e = max(0, min(e, total_items - 1))

        # Update pending range and restart timer (debounce)
        self._pending_page_range = (s, e)
        self._page_debouncer.start()

    def _process_pending_page_requests(self):
        """Process the latest requested page range (called by debounce timer)."""
        if not self._pending_page_range or not self._paginated_mode:
            return
        if not self._db:
            return

        priority_page = self._page_load_priority_page
        if (
            isinstance(priority_page, int)
            and time.time() <= self._page_load_priority_until
            and not self._pages.get(priority_page)
        ):
            # Paint and scroll callbacks can request neighbors while a jump is
            # pending. Let its target arrive before filling the worker queue.
            self._request_page_load(priority_page)
            return

        start_idx, end_idx = self._pending_page_range
        total_items = int(getattr(self, "_total_count", 0) or 0)
        if total_items <= 0:
            return
        if start_idx > end_idx:
            start_idx, end_idx = end_idx, start_idx
        start_idx = max(0, min(int(start_idx), total_items - 1))
        end_idx = max(0, min(int(end_idx), total_items - 1))
        if end_idx < start_idx:
            return

        start_page = self._get_page_for_index(start_idx)
        end_page = self._get_page_for_index(end_idx)
        last_page = max(0, (total_items - 1) // self.PAGE_SIZE)
        start_page = max(0, min(start_page, last_page))
        end_page = max(0, min(end_page, last_page))
        if end_page < start_page:
            return

        # Keep actively requested pages protected from LRU eviction churn.
        protect_start = start_page
        protect_end = end_page
        self.set_page_protection_window(protect_start, protect_end)
        
        # print(f"[PAGINATION] Processing range {start_idx}-{end_idx} (Pages {start_page}-{end_page})")

        # Keep a small margin around the window to avoid cancellation churn
        # near page boundaries; stop obsolete reads beyond that margin.
        keep_window = set(range(start_page - 2, end_page + 3))
        self.cancel_pending_loads_except(keep_window)

        # 2. Submit new requests
        requested_any = False
        center_page = (start_page + end_page) // 2
        try:
            priority_page = getattr(self, "_page_load_priority_page", None)
            priority_until = float(getattr(self, "_page_load_priority_until", 0.0) or 0.0)
            if (
                isinstance(priority_page, int)
                and time.time() <= priority_until
                and start_page <= int(priority_page) <= end_page
            ):
                center_page = int(priority_page)
        except Exception:
            pass
        request_pages = self._order_window_pages(start_page, end_page, center_page)

        for page_num in request_pages:
             should_load = False
             
             with self._page_load_lock:
                 if not self._pages.get(page_num):
                     if page_num not in self._loading_pages:
                         should_load = True
             
             if should_load:
                 self._request_page_load(page_num)
                 requested_any = True

        if requested_any:
            self._log_flow("PAGINATION", f"Triggered loads for page range {start_page}-{end_page}",
                           throttle_key="page_range", every_s=1.0)

    def event(self, event):
        """Handle custom events for page loading."""
        if isinstance(event, PageLoadedEvent):
            import time
            timestamp = time.strftime("%H:%M:%S")
            print(f"[PAGE {timestamp}] Received PageLoadedEvent for page {event.page_num}")
            self._on_page_loaded(event.page_num)
            return True
        return super().event(event)

    def _on_page_loaded_signal(
        self,
        page_num: int,
        generation: int | None = None,
    ):
        """Called on main thread when a page finishes loading (via signal)."""
        if not self._paginated_mode:
            return
        if (
            generation is not None
            and int(generation) != int(self._page_load_generation)
        ):
            return

        effective_generation = (
            int(self._page_load_generation)
            if generation is None
            else int(generation)
        )
        with self._page_load_lock:
            page_result = self._pending_page_results.pop(
                (effective_generation, int(page_num)),
                None,
            )
            page_already_stored = int(page_num) in self._pages
        if page_result is not None:
            images, missing_rel_paths = page_result
            if not self._store_page(
                page_num,
                images,
                generation=effective_generation,
            ):
                return
        elif page_already_stored:
            # Compatibility for the legacy PageLoadedEvent path, whose worker
            # stored the page before notifying the UI thread.
            missing_rel_paths = []
        else:
            return
        if getattr(self, '_target_page_first', None) == (effective_generation, int(page_num)):
            self._target_page_first = None
        if missing_rel_paths:
            self.stale_index_paths_detected.emit(
                missing_rel_paths,
                int(page_num),
                effective_generation,
            )

        initial_page_finished = bool(
            int(page_num) == 0
            and getattr(self, '_initial_page_load_pending', False)
        )
        if initial_page_finished:
            self._initial_page_load_pending = False
            self.initial_page_load_finished.emit()
            warm_pages = tuple(getattr(self, '_initial_warm_pages', ()) or ())
            self._initial_warm_pages = ()
            for warm_page_num in warm_pages:
                self._request_page_load(int(warm_page_num))

        priority_page_finished = (
            int(page_num) == getattr(self, "_page_load_priority_page", None)
            and bool(self._pages.get(int(page_num)))
        )
        if priority_page_finished:
            self._page_load_priority_page = None
            self._page_load_priority_until = 0.0
            if self._pending_page_range:
                self._page_debouncer.start()

        self._log_flow("PAGE", f"Loaded page {page_num}; in-memory pages={len(self._pages)}",
                       throttle_key="page_loaded", every_s=0.2)

        # Track if we're still in initial bootstrap (first 3 pages: 0, 1, 2)
        if not hasattr(self, '_bootstrap_complete'):
            self._bootstrap_complete = False

        # Mark bootstrap complete once we have pages 0, 1, 2 loaded
        if not self._bootstrap_complete and 0 in self._pages and 1 in self._pages and 2 in self._pages:
            self._bootstrap_complete = True
            self._log_flow("PAGE", "Initial bootstrap complete; switching to pages_updated flow", level="INFO")

        # CRITICAL: Only trigger masonry recalc during initial bootstrap
        # After that, pages load in background without triggering UI updates
        if priority_page_finished:
            # Show the destination immediately instead of waiting for 300ms
            # of silence from adjacent page completions.
            self._emit_pages_updated()
        elif not self._bootstrap_complete:
            # Bootstrap phase: trigger layout updates so user sees images appear
            # Use layoutChanged here (not pages_updated) because Qt needs to know about new items
            if not hasattr(self, '_page_load_debounce_timer'):
                self._page_load_debounce_timer = QTimer()
                self._page_load_debounce_timer.setSingleShot(True)
                self._page_load_debounce_timer.timeout.connect(self._emit_paginated_layout_refresh)

            # Trigger layout change after 200ms of no new page loads
            self._page_load_debounce_timer.stop()
            self._page_load_debounce_timer.start(200)
        else:
            # After bootstrap: trigger masonry recalc for newly loaded pages
            # Use debounce to batch multiple page loads together
            if not hasattr(self, '_post_bootstrap_debounce_timer'):
                self._post_bootstrap_debounce_timer = QTimer()
                self._post_bootstrap_debounce_timer.setSingleShot(True)
                self._post_bootstrap_debounce_timer.timeout.connect(self._emit_pages_updated)

            # Deliver arrived pages every 300ms during a burst, without
            # postponing nearby content until all farther pages finish.
            if not self._post_bootstrap_debounce_timer.isActive():
                self._post_bootstrap_debounce_timer.start(300)

        if initial_page_finished:
            self._start_paginated_enrichment(
                window_pages={0},
                scope='window',
            )
            QTimer.singleShot(0, self._finalize_paginated_bootstrap_refresh)

    def _emit_pages_updated(self):
        """Emit pages_updated signal with current loaded pages (safe alternative to layoutChanged)."""
        with self._page_load_lock:
            loaded_pages = list(self._pages.keys())
        self.pages_updated.emit(loaded_pages)
        self._log_flow("PAGE", f"Emitted pages_updated with {len(loaded_pages)} pages",
                       throttle_key="pages_updated", every_s=0.3)

    @Slot()
    def _finalize_paginated_bootstrap_refresh(self):
        """Return buffered-mode layout handling to post-bootstrap behavior."""
        if not self._paginated_mode:
            return
        self._bootstrap_complete = bool(getattr(self, "_pages", {}))

    def _emit_paginated_layout_refresh(self):
        """Mirror the initial paginated bootstrap signal ordering after page rebuilds."""
        if self._paginated_mode:
            self._bootstrap_complete = False
        self._emit_pages_updated()
        # QSortFilterProxyModel captures its persistent selections in the
        # about-to-change signal. An unpaired layoutChanged leaves those
        # selections pointing at freed native mapping storage.
        self.layoutAboutToBeChanged.emit()
        self.layoutChanged.emit()
        if self._paginated_mode:
            QTimer.singleShot(0, self._finalize_paginated_bootstrap_refresh)

    @Slot(list, int, int)
    def _on_stale_index_paths_detected(
        self,
        rel_paths: list,
        page_num: int,
        generation: int | None = None,
    ):
        """Reconcile stale DB rows discovered during asynchronous page loads."""
        if not self._paginated_mode:
            return
        if (
            generation is not None
            and int(generation) != int(self._page_load_generation)
        ):
            return

        self.prepare_ordered_view(reason='stale', stale_paths=rel_paths)

    def _compute_new_media_refresh_result(
        self,
        directory_path: Path,
        *,
        generation: int,
        filter_sql: str,
        filter_bindings: tuple,
        loaded_pages_snapshot: tuple[int, ...],
        sort_field: str,
        sort_dir: str,
        random_seed: int,
        image_suffixes: frozenset[str],
        repair_extensionless_images: bool,
        dimension_cache_enabled: bool,
    ) -> dict[str, Any]:
        """Scan and index newly added media without touching Qt model state."""
        result: dict[str, Any] = {
            'supported': False,
            'requires_full_reload': False,
            'added_count': 0,
            'removed_count': 0,
            'tag_updates_count': 0,
            'changed_root_count': 0,
            'scanned_image_count': 0,
            'directory_path': str(directory_path),
            'generation': int(generation),
            'elapsed_ms': 0,
        }
        if not directory_path:
            return result

        start_ts = time.monotonic()
        db = None

        result['supported'] = True
        try:
            _trace_new_media_refresh(self, generation, 'open-index')
            db = ImageIndexDB(directory_path, dimension_cache_enabled=dimension_cache_enabled)
            _trace_new_media_refresh(self, generation, 'check-directories')
            stored_dir_mtimes = db.get_directory_signatures()
            if stored_dir_mtimes:
                changed_roots = get_changed_directory_roots(directory_path, stored_dir_mtimes)
            else:
                changed_roots = [""]
            result['changed_root_count'] = len(changed_roots)

            if not changed_roots:
                print("[REFRESH_NEW] No directory changes detected")
                return result

            self._configure_filter_db(db)
            cached_paths = db.get_all_paths(raise_errors=True)
            _trace_new_media_refresh(self, generation, f'group-paths count={len(cached_paths)}')
            current_rel_paths = {_normalize_relative_path(path) for path in cached_paths}

            refreshed_rel_paths, refreshed_dir_mtimes = self._scan_changed_subtrees(
                directory_path,
                changed_roots,
                image_suffixes,
                repair_extensionless_images=repair_extensionless_images,
            )
            result['scanned_image_count'] = len(refreshed_rel_paths)

            scoped_current_rel_paths = {
                rel_path for rel_path in current_rel_paths
                if any(
                    _path_is_within_subtree(rel_path, changed_root)
                    for changed_root in changed_roots
                )
            }
            removed_rel_paths = sorted(scoped_current_rel_paths - refreshed_rel_paths)
            if removed_rel_paths:
                result['requires_full_reload'] = True
                result['removed_count'] = len(removed_rel_paths)
                print(
                    "[REFRESH_NEW] Additions-only refresh aborted; detected "
                    f"{len(removed_rel_paths):,} removed or renamed media path(s)"
                )
                return result

            added_rel_paths = sorted(refreshed_rel_paths - current_rel_paths)
            added_db_paths = [_to_native_relative_path(rel_path) for rel_path in added_rel_paths]

            if stored_dir_mtimes:
                merged_dir_mtimes = {
                    rel_dir: mtime
                    for rel_dir, mtime in stored_dir_mtimes.items()
                    if not any(
                        _path_is_within_subtree(rel_dir, changed_root)
                        for changed_root in changed_roots
                    )
                }
            else:
                merged_dir_mtimes = {}
            merged_dir_mtimes.update(refreshed_dir_mtimes)
            added_count, _ = db.apply_directory_path_changes(added_db_paths, [], merged_dir_mtimes)
            result['added_count'] = added_count

            tag_updates_count = 0
            ideogram_updates_count = 0
            if added_db_paths:
                tag_updates_count = int(
                    self._index_tags_for_relative_paths(
                        added_db_paths,
                        db=db,
                        directory_path=directory_path,
                    ) or 0
                )
                ideogram_updates_count = int(
                    self._index_ideogram_captions_for_relative_paths(
                        added_db_paths,
                        db=db,
                        directory_path=directory_path,
                    ) or 0
                )
            result['tag_updates_count'] = tag_updates_count
            result['ideogram_updates_count'] = ideogram_updates_count

            if not added_db_paths:
                print("[REFRESH_NEW] No new media detected")
                return result

            new_total = int(
                db.count(
                    filter_sql=filter_sql,
                    bindings=filter_bindings,
                ) or 0
            )
            result['new_total'] = new_total

            total_pages = max(0, (new_total + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
            pages_to_reload = [
                int(page_num) for page_num in loaded_pages_snapshot
                if 0 <= int(page_num) < total_pages
            ]
            if not pages_to_reload and total_pages > 0:
                pages_to_reload = list(range(min(3, total_pages)))
            result['pages_to_reload'] = list(pages_to_reload)

            preloaded_pages: dict[int, list[Image]] = {}
            _trace_new_media_refresh(self, generation, f'preload-pages count={len(pages_to_reload)}')
            for page_num in pages_to_reload:
                page_images, _missing_rel_paths = self._load_images_from_db(
                    int(page_num),
                    db=db,
                    directory_path=directory_path,
                    sort_field=sort_field,
                    sort_dir=sort_dir,
                    filter_sql=filter_sql,
                    filter_bindings=filter_bindings,
                    random_seed=random_seed,
                )
                preloaded_pages[int(page_num)] = page_images
            result['preloaded_pages'] = preloaded_pages

            print(
                "[REFRESH_NEW] Added "
                f"{result['added_count']:,} new media item(s)"
            )
            return result
        finally:
            result['elapsed_ms'] = int((time.monotonic() - start_ts) * 1000)
            if db is not None:
                db.close()

    def start_refresh_new_media_only_async(self) -> bool:
        """Run additions-only refresh in the background."""
        if self._shutdown_requested or not self._paginated_mode or not self._directory_path:
            return False
        if self._new_media_refresh_running:
            return False

        # QSettings is reentrant for distinct instances. Snapshot the shared
        # GUI-owned instance before handing refresh work to the executor.
        image_suffixes = frozenset(parse_image_list_formats(settings.value(
            'image_list_file_formats', DEFAULT_SETTINGS['image_list_file_formats'], type=str,
        )))
        repair_extensionless_images = settings.value(
            'repair_extensionless_images', DEFAULT_SETTINGS['repair_extensionless_images'], type=bool,
        )
        dimension_cache_enabled = settings.value(
            'enable_dimension_cache', DEFAULT_SETTINGS['enable_dimension_cache'], type=bool,
        )
        self._new_media_refresh_running = True
        self._new_media_refresh_generation += 1
        generation = int(self._new_media_refresh_generation)
        page_generation = int(self._page_load_generation)
        directory_path = Path(self._directory_path)
        filter_sql = str(self._filter_sql or '')
        filter_bindings = tuple(self._filter_bindings or ())
        sort_field = str(self._sort_field or 'mtime')
        sort_dir = str(self._sort_dir or 'DESC')
        random_seed = int(self._random_seed or 0)
        with self._page_load_lock:
            loaded_pages_snapshot = tuple(sorted(int(page_num) for page_num in self._pages.keys()))

        def worker():
            try:
                result = self._compute_new_media_refresh_result(
                    directory_path,
                    generation=generation,
                    filter_sql=filter_sql,
                    filter_bindings=filter_bindings,
                    loaded_pages_snapshot=loaded_pages_snapshot,
                    sort_field=sort_field,
                    sort_dir=sort_dir,
                    random_seed=random_seed,
                    image_suffixes=image_suffixes,
                    repair_extensionless_images=repair_extensionless_images,
                    dimension_cache_enabled=dimension_cache_enabled,
                )
            except Exception as e:
                result = {
                    'supported': True,
                    'requires_full_reload': True,
                    'added_count': 0,
                    'removed_count': 0,
                    'tag_updates_count': 0,
                    'changed_root_count': 0,
                    'scanned_image_count': 0,
                    'directory_path': str(directory_path),
                    'generation': generation,
                    'elapsed_ms': 0,
                    'error': str(e),
                }
                print(f"[REFRESH_NEW] Background refresh failed: {e}")
            finally:
                self._new_media_refresh_running = False

            result['page_generation'] = page_generation
            _trace_new_media_refresh(self, generation, 'dispatch-result')
            self.new_media_refresh_finished.emit(result)

        self._refresh_executor.submit(worker)
        return True

    def apply_refresh_new_media_only_result(self, result: dict[str, Any]) -> dict[str, Any]:
        """Apply a completed additions-only refresh result on the UI thread."""
        _trace_new_media_refresh(self, result.get('generation'), 'apply-result')
        if not result.get('supported', False):
            return result
        if result.get('requires_full_reload', False):
            return result
        if 'new_total' not in result:
            return result
        if int(result.get('generation', -1) or -1) != int(self._new_media_refresh_generation):
            result['stale'] = True
            return result

        result_directory = Path(str(result.get('directory_path') or ''))
        if not result_directory or self._directory_path != result_directory:
            result['stale'] = True
            return result

        new_total = int(result.get('new_total', 0) or 0)
        pages_to_reload = [int(page_num) for page_num in (result.get('pages_to_reload') or [])]
        preloaded_pages = {
            int(page_num): list(images or [])
            for page_num, images in (result.get('preloaded_pages') or {}).items()
        }
        if not pages_to_reload and preloaded_pages:
            pages_to_reload = sorted(int(page_num) for page_num in preloaded_pages.keys())

        # The refresh worker committed through its own connection. Reuse the
        # model's live wrapper so queued thumbnail metadata writes cannot race
        # with closing and replacing its SQLite connection.
        if self._db is None:
            self._db = ImageIndexDB(self._directory_path)
            self._configure_filter_db(self._db)

        changed_view = result.get('page_generation', self._page_load_generation) != self._page_load_generation
        if changed_view or self._active_load_options is not None:
            # The index changes are valid, but these page objects belong to
            # the sort/filter captured before the user changed the view.
            self.prepare_ordered_view(reason='refresh', refresh_scope=self._active_load_options is not None)
            result['view_changed_during_refresh'] = changed_view
            result['model_refresh_pending'] = True
            result['reloaded_page_count'] = len(pages_to_reload)
            result['refreshed_model'] = True
            return result

        reloaded_pages = self._reload_paginated_model_after_db_update(
            new_total=new_total,
            preloaded_pages=preloaded_pages,
        )
        result['reloaded_page_count'] = len(reloaded_pages or pages_to_reload)
        result['refreshed_model'] = True

        print(
            "[REFRESH_NEW] Applied background refresh; "
            f"reloaded {result['reloaded_page_count']} page(s)"
        )
        return result

    def _index_tags_for_relative_paths(
        self,
        rel_paths: list[str],
        *,
        db: ImageIndexDB | None = None,
        directory_path: Path | None = None,
    ) -> int:
        """Index .txt sidecar tags for specific relative media paths."""
        active_db = db or self._db
        base_dir = directory_path or self._directory_path
        if not active_db or not base_dir or not rel_paths:
            return 0

        updated_count = 0
        for rel_path in rel_paths:
            if not rel_path:
                continue

            image_id = active_db.get_image_id(rel_path)
            if not image_id:
                continue

            txt_path = (base_dir / rel_path).with_suffix('.txt')
            txt_sidecar_mtime = None
            tags: list[str] = []

            if txt_path.exists():
                try:
                    txt_sidecar_mtime = float(txt_path.stat().st_mtime)
                except OSError:
                    txt_sidecar_mtime = None

                try:
                    caption = txt_path.read_text(encoding='utf-8', errors='replace')
                except OSError:
                    caption = ''

                if caption:
                    tags = self._normalize_tags(caption.split(self.tag_separator))

            if tags:
                active_db.set_tags_for_image(image_id, tags)
            else:
                active_db.set_tags_for_image(image_id, [])
                active_db.add_tag_to_image(image_id, '__no_tags__')
            active_db.set_txt_sidecar_mtime(image_id, txt_sidecar_mtime)
            updated_count += 1

        return updated_count

    def _index_ideogram_captions_for_relative_paths(
        self,
        rel_paths: list[str],
        *,
        db: ImageIndexDB | None = None,
        directory_path: Path | None = None,
    ) -> int:
        """Index Ideogram structured-caption search text for relative media paths."""
        active_db = db or self._db
        base_dir = directory_path or self._directory_path
        if not active_db or not base_dir or not rel_paths:
            return 0

        updated_count = 0
        for rel_path in rel_paths:
            if not rel_path:
                continue
            active_db.set_ideogram_caption_text_for_file(
                str(rel_path),
                base_dir / rel_path,
            )
            updated_count += 1
        return updated_count

    def _reload_paginated_model_after_db_update(
        self,
        *,
        new_total: int,
        touched_paths: list[Path] | None = None,
        preloaded_pages: dict[int, list[Image]] | None = None,
    ) -> list[int]:
        """Refresh loaded paginated pages after the DB changed without reloading the folder."""
        if not self._paginated_mode:
            return []

        # Page workers capture DB/query state at submission time. Invalidate
        # them before rebuilding so no queued completion can mutate this reset.
        self._advance_page_load_generation()

        total_pages = max(0, (int(new_total) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        pages_to_reload = {
            int(page_num) for page_num in self._pages.keys()
            if 0 <= int(page_num) < total_pages
        }

        if touched_paths and total_pages > 0:
            # Avoid per-file rank lookups on the UI thread during background
            # refresh apply. Newly detected files most commonly affect page 0
            # for recency sorts; already-loaded pages are refreshed above.
            pages_to_reload.add(0)

        if not pages_to_reload and new_total > 0:
            pages_to_reload.add(0)

        # A scan may finish after navigation has evicted its original window.
        # Reuse prepared rows only for pages still needed by this refresh;
        # installing the old window schedules unnecessary eviction and repair.
        preloaded = {
            int(page_num): images
            for page_num, images in (preloaded_pages or {}).items()
            if int(page_num) in pages_to_reload
        }
        missing_prepared = sorted(pages_to_reload - preloaded.keys())
        if missing_prepared and not preloaded:
            self.prepare_ordered_view(reason='refresh')
            return sorted(pages_to_reload)

        self.beginResetModel()
        try:
            with self._page_load_lock:
                self._pages.clear()
                self._page_load_order.clear()
            self.images = []
            self._total_count = int(new_total)
        finally:
            self.endResetModel()

        ordered_pages = sorted(preloaded.keys())
        for page_num in ordered_pages:
            self._store_page(int(page_num), preloaded[int(page_num)])

        # A refresh can supersede the asynchronous bootstrap page worker. When
        # the refreshed page zero is installed here, complete the same activity
        # lifecycle that _on_page_loaded_signal() would have completed; without
        # this, the collapsible title/progress strip remains red indefinitely.
        if (
            bool(getattr(self, '_initial_page_load_pending', False))
            and 0 in ordered_pages
        ):
            self._initial_page_load_pending = False
            self._initial_warm_pages = ()
            self.initial_page_load_finished.emit()

        self.total_count_changed.emit(self._total_count)
        self._emit_paginated_layout_refresh()
        for page_num in missing_prepared:
            self._request_page_load(page_num)
        if ordered_pages:
            self._start_paginated_enrichment(
                window_pages={int(ordered_pages[0])},
                scope='window',
            )

        return ordered_pages


    def _process_enrichment_queue(self):
        """Process dimension updates from background thread (runs on main thread via timer)."""
        try:
            import time
            from queue import Empty

            processed = 0
            batch_start = time.time()
            updated_indices = []

            # Process up to 100 updates per timer tick (balance responsiveness vs throughput)
            while processed < 100:
                try:
                    idx, dimensions, video_metadata = self._enrichment_queue.get_nowait()

                    # Update image dimensions on main thread with lock
                    with self._images_lock:
                        if idx < len(self.images):
                            self.images[idx].dimensions = dimensions
                            if video_metadata:
                                self.images[idx].video_metadata = video_metadata
                            updated_indices.append(idx)

                    processed += 1
                except Empty:
                    break

            # Log processing (don't emit signals during enrichment to avoid crashes)
            if updated_indices and not self._suppress_enrichment_signals:
                if self._paginated_mode:
                    page_size = max(1, int(getattr(self, 'PAGE_SIZE', 1000) or 1000))
                    changed_pages = {
                        int(idx) // page_size
                        for idx in updated_indices
                        if isinstance(idx, int) and idx >= 0
                    }
                    self._recent_dimension_update_pages.update(changed_pages)
                    active_scope = getattr(self, '_enrichment_scope', 'window')
                    active_target_pages = getattr(self, '_enrichment_target_pages', None)
                    is_local_window_repair = (
                        active_scope == 'window'
                        and isinstance(active_target_pages, frozenset)
                        and len(active_target_pages) == 1
                        and bool(changed_pages)
                    )
                    is_background_preload = (
                        active_scope == 'preload'
                        and bool(changed_pages)
                    )
                    # Paginated visible layout ownership now belongs to the
                    # incremental cache, not to enrichment batches.
                    #
                    # - Local visible-page repair updates dimensions in memory
                    #   during the batch but reflows once on completion.
                    # - Preload updates future pages silently so they append
                    #   with correct geometry when the user reaches them.
                    #
                    # Emitting dimensions_updated during either phase causes
                    # bursty visible repositioning.
                    if not (is_local_window_repair or is_background_preload):
                        self._schedule_dimensions_updated()
                batch_time = (time.time() - batch_start) * 1000
                # Disabled: Too spammy for large datasets (1M images)
                # if processed >= 50:  # Only log significant batches
                #     timestamp = time.strftime("%H:%M:%S")
                #     print(f"[ENRICH {timestamp}] Processed {processed} dimension updates in {batch_time:.1f}ms")

            # DISABLED: Incremental recalcs during enrichment cause crashes/freezes on large datasets
            # Only recalc once at the end when enrichment completes

            # Continue processing if queue has more items
            if not self._enrichment_queue.empty():
                # Schedule next batch immediately
                if self._enrichment_timer:
                    self._enrichment_timer.start(10)  # 10ms between batches
            else:
                # Queue empty - check if enrichment just completed
                if self._enrichment_completed_flag:
                    self._enrichment_completed_flag = False
                    timestamp = time.strftime("%H:%M:%S")
                    print(f"[ENRICH {timestamp}] Enrichment complete - scheduling final masonry recalc in 2 seconds")

                    # Cancel any existing final recalc timer to prevent overlapping recalcs
                    if self._final_recalc_timer is not None:
                        self._final_recalc_timer.stop()
                        self._final_recalc_timer.deleteLater()
                        print(f"[ENRICH {timestamp}] Cancelled previous final recalc timer")

                    # Wait 2 seconds to let everything settle before final recalc
                    def trigger_final_recalc():
                        timestamp = time.strftime("%H:%M:%S")

                        # Check if enrichment was cancelled/restarted while we were waiting
                        if self._enrichment_cancelled.is_set():
                            print(f"[ENRICH {timestamp}] Skipping final recalc - enrichment was restarted")
                            return

                        # Rebuild aspect ratio cache with final dimensions
                        self._rebuild_aspect_ratio_cache()

                        # Trigger final masonry recalc WITHOUT invalidating layout
                        # Using dimensions_updated instead of layoutChanged to avoid Qt crash
                        # (layoutChanged invalidates proxy indices mid-calculation with 32K items)
                        print(f"[ENRICH {timestamp}] Triggering final masonry recalc (dimensions only)")
                        self._schedule_dimensions_updated()

                        # Signal that enrichment is complete (for cache warming to start)
                        print(f"[ENRICH {timestamp}] Enrichment complete")
                        self._notify_enrichment_complete()

                        # Clear timer reference
                        self._final_recalc_timer = None

                    from PySide6.QtCore import QTimer
                    self._final_recalc_timer = QTimer()
                    self._final_recalc_timer.setSingleShot(True)
                    self._final_recalc_timer.timeout.connect(trigger_final_recalc)
                    self._final_recalc_timer.start(2000)  # 2 seconds delay

                # Check again in 100ms
                if self._enrichment_timer:
                    self._enrichment_timer.start(100)

        except Exception as e:
            # Catch any crashes in queue processing to prevent app crash
            import traceback
            timestamp = time.strftime("%H:%M:%S")
            print(f"[ENRICH {timestamp}] ERROR in queue processing: {e}")
            traceback.print_exc()
            # Stop timer to prevent repeated crashes
            if self._enrichment_timer:
                self._enrichment_timer.stop()

    def _preload_thumbnails_async(self):
        """Preload thumbnails in background (only helps for uncached images)."""
        total_images = len(self.images)

        # Adaptive preloading strategy based on folder size
        if total_images > 5000:
            # Huge folders: only preload first 1000 to avoid flooding executor
            preload_limit = 1000
            print(f"[THUMBNAIL] Huge folder ({total_images} images), will check cache for first {preload_limit}")
        elif total_images > 2500:
            # Large folders: preload first 500
            preload_limit = 500
            print(f"[THUMBNAIL] Large folder ({total_images} images), will check cache for first {preload_limit}")
        else:
            # Normal folders: check cache and decide
            from utils.thumbnail_cache import get_thumbnail_cache
            cache = get_thumbnail_cache()

            uncached_count = 0
            for image in self.images:
                if image.thumbnail or image.thumbnail_qimage:
                    continue
                try:
                    mtime = image.path.stat().st_mtime
                    if not cache.has_thumbnail(
                        image.path,
                        mtime,
                        self.thumbnail_generation_width,
                        image.crop,
                    ):
                        uncached_count += 1
                except:
                    uncached_count += 1
                # The exact count is only needed below this threshold. Once
                # reached, the submission pass will inspect every candidate.
                if uncached_count >= 50:
                    break

            # Pagination mode always needs smart preload for smoothness
            # Normal mode can skip if mostly cached
            if not self._paginated_mode and uncached_count < 50:
                print(f"[THUMBNAIL] Only {uncached_count} uncached, using on-demand loading")
                return

            print(f"[THUMBNAIL] At least {uncached_count} uncached images, starting parallel loading")
            preload_limit = None  # Preload all

        # Cancel any existing thumbnail loading
        with self._thumbnail_lock:
            pending = list(self._thumbnail_futures.values())
            self._thumbnail_futures.clear()
        # Future.cancel invokes cleanup callbacks immediately. Those callbacks
        # take _thumbnail_lock too, so cancelling under it deadlocks the caller.
        for entry in pending:
            future = entry[0] if isinstance(entry, tuple) else entry
            future.cancel()

        # Submit images up to preload_limit (or all if None)
        # But skip images that already have thumbnails loaded OR cached on disk
        from utils.thumbnail_cache import get_thumbnail_cache
        cache = get_thumbnail_cache()

        submitted = 0
        checked = 0
        skipped_memory = 0
        skipped_cache = 0

        for idx, image in enumerate(self.images):
            # Stop if we've checked enough images (preload_limit)
            if preload_limit is not None and checked >= preload_limit:
                break
            checked += 1

            # Skip if already loaded in memory
            if image.thumbnail or image.thumbnail_qimage:
                skipped_memory += 1
                continue

            # Skip if cached on disk (no need to submit to worker)
            if cache.enabled:
                try:
                    mtime = image.path.stat().st_mtime
                    if cache.has_thumbnail(
                        image.path,
                        mtime,
                        self.thumbnail_generation_width,
                        image.crop,
                    ):
                        skipped_cache += 1
                        continue  # Don't submit - will be loaded on-demand from cache
                except Exception:
                    pass  # Can't check cache, submit to worker

            self.queue_thumbnail_load(idx)
            submitted += 1

        if checked < total_images:
            print(f"[THUMBNAIL] Checked first {checked} images: {skipped_memory} in memory, {skipped_cache} cached, {submitted} submitted")
        else:
            print(f"[THUMBNAIL] Checked all {checked} images: {skipped_memory} in memory, {skipped_cache} cached, {submitted} submitted")

        # Start a timer to report cache save progress every 30 seconds
        from PySide6.QtCore import QTimer
        self._cache_report_timer = QTimer()
        self._cache_report_timer.timeout.connect(self._report_cache_progress)
        self._cache_report_timer.start(30000)  # 30 seconds

    def queue_thumbnail_load(self, idx: int, *, visible=False):
        """Share one decode between normal-mode preload and visible paint."""
        if self._shutdown_requested or self._load_executor is None or not 0 <= idx < len(self.images):
            return
        image = self.images[idx]
        if image.thumbnail or image.thumbnail_qimage:
            if visible:
                self._post_thumbnail_ready(idx, image.path, (-1, -1))
            return
        crop_key = _thumbnail_crop_key(image.crop)
        with self._thumbnail_lock:
            entry = self._thumbnail_futures.get(idx)
            if entry and entry[1:] == (image.path, crop_key):
                future = entry[0]
                if visible:
                    self._load_executor.promote(future, 0)
            else:
                future = self._load_executor.submit_priority(
                    0 if visible else 10, self._load_thumbnail_worker, idx, image.path,
                    image.crop, self.thumbnail_generation_width, image.is_video,
                    _needs_thumbnail_dimensions(image),
                )
                self._track_thumbnail_future(idx, image.path, future, crop_key)
            if visible and not getattr(future, '_repaint_requested', False):
                future._repaint_requested = True
                future.add_done_callback(lambda done: self._notify_visible_thumbnail(idx, done))

    def _notify_visible_thumbnail(self, row, future):
        if not self._shutdown_requested and not future.cancelled() and future.exception() is None:
            path = future.result()
            if path is not None:
                self._post_thumbnail_ready(row, path, (-1, -1))

    def _post_thumbnail_ready(self, row, path, dimensions):
        QMetaObject.invokeMethod(
            self, "_notify_thumbnail_ready", Qt.ConnectionType.QueuedConnection,
            Q_ARG(int, row), Q_ARG(int, dimensions[0]), Q_ARG(int, dimensions[1]), Q_ARG(str, str(path)),
        )

    def queue_paginated_thumbnail_load(self, global_index: int, *, priority=10) -> bool:
        """Submit paginated thumbnail I/O without converting its result on the UI thread."""
        if not self._paginated_mode or self._pause_thumbnail_loading:
            return False
        try:
            global_index = int(global_index)
            page_num, page_offset = divmod(global_index, self.PAGE_SIZE)
        except (TypeError, ValueError):
            return False
        with self._page_load_lock:
            page = self._pages.get(page_num)
            image = page[page_offset] if page is not None and page_offset < len(page) else None
        if image is None or image.thumbnail is not None or image.thumbnail_qimage is not None:
            return bool(image is not None)
        executor = self._load_executor
        if self._shutdown_requested or executor is None:
            return False

        job_key = image.path
        crop_key = _thumbnail_crop_key(getattr(image, 'crop', None))
        with self._thumbnail_lock:
            entry = self._thumbnail_futures.get(job_key)
            if entry is not None:
                submitted_path = entry[1] if isinstance(entry, tuple) and len(entry) > 1 else None
                submitted_crop = entry[2] if isinstance(entry, tuple) and len(entry) > 2 else None
                if (submitted_path == image.path and submitted_crop == crop_key
                        and not entry[0].cancelled()):
                    if hasattr(executor, 'promote'):
                        executor.promote(entry[0], priority)
                    return True
                future = entry[0] if isinstance(entry, tuple) else entry
                if not future.done() and not future.cancel():
                    return False
                self._thumbnail_futures.pop(job_key, None)
            submit = getattr(executor, 'submit_priority', None)
            future = (submit(priority, self._load_thumbnail_async, image.path,
                             image.crop, image.is_video, _needs_thumbnail_dimensions(image), global_index) if submit else executor.submit(
                self._load_thumbnail_async,
                image.path,
                image.crop,
                image.is_video,
                _needs_thumbnail_dimensions(image),
                global_index,
            ))
            self._thumbnail_futures[job_key] = (future, image.path, crop_key)
        return True

    def _track_thumbnail_future(self, idx: int, path: Path, future, crop_key=None):
        """Register a thumbnail task before allowing completion cleanup."""
        with self._thumbnail_lock:
            self._thumbnail_futures[idx] = (future, path, crop_key)
        future.add_done_callback(
            lambda completed, row=idx: self._forget_thumbnail_future(row, completed)
        )

    def _forget_thumbnail_future(self, idx: int, completed_future):
        """Remove only the task that currently owns a row's future slot."""
        with self._thumbnail_lock:
            entry = self._thumbnail_futures.get(idx)
            current_future = entry[0] if isinstance(entry, tuple) else entry
            if current_future is completed_future:
                self._thumbnail_futures.pop(idx, None)

    def _report_cache_progress(self):
        """Periodically report thumbnail cache save progress."""
        with self._cache_saves_lock:
            if self._cache_saves_count > self._last_reported_saves:
                new_saves = self._cache_saves_count - self._last_reported_saves
                print(f"[THUMBNAIL CACHE] {new_saves} thumbnails saved to cache (total: {self._cache_saves_count})")
                self._last_reported_saves = self._cache_saves_count

    # DISABLED: Cache warming causes UI blocking
    # def start_cache_warming(self, start_idx: int, direction: str):
    #     """
    #     Start proactive cache warming in background (idle state only).
    #     Generates thumbnails ahead of scroll to build disk cache.
    #
    #     Args:
    #         start_idx: Index to start warming from
    #         direction: 'down' or 'up' - which direction to warm
    #     """
    #     # Only in pagination mode
    #     if not self._paginated_mode:
    #         return
    #
    #     # Don't restart if already running
    #     with self._cache_warm_lock:
    #         if self._cache_warm_running:
    #             return
    #         self._cache_warm_running = True
    #
    #     # Clear cancellation flag
    #     self._cache_warm_cancelled.clear()
    #
    #     # Cancel any existing cache warming tasks
    #     with self._cache_warm_lock:
    #         for future in self._cache_warm_futures:
    #             future.cancel()
    #         self._cache_warm_futures.clear()

    #         # Determine range to warm - ENTIRE folder with nearby prioritized first
    #         total_images = len(self.images)
    # 
    #         if direction == 'down':
    #             # Prioritize next 500, then rest after, then before start
    #             priority_end = min(start_idx + 500, total_images)
    #             indices_to_warm = list(range(start_idx, priority_end))
    #             # Then rest of folder after priority zone
    #             if priority_end < total_images:
    #                 indices_to_warm.extend(range(priority_end, total_images))
    #             # Finally images before start_idx
    #             if start_idx > 0:
    #                 indices_to_warm.extend(range(start_idx - 1, -1, -1))
    #         else:  # up
    #             # Prioritize previous 500, then rest before, then after start
    #             priority_start = max(start_idx - 500, 0)
    #             indices_to_warm = list(range(start_idx, priority_start, -1))
    #             # Then beginning of folder
    #             if priority_start > 0:
    #                 indices_to_warm.extend(range(priority_start - 1, -1, -1))
    #             # Finally images after start_idx
    #             if start_idx < total_images - 1:
    #                 indices_to_warm.extend(range(start_idx + 1, total_images))
    # 
    #         # Filter out already-cached images using DB (FAST - no disk scans!)
    #         uncached_indices = []
    # 
    #         for idx in indices_to_warm:
    #             if idx < 0 or idx >= len(self.images):
    #                 continue
    # 
    #             image = self.images[idx]
    # 
    #             # Skip if already loaded in memory
    #             if image.thumbnail or image.thumbnail_qimage:
    #                 continue
    # 
    #             # Query DB directly for current cached status (don't rely on stale _db_cached_info)
    #             if self._db and self._directory_path:
    #                 try:
    #                     relative_path = str(image.path.relative_to(self._directory_path))
    #                     cached_info = self._db.get_cached_info(relative_path, image.path.stat().st_mtime)
    #                     if cached_info and cached_info.get('thumbnail_cached', 0) == 1:
    #                         continue  # DB says it's cached, skip
    #                 except (ValueError, OSError):
    #                     pass  # Path error or file doesn't exist, assume uncached
    # 
    #             # Not cached, add to warm list
    #             uncached_indices.append(idx)
    # 
    #         if not uncached_indices:
    #             return
    # 
    #         # Store total for progress tracking
    #         self._cache_warm_total = len(uncached_indices)
    #         self._cache_warm_progress = 0
    # 
    #         # Emit initial progress to show label immediately
    #         self.cache_warm_progress.emit(0, len(uncached_indices))
    # 
    #         # Submit cache warming tasks (use separate executor with 1 worker for low resource usage)
    #         def cache_warm_worker(idx):
    #             """Worker that generates and caches a thumbnail (low priority, slow)."""
    #             # Add small delay to avoid resource spikes
    #             import time
    #             time.sleep(0.1)  # 100ms delay between each thumbnail
    # 
    #             # Check if cancelled
    #             if self._cache_warm_cancelled.is_set():
    #                 return False
    # 
    #             if idx >= len(self.images):
    #                 return False
    # 
    #             image = self.images[idx]
    #             success = False
    # 
    #             try:
    #                 # Load thumbnail (generates if needed)
    #                 qimage, was_cached = load_thumbnail_data(image.path, image.crop,
    #                                                          self.thumbnail_generation_width, image.is_video)
    # 
    #                 if qimage and not qimage.isNull():
    #                     # Store in memory
    #                     image.thumbnail_qimage = qimage
    #                     image._last_thumbnail_was_cached = was_cached
    #                     success = True
    # 
    #                     # If not from cache, save to disk cache
    #                     if not was_cached:
    #                         from PySide6.QtGui import QIcon, QPixmap
    #                         pixmap = QPixmap.fromImage(qimage)
    #                         icon = QIcon(pixmap)
    # 
    #                         # Save to disk cache
    #                         from utils.thumbnail_cache import get_thumbnail_cache
    #                         get_thumbnail_cache().save_thumbnail(image.path, image.path.stat().st_mtime,
    #                                                             self.thumbnail_generation_width, icon)
    # 
    #                     # Mark in DB as cached (whether it was already cached or just generated)
    #                     # Debug: log first check
    #                     if not hasattr(self, '_db_check_logged'):
    #                         print(f'[DB CHECK] _db={self._db is not None}, _directory_path={self._directory_path is not None}')
    #                         if self._db:
    #                             print(f'[DB CHECK] DB enabled={self._db.enabled}')
    #                         self._db_check_logged = True
    # 
    #                     if self._db and self._directory_path:
    #                         try:
    #                             relative_path = str(image.path.relative_to(self._directory_path))
    #                             # Debug: log first 3 DB updates
    #                             if not hasattr(self, '_db_update_log_count'):
    #                                 self._db_update_log_count = 0
    #                             if self._db_update_log_count < 3:
    #                                 print(f'[DB UPDATE] Marking cached: {relative_path}')
    #                                 self._db_update_log_count += 1
    #                             self._db.mark_thumbnail_cached(relative_path, cached=True)
    # 
    #                             # Update in-memory flag so next warming cycle knows it's cached
    #                             if not hasattr(image, '_db_cached_info') or image._db_cached_info is None:
    #                                 image._db_cached_info = {}
    #                             image._db_cached_info['thumbnail_cached'] = 1
    #                         except ValueError as e:
    #                             print(f'[DB UPDATE ERROR] ValueError: {e} for path {image.path}')
    #                             pass
    # 
    #                 # Check if cancelled after generation
    #                 if self._cache_warm_cancelled.is_set():
    #                     return False
    # 
    #             except Exception as e:
    #                 print(f"[CACHE WARM] Error warming cache for {image.path.name}: {e}")
    # 
    #             # ALWAYS increment progress and emit (even on failure, so progress bar advances)
    #             self._cache_warm_progress += 1
    #             if self._cache_warm_progress % 5 == 0 or self._cache_warm_progress >= self._cache_warm_total:
    #                 # Emit every 5 items or on completion (reduce signal spam)
    #                 self.cache_warm_progress.emit(self._cache_warm_progress, self._cache_warm_total)
    # 
    #             return success
    # 
    #         # Submit warming tasks slowly to minimize resource usage
    #         # Only warm 50 images at a time, with delays between batches
    #         max_batch_size = 50
    #         uncached_batch = uncached_indices[:max_batch_size]
    # 
    #         with self._cache_warm_lock:
    #             for idx in uncached_batch:
    #                 future = self._cache_warm_executor.submit(cache_warm_worker, idx)
    #                 self._cache_warm_futures.append(future)
    # 
    #         print(f"[CACHE WARM] Starting batch of {len(uncached_batch)} thumbnails (low priority)")
    # 
    #         # Add callback to mark warming complete when all futures finish
    #         def on_warming_complete():
    #             progress = self._cache_warm_progress
    #             total = self._cache_warm_total
    #             with self._cache_warm_lock:
    #                 self._cache_warm_running = False
    #             print(f"[CACHE WARM] Completed - {progress}/{total} cached")
    #             # Emit 0, 0 to signal completion and show real cache status
    #             self.cache_warm_progress.emit(0, 0)
    # 
    #         # Wait for all futures in background thread
    #         def wait_for_completion():
    #             for future in self._cache_warm_futures:
    #                 try:
    #                     future.result()  # Wait for completion
    #                 except Exception:
    #                     pass
    #             on_warming_complete()
    # 
    #         # Submit waiter to separate thread
    #         import threading
    #         threading.Thread(target=wait_for_completion, daemon=True).start()

    # DISABLED: Cache warming causes UI blocking
    # def stop_cache_warming(self):
    #     """Stop background cache warming immediately (called when user interacts)."""
    #     # Set cancellation flag
    #     self._cache_warm_cancelled.set()
    #
    #     # Cancel all pending futures
    #     with self._cache_warm_lock:
    #         for future in self._cache_warm_futures:
    #             future.cancel()
    #         self._cache_warm_futures.clear()
    #         self._cache_warm_running = False  # Allow restart
    #
    #     # Reset progress
    #     self._cache_warm_progress = 0
    #     self._cache_warm_total = 0
    #
    #     # Emit signal to hide label
    #     self.cache_warm_progress.emit(0, 0)

    def get_cache_stats(self) -> tuple[int, int]:
        """
        Get real cache statistics from DB.
        Returns: (cached_count, total_count)
        """
        if not self._db or not self._paginated_mode:
            return (0, 0)

        try:
            cached = self._db.count_cached_thumbnails()
            total = len(self.images)
            return (cached, total)
        except Exception as e:
            print(f"[CACHE] Error getting cache stats: {e}")
            return (0, 0)

    def set_scrolling_state(self, is_scrolling: bool):
        """
        Update scrolling state to defer cache writes during scroll.
        Called by view when scrolling starts/stops.
        """
        self._is_scrolling = is_scrolling

        self.defer_thumbnail_cache_writes()

    def defer_thumbnail_cache_writes(self):
        """Give interactive image reads priority over optional cache writes."""
        self._cache_writes_paused = True
        if self._is_scrolling:
            self._db_flush_timer.stop()
        elif not self._shutdown_requested:
            self._db_flush_timer.start()

    def _resume_thumbnail_cache_writes(self):
        if self._shutdown_requested or self._is_scrolling:
            return
        self._cache_writes_paused = False
        self._flush_pending_cache_saves()
        self._flush_db_cache_flags()

    def set_visible_indices(self, visible_indices: set):
        """
        Update which indices are currently visible in viewport.
        Used to prioritize enrichment for visible images.
        """
        self._visible_indices_hint = visible_indices

    def _queue_thumbnail_save(self, path, mtime, width, qimage, crop):
        """Retain only a bounded, deduplicated set of optional cache hints."""
        if self._shutdown_requested or self._save_executor is None:
            return
        payload = (path, mtime, width, qimage, QRect(crop) if crop is not None else None)
        self._pending_cache_saves.put((path, width, _thumbnail_crop_key(crop)),
                                      payload, int(qimage.sizeInBytes()))
        if not self._is_scrolling:
            self._flush_pending_cache_saves()

    def _flush_pending_cache_saves(self, force=False):
        """Drain one image at a time; never move the backlog into executor arguments."""
        if self._shutdown_requested or not self._save_executor or not len(self._pending_cache_saves):
            return
        if not force and (self._is_scrolling or self._cache_writes_paused):
            return
        with self._cache_flush_lock:
            if self._cache_flush_scheduled:
                return
            self._cache_flush_scheduled = True
        def background_flush():
            try:
                while not self._shutdown_requested and (force or not self._cache_writes_paused):
                    payload = self._pending_cache_saves.pop()
                    if payload is None:
                        break
                    self._save_thumbnail_worker(*payload)
            finally:
                with self._cache_flush_lock:
                    self._cache_flush_scheduled = False
                # A producer may have arrived between the last pop and this flag.
                self._flush_pending_cache_saves(force=force)
        try:
            self._save_executor.submit(background_flush)
        except RuntimeError:
            with self._cache_flush_lock:
                self._cache_flush_scheduled = False

    def _load_thumbnail_worker(self, idx: int, path: Path, crop: QRect, width: int, is_video: bool, need_dimensions=False):
        """Worker function that runs in background thread to load thumbnail data (QImage)."""
        if self._shutdown_requested:
            return
        try:
            # Load QImage in background thread (thread-safe, I/O bound)
            qimage, was_cached, dimensions, resolved_path = load_thumbnail_data(
                path, crop, width, is_video, need_dimensions=need_dimensions
            )

            if qimage and not qimage.isNull():
                # In the common case the row has not moved since submission.
                # Preserve the path fallback for a concurrent sort/reorder.
                img = self.images[idx] if 0 <= idx < len(self.images) else None
                if img is None or img.path != path:
                    img = next((candidate for candidate in self.images
                                if candidate.path == path), None)
                if (
                    img is not None
                    and _thumbnail_crop_key(getattr(img, 'crop', None))
                    == _thumbnail_crop_key(crop)
                ):
                    if resolved_path != path:
                        img.path = resolved_path
                    img.thumbnail_qimage = qimage
                    img._thumbnail_crop_key = _thumbnail_crop_key(crop)
                    img._last_thumbnail_was_cached = was_cached

                    if need_dimensions and dimensions and min(dimensions) > 0 and img.dimensions != dimensions:
                        self._post_thumbnail_ready(idx, resolved_path, dimensions)
                    return resolved_path
                # A crop edit discarded these pixels. Let a waiting view request its new crop.
                return path
        except Exception as e:
            print(f"Error in thumbnail worker for {path}: {e}")
            import traceback
            traceback.print_exc()
    def _save_thumbnail_worker(
        self,
        path: Path,
        mtime: float | None,
        width: int,
        qimage,
        crop=None,
    ):
        """Worker function that saves thumbnail QImage to disk cache.

        Accepts a QImage (thread-safe) instead of QIcon/QPixmap to avoid
        GIL contention that stalls the main thread.
        """
        if self._shutdown_requested:
            return
        cache_db = self._db
        cache_directory = getattr(cache_db, '_directory_path', None)
        import time

        # Small delay to prevent disk I/O saturation
        time.sleep(0.05)  # 50ms delay between saves

        try:
            # Resolve filesystem metadata here, never in paint/preload data().
            try:
                current_stat = path.stat()
            except FileNotFoundError:
                return  # A rename or deletion retired this queued cache hint.
            source_text = qimage.text('taggui_source')
            if source_text:
                source_path, source_ns, source_size, source_mtime = json.loads(source_text)
                if (source_path != str(path) or
                        (source_ns, source_size) != (current_stat.st_mtime_ns, current_stat.st_size)):
                    return
                mtime = source_mtime
            elif mtime is None:
                # Unowned/legacy pixels cannot safely acquire a new timestamp.
                return
            elif mtime != current_stat.st_mtime:
                return
            from utils.thumbnail_cache import get_thumbnail_cache
            with _thumbnail_save_lock:
                published = get_thumbnail_cache().save_thumbnail_qimage(
                    path,
                    mtime,
                    width,
                    qimage,
                    crop,
                )
            if not published:
                return
            try:
                after_stat = path.stat()
            except FileNotFoundError:
                return
            if (after_stat.st_mtime_ns, after_stat.st_size) != (current_stat.st_mtime_ns, current_stat.st_size):
                return  # Publication used the old key; never mark the new source cached.

            # Queue DB update for deferred batch write (when truly idle)
            if cache_db and cache_directory:
                try:
                    relative_path = str(path.relative_to(cache_directory))
                    with self._pending_db_cache_flags_lock:
                        self._pending_db_cache_flags.append((cache_db, relative_path, mtime))
                        # REMOVED: Immediate flush every 100 items (caused blocking)
                        # DB updates now deferred to idle time (5+ seconds after scrolling stops)
                except ValueError:
                    # Path not relative to directory, skip
                    pass

            with self._cache_saves_lock:
                self._cache_saves_count += 1

                # DISABLED: Cache warming causes UI blocking
                # Emit cache status update every 10 saves (not too spammy)
                # if self._cache_saves_count % 10 == 0:
                #     self.cache_warm_progress.emit(0, 0)  # Signal to refresh cache status
        except Exception as e:
            print(f"[CACHE] ERROR saving in background: {e}")
            import traceback
            traceback.print_exc()

    def _flush_db_cache_flags(self):
        """Flush cache hints on the same worker that publishes the thumbnails."""
        if self._shutdown_requested or not self._save_executor:
            return

        active_db = self._db
        if active_db is None:
            return

        # Submit DB flush to background thread (never blocks main thread)
        def db_flush_worker():
            """Worker function that performs DB commit in small chunks."""
            import time
            with self._pending_db_cache_flags_lock:
                if self._db is not active_db or self._shutdown_requested or self._cache_writes_paused:
                    return
                pending = self._pending_db_cache_flags
                self._pending_db_cache_flags = []
            batch = list(dict.fromkeys((path, mtime) for db, path, mtime in pending if db is active_db))
            CHUNK = 50
            total = len(batch)
            flushed = 0
            try:
                for i in range(0, total, CHUNK):
                    if self._shutdown_requested or self._db is not active_db:
                        return
                    chunk = batch[i:i + CHUNK]
                    with active_db._db_lock:
                        if self._shutdown_requested or self._db is not active_db:
                            return
                        if self._cache_writes_paused:
                            break
                        cursor = active_db.conn.cursor()
                        cursor.executemany(
                            'UPDATE images SET thumbnail_cached = 1 WHERE file_name = ? AND mtime = ?',
                            chunk
                        )
                        active_db.conn.commit()
                    flushed += len(chunk)
                    # Yield between chunks so page loads can acquire the lock
                    if i + CHUNK < total:
                        time.sleep(0.02)  # 20ms
                if flushed < total:
                    with self._pending_db_cache_flags_lock:
                        self._pending_db_cache_flags.extend(
                            (active_db, path, mtime) for path, mtime in batch[flushed:]
                        )
                if flushed:
                    print(f"[DB] Flushed {flushed} thumbnail_cached flags in background")
            except Exception as e:
                print(f"[DB] ERROR batch updating thumbnail_cached flags: {e}")

        # Submit to save executor (dedicated thread pool for I/O operations)
        self._save_executor.submit(db_flush_worker)

    def shutdown_background_workers(self):
        """Cancel pending background work so app shutdown does not stall."""
        if self._shutdown_requested:
            return
        self._shutdown_requested = True
        self.cancel_background_path_validation()
        for reader in getattr(self, '_auxiliary_count_readers', ()):
            reader.cancel()
        self._view_prepare_task.close()
        self._advance_page_load_generation()
        self._enrichment_cancelled.set()

        # Stop timers that can enqueue additional work while shutting down.
        for timer_name in (
            '_page_debouncer',
            '_thumbnail_batch_timer',
            '_db_flush_timer',
            '_dimensions_update_timer',
            '_page_load_debounce_timer',
            '_post_bootstrap_debounce_timer',
            '_final_recalc_timer',
            '_cache_report_timer',
            '_enrichment_timer',
            '_qimage_timer',
        ):
            timer = getattr(self, timer_name, None)
            if timer is not None and hasattr(timer, 'stop'):
                try:
                    timer.stop()
                except Exception:
                    pass

        # Drop pending queues; these are cache/perf hints, safe to rebuild later.
        with self._pending_cache_saves_lock:
            self._pending_cache_saves.clear()
        with self._pending_db_cache_flags_lock:
            self._pending_db_cache_flags.clear()

        # Cancel queued jobs in all executors to prevent minute-long shutdown hangs.
        for executor_name in (
            '_page_executor',
            '_load_executor',
            '_enrichment_executor',
            '_refresh_executor',
            '_save_executor',
            '_scan_process_executor',
        ):
            executor = getattr(self, executor_name, None)
            if executor is None:
                continue
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                # Python fallback if cancel_futures isn't supported
                executor.shutdown(wait=False)
            except Exception as e:
                print(f"[SHUTDOWN] Executor shutdown warning ({executor_name}): {e}")
            setattr(self, executor_name, None)

    def quiesce_for_directory_relocation(self):
        """Release live filesystem/DB handles before renaming a loaded root."""
        self.quiesce_ordered_view()
        for reader in getattr(self, '_auxiliary_count_readers', ()):
            reader.drain()
        self.cancel_background_path_validation()
        self._advance_page_load_generation()
        try:
            self._enrichment_cancelled.set()
        except Exception:
            pass

        for timer_name in (
            '_page_debouncer',
            '_thumbnail_batch_timer',
            '_db_flush_timer',
            '_dimensions_update_timer',
            '_page_load_debounce_timer',
            '_post_bootstrap_debounce_timer',
            '_final_recalc_timer',
            '_enrichment_timer',
            '_qimage_timer',
        ):
            timer = getattr(self, timer_name, None)
            if timer is not None:
                try:
                    timer.stop()
                except Exception:
                    pass

        # Windows directory rename requires every child handle to be released.
        # Cancel queued work and wait only for already-running short file reads.
        for executor_name in (
            '_page_executor',
            '_load_executor',
            '_enrichment_executor',
            '_refresh_executor',
            '_save_executor',
            '_scan_process_executor',
        ):
            executor = getattr(self, executor_name, None)
            if executor is None:
                continue
            try:
                executor.shutdown(wait=True, cancel_futures=True)
            except TypeError:
                executor.shutdown(wait=True)
            setattr(self, executor_name, None)

        database = self._db
        if database is not None:
            database.close()
            self._db = None

        # The model remains reusable; a subsequent load repopulates its state.
        self._page_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="page_load")
        self._load_executor = DemandExecutor(max_workers=6, thread_name_prefix="thumb_load")
        self._enrichment_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="page_enrich",
            initializer=self._set_low_priority_thread,
        )
        self._refresh_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="folder_refresh",
            initializer=self._set_low_priority_thread,
        )
        self._save_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="thumb_save",
            initializer=self._set_low_priority_thread,
        )

    @Slot(int, int, int, str)
    def _notify_thumbnail_ready(self, idx: int, width: int = -1, height: int = -1, path: str = ""):
        """Called on main thread when thumbnail QImage is ready (batched to reduce repaints).
        
        Args:
            idx: Global index of image (resolved to a resident row on delivery)
            width, height: Original dimensions found during load (optional, -1 if unknown)
        """
        # JUST-IN-TIME ENRICHMENT:
        # If we found dimensions during loading and the model doesn't have them (or has None),
        # update them now to fix masonry layout instantly!
        
        # Buffered rows shift as neighboring pages arrive. The worker carries
        # a global index; resolve it only now, without a DB lookup or page load.
        if self._paginated_mode:
            idx = self.get_loaded_row_for_global_index(idx)
            if idx < 0:
                return
        image = self.get_image_at_row(idx)
        if path:
            target = Path(path)
            if image is None or image.path != target:
                if self._paginated_mode:
                    return
                # Normally the row is still valid. If a sort moves it during
                # decode, deliver to the same media without repainting its old row.
                idx = self.get_loaded_row_for_path(target)
                if idx < 0:
                    return
                image = self.get_image_at_row(idx)
        
        if image and width > 0 and height > 0:
            # Update dimensions if missing
            if _needs_thumbnail_dimensions(image) and image.dimensions != (width, height):
                # print(f"[JIT] Updating dimensions for {image.path.name}: {width}x{height}")
                image.dimensions = (width, height)

                if self._paginated_mode:
                    try:
                        global_index = int(self.get_global_index_for_row(idx))
                    except Exception:
                        global_index = -1
                    if global_index >= 0:
                        try:
                            page_size = max(1, int(getattr(self, 'PAGE_SIZE', 1000) or 1000))
                            self._recent_dimension_update_pages.add(int(global_index) // page_size)
                        except Exception:
                            pass
                
                else:
                    with self._aspect_ratio_cache_lock:
                        if idx < len(self._aspect_ratio_cache):
                            self._aspect_ratio_cache[idx] = image.thumbnail_aspect_ratio

                # Update DB in background 
                db = self._db
                save_executor = self._save_executor
                if db is not None and save_executor is not None:
                    relative_path = None
                    try:
                        if self._directory_path:
                            relative_path = str(image.path.relative_to(self._directory_path))
                    except Exception:
                        relative_path = None
                    persist_key = relative_path or str(image.path)
                    save_executor.submit(
                        db.update_image_dimensions,
                        persist_key,
                        width,
                        height,
                    )

                # Trigger debounced dimension update signal so masonry refreshes smoothly.
                self._schedule_dimensions_updated()

        # Queue repaint (dataChanged)
        # In buffered mode, idx is local row, so standard len check fails
        valid_idx = False
        if self._paginated_mode:
            if idx >= 0: valid_idx = True
        elif idx < len(self.images):
            valid_idx = True

        if valid_idx:
            self._pending_thumbnail_updates.add(idx)
            # Keep a fixed delivery deadline. Restarting for every completion
            # can suppress repaint indefinitely while thumbnails keep arriving.
            if not self._thumbnail_batch_timer.isActive():
                self._thumbnail_batch_timer.start()

    def _load_thumbnail_async(self, path: Path, crop, is_video: bool, need_dimensions: bool, global_index: int):
        """Load thumbnail in background thread, then notify UI."""
        try:
            qimage, was_cached, original_size, _resolved_path = load_thumbnail_data(
                path, crop, self.thumbnail_generation_width, is_video, need_dimensions=need_dimensions
            )
            
            dimensions = original_size if original_size and qimage is not None and not qimage.isNull() else (-1, -1)
            self._post_thumbnail_ready(global_index, path, dimensions)
            return qimage, was_cached
        except Exception as e:
            print(f"[THUMBNAIL ASYNC] Error loading {path.name}: {e}")
            return None, False

    def _get_placeholder_icon(self):
        """Return a placeholder icon for thumbnails being loaded."""
        # Cache the placeholder to avoid recreating it
        if not hasattr(self, '_placeholder_icon'):
            # Create a simple grey square as placeholder
            from PySide6.QtGui import QPixmap, QColor
            # Ensure valid size even if image_list_image_width is uninitialized or 0
            size = getattr(self, 'image_list_image_width', 200)
            if size <= 0: 
                size = 200
                
            pixmap = QPixmap(size, size)
            pixmap.fill(QColor(40, 40, 40))  # Dark grey for placeholder (better for dark theme)
            
            # Draw a simple border or content to make it visible
            from PySide6.QtGui import QPainter
            painter = QPainter(pixmap)
            painter.setPen(QColor(60, 60, 60))
            painter.drawRect(0, 0, size-1, size-1)
            painter.end()
            
            self._placeholder_icon = QIcon(pixmap)
        return self._placeholder_icon



    def _flush_thumbnail_updates(self):
        """Emit batched dataChanged for all pending thumbnail updates."""
        if not self._pending_thumbnail_updates:
            return

        # In paginated masonry mode, never emit dataChanged for thumbnail updates.
        # The custom paintEvent reads image.thumbnail directly on every viewport.update(),
        # so dataChanged is redundant and harmful — it causes QSortFilterProxyModel to
        # re-evaluate all 1274 rows and triggers QListView::doItemsLayout(), which iterates
        # every row calling sizeHintForIndex(). That's 800ms-1300ms of frozen event loop.
        if self._paginated_mode:
            self._pending_thumbnail_updates.clear()
            self.thumbnail_updates_ready.emit()
            return

        # Emit single dataChanged for contiguous ranges (more efficient than individual)
        indices = sorted(self._pending_thumbnail_updates)
        self._pending_thumbnail_updates.clear()

        # Group into contiguous ranges
        if not indices:
            return

        range_start = indices[0]
        range_end = indices[0]

        for idx in indices[1:]:
            if idx == range_end + 1:
                # Extend current range
                range_end = idx
            else:
                # Emit current range and start new one
                self.dataChanged.emit(
                    self.index(range_start), self.index(range_end),
                    [Qt.ItemDataRole.DecorationRole]
                )
                range_start = idx
                range_end = idx

        # Emit final range
        self.dataChanged.emit(
            self.index(range_start), self.index(range_end),
            [Qt.ItemDataRole.DecorationRole]
        )

    def event(self, event):
        """Handle custom events (background load completion and enrichment)."""
        if event.type() == BackgroundLoadCompleteEvent.EVENT_TYPE:
            # Append background-loaded images to the model
            start_idx = len(self.images)
            self.beginInsertRows(QModelIndex(), start_idx, start_idx + len(event.images) - 1)
            self.images.extend(event.images)
            self.endInsertRows()

            # Rebuild aspect ratio cache with new images
            self._rebuild_aspect_ratio_cache()

            print(f"[PROGRESSIVE] Model updated: {len(self.images)} total images")
            return True
        # BackgroundEnrichmentProgressEvent removed - now using queue + timer approach
        return super().event(event)

    def flags(self, index):
        default_flags = super().flags(index)
        if index.isValid():
            return Qt.ItemFlags.ItemIsDragEnabled | default_flags
        return default_flags

    def mimeTypes(self):
        return ('text/uri-list', 'text/plain')

    def mimeData(self, indexes):
        mimeData = QMimeData()
        mimeData.setUrls([QUrl('file://' + str(self.data(
            image_index, Qt.ItemDataRole.UserRole
            ).path)) for image_index in indexes])
        mimeData.setText('\r\n'.join(['file://' + str(self.data(
            image_index, Qt.ItemDataRole.UserRole
            ).path) for image_index in indexes]))
        return mimeData

    def rowCount(self, parent=None) -> int:
        # Buffered pagination mode: return only loaded items (not total)
        # This prevents Qt from iterating 1M unloaded items
        if self._paginated_mode:
            # Return count of loaded items only
            with self._page_load_lock:
                loaded_count = sum(len(page) for page in self._pages.values())
            return loaded_count
        return len(self.images)

    def get_global_index_for_row(self, row: int) -> int:
        """Get the absolute global index for a visible row. Returns -1 if not found."""
        if not self._paginated_mode:
            return row if row < len(self.images) else -1
            
        with self._page_load_lock:
            cumulative = 0
            for page_num in sorted(self._pages.keys()):
                page_size = len(self._pages[page_num])
                if row < cumulative + page_size:
                    return (page_num * self.PAGE_SIZE) + (row - cumulative)
                cumulative += page_size
        return -1

    def data(self, index: QModelIndex, role=None) -> Image | str | QIcon | QSize:
        # Validate index bounds to prevent errors during model reset
        try:
            row = index.row()
            if not index.isValid():
                return None

            # Get image - different logic for paginated vs normal mode
            if self._paginated_mode:
                # Buffered pagination: row is index into loaded items only
                # Need to map row to actual page/offset
                try:
                    with self._page_load_lock:
                        sorted_pages = sorted(self._pages.keys())
                        cumulative = 0
                        for page_num in sorted_pages:
                            if page_num not in self._pages:
                                continue  # Page was evicted during iteration
                            page = self._pages[page_num]
                            page_size = len(page)
                            if row < cumulative + page_size:
                                # Row is in this page
                                page_offset = row - cumulative
                                if page_offset < len(page):
                                    self._touch_page(page_num)
                                    image = page[page_offset]
                                    break
                                else:
                                    return None
                            cumulative += page_size
                        else:
                            # Row not found in loaded pages
                            return None
                except Exception as e:
                    # Race condition during page load/eviction
                    return None
            else:
                # Normal mode: use self.images list
                if row >= len(self.images) or row < 0:
                    return None
                image = self.images[row]

            if role == Qt.ItemDataRole.UserRole:
                return image

            if image is None:
                return None
        except Exception as e:
            print(f"[MODEL] ERROR in data() for row {row if 'row' in locals() else '?'}: {e}")
            return None

        if role == Qt.ItemDataRole.DisplayRole:
            # The text shown next to the thumbnail in the image list.
            text = image.path.name
            if image.tags:
                caption = self.tag_separator.join(image.tags)
                text += f'\n{caption}'
            return text
        if role == Qt.ItemDataRole.DecorationRole:
            # DEBUG: Trace why thumbnails are missing
            # if row == 0 or row == 1:
            #     print(f"[DATA DEBUG] DecorationRole for row {row}, image={image}, thumbnail={image.thumbnail}, qimage={image.thumbnail_qimage}")

            # During scrollbar drag ONLY: return placeholders to keep drag smooth
            # Mouse wheel scroll: allow loading (async is fast enough)
            if self._pause_thumbnail_loading:
                if image.thumbnail:
                    return image.thumbnail  # Show already loaded
                else:
                    return self._get_placeholder_icon()  # Don't load new ones during drag

            # Check if background thread loaded a QImage for us. A crop change
            # invalidates any result that was generated for the old rectangle.
            current_crop_key = _thumbnail_crop_key(getattr(image, 'crop', None))
            loaded_crop_key = getattr(image, '_thumbnail_crop_key', current_crop_key)
            if loaded_crop_key != current_crop_key:
                image.thumbnail = None
                image.thumbnail_qimage = None

            # Check if we already have a QIcon (from cache or previous lazy conversion)
            if image.thumbnail:
                return image.thumbnail

            if image.thumbnail_qimage and not image.thumbnail_qimage.isNull():
                # Lazy conversion: QImage → QPixmap → QIcon (on main thread, but only for visible items)
                pixmap = QPixmap.fromImage(image.thumbnail_qimage)
                thumbnail = QIcon(pixmap)
                image.thumbnail = thumbnail
                image._thumbnail_crop_key = current_crop_key

                # Save to disk cache in background thread if not from cache
                # Only save if flag is explicitly set AND false (not from cache)
                # If flag doesn't exist or is True, don't save (either from cache or uncertain)
                has_flag = hasattr(image, '_last_thumbnail_was_cached')
                flag_value = getattr(image, '_last_thumbnail_was_cached', None) if has_flag else None
                should_save = has_flag and not flag_value

                if should_save:
                    # Pass QImage (thread-safe) instead of QIcon (needs QPixmap = GIL contention)
                    save_qimage = image.thumbnail_qimage
                    if save_qimage and not save_qimage.isNull():
                        self._queue_thumbnail_save(image.path, None,
                            self.thumbnail_generation_width, save_qimage, image.crop)

                return thumbnail

            if not self._paginated_mode:
                self.queue_thumbnail_load(row, visible=True)
                return self._get_placeholder_icon()

            # Async loading with placeholders for paginated rows.
            # _thumbnail_futures stores the future, path, and crop signature so
            # row remaps reuse work, while crop edits reject stale results.
            job_key = image.path
            global_index = page_num * self.PAGE_SIZE + page_offset if self._paginated_mode else row
            with self._thumbnail_lock:
                # Check if already loading
                if job_key in self._thumbnail_futures:
                    entry = self._thumbnail_futures[job_key]
                    if isinstance(entry, tuple):
                        future = entry[0]
                        submitted_path = entry[1] if len(entry) > 1 else None
                        submitted_crop_key = entry[2] if len(entry) > 2 else None
                    else:
                        future = entry
                        submitted_path = None
                        submitted_crop_key = None
                    try:
                        # Keep the path check for legacy entries and reject
                        # results generated before a crop edit.
                        if future.cancelled() or (
                            submitted_path is not None
                            and image.path != submitted_path
                        ) or (
                            isinstance(entry, tuple) and len(entry) > 2
                            and submitted_crop_key != current_crop_key
                        ):
                            del self._thumbnail_futures[job_key]
                            # Fall through to re-submit below
                        else:
                            if not future.done():
                                if hasattr(self._load_executor, 'promote'):
                                    self._load_executor.promote(future, 0)
                                return self._get_placeholder_icon()
                            qimage, was_cached = future.result()
                            thumbnail = None
                            if qimage and not qimage.isNull():
                                pixmap = QPixmap.fromImage(qimage)
                                thumbnail = QIcon(pixmap)
                                image.thumbnail = thumbnail
                                image._thumbnail_crop_key = current_crop_key
                                image._last_thumbnail_was_cached = was_cached

                                # Save to cache if needed
                                if not was_cached:
                                    self._queue_thumbnail_save(image.path, None,
                                        self.thumbnail_generation_width, qimage, image.crop)

                            del self._thumbnail_futures[job_key]
                            return thumbnail
                    except Exception as e:
                        print(f"[THUMBNAIL ERROR] Failed to load thumbnail for {image.path.name}: {e}")
                        del self._thumbnail_futures[job_key]
                        return None

                # Not loading yet (or stale entry was discarded) - submit to background thread
                if job_key not in self._thumbnail_futures:
                    future = self._load_executor.submit_priority(
                        0,
                        self._load_thumbnail_async,
                        image.path,
                        image.crop,
                        image.is_video,
                        _needs_thumbnail_dimensions(image),
                        global_index
                    )
                    self._thumbnail_futures[job_key] = (
                        future,
                        image.path,
                        current_crop_key,
                    )

                # Return placeholder immediately (smooth scrolling)
                # print(f"[DATA DEBUG] Returning PLACEHOLDER for row {row}")
                return self._get_placeholder_icon()
        if role == Qt.ItemDataRole.SizeHintRole:
            # Don't use thumbnail.availableSizes() - that returns the 512px generation size
            # Instead, calculate based on the actual image dimensions
            dimensions = image.crop.size().toTuple() if image.crop else image.dimensions
            base_width = int(self.image_list_image_width) if self.image_list_image_width else 512
            if not dimensions or len(dimensions) < 2:
                return QSize(base_width, base_width)

            width, height = dimensions[0], dimensions[1]
            try:
                width = int(width) if width is not None else 0
                height = int(height) if height is not None else 0
            except Exception:
                width, height = 0, 0

            if width <= 0 or height <= 0:
                return QSize(base_width, base_width)

            # Scale the dimensions to the image width.
            return QSize(base_width, int(base_width * min(height / width, 3)))
        if role == Qt.ItemDataRole.ToolTipRole:
            path = image.path.relative_to(settings.value('directory_path', type=str))
            valid_dimensions = image.valid_dimensions()
            dimensions = (
                f'{valid_dimensions[0]}:{valid_dimensions[1]}'
                if valid_dimensions else 'unknown'
            )
            if not image.target_dimension:
                if image.crop:
                    image.target_dimension = target_dimension.get(image.crop.size())
                else:
                    image_size = image.dimensions_qsize()
                    if image_size is not None:
                        image.target_dimension = target_dimension.get(image_size)
            if image.target_dimension:
                target = f'{image.target_dimension.width()}:{image.target_dimension.height()}'
                return f'{path}\n{dimensions} 🠮 {target}'
            return f'{path}\n{dimensions}'

    def _notify_enrichment_complete(self, *, tags_changed=True):
        # Capture the kind of completed work at its source. Reading mutable
        # scope state in a queued listener can observe a newer repair job.
        if tags_changed:
            self.enrichment_tags_updated.emit()
        self.enrichment_complete.emit()

    @Slot(object)
    def _on_paginated_enrichment_finished(self, result):
        generation, dataset_identity, tags_changed = result
        if (dataset_identity != (self._page_load_generation, self._directory_path)
                or self._shutdown_requested):
            return
        if generation != self._enrichment_generation:
            # A newer repair owns the layout, but committed tag changes from
            # this same dataset still need their count notification.
            if tags_changed:
                self.enrichment_tags_updated.emit()
            return
        self._notify_enrichment_complete(tags_changed=tags_changed)

    def _start_paginated_enrichment(self, *, window_pages=None, scope='window'):
        """Start background enrichment for paginated mode (using DB placeholders).

        Args:
            window_pages: Optional range/iterable of page numbers to enrich.
                          If provided, ONLY images from these pages are enriched.
                          If None, falls back to all loaded pages (legacy behavior).
            scope: 'window' for visible-area enrichment (triggers masonry refresh
                   on completion), 'preload' for ahead-of-scroll enrichment
                   (no masonry refresh, no retrigger).
        """
        if self._shutdown_requested or self._enrichment_executor is None:
            return
        # Snapshot the window pages for the worker closure
        _window_page_set = set(window_pages) if window_pages is not None else None
        requested_target_pages = (
            frozenset(_window_page_set) if _window_page_set else None
        )
        current_target_pages = getattr(self, '_enrichment_target_pages', None)
        current_scope = getattr(self, '_enrichment_scope', 'window')
        last_zero_target_pages = getattr(self, '_enrichment_zero_target_pages', None)
        last_zero_scope = getattr(self, '_enrichment_zero_scope', None)
        current_cancel_event = getattr(self, '_enrichment_cancelled', None)
        cancel_requested = bool(
            current_cancel_event is not None and current_cancel_event.is_set()
        )

        if (
            scope == 'window'
            and requested_target_pages
            and last_zero_scope == 'window'
            and last_zero_target_pages == requested_target_pages
        ):
            return

        # Re-requesting the same running window/preload target only burns work
        # and makes deep-page masonry repair feel random because batches keep
        # restarting before they finish.
        if (
            getattr(self, '_enrichment_running', False)
            and current_scope == scope
            and current_target_pages == requested_target_pages
            and not cancel_requested
        ):
            return

        # Cancel only when retargeting a different enrichment job.
        if getattr(self, '_enrichment_running', False) and hasattr(self, '_enrichment_cancelled'):
            self._enrichment_cancelled.set()
            # Non-blocking: the worker checks between files. An individual
            # filesystem/decoder call can still take longer to return.
            self._enrichment_cancelled = threading.Event()
        elif not hasattr(self, '_enrichment_cancelled') or self._enrichment_cancelled.is_set():
            self._enrichment_cancelled = threading.Event()
        cancel_event = self._enrichment_cancelled

        self._enrichment_generation = int(getattr(self, '_enrichment_generation', 0) or 0) + 1
        generation = int(self._enrichment_generation)
        self._enrichment_running = True
        self._enrichment_scope = scope
        self._enrichment_target_pages = requested_target_pages
        enrichment_signature = (
            scope,
            tuple(sorted(_window_page_set)) if _window_page_set else (),
        )
        if self._enrichment_log_signature != enrichment_signature:
            self._enrichment_log_signature = enrichment_signature
            self._enrichment_log_batches = 0
            self._enrichment_log_total = 0

        # Keep file reads, DB writes, and queued UI updates tied to the same
        # dataset even if a folder/sort switch occurs while a file is open.
        dataset_identity = (self._page_load_generation, self._directory_path)
        directory_path = self._directory_path
        sort_snapshot = (self._sort_field, self._sort_dir, self._filter_sql,
                         tuple(self._filter_bindings or ()), self._random_seed)

        def is_current():
            return (
                generation == int(getattr(self, '_enrichment_generation', 0))
                and not cancel_event.is_set()
                and dataset_identity == (self._page_load_generation, self._directory_path)
            )

        def enrich_worker_body():
             from utils.image_index_db import ImageIndexDB
             from utils.image import Image
             import time
             from pathlib import Path

             if not is_current():
                 return

             if not directory_path:
                 if generation == int(getattr(self, '_enrichment_generation', 0) or 0):
                     self._enrichment_running = False
                 return

             db_bg = ImageIndexDB(directory_path)

             def describe_scope(page_set) -> str:
                 phase = 'window repair' if scope == 'window' else 'preload warmup'
                 if not page_set:
                     return f"{phase} for all loaded pages"
                 pages_sorted = sorted(page_set)
                 start_page = pages_sorted[0]
                 end_page = pages_sorted[-1]
                 page_count = len(pages_sorted)
                 if start_page == end_page:
                     return f"{phase} on page {start_page}"
                 return f"{phase} on pages {start_page}-{end_page} ({page_count} pages)"

             scoped_page_repair = _window_page_set is not None

             # Collect unenriched images — scoped to window pages if provided.
             prioritized_rel_paths = []
             seen = set()
             if scoped_page_repair:
                 # Window-scoped: use DB to find unenriched files (avoids stale in-memory data).
                 # Query DB for placeholder files in the page range, ordered center-out.
                 pages_sorted = sorted(_window_page_set)
                 center = pages_sorted[len(pages_sorted) // 2]
                 page_size = self.PAGE_SIZE if hasattr(self, 'PAGE_SIZE') else 1000
                 _sort_field, _sort_dir, _filter_sql, _filter_bindings, _random_seed = sort_snapshot
                 for page_num in sorted(pages_sorted, key=lambda p: abs(p - center)):
                     if not is_current():
                         return
                     start_rank = page_num * page_size
                     end_rank = start_rank + page_size
                     page_placeholders = db_bg.get_placeholder_files_in_range(
                         start_rank, end_rank,
                         sort_field=_sort_field,
                         sort_dir=_sort_dir,
                         filter_sql=_filter_sql,
                         bindings=_filter_bindings,
                         random_seed=_random_seed,
                     )
                     for rel_path in page_placeholders:
                         if rel_path not in seen:
                             prioritized_rel_paths.append(rel_path)
                             seen.add(rel_path)
                     # Keep window repair local and ripple outward page-by-page.
                     # Finishing the nearest page first avoids whole-window reshuffles
                     # while the user is looking at a freshly landed target.
                     if page_placeholders and scope == 'window':
                         break
                 # DB query is the source of truth for what needs enrichment.
                 # No in-memory fallback — stale in-memory objects report dims=None
                 # even after DB has real values, causing infinite re-enrichment.
                 placeholders = prioritized_rel_paths[:]
             else:
                 # Legacy: scan in-memory pages + DB candidates
                 with self._page_load_lock:
                     pages_to_scan = list(reversed(self._page_load_order)) if self._page_load_order else sorted(self._pages.keys())
                     for page_num in pages_to_scan:
                         page = self._pages.get(page_num, [])
                         for image in page:
                             if not image:
                                 continue
                             try:
                                 rel_path = str(image.path.relative_to(directory_path))
                             except Exception:
                                 rel_path = image.path.name
                             dims = image.dimensions
                             if (not dims or dims[0] is None or dims[1] is None or dims == (512, 512)) and rel_path not in seen:
                                 prioritized_rel_paths.append(rel_path)
                                 seen.add(rel_path)
                 db_candidates = db_bg.get_placeholder_files(limit=5000)
                 placeholders = prioritized_rel_paths[:]
                 for rel_path in db_candidates:
                     if rel_path not in seen:
                         placeholders.append(rel_path)
                         seen.add(rel_path)

             # Keep scoped window repair batches small so the viewport gets a
             # visible masonry correction quickly instead of waiting for one
             # huge batch to finish. Preload/legacy work can stay larger.
             if scope == 'window' and scoped_page_repair:
                 max_enrich_per_cycle = 250
             else:
                 max_enrich_per_cycle = 1500
             placeholders = placeholders[:max_enrich_per_cycle]
             placeholder_count = len(placeholders)

             if not is_current():
                 return
             if not placeholders:
                 self._enrichment_zero_scope = scope
                 self._enrichment_zero_target_pages = requested_target_pages
                 self._enrichment_exhausted = True
                 self._enrichment_actual_count = 0
                 self._enrichment_running = False
                 # 0 files to enrich = area already enriched in DB.
                 # Don't emit — no data changed, so masonry refresh would be
                 # pointless and can break restore scroll position at startup.
                 scope_label = describe_scope(_window_page_set)
                 if self._enrichment_log_batches > 0 or self._enrichment_log_total > 0:
                     diagnostic_print(
                         f"[ENRICH] {scope_label} complete after "
                         f"{self._enrichment_log_batches} batch(es), "
                         f"{self._enrichment_log_total} item(s) total [ALL DONE]",
                         detail="verbose",
                     )
                 else:
                     diagnostic_print(f"[ENRICH] {scope_label} already up to date [ALL DONE]", detail="verbose")
                 diagnostic_print(
                     f"{diagnostic_time_prefix()} [ENRICH] {scope_label}: 0 placeholder(s), nothing to repair",
                     detail="essential",
                 )
                 return

             scope_label = describe_scope(_window_page_set)
             diagnostic_print(
                 f"{diagnostic_time_prefix()} [ENRICH] Starting {scope_label}: {len(placeholders)} placeholder(s)",
                 detail="essential",
             )
             self._enrichment_log_batches += 1
             batch_number = self._enrichment_log_batches

             enriched_count = 0
             paginated_ui_updates = []
             commit_interval = 100
             video_extensions = {'.mp4', '.avi', '.mov', '.mkv', '.webm'}
             
             for i, rel_path in enumerate(placeholders):
                 if not is_current():
                     db_bg.commit()
                     return

                 # Yield disk time every 10 files to avoid blocking thumbnail I/O
                 if i > 0 and i % 10 == 0:
                     time.sleep(0.002)

                 full_path = directory_path / rel_path
                 
                 try:
                      is_video = Path(rel_path).suffix.lower() in video_extensions
                      dimensions = None
                      video_metadata = None
                      tags = []
                      
                      # Scoped paginated repair exists to fix masonry dimensions
                      # for the active pages. Tag sidecar indexing is much more
                      # expensive and is handled elsewhere, so skip it here.
                      txt_sidecar_mtime = None
                      if not scoped_page_repair:
                          txt_path = full_path.with_suffix('.txt')
                          if txt_path.exists():
                              try:
                                  txt_sidecar_mtime = float(txt_path.stat().st_mtime)
                                  caption = txt_path.read_text(encoding='utf-8', errors='replace')
                                  if caption:
                                      tags = [t.strip() for t in caption.split(self.tag_separator) if t.strip()]
                              except Exception:
                                  pass
                      
                      # Extract dimensions
                      if is_video:
                         dimensions, video_metadata, _ = extract_video_info(full_path)
                      elif full_path.suffix.lower() == '.jxl':
                         from utils.jxlutil import get_jxl_size
                         dimensions = get_jxl_size(full_path)
                      else:
                          # Try fast imagesize first
                          dimensions = _get_imagesize_module().get(str(full_path))
                          
                          # HEURISTIC CHECK:
                          # If dimensions seem "Impossible" or "Suspicious" (Super Tall/Fat),
                          # Double check with PIL. This catches corrupted headers where imagesize reads garbage.
                          is_suspicious = False
                          
                          if dimensions == (-1, -1):
                              is_suspicious = True
                          elif dimensions[0] > 0 and dimensions[1] > 0:
                              aspect_ratio = dimensions[0] / dimensions[1]
                              # Thresholds: Taller than 1:5 (0.2) or Wider than 5:1 (5.0)
                              # Normal panoramas might trigger this, but verifying them via PIL is safe/fast enough.
                              if aspect_ratio < 0.2 or aspect_ratio > 5.0:
                                  is_suspicious = True
                              # New check: Max Dimension (> 12,000px)
                              # Many corrupted files report huge dims (e.g. 60,000px)
                              elif dimensions[0] > 12000 or dimensions[1] > 12000:
                                  is_suspicious = True

                          # For Suspicious items OR JPEGs (that risk EXIF rotation issues), verify with PIL
                          # (We verify suspicious PNGs/WebP too)
                          if is_suspicious and full_path.suffix.lower() in ('.jpg', '.jpeg', '.webp', '.tiff', '.png'):
                               try:
                                   with pilimage.open(full_path) as img:
                                       # Trust PIL dimensions over imagesize (fixes corruption cases)
                                       dimensions = img.size

                                       # Orientation is relevant only for EXIF-backed formats.
                                       # Avoid getexif() for PNG/WebP to reduce decoder crash surface.
                                       if full_path.suffix.lower() in ('.jpg', '.jpeg', '.tif', '.tiff'):
                                           exif = img.getexif()
                                           if exif:
                                               orientation = exif.get(274)
                                               if orientation in (5, 6, 7, 8):
                                                   dimensions = (dimensions[1], dimensions[0])
                               except:
                                   # If PIL fails, fall back to whatever imagesize got (or try custom parser)
                                   if dimensions == (-1, -1) and full_path.suffix.lower() in ('.jpg', '.jpeg'):
                                        dimensions = self._read_jpeg_header_dimensions(full_path) or (-1, -1)
                       
                      if dimensions and dimensions != (-1, -1):
                           mtime = full_path.stat().st_mtime
                           # Save dimensions
                           db_bg.save_info(rel_path, dimensions[0], dimensions[1], int(is_video), mtime, video_metadata)
                           if scoped_page_repair:
                               try:
                                   paginated_ui_updates.append(
                                       (
                                           str(rel_path),
                                           (int(dimensions[0]), int(dimensions[1])),
                                           video_metadata if is_video else None,
                                       )
                                   )
                               except Exception:
                                   pass
                           
                           if not scoped_page_repair:
                               # Legacy/full enrichment also backfills tag sidecars.
                               image_id = db_bg.get_image_id(rel_path)
                               if image_id:
                                   if tags:
                                       db_bg.set_tags_for_image(image_id, tags)
                                   else:
                                       # Mark as scanned with special tag to prevent reprocessing
                                       db_bg.add_tag_to_image(image_id, '__no_tags__')
                                   db_bg.set_txt_sidecar_mtime(image_id, txt_sidecar_mtime)
                                   db_bg.set_ideogram_caption_text_for_file(
                                       str(rel_path),
                                       full_path,
                                   )
                                   
                           enriched_count += 1

                           if enriched_count % commit_interval == 0:
                                db_bg.commit()

                 except Exception as e:
                      pass

             db_bg.commit()
             if not is_current():
                 return
             if enriched_count > 0:
                 self._enrichment_zero_scope = None
                 self._enrichment_zero_target_pages = None
             elif scope == 'window':
                 self._enrichment_zero_scope = scope
                 self._enrichment_zero_target_pages = requested_target_pages
             self._enrichment_exhausted = (
                 placeholder_count < max_enrich_per_cycle
                 or enriched_count == 0
             )
             self._enrichment_actual_count = enriched_count
             self._enrichment_running = False
             if paginated_ui_updates:
                 try:
                     self._queue_paginated_dimension_updates(paginated_ui_updates, dataset_identity=dataset_identity)
                 except Exception:
                     pass
             self._enrichment_log_total += enriched_count
             cumulative_total = self._enrichment_log_total
             if self._enrichment_exhausted:
                 diagnostic_print(
                     f"[ENRICH] {scope_label}: batch {batch_number} finished "
                     f"({enriched_count} item(s)); cumulative {cumulative_total} "
                     f"across {self._enrichment_log_batches} batch(es) [ALL DONE]",
                     detail="verbose",
                 )
             else:
                 diagnostic_print(
                     f"[ENRICH] {scope_label}: batch {batch_number} finished "
                     f"({enriched_count} item(s)); cumulative {cumulative_total}, continuing",
                     detail="verbose",
                 )
             diagnostic_print(
                 f"{diagnostic_time_prefix()} [ENRICH] {scope_label}: batch {batch_number} "
                 f"enriched {enriched_count}, cumulative {cumulative_total}, "
                 f"{'done' if self._enrichment_exhausted else 'continuing'}",
                 detail="essential",
             )

             # Signal completion from background thread
             self.paginated_enrichment_finished.emit(
                 (generation, dataset_identity, not scoped_page_repair)
             )

        def enrich_worker():
            try:
                enrich_worker_body()
            finally:
                # An obsolete worker must not clear a replacement's running
                # flag, but cancellation/errors must not strand its own flag.
                if (generation == self._enrichment_generation
                        and self._enrichment_cancelled is cancel_event):
                    self._enrichment_running = False

        self._enrichment_executor.submit(enrich_worker)

    def _should_use_cached_paginated_bootstrap(self, cached_count: int) -> bool:
        """Use cached-image bootstrap only when the folder will enter paginated mode."""
        pagination_threshold = settings.value(
            'pagination_threshold',
            defaultValue=DEFAULT_SETTINGS['pagination_threshold'],
            type=int,
        )
        return pagination_threshold == 0 or int(cached_count) >= int(pagination_threshold)

    def _queue_path_validation_result(self, result: dict):
        """Store a background path-validation result and apply it on the UI thread."""
        with self._path_validation_lock:
            if self._shutdown_requested or result.get('generation') != self._path_validation_generation:
                return
            self._pending_path_validation_result = result
            QMetaObject.invokeMethod(
                self,
                "_apply_pending_path_validation",
                Qt.ConnectionType.QueuedConnection,
            )

    def cancel_background_path_validation(self):
        """Invalidate scheduled/in-flight folder validation before a file workflow."""
        with self._path_validation_lock:
            self._path_validation_generation += 1
            self._pending_path_validation_result = None
        self._close_background_validation_progress()

    def _compute_paginated_refresh_preload(
        self,
        db: ImageIndexDB,
        directory_path: Path,
        *,
        added_db_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Prepare paginated refresh data off the UI thread."""
        with self._page_load_lock:
            loaded_pages_snapshot = tuple(sorted(int(page_num) for page_num in self._pages.keys()))

        filter_sql = str(self._filter_sql or '')
        filter_bindings = tuple(self._filter_bindings or ())
        sort_field = str(self._sort_field or 'mtime')
        sort_dir = str(self._sort_dir or 'DESC')
        random_seed = int(self._random_seed or 0)
        new_total = int(
            db.count(
                filter_sql=filter_sql,
                bindings=filter_bindings,
            ) or 0
        )

        total_pages = max(0, (new_total + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        pages_to_reload = {
            int(page_num) for page_num in loaded_pages_snapshot
            if 0 <= int(page_num) < total_pages
        }
        if added_db_paths and total_pages > 0:
            pages_to_reload.add(0)
        if not pages_to_reload and new_total > 0:
            pages_to_reload.add(0)

        preloaded_pages: dict[int, list[Image]] = {}
        for page_num in sorted(pages_to_reload):
            page_images, _missing_rel_paths = self._load_images_from_db(
                int(page_num),
                db=db,
                directory_path=directory_path,
                sort_field=sort_field,
                sort_dir=sort_dir,
                filter_sql=filter_sql,
                filter_bindings=filter_bindings,
                random_seed=random_seed,
            )
            preloaded_pages[int(page_num)] = page_images

        return {
            'new_total': new_total,
            'pages_to_reload': sorted(pages_to_reload),
            'preloaded_pages': preloaded_pages,
            'filter_sql': filter_sql,
            'filter_bindings': filter_bindings,
            'sort_field': sort_field,
            'sort_dir': sort_dir,
            'random_seed': random_seed,
        }

    @Slot()
    def _apply_pending_path_validation(self):
        """Apply the latest completed background path-validation result."""
        if self._native_qt_drag_active:
            if not self._path_validation_drag_retry_pending:
                self._path_validation_drag_retry_pending = True
                QTimer.singleShot(50, self, self._retry_pending_path_validation_after_drag)
            return

        with self._path_validation_lock:
            result = self._pending_path_validation_result
            self._pending_path_validation_result = None

        if not result:
            return

        if result.get('generation') != self._path_validation_generation:
            return

        directory_path = result.get('directory_path')
        if not isinstance(directory_path, Path):
            return

        if self._directory_path != directory_path:
            return

        tag_updates = int(result.get('tag_updates_count', 0) or 0)
        ideogram_updates = int(result.get('ideogram_updates_count', 0) or 0)
        if not result.get('changes_detected') and tag_updates <= 0 and ideogram_updates <= 0:
            return

        added_count = int(result.get('added_count', 0) or 0)
        removed_count = int(result.get('removed_count', 0) or 0)
        if result.get('changes_detected'):
            print(f"[CACHE] Applying background refresh (+{added_count:,} / -{removed_count:,})")
            self.background_validation_progress.emit("Applying folder refresh...", 0, 0, False)
        elif tag_updates > 0 or ideogram_updates > 0:
            print(
                "[CACHE] Applying background caption refresh "
                f"({tag_updates:,} tag sidecar(s), {ideogram_updates:,} Ideogram sidecar(s))"
            )
            self.background_validation_progress.emit("Applying caption refresh...", 0, 0, False)
            self._notify_enrichment_complete()
            self.background_validation_progress.emit("", -1, 0, True)
            return

        added_paths: list[Path] = []
        for rel_path in result.get('added_db_paths') or []:
            try:
                added_paths.append(directory_path / rel_path)
            except Exception:
                continue

        if (
            self._paginated_mode
            and bool(result.get('db_synced'))
        ):
            # The validation worker committed through a separate connection;
            # the existing wrapper can observe those commits without being
            # closed underneath page and thumbnail workers.
            if self._db is None:
                self._db = ImageIndexDB(self._directory_path)
                self._configure_filter_db(self._db)
            snapshot_matches = (
                str(result.get('filter_sql') or '') == str(self._filter_sql or '')
                and tuple(result.get('filter_bindings') or ()) == tuple(self._filter_bindings or ())
                and str(result.get('sort_field') or 'mtime') == str(self._sort_field or 'mtime')
                and str(result.get('sort_dir') or 'DESC') == str(self._sort_dir or 'DESC')
                and int(result.get('random_seed', 0) or 0) == int(self._random_seed or 0)
            )
            preloaded_pages = None
            new_total = None
            if self._active_load_options is None and snapshot_matches:
                preloaded_pages = {
                    int(page_num): list(images or [])
                    for page_num, images in (result.get('preloaded_pages') or {}).items()
                }
                if 'new_total' in result:
                    new_total = int(result.get('new_total', 0) or 0)
            if new_total is None:
                self.prepare_ordered_view(reason='refresh', refresh_scope=self._active_load_options is not None)
                reloaded_pages = list(self._pages)
            else:
                reloaded_pages = self._reload_paginated_model_after_db_update(
                    new_total=new_total,
                    touched_paths=added_paths,
                    preloaded_pages=preloaded_pages,
                )
            self.background_validation_applied.emit({
                'directory_path': str(directory_path),
                'added_count': added_count,
                'removed_count': removed_count,
                'tag_updates_count': tag_updates,
                'ideogram_updates_count': ideogram_updates,
                'reloaded_page_count': len(reloaded_pages),
            })
            self.background_validation_progress.emit("", -1, 0, True)
            return

        self.load_directory(
            directory_path,
            precomputed_rel_paths=result.get('precomputed_rel_paths'),
            skip_background_validation=True,
            db_synced=bool(result.get('db_synced')),
            load_options=self._active_load_options,
        )
        self.background_validation_applied.emit({
            'directory_path': str(directory_path),
            'added_count': added_count,
            'removed_count': removed_count,
            'tag_updates_count': tag_updates,
            'ideogram_updates_count': ideogram_updates,
        })
        self.background_validation_progress.emit("", -1, 0, True)

    @Slot()
    def _retry_pending_path_validation_after_drag(self):
        """Apply a validation result after Qt's native drag loop has exited."""
        self._path_validation_drag_retry_pending = False
        self._apply_pending_path_validation()

    def _refresh_cached_video_if_stale(
        self,
        db,
        directory_path: Path,
        media_path: Path,
    ) -> bool:
        """Refresh one restored/selected video's stale cached metadata."""
        try:
            resolved_directory = directory_path.resolve()
            resolved_path = media_path.resolve()
            relative_path = str(resolved_path.relative_to(resolved_directory))
            if resolved_path.suffix.lower() not in {'.mp4', '.avi', '.mov', '.mkv', '.webm'}:
                return False
            stat = resolved_path.stat()
            if db.get_cached_info(relative_path, stat.st_mtime, stat.st_size) is not None:
                return False

            image_id = db.get_image_id(relative_path)
            if not image_id:
                return False
            # Finish the probe before using its mtime or dimensions for folder
            # ordering and selection, while keeping Qt responsive during I/O.
            self._directory_load_in_progress = True
            try:
                dimensions, video_metadata, _preview = run_background_operation(
                    lambda _update, _cancelled: extract_video_info(resolved_path),
                    title='Checking Selected Video', label=f'Checking {resolved_path.name}…',
                    should_cancel=lambda: self._shutdown_requested,
                )
            finally:
                self._directory_load_in_progress = False
            if not dimensions or not video_metadata:
                return False
            current = resolved_path.stat()
            if ((current.st_mtime_ns, current.st_size) != (stat.st_mtime_ns, stat.st_size)
                    or db.get_image_id(relative_path) != image_id):
                return False

            db.save_info(
                relative_path,
                dimensions[0],
                dimensions[1],
                True,
                stat.st_mtime,
                video_metadata,
                file_size=stat.st_size,
                file_type=resolved_path.suffix.lower(),
                ctime=getattr(stat, 'st_ctime', stat.st_mtime),
            )
            db.commit()
            print(f"[CACHE] Refreshed stale selected video metadata: {relative_path}")
            return True
        except BackgroundOperationCancelled:
            raise
        except (OSError, ValueError):
            return False
        except Exception as e:
            print(f"[CACHE] Failed to refresh selected video metadata: {e}")
            return False

    def _validate_cached_paths_in_background(
        self,
        directory_path: Path,
        cached_rel_paths: list[str] | None,
        image_suffixes: list[str],
        generation: int,
        force_full_scan: bool = False,
    ):
        """Validate cached paths without blocking startup, then queue a fast refresh if needed."""
        db = None
        try:
            db = ImageIndexDB(directory_path)

            def _emit_progress(label: str, current: int, maximum: int, done: bool):
                if generation != self._path_validation_generation:
                    return False
                self.background_validation_progress.emit(label, current, maximum, done)
                return True

            stored_dir_mtimes = db.get_directory_signatures()
            changed_roots = (
                [""]
                if force_full_scan
                else (
                    get_changed_directory_roots(directory_path, stored_dir_mtimes)
                    if stored_dir_mtimes
                    else [""]
                )
            )
            if (
                cached_rel_paths is None
                and stored_dir_mtimes
                and not changed_roots
            ):
                print("[CACHE] Background validation complete: no directory changes detected")
                self._queue_path_validation_result({
                    'generation': generation,
                    'directory_path': directory_path,
                    'changes_detected': False,
                })
                _emit_progress("", -1, 0, True)
                return

            if cached_rel_paths is None:
                cached_rel_paths = db.get_all_paths(raise_errors=True)

            current_rel_map = {}
            duplicate_db_paths = []
            for rel_path in cached_rel_paths:
                normalized = _normalize_relative_path(rel_path)
                existing = current_rel_map.get(normalized)
                if existing is None:
                    current_rel_map[normalized] = rel_path
                    continue
                if rel_path == existing:
                    continue
                if rel_path < existing:
                    duplicate_db_paths.append(existing)
                    current_rel_map[normalized] = rel_path
                else:
                    duplicate_db_paths.append(rel_path)
            current_rel_paths = current_rel_map.keys()
            if stored_dir_mtimes:
                if not changed_roots:
                    duplicate_db_paths = sorted(set(duplicate_db_paths))
                    if duplicate_db_paths:
                        _, removed_count = db.apply_directory_path_changes(
                            [], duplicate_db_paths, stored_dir_mtimes,
                        )
                        print(
                            "[CACHE] Background validation: removed "
                            f"{removed_count:,} duplicate index entries"
                        )
                        self._queue_path_validation_result({
                            'generation': generation,
                            'directory_path': directory_path,
                            'changes_detected': True,
                            'added_count': 0,
                            'removed_count': removed_count,
                            'added_db_paths': [],
                            'precomputed_rel_paths': {
                                current_rel_map.get(rel_path, _to_native_relative_path(rel_path))
                                for rel_path in current_rel_paths
                            },
                            'db_synced': True,
                        })
                    else:
                        print("[CACHE] Background validation complete: no directory changes detected")
                        self._queue_path_validation_result({
                            'generation': generation,
                            'directory_path': directory_path,
                            'changes_detected': False,
                        })
                    _emit_progress("", -1, 0, True)
                    return

                if len(changed_roots) == 1 and changed_roots[0] == "":
                    print("[CACHE] Background validation: root directory changed, rescanning indexed images")
                    progress_maximum = len(current_rel_paths)
                    progress_label = "Validating folder changes..."
                else:
                    print(
                        f"[CACHE] Background validation: {len(changed_roots)} changed directory subtree(s)"
                    )
                    progress_maximum = 0
                    progress_label = "Validating changed folders..."
            else:
                changed_roots = [""]
                print("[CACHE] Background validation: no directory signatures yet, scanning all indexed images")
                progress_maximum = len(current_rel_paths)
                progress_label = "Validating folder changes..."

            _emit_progress(progress_label, 0, progress_maximum, False)
            repair_extensionless_images = settings.value(
                'repair_extensionless_images',
                defaultValue=DEFAULT_SETTINGS['repair_extensionless_images'],
                type=bool,
            )

            refreshed_rel_paths, refreshed_dir_mtimes = scan_image_paths_in_subtrees(
                directory_path,
                changed_roots,
                set(image_suffixes),
                progress_callback=lambda count: _emit_progress(
                    progress_label,
                    int(count),
                    int(progress_maximum),
                    False,
                ),
                repair_extensionless_images=repair_extensionless_images,
            )

            # A foreground file workflow may invalidate this generation while
            # the filesystem scan is running. Never let a stale scan mutate the
            # index after that point.
            if generation != self._path_validation_generation:
                return

            merged_rel_paths = {
                rel_path for rel_path in current_rel_paths
                if not any(
                    _path_is_within_subtree(rel_path, changed_root)
                    for changed_root in changed_roots
                )
            }
            merged_rel_paths.update(refreshed_rel_paths)

            merged_dir_mtimes = {
                rel_dir: mtime
                for rel_dir, mtime in stored_dir_mtimes.items()
                if not any(
                    _path_is_within_subtree(rel_dir, changed_root)
                    for changed_root in changed_roots
                )
            }
            merged_dir_mtimes.update(refreshed_dir_mtimes)

            added_rel_paths = sorted(merged_rel_paths - current_rel_paths)
            removed_rel_paths = sorted(current_rel_paths - merged_rel_paths)
            added_db_paths = [_to_native_relative_path(rel_path) for rel_path in added_rel_paths]
            removed_db_paths = [
                current_rel_map.get(rel_path, _to_native_relative_path(rel_path))
                for rel_path in removed_rel_paths
            ]
            if duplicate_db_paths:
                removed_db_paths.extend(duplicate_db_paths)
            removed_db_paths = sorted(set(removed_db_paths))
            merged_native_paths = {
                current_rel_map.get(rel_path, _to_native_relative_path(rel_path))
                for rel_path in merged_rel_paths
            }

            if generation != self._path_validation_generation:
                return

            added_count, removed_count = db.apply_directory_path_changes(
                added_db_paths, removed_db_paths, merged_dir_mtimes,
            )
            tag_updates_count = int(
                db.reconcile_tags_in_subtrees(
                    directory_path,
                    changed_roots,
                    self.tag_separator,
                ) or 0
            )
            if tag_updates_count > 0:
                print(
                    "[CACHE] Background validation: reconciled "
                    f"{tag_updates_count:,} image tag sidecar(s)"
                )

            changes_detected = bool(added_rel_paths or removed_db_paths)
            if not changes_detected:
                if tag_updates_count <= 0:
                    print("[CACHE] Background validation complete: image list unchanged")

            paginated_refresh = None
            if self._paginated_mode and self._active_load_options is None:
                paginated_refresh = self._compute_paginated_refresh_preload(
                    db,
                    directory_path,
                    added_db_paths=added_db_paths,
                )

            _emit_progress(progress_label, len(refreshed_rel_paths), progress_maximum, True)

            result_payload = {
                'generation': generation,
                'directory_path': directory_path,
                'changes_detected': changes_detected,
                'added_count': added_count,
                'removed_count': removed_count,
                'added_db_paths': added_db_paths,
                'tag_updates_count': tag_updates_count,
                'precomputed_rel_paths': merged_native_paths if changes_detected else None,
                'db_synced': bool(changes_detected or tag_updates_count),
            }
            if paginated_refresh is not None:
                result_payload.update(paginated_refresh)
            self._queue_path_validation_result(result_payload)

        except Exception as e:
            if generation == self._path_validation_generation:
                self.background_validation_progress.emit("", -1, 0, True)
            print(f"[CACHE] Background validation failed: {e}")
        finally:
            if db is not None:
                db.close()

    def load_directory(self, directory_path: Path, *, precomputed_rel_paths=None,
                       skip_background_validation: bool = False,
                       db_synced: bool = False,
                       load_options: LimitedLoadOptions | None = None,
                       force_background_validation: bool = False,
                       validate_media_path: Path | None = None):
        from PySide6.QtWidgets import QProgressDialog, QApplication, QMessageBox
        from PySide6.QtCore import Qt
        from utils.settings import settings, DEFAULT_SETTINGS

        if self._directory_load_in_progress:
            return False
        error_messages: list[str] = []
        new_images = []
        normalized_load_options = _normalize_limited_load_options(load_options)
        load_generation = None

        def commit_load_state():
            nonlocal load_generation
            # Until discovery succeeds, old pages and refresh callbacks still
            # belong to the displayed folder. Cancellation leaves that owner
            # intact, rather than exposing old rows with the new folder path.
            self._view_prepare_task.cancel()
            self._view_prepare_owner = None
            self._active_load_options = normalized_load_options
            self._text_filter_sql = ''
            self._text_filter_bindings = ()
            self._set_scope_from_rel_paths(None)
            if normalized_load_options is not None:
                print(f"[LIMIT] Requested limited folder view: {normalized_load_options.describe()}")
                self._sort_field = normalized_load_options.db_sort_field
                self._sort_dir = normalized_load_options.sort_dir
            self._directory_path = directory_path
            with self._sidecar_meta_cache_lock:
                self._sidecar_meta_cache.clear()
            self.cancel_background_path_validation()
            load_generation = self._path_validation_generation

        # Try to load file paths from DB cache first (much faster for large folders)
        from utils.image_index_db import ImageIndexDB
        db = ImageIndexDB(directory_path)
        if db.schema_error:
            QMessageBox.warning(QApplication.activeWindow(), 'Incompatible Folder Index', db.schema_error)
            return False
        # A COUNT is effectively free in SQLite, while materializing 1M path
        # strings costs seconds and hundreds of MB. The paginated fast path
        # only needs the count; its deferred validator loads paths off-thread.
        cached_count = int(db.count() or 0)
        cached_paths = None
        stored_dir_mtimes = db.get_directory_signatures()

        pagination_threshold = settings.value(
            'pagination_threshold',
            defaultValue=DEFAULT_SETTINGS['pagination_threshold'],
            type=int
        )

        image_suffixes_string = settings.value(
            'image_list_file_formats',
            defaultValue=DEFAULT_SETTINGS['image_list_file_formats'], type=str)
        image_suffixes = parse_image_list_formats(image_suffixes_string)
        repair_extensionless_images = settings.value(
            'repair_extensionless_images',
            defaultValue=DEFAULT_SETTINGS['repair_extensionless_images'],
            type=bool,
        )

        if validate_media_path is not None:
            try:
                self._refresh_cached_video_if_stale(db, directory_path, Path(validate_media_path))
            except BackgroundOperationCancelled:
                db.close()
                return False

        def _schedule_background_validation(delay_ms: int = 0):
            if skip_background_validation:
                return
            if (
                normalized_load_options is not None
                and not force_background_validation
                and os.getenv('TAGGUI_SKIP_LIMITED_VALIDATION', '0') == '1'
            ):
                print("[CACHE] Skipping limited-mode background validation")
                return

            def _start_validation():
                executor = self._load_executor
                if self._shutdown_requested or executor is None or load_generation != self._path_validation_generation:
                    return
                if load_generation == int(getattr(self, '_path_validation_satisfied_generation', -1) or -1):
                    print("[CACHE] Skipping background validation; index already synchronized")
                    self.background_validation_progress.emit("", -1, 0, True)
                    return
                print("[CACHE] Starting background validation...")
                executor.submit(
                    self._validate_cached_paths_in_background,
                    directory_path,
                    list(cached_paths) if cached_paths is not None else None,
                    list(image_suffixes),
                    load_generation,
                    force_background_validation,
                )

            if delay_ms > 0:
                print(f"[CACHE] Deferring background validation by {delay_ms}ms")
                QTimer.singleShot(int(delay_ms), self, _start_validation)
            else:
                _start_validation()

        precomputed_count = len(precomputed_rel_paths) if precomputed_rel_paths is not None else None
        if normalized_load_options is not None and precomputed_rel_paths is not None:
            limited_precomputed_rel_paths = db.get_limited_paths(normalized_load_options)
            if not limited_precomputed_rel_paths:
                file_path_candidates = {directory_path / rel_path for rel_path in precomputed_rel_paths}
                limited_precomputed_rel_paths = _select_limited_paths_from_files(
                    directory_path,
                    file_path_candidates,
                    set(image_suffixes),
                    normalized_load_options,
                )
            if limited_precomputed_rel_paths:
                precomputed_rel_paths = list(limited_precomputed_rel_paths)
                precomputed_count = len(precomputed_rel_paths)
                print(
                    "[LIMIT] Resolved precomputed limited folder view "
                    f"({precomputed_count:,} items, {normalized_load_options.describe()})"
                )
            else:
                print(
                    "[LIMIT] No items matched the precomputed limited folder view; "
                    "falling back to normal folder load"
                )
                self._active_load_options = None
                normalized_load_options = None

        threshold_value = int(pagination_threshold)
        paginated_from_precomputed = (
            precomputed_count is not None
            and (threshold_value == 0 or precomputed_count >= threshold_value)
        )

        if paginated_from_precomputed:
            print(f"[CACHE] Reusing precomputed index for {precomputed_count:,} files")
            db.close()
            commit_load_state()
            self._load_directory_paginated(
                directory_path,
                image_paths=None,
                file_paths=None,
                db_synced=True,
                preindexed_count=precomputed_count,
                scoped_rel_paths=list(precomputed_rel_paths or []),
                load_options=normalized_load_options,
            )
            return

        limited_cached_rel_paths = []
        if normalized_load_options is not None and cached_count > 0:
            limited_cached_rel_paths = db.get_limited_paths(normalized_load_options)
            if limited_cached_rel_paths:
                print(
                    "[LIMIT] Using cached limited folder view "
                    f"({len(limited_cached_rel_paths):,} items, {normalized_load_options.describe()})"
                )

        effective_cached_count = (
            len(limited_cached_rel_paths)
            if limited_cached_rel_paths
            else cached_count
        )

        should_use_limited_cached_bootstrap = (
            normalized_load_options is not None
            and bool(limited_cached_rel_paths)
        )
        if (
            should_use_limited_cached_bootstrap
            or (
                effective_cached_count > 0
                and self._should_use_cached_paginated_bootstrap(effective_cached_count)
            )
        ):
            print(f"[CACHE] Using {effective_cached_count:,} cached file paths (background validation scheduled)")
            db.close()
            commit_load_state()
            self._load_directory_paginated(
                directory_path,
                image_paths=None,
                file_paths=None,
                db_synced=True,
                preindexed_count=effective_cached_count,
                scoped_rel_paths=limited_cached_rel_paths or None,
                load_options=normalized_load_options,
            )
            validation_delay_ms = (
                _limited_background_validation_delay_ms(
                    has_directory_signatures=bool(stored_dir_mtimes),
                    cached_count=effective_cached_count,
                )
                if normalized_load_options is not None
                else _background_validation_delay_ms()
            )
            _schedule_background_validation(delay_ms=validation_delay_ms)
            return

        if precomputed_rel_paths is not None:
            file_paths = {directory_path / rel_path for rel_path in precomputed_rel_paths}
        else:
            # Discovery, extension repair and bulk stat/index work must not run
            # in the GUI thread. Keep the load API synchronous via Qt's modal
            # event loop, with no worker join when the user cancels a slow read.
            db.close()
            self._directory_load_in_progress = True
            try:
                file_paths, indexed = run_background_operation(
                    lambda update, cancelled: _prepare_directory_files(
                        directory_path, cached_count, set(image_suffixes),
                        repair_extensionless_images, threshold_value, update, cancelled,
                    ),
                    title='Scanning Folder', label='Scanning folder files...',
                    should_cancel=lambda: self._shutdown_requested,
                )
                db_synced = db_synced or indexed
            except BackgroundOperationCancelled:
                return False
            finally:
                self._directory_load_in_progress = False
            db = ImageIndexDB(directory_path)

        commit_load_state()

        if normalized_load_options is not None:
            limited_rel_paths = []
            if precomputed_rel_paths is not None:
                limited_rel_paths = db.get_limited_paths(normalized_load_options)
                if not limited_rel_paths:
                    file_path_candidates = {directory_path / rel_path for rel_path in precomputed_rel_paths}
                    limited_rel_paths = _select_limited_paths_from_files(
                        directory_path,
                        file_path_candidates,
                        set(image_suffixes),
                        normalized_load_options,
                    )
            else:
                limited_rel_paths = db.get_limited_paths(normalized_load_options)
                if not limited_rel_paths and 'file_paths' in locals():
                    limited_rel_paths = _select_limited_paths_from_files(
                        directory_path,
                        file_paths,
                        set(image_suffixes),
                        normalized_load_options,
                    )

            if limited_rel_paths:
                file_paths = {directory_path / rel_path for rel_path in limited_rel_paths}
                precomputed_rel_paths = list(limited_rel_paths)
                print(
                    "[LIMIT] Resolved limited folder view "
                    f"({len(limited_rel_paths):,} items, {normalized_load_options.describe()})"
                )
            else:
                print(
                    "[LIMIT] No cached items matched the requested limited folder view; "
                    "falling back to normal folder load"
                )
                self._active_load_options = None
                normalized_load_options = None

        image_paths = list(path for path in file_paths
                           if path.suffix.lower() in image_suffixes)

        # Debug: check what extensions are being filtered out
        print(f"[FILTER] Total files found: {len(file_paths)}")
        print(f"[FILTER] Image files after filter: {len(image_paths)}")
        if len(file_paths) != len(image_paths):
            excluded = len(file_paths) - len(image_paths)
            excluded_exts = {}
            for path in file_paths:
                if path.suffix.lower() not in image_suffixes:
                    ext = path.suffix.lower() or '(no extension)'
                    excluded_exts[ext] = excluded_exts.get(ext, 0) + 1
            print(f"[FILTER] Excluded {excluded} files by extension:")
            for ext, count in sorted(excluded_exts.items(), key=lambda x: -x[1])[:10]:
                print(f"  - {count:5d} files with extension '{ext}'")
            print(f"[FILTER] Accepted extensions: {', '.join(sorted(image_suffixes))}")

        # Check for pagination mode (based on user setting)
        total_images = len(image_paths)

        if total_images >= pagination_threshold:
            if pagination_threshold == 0:
                print(f"[PAGINATION] Using paginated mode (always paginate enabled)")
            else:
                print(f"[PAGINATION] Large folder detected ({total_images} images >= {pagination_threshold} threshold), switching to paginated mode")
            db.close()
            self._load_directory_paginated(
                directory_path,
                image_paths,
                file_paths,
                db_synced=db_synced,
                scoped_rel_paths=list(precomputed_rel_paths or []) if normalized_load_options is not None else None,
                load_options=normalized_load_options,
            )
            return

        # Normal folder - reset pagination flag
        self._paginated_mode = False

        # Sort paths early for consistent ordering.
        if normalized_load_options is not None:
            if normalized_load_options.sort_by == 'mtime':
                image_paths.sort(
                    key=lambda path: (
                        float(path.stat().st_mtime) if path.exists() else 0.0,
                        str(path.relative_to(directory_path)).lower(),
                    ),
                    reverse=normalized_load_options.sort_dir == 'DESC',
                )
            elif normalized_load_options.sort_by == 'rating' and precomputed_rel_paths is not None:
                scope_order = {
                    _normalize_relative_path(str(rel_path)): index
                    for index, rel_path in enumerate(precomputed_rel_paths)
                }
                image_paths.sort(
                    key=lambda path: scope_order.get(
                        _normalize_relative_path(str(path.relative_to(directory_path))),
                        len(scope_order),
                    ),
                )
            else:
                image_paths.sort(
                    key=lambda path: str(path.relative_to(directory_path)).lower(),
                    reverse=normalized_load_options.sort_dir == 'DESC',
                )
        else:
            image_paths.sort(key=natural_sort_key)

        # Comparing paths is slow on some systems, so convert the paths to
        # strings.
        text_file_path_strings = {str(path) for path in file_paths
                                  if path.suffix == '.txt'}
        json_file_path_strings = {str(path) for path in file_paths
                                  if path.suffix == '.json'}
        # Define video extensions
        video_extensions = {'.mp4', '.avi', '.mov', '.mkv', '.webm'}

        # Initialize database cache
        db = ImageIndexDB(directory_path)
        # Run maintenance to fix bad dimensions (Super Tall/Fat glitches) and backfill metadata
        db.run_maintenance(directory_path)

        # Fast metadata-only loading for large folders
        if total_images > 5000:
            use_fast_load = True
            progress = QProgressDialog(f"Loading {total_images} images...", "Cancel", 0, total_images)
        else:
            use_fast_load = False
            progress = QProgressDialog("Loading images...", "Cancel", 0, total_images)

        progress.setWindowTitle("Loading Directory")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(500)  # Show after 500ms if still loading
        progress.setAutoClose(True)
        progress.setAutoReset(False)

        loaded_count = 0
        cache_hits = 0
        cache_misses = 0
        corrupted_files = 0
        failed_video_extractions = 0
        skip_reasons = {}  # Track why images were skipped

        # Scale processEvents frequency for large folders
        # Huge folders: update every 500 images, Large: every 100, Normal: every 10
        if total_images > 20000:
            update_interval = 500
        elif total_images > 5000:
            update_interval = 100
        else:
            update_interval = max(10, total_images // 100)

        for image_path in image_paths:
            # Update progress at scaled intervals to reduce UI overhead
            if loaded_count % update_interval == 0:
                progress.setValue(loaded_count)
                QApplication.processEvents()
                if progress.wasCanceled():
                    break

            loaded_count += 1
            is_video = image_path.suffix.lower() in video_extensions
            video_metadata = None
            first_frame_pixmap = None
            dimensions = None
            cached = None

            if use_fast_load:
                # Fast load: only check cache, skip expensive operations
                try:
                    stat = image_path.stat()
                    mtime = stat.st_mtime
                    relative_path = str(image_path.relative_to(directory_path))
                    cached = db.get_cached_info(relative_path, mtime, stat.st_size)

                    if cached:
                        dimensions = cached['dimensions']
                        is_video = cached['is_video']
                        video_metadata = cached.get('video_metadata')
                        cache_hits += 1
                    else:
                        # No cache - use placeholder dimensions, will enrich in background
                        cache_misses += 1
                        dimensions = (512, 512)  # Placeholder for uncached images
                except (ValueError, OSError) as e:
                    corrupted_files += 1
                    reason = f"stat error: {type(e).__name__}"
                    skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
                    continue
            else:
                # Normal load: read dimensions from files as before
                try:
                    stat = image_path.stat()
                    mtime = stat.st_mtime
                    relative_path = str(image_path.relative_to(directory_path))
                    cached = db.get_cached_info(relative_path, mtime, stat.st_size)

                    if cached:
                        dimensions = cached['dimensions']
                        is_video = cached['is_video']
                        video_metadata = cached.get('video_metadata')
                        cache_hits += 1
                    else:
                        cache_misses += 1

                        if is_video:
                            dimensions, video_metadata, first_frame_pixmap = extract_video_info(image_path)
                            if dimensions is None:
                                failed_video_extractions += 1
                                reason = "video extraction failed"
                                skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
                                error_messages.append(f'Failed to extract video info from '
                                                    f'{image_path}')
                                continue
                        elif str(image_path).endswith('jxl'):
                            dimensions = get_jxl_size(image_path)
                        else:
                            dimensions = _get_imagesize_module().get(str(image_path))
                            if dimensions == (-1, -1):
                                dimensions = pilimage.open(image_path).size

                        if dimensions:
                            db.save_info(
                                relative_path, dimensions[0], dimensions[1],
                                is_video, mtime, video_metadata,
                                file_size=stat.st_size,
                                file_type=image_path.suffix.lower(),
                                ctime=getattr(stat, 'st_ctime', mtime),
                            )

                            if cache_misses % 100 == 0:
                                db.commit()

                except (ValueError, OSError) as exception:
                    corrupted_files += 1
                    reason = f"corrupted: {type(exception).__name__}"
                    skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
                    print(f'Skipping corrupted/unreadable image: {image_path.name}', file=sys.stderr)
                    continue

                # Only check EXIF orientation if not from cache (cache already has corrected dimensions)
                if not cached and not is_video:
                    try:
                        with open(image_path, 'rb') as image_file:
                            exif_tags = _get_exifread_module().process_file(
                                image_file, details=False, extract_thumbnail=False,
                                stop_tag='Image Orientation')
                            if 'Image Orientation' in exif_tags:
                                orientations = (exif_tags['Image Orientation']
                                                .values)
                                if any(value in orientations
                                       for value in (5, 6, 7, 8)):
                                    dimensions = (dimensions[1], dimensions[0])
                                    db.save_info(relative_path, dimensions[0], dimensions[1],
                                               is_video, mtime, video_metadata)
                    except Exception as exception:
                        error_messages.append(f'Failed to get Exif tags for '
                                              f'{image_path}: {exception}')

            tags = []
            text_file_path = image_path.with_suffix('.txt')
            if str(text_file_path) in text_file_path_strings:
                # `errors='replace'` inserts a replacement marker such as '?'
                # when there is malformed data.
                caption = text_file_path.read_text(encoding='utf-8',
                                                   errors='replace')
                if caption:
                    tags = caption.split(self.tag_separator)
                    tags = [tag.strip() for tag in tags]
                    tags = [tag for tag in tags if tag]
            image = Image(
                image_path,
                dimensions,
                tags,
                is_video=is_video,
                video_metadata=video_metadata,
                rating=float((cached or {}).get('rating', 0.0) or 0.0),
                love=bool((cached or {}).get('love', False)),
                bomb=bool((cached or {}).get('bomb', False)),
                reaction_updated_at=(cached or {}).get('reaction_updated_at'),
                review_rank=int((cached or {}).get('review_rank', 0) or 0),
                review_flags=int((cached or {}).get('review_flags', 0) or 0),
                review_updated_at=(cached or {}).get('review_updated_at'),
                caption_needs_review_count=int((cached or {}).get('caption_needs_review_count', 0) or 0),
                caption_excluded_count=int((cached or {}).get('caption_excluded_count', 0) or 0),
            )
            # Store DB cached info (including thumbnail_cached flag) for fast cache checks
            image._db_cached_info = cached if cached else {}
            json_file_path = self._preferred_sidecar_meta_path(
                image_path,
                available_json_path_strings=json_file_path_strings,
            )
            if json_file_path is not None:
                meta = self._read_cached_sidecar_meta(json_file_path)
                if meta is not None:
                    self._apply_image_metadata_from_meta(image, meta)
                    # Silently ignore legacy sibling JSON files that are not TagGUI metadata.
            new_images.append(image)

        progress.setValue(total_images)  # Complete load

        # Close database (will reopen for background enrichment if needed)
        db.commit()
        db.close()

        # Print loading summary
        print("\n" + "="*80)
        print(f"LOAD SUMMARY: {len(new_images)} images loaded from {total_images} image files")
        if total_images != len(new_images):
            skipped = total_images - len(new_images)
            print(f"  ⚠ WARNING: {skipped} images were SKIPPED")
            if skip_reasons:
                print(f"  Skip reasons:")
                for reason, count in sorted(skip_reasons.items(), key=lambda x: -x[1]):
                    print(f"    - {count:5d} {reason}")
            else:
                print(f"    - No skip reasons tracked (unknown cause)")

        if cache_hits > 0 or cache_misses > 0:
            cache_rate = (cache_hits / (cache_hits + cache_misses)) * 100 if (cache_hits + cache_misses) > 0 else 0
            print(f"Database cache: {cache_hits} hits, {cache_misses} misses ({cache_rate:.1f}% hit rate)")
        print("="*80 + "\n")

        # new_images already sorted by image_paths ordering (no need to re-sort)

        # NOW reset the model (fast swap of data, minimal UI blocking)
        self.beginResetModel()
        self.images.clear()
        self.images = new_images
        self.undo_stack.clear()
        self.redo_stack.clear()
        self.update_undo_and_redo_actions_requested.emit()
        self._rebuild_aspect_ratio_cache()  # Build cache after loading
        self.endResetModel()

        # Start background thumbnail loading (parallel I/O)
        self._preload_thumbnails_async()

        # If using fast load with uncached images, enrich dimensions in background
        if use_fast_load and cache_misses > 0:
            import time
            timestamp = time.strftime("%H:%M:%S")
            print(f"[ENRICH {timestamp}] Starting background enrichment for {cache_misses} images...")

            # Start timer to process enrichment queue on main thread
            self._enrichment_timer = QTimer()
            self._enrichment_timer.timeout.connect(self._process_enrichment_queue)
            self._enrichment_timer.start(100)  # Check queue every 100ms

            # Trigger background metadata backfill safely handled later
            self._trigger_metadata_backfill_later(directory_path)

            # Enrich dimensions in background thread
            def enrich_dimensions():
                db_bg = ImageIndexDB(directory_path)
                enriched_count = 0
                enriched_indices = []  # Track which indices changed

                # Adaptive batching based on total image count
                commit_interval = 500 if total_images > 20000 else 100
                layout_update_interval = 1000 if total_images > 20000 else 100

                for idx, image in enumerate(self.images):
                    # Check if cancelled (e.g., due to sort/filter)
                    if self._enrichment_cancelled.is_set():
                        print(f"[FAST_LOAD] Background enrichment cancelled after {enriched_count} images")
                        db_bg.commit()
                        db_bg.close()
                        return

                    # Skip if already has real dimensions (from cache)
                    if image.dimensions != (512, 512):
                        continue

                    try:
                        is_video = image.path.suffix.lower() in video_extensions
                        relative_path = str(image.path.relative_to(directory_path))
                        mtime = image.path.stat().st_mtime

                        # Read actual dimensions
                        if is_video:
                            dimensions, video_metadata, _ = extract_video_info(image.path)
                            if dimensions is None:
                                continue
                            image.video_metadata = video_metadata
                        elif str(image.path).endswith('jxl'):
                            dimensions = get_jxl_size(image.path)
                        else:
                            dimensions = _get_imagesize_module().get(str(image.path))
                            if dimensions == (-1, -1):
                                dimensions = pilimage.open(image.path).size

                        if not dimensions:
                            continue

                        # Check EXIF orientation
                        if not is_video:
                            try:
                                with open(image.path, 'rb') as image_file:
                                    exif_tags = _get_exifread_module().process_file(
                                        image_file, details=False, extract_thumbnail=False,
                                        stop_tag='Image Orientation')
                                    if 'Image Orientation' in exif_tags:
                                        orientations = exif_tags['Image Orientation'].values
                                        if any(value in orientations for value in (5, 6, 7, 8)):
                                            dimensions = (dimensions[1], dimensions[0])
                            except Exception:
                                pass

                        # Send update to queue (THREAD-SAFE - no direct image modification)
                        self._enrichment_queue.put((idx, dimensions, video_metadata if is_video else None))
                        enriched_indices.append(idx)

                        # Save to cache
                        db_bg.save_info(relative_path, dimensions[0], dimensions[1],
                                      is_video, mtime, video_metadata if is_video else None)

                        enriched_count += 1

                        # Commit to database at intervals
                        if enriched_count % commit_interval == 0:
                            db_bg.commit()

                    except Exception:
                        pass  # Skip problematic images silently

                db_bg.commit()
                db_bg.close()

                diagnostic_print(
                    f"[ENRICH] BG enrichment done: {enriched_count} updated, {self._enrichment_queue.qsize()} queued",
                    detail="verbose",
                )

                # Timer will continue processing queue until empty, then stop itself

            # Submit background enrichment task
            self._load_executor.submit(enrich_dimensions)

    def _schedule_paginated_maintenance(self, directory_path: Path):
        """Run paginated DB maintenance in the background after the UI is visible."""
        executor = getattr(self, '_load_executor', None)
        if self._shutdown_requested or executor is None:
            return
        with self._paginated_maintenance_lock:
            if self._paginated_maintenance_running:
                return
            self._paginated_maintenance_running = True
        maintenance_generation = int(self._path_validation_generation)
        loaded_rel_paths_snapshot: list[str] = []
        seen_rel_paths: set[str] = set()
        if directory_path == self._directory_path:
            for page_images in self._pages.values():
                for image in page_images:
                    try:
                        rel_path = str(image.path.relative_to(directory_path))
                    except Exception:
                        continue
                    if rel_path in seen_rel_paths:
                        continue
                    seen_rel_paths.add(rel_path)
                    loaded_rel_paths_snapshot.append(rel_path)

        def maintenance_worker():
            try:
                db_bg = ImageIndexDB(directory_path)
                db_bg.run_maintenance(directory_path)
                tag_migrated_total = 0
                loaded_tag_updates = 0
                incremental_tag_updates = 0
                ideogram_migrated_total = 0
                loaded_ideogram_updates = 0
                incremental_ideogram_updates = 0
                migrated_total = 0
                review_migrated_total = 0
                deadline = time.monotonic() + 20.0
                tag_done = False
                ideogram_done = False
                reaction_done = False
                review_done = False
                while time.monotonic() < deadline and not tag_done:
                    migrated_tags, scanned_tag_sidecars, tag_done = db_bg.migrate_tags_from_sidecars(
                        directory_path,
                        self.tag_separator,
                        batch_size=8000,
                        max_seconds=1.5,
                    )
                    tag_migrated_total += int(migrated_tags or 0)
                    if migrated_tags > 0:
                        print(
                            "[DB] Tag migration: imported "
                            f"{migrated_tags} image tag sidecar(s) from {scanned_tag_sidecars} candidate sidecar(s)."
                        )
                    elif not tag_done and scanned_tag_sidecars > 0:
                        print(
                            "[DB] Tag migration: scanned "
                            f"{scanned_tag_sidecars} candidate sidecar(s) (no new tag index rows yet)."
                        )
                if loaded_rel_paths_snapshot:
                    loaded_tag_updates = int(
                        db_bg.reconcile_tags_for_relative_paths(
                            directory_path,
                            loaded_rel_paths_snapshot,
                            self.tag_separator,
                            batch_size=1000,
                        ) or 0
                    )
                    if loaded_tag_updates > 0:
                        print(
                            "[DB] Tag reconcile: refreshed "
                            f"{loaded_tag_updates} loaded image sidecar(s)."
                        )
                incremental_tag_updates, processed_tag_rows, wrapped_tag_cursor = db_bg.reconcile_tags_incremental(
                    directory_path,
                    self.tag_separator,
                    batch_size=4000,
                    max_seconds=1.0,
                )
                if incremental_tag_updates > 0:
                    print(
                        "[DB] Tag reconcile: refreshed "
                        f"{incremental_tag_updates} image sidecar(s) from {processed_tag_rows} indexed row(s)."
                    )
                while time.monotonic() < deadline and not ideogram_done:
                    migrated_ideogram, scanned_ideogram_sidecars, ideogram_done = db_bg.migrate_ideogram_captions_from_sidecars(
                        directory_path,
                        batch_size=8000,
                        max_seconds=1.5,
                    )
                    ideogram_migrated_total += int(migrated_ideogram or 0)
                    if migrated_ideogram > 0:
                        print(
                            "[DB] Ideogram migration: imported "
                            f"{migrated_ideogram} structured caption sidecar(s) from {scanned_ideogram_sidecars} candidate sidecar(s)."
                        )
                    elif not ideogram_done and scanned_ideogram_sidecars > 0:
                        print(
                            "[DB] Ideogram migration: scanned "
                            f"{scanned_ideogram_sidecars} candidate sidecar(s) (no new caption index rows yet)."
                        )
                if loaded_rel_paths_snapshot:
                    loaded_ideogram_updates = int(
                        db_bg.reconcile_ideogram_captions_for_relative_paths(
                            directory_path,
                            loaded_rel_paths_snapshot,
                            batch_size=1000,
                        ) or 0
                    )
                    if loaded_ideogram_updates > 0:
                        print(
                            "[DB] Ideogram reconcile: refreshed "
                            f"{loaded_ideogram_updates} loaded structured caption sidecar(s)."
                        )
                incremental_ideogram_updates, processed_ideogram_rows, wrapped_ideogram_cursor = db_bg.reconcile_ideogram_captions_incremental(
                    directory_path,
                    batch_size=4000,
                    max_seconds=1.0,
                )
                if incremental_ideogram_updates > 0:
                    print(
                        "[DB] Ideogram reconcile: refreshed "
                        f"{incremental_ideogram_updates} structured caption sidecar(s) from {processed_ideogram_rows} indexed row(s)."
                    )
                while time.monotonic() < deadline and not reaction_done:
                    migrated, scanned, reaction_done = db_bg.migrate_reactions_from_sidecars(
                        directory_path,
                        batch_size=8000,
                        max_seconds=1.5,
                    )
                    migrated_total += int(migrated or 0)
                    if migrated > 0:
                        print(f"[DB] Reaction migration: restored {migrated} curated item(s) from {scanned} candidate sidecar(s).")
                    elif not reaction_done and scanned > 0:
                        print(f"[DB] Reaction migration: scanned {scanned} candidate sidecar(s) (no new curator data yet).")
                while time.monotonic() < deadline and not review_done:
                    migrated, scanned, review_done = db_bg.migrate_review_state_from_sidecars(
                        directory_path,
                        batch_size=8000,
                        max_seconds=1.5,
                    )
                    review_migrated_total += int(migrated or 0)
                    if migrated > 0:
                        print(f"[DB] Review migration: restored {migrated} reviewed item(s) from {scanned} candidate sidecar(s).")
                    elif not review_done and scanned > 0:
                        print(f"[DB] Review migration: scanned {scanned} candidate sidecar(s) (no new review data yet).")
                total_tag_updates = int(tag_migrated_total + loaded_tag_updates + incremental_tag_updates)
                total_ideogram_updates = int(
                    ideogram_migrated_total
                    + loaded_ideogram_updates
                    + incremental_ideogram_updates
                )
                self.paginated_maintenance_applied.emit({
                    'directory_path': str(directory_path),
                    'generation': maintenance_generation,
                    'tag_updates_count': total_tag_updates,
                    'ideogram_updates_count': total_ideogram_updates,
                    'reaction_updates_count': int(migrated_total),
                    'review_updates_count': int(review_migrated_total),
                })
                db_bg.close()
            except Exception as e:
                print(f"[DB] Background maintenance error: {e}")
            finally:
                with self._paginated_maintenance_lock:
                    self._paginated_maintenance_running = False

        try:
            executor.submit(maintenance_worker)
        except RuntimeError:
            with self._paginated_maintenance_lock:
                self._paginated_maintenance_running = False

    def _resolve_page_memory_limits(self) -> tuple[int, int, int]:
        """Resolve raw + effective paginated page-memory limits from settings."""
        raw_max = settings.value(
            'max_pages_in_memory',
            defaultValue=DEFAULT_SETTINGS.get('max_pages_in_memory', 20),
            type=int,
        )
        raw_max = max(3, min(int(raw_max), 60))

        eviction_pages = settings.value(
            'thumbnail_eviction_pages',
            defaultValue=DEFAULT_SETTINGS.get('thumbnail_eviction_pages', 3),
            type=int,
        )
        eviction_pages = max(1, min(int(eviction_pages), 5))

        # Must at least hold the active strict masonry window plus one extra
        # neighbor page. Without that cushion, ownership can wobble by one
        # page after a drag-jump (for example 9 <-> 10), and the union of the
        # two windows exceeds the memory budget by exactly one page. That
        # causes endless edge-page eviction/reload churn such as repeated
        # "Triggered loads for page range 7-13" loops.
        required_min = (2 * eviction_pages) + 2
        effective_max = max(raw_max, required_min)
        return raw_max, eviction_pages, effective_max

    def _load_directory_paginated(self, directory_path: Path,
                                  image_paths: list[Path] | None,
                                  file_paths: set[Path] | None,
                                  db_synced: bool = False,
                                  preindexed_count: int | None = None,
                                  scoped_rel_paths: list[str] | None = None,
                                  load_options: LimitedLoadOptions | None = None):
        """Load a large directory using buffered virtual pagination (1M+ images).

        Strategy: Don't load ANY Image objects upfront. Pages (1000 images each) are loaded
        on-demand as user scrolls. Masonry calculates only for loaded pages (buffered range).

        Memory: ~6MB for buffered pages vs ~300MB for all Image objects.
        """
        import time

        # A previous page request may still be running when background
        # validation or a folder switch enters this method.
        self._advance_page_load_generation()
        total_images = int(preindexed_count if preindexed_count is not None else len(image_paths or []))

        # Initialize database
        self._directory_path = directory_path
        with self._sidecar_meta_cache_lock:
            self._sidecar_meta_cache.clear()
        # Reset enrichment/session state for a fresh paginated load. Without
        # this, a previous folder session can leave stale "page already done"
        # or pending dimension-update state behind, which suppresses repair on
        # the new cold load and makes masonry/selection logs contradictory.
        try:
            self._enrichment_cancelled.set()
        except Exception:
            pass
        self._enrichment_cancelled = threading.Event()
        self._enrichment_paused.clear()
        self._enrichment_running = False
        self._enrichment_scope = 'window'
        self._enrichment_target_pages = None
        self._enrichment_zero_scope = None
        self._enrichment_zero_target_pages = None
        self._enrichment_exhausted = False
        self._enrichment_actual_count = -1
        self._enrichment_completed_flag = False
        self._enrichment_log_signature = None
        self._enrichment_log_batches = 0
        self._enrichment_log_total = 0
        self._recent_dimension_update_pages.clear()
        with self._paginated_dimension_updates_lock:
            self._pending_paginated_dimension_updates.clear()
        try:
            while True:
                self._enrichment_queue.get_nowait()
        except Exception:
            pass
        if self._final_recalc_timer is not None:
            try:
                self._final_recalc_timer.stop()
                self._final_recalc_timer.deleteLater()
            except Exception:
                pass
            self._final_recalc_timer = None
        
        # Load max pages from settings with safety guardrail:
        # keep at least the current +/- eviction window (+ current page).
        raw_max, eviction_pages, effective_max = self._resolve_page_memory_limits()
        self.MAX_PAGES_IN_MEMORY = effective_max
        if effective_max != raw_max:
            print(f"[PAGINATION] Max pages in memory: {effective_max} "
                  f"(raised from {raw_max} to satisfy eviction window {eviction_pages})")
        else:
            print(f"[PAGINATION] Max pages in memory: {self.MAX_PAGES_IN_MEMORY}")

        self._db = ImageIndexDB(directory_path)
        self._configure_filter_db(self._db)
        self._paginated_mode = True
        self._active_load_options = _normalize_limited_load_options(load_options)

        # CRITICAL: Ensure DB is populated with files for paginated access
        # Skip the pass when a background validation already synchronized the DB.
        if db_synced:
            print(f"[PAGINATION] Using existing DB index for {total_images:,} files")
        else:
            file_count = len(image_paths or [])
            print(f"[PAGINATION] Ensuring DB is populated for {file_count:,} files...")
            self._db.bulk_insert_files(image_paths or [], directory_path)

        print(f"[PAGINATION] Buffered virtual mode: {total_images} images")
        start_time = time.time()

        self.beginResetModel()

        # Don't load Image objects - keep self.images empty for paginated mode
        self.images = []
        self._set_scope_from_rel_paths(scoped_rel_paths)
        # Prefer authoritative preindexed count (from cache snapshot/refresh)
        # over raw DB COUNT(*), which may include stale duplicate path variants.
        db_count = int(self._db.count(
            filter_sql=self._filter_sql,
            bindings=self._filter_bindings,
        ) or 0)
        if preindexed_count is not None and scoped_rel_paths is not None:
            expected_count = max(0, int(preindexed_count))
            self._total_count = expected_count
            if db_count != expected_count:
                print(
                    "[PAGINATION] Count mismatch detected "
                    f"(DB={db_count:,}, index={expected_count:,}); using index count"
                )
        elif preindexed_count is not None and self._active_load_options is None:
            expected_count = max(0, int(preindexed_count))
            self._total_count = expected_count
            if db_count != expected_count:
                print(
                    "[PAGINATION] Count mismatch detected "
                    f"(DB={db_count:,}, index={expected_count:,}); using index count"
                )
        else:
            self._total_count = db_count
        self._pages = {}  # Will be populated on-demand
        self._page_load_order.clear()

        self.endResetModel()

        # Emit signal
        self.total_count_changed.emit(self._total_count)

        # Load the entire bootstrap window in the background. A page can require
        # hundreds of filesystem checks and sidecar reads, so even page zero
        # must not block Qt's paint/event loop after the empty shell is shown.
        bootstrap_page_count = min(
            3,
            (self._total_count + self.PAGE_SIZE - 1) // self.PAGE_SIZE,
        )
        print(
            "[PAGINATION] Loading first page in background; "
            f"warming {max(0, bootstrap_page_count - 1)} adjacent page(s)..."
        )
        self._initial_page_load_pending = bootstrap_page_count > 0
        self._initial_warm_pages = tuple(range(1, bootstrap_page_count))
        if self._initial_page_load_pending:
            self.initial_page_load_started.emit()
            self._request_page_load(0)
        print(
            f"[PAGINATION] Loaded {len(self._pages)} page(s) initially; "
            f"{max(0, bootstrap_page_count - len(self._pages))} warming"
        )

        # Trigger masonry calculation now that we have initial pages
        # CRITICAL: Emit pages_updated BEFORE layoutChanged so proxy invalidates first
        # Otherwise proxy.rowCount() returns 0 during masonry calculation
        self._emit_paginated_layout_refresh()
        QTimer.singleShot(
            250,
            lambda path=Path(directory_path): self._schedule_paginated_maintenance(path),
        )

        elapsed = time.time() - start_time
        print(f"================================================================================")
        print(f"BUFFERED VIRTUAL PAGINATION: {self._total_count} images ready")
        print(f"Load time: {elapsed*1000:.0f}ms")
        print(f"Memory: Minimal (pages load on-demand)")
        print(
            f"Pages: {len(self._pages)}/"
            f"{(total_images + self.PAGE_SIZE - 1) // self.PAGE_SIZE} loaded initially"
        )
        print(f"Masonry: Calculated only for loaded pages (buffered range)")
        print(f"================================================================================")

    def _read_jpeg_header_dimensions(self, file_path):
        """
        Read JPEG dimensions directly from file header.
        This works on some corrupted JPEG files where PIL fails.
        Returns (width, height) or None if header is too corrupted.
        """
        try:
            with open(file_path, 'rb') as f:
                # Check JPEG signature
                if f.read(2) != b'\xff\xd8':
                    return None

                # Scan for SOF (Start of Frame) marker
                while True:
                    marker = f.read(2)
                    if not marker:
                        return None
                    if marker[0] != 0xff:
                        return None

                    # SOF markers: 0xC0-0xCF (except 0xC4, 0xC8, 0xCC)
                    marker_type = marker[1]
                    if 0xC0 <= marker_type <= 0xCF and marker_type not in (0xC4, 0xC8, 0xCC):
                        # Found SOF - read dimensions
                        length = int.from_bytes(f.read(2), 'big')
                        f.read(1)  # precision
                        height = int.from_bytes(f.read(2), 'big')
                        width = int.from_bytes(f.read(2), 'big')
                        return (width, height)

                    # Skip to next marker
                    length = int.from_bytes(f.read(2), 'big')
                    if length < 2:
                        return None
                    f.seek(length - 2, 1)  # Relative seek
        except Exception:
            return None

    def _restart_enrichment(self):
        """Restart background enrichment after sorting/filtering (with new indices)."""
        # Pagination mode now uses enrichment too for uncached files

        # Cancel any pending final recalc timer from previous enrichment
        if self._final_recalc_timer is not None:
            self._final_recalc_timer.stop()
            self._final_recalc_timer.deleteLater()
            self._final_recalc_timer = None
            import time
            timestamp = time.strftime("%H:%M:%S")
            print(f"[ENRICH {timestamp}] Cancelled pending final recalc timer (sort restarted enrichment)")

        # Clear cancellation flag and completion flag
        self._enrichment_cancelled.clear()
        self._enrichment_completed_flag = False

        # Count how many images still need enrichment
        needs_enrichment = sum(1 for img in self.images if img.dimensions == (512, 512))

        if needs_enrichment == 0:
            return  # Nothing to enrich

        import time

        # Reset incremental recalc counter
        self._enrichment_recalc_counter = 0
        self._last_recalc_time = time.time()

        timestamp = time.strftime("%H:%M:%S")
        print(f"[ENRICH {timestamp}] Restarting background enrichment for {needs_enrichment} images after sort")

        # Start/restart timer if not already running
        if not self._enrichment_timer:
            self._enrichment_timer = QTimer()
            self._enrichment_timer.timeout.connect(self._process_enrichment_queue)
        if not self._enrichment_timer.isActive():
            self._enrichment_timer.start(100)

        # Submit background enrichment task using paginated-aware worker
        self._start_paginated_enrichment()

    @property
    def is_paginated(self) -> bool:
        """Check if model is in paginated mode."""
        return getattr(self, '_paginated_mode', False)

    def get_all_tags_stats(self) -> list[dict]:
        """Get all tags with counts from DB (paginated mode)."""
        if self._db:
             return self._db.get_all_tags()
        return []

    def get_filtered_tags_stats(self) -> list[dict]:
        """Get full-folder tag counts for the current paginated filter."""
        if self._db:
            return self._db.get_filtered_tags(
                filter_sql=self._filter_sql,
                bindings=self._filter_bindings,
            )
        return []

    def add_to_undo_stack(self, action_name: str,
                          should_ask_for_confirmation: bool):
        """Add the current state of the image tags to the undo stack."""
        if self._paginated_mode:
            self.undo_stack.append(HistoryItem(
                action_name,
                [],
                should_ask_for_confirmation,
                paginated_snapshot=self._capture_paginated_tag_snapshot(),
            ))
            self.redo_stack.clear()
            self.update_undo_and_redo_actions_requested.emit()
            return

        tags = [{'tags': image.tags.copy(),
                 'rating': image.rating,
                 'love': bool(getattr(image, 'love', False)),
                 'bomb': bool(getattr(image, 'bomb', False)),
                 'reaction_updated_at': getattr(image, 'reaction_updated_at', None),
                 'review_rank': int(getattr(image, 'review_rank', 0) or 0),
                 'review_flags': int(getattr(image, 'review_flags', 0) or 0),
                 'review_updated_at': getattr(image, 'review_updated_at', None),
                 'crop': QRect(image.crop) if image.crop is not None else None,
                 'markings': image.markings.copy(),
                 'loop_start_frame': image.loop_start_frame,
                 'loop_end_frame': image.loop_end_frame} for image in self.images]
        self.undo_stack.append(HistoryItem(action_name, tags,
                                           should_ask_for_confirmation))
        self.redo_stack.clear()
        self.update_undo_and_redo_actions_requested.emit()

    def begin_streaming_paginated_tag_history(
        self,
        action_name: str,
        should_ask_for_confirmation: bool,
    ):
        """Start an incremental tag undo snapshot for a paginated model job."""
        self._streaming_paginated_tag_history = {
            'action_name': str(action_name),
            'should_ask_for_confirmation': bool(should_ask_for_confirmation),
            'snapshot': {},
        }

    def record_streaming_paginated_tag_history(self, image_reference):
        """Record one image's pre-change tags at most once during a model job."""
        history = self._streaming_paginated_tag_history
        if not self._paginated_mode or history is None or not self._directory_path:
            return
        image = self.resolve_image_reference(image_reference)
        if image is None:
            return
        try:
            rel_path = str(image.path.relative_to(self._directory_path))
        except ValueError:
            rel_path = image.path.name
        snapshot = history['snapshot']
        if rel_path in snapshot:
            return
        try:
            snapshot[rel_path] = self._read_sidecar_tags(
                image.path,
                preserve_empty=True,
            )
        except OSError:
            snapshot[rel_path] = list(image.tags)

    def commit_streaming_paginated_tag_history(self):
        """Commit the incrementally captured tag history after a model job."""
        history = self._streaming_paginated_tag_history
        self._streaming_paginated_tag_history = None
        if not history or not history['snapshot']:
            return
        self.undo_stack.append(HistoryItem(
            history['action_name'],
            [],
            history['should_ask_for_confirmation'],
            paginated_snapshot=dict(history['snapshot']),
        ))
        self.redo_stack.clear()
        self.update_undo_and_redo_actions_requested.emit()

    def begin_streaming_paginated_review_history(
        self,
        action_name: str,
        should_ask_for_confirmation: bool,
    ):
        """Start a path-backed review-state undo snapshot."""
        self._streaming_paginated_review_history = {
            'action_name': str(action_name),
            'should_ask_for_confirmation': bool(should_ask_for_confirmation),
            'snapshot': {},
        }

    def record_streaming_paginated_review_history(self, image: Image):
        history = self._streaming_paginated_review_history
        if history is None or not self._paginated_mode or not self._directory_path:
            return
        try:
            rel_path = str(image.path.relative_to(self._directory_path))
        except (AttributeError, ValueError):
            return
        history['snapshot'].setdefault(rel_path, {
            'rating': float(getattr(image, 'rating', 0.0) or 0.0),
            'love': bool(getattr(image, 'love', False)),
            'bomb': bool(getattr(image, 'bomb', False)),
            'reaction_updated_at': getattr(image, 'reaction_updated_at', None),
            'review_rank': int(getattr(image, 'review_rank', 0) or 0),
            'review_flags': int(getattr(image, 'review_flags', 0) or 0),
            'review_updated_at': getattr(image, 'review_updated_at', None),
            'review_stickers': [vars(sticker) for sticker in image.review_stickers],
            'sticker_owned_flags': int(image.sticker_owned_flags or 0),
        })

    def commit_streaming_paginated_review_history(self):
        history = self._streaming_paginated_review_history
        self._streaming_paginated_review_history = None
        if not history or not history['snapshot']:
            return
        self.add_paginated_review_snapshot_to_undo_stack(
            history['action_name'],
            history['snapshot'],
            should_ask_for_confirmation=history['should_ask_for_confirmation'],
        )

    def add_paginated_review_snapshot_to_undo_stack(
        self,
        action_name: str,
        snapshot: dict[str, dict[str, Any]],
        *,
        should_ask_for_confirmation: bool,
    ):
        """Add a path-backed review snapshot without loading thumbnail pages."""
        if not snapshot:
            return
        self.undo_stack.append(HistoryItem(
            str(action_name),
            [],
            bool(should_ask_for_confirmation),
            paginated_review_snapshot=dict(snapshot),
        ))
        self.redo_stack.clear()
        self.update_undo_and_redo_actions_requested.emit()

    def _capture_history_image_state(self, image: Image) -> dict[str, Any]:
        return {
            'tags': image.tags.copy(),
            'rating': image.rating,
            'love': bool(getattr(image, 'love', False)),
            'bomb': bool(getattr(image, 'bomb', False)),
            'reaction_updated_at': getattr(image, 'reaction_updated_at', None),
            'review_rank': int(getattr(image, 'review_rank', 0) or 0),
            'review_flags': int(getattr(image, 'review_flags', 0) or 0),
            'review_updated_at': getattr(image, 'review_updated_at', None),
            'crop': QRect(image.crop) if image.crop is not None else None,
            'review_stickers': image.review_stickers,
            'sticker_owned_flags': image.sticker_owned_flags,
            'target_dimension': QSize(image.target_dimension)
            if image.target_dimension is not None else None,
            'markings': image.markings.copy(),
            'loop_start_frame': image.loop_start_frame,
            'loop_end_frame': image.loop_end_frame,
            'ideogram_caption': self._capture_ideogram_history_state(image),
        }

    @staticmethod
    def _legacy_path_is_ideogram_caption(path: Path) -> bool:
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return False
        return is_ideogram_caption_dict(payload)

    @classmethod
    def _capture_ideogram_history_state(cls, image: Image) -> dict[str, Any]:
        preferred_path = ideogram_caption_path(image.path)
        legacy_path = legacy_ideogram_caption_path(image.path)
        sidecar_path = (
            preferred_path
            if preferred_path.exists()
            else legacy_path
            if legacy_path.exists() and cls._legacy_path_is_ideogram_caption(legacy_path)
            else preferred_path
        )
        try:
            if sidecar_path.exists():
                return {
                    'exists': True,
                    'path': str(sidecar_path),
                    'text': sidecar_path.read_text(encoding='utf-8'),
                }
        except OSError:
            pass
        return {
            'exists': False,
            'path': str(preferred_path),
            'text': '',
        }

    def _history_image_key(self, image: Image) -> str:
        try:
            return str(getattr(image, 'path', '') or '')
        except Exception:
            return ''

    def add_image_to_undo_stack(
        self,
        image: Image | None,
        action_name: str,
        should_ask_for_confirmation: bool,
        *,
        data_change_roles: tuple[int, ...] | None = None,
    ):
        """Add a lightweight undo snapshot for a single image."""
        if image is None:
            self.add_to_undo_stack(action_name, should_ask_for_confirmation)
            return

        self.undo_stack.append(HistoryItem(
            action_name,
            [],
            should_ask_for_confirmation,
            image_snapshots=[{
                'image': image,
                'path': self._history_image_key(image),
                'state': self._capture_history_image_state(image),
            }],
            data_change_roles=data_change_roles,
        ))
        self.redo_stack.clear()
        self.update_undo_and_redo_actions_requested.emit()

    def add_images_to_undo_stack(
        self,
        images: list[Image],
        action_name: str,
        should_ask_for_confirmation: bool,
        *,
        data_change_roles: tuple[int, ...] | None = None,
    ):
        """Add a lightweight undo snapshot for one or more images."""
        valid_images = [image for image in images if image is not None]
        if not valid_images:
            self.add_to_undo_stack(action_name, should_ask_for_confirmation)
            return

        self.undo_stack.append(HistoryItem(
            action_name,
            [],
            should_ask_for_confirmation,
            image_snapshots=[{
                'image': image,
                'path': self._history_image_key(image),
                'state': self._capture_history_image_state(image),
            } for image in valid_images],
            data_change_roles=data_change_roles,
        ))
        self.redo_stack.clear()
        self.update_undo_and_redo_actions_requested.emit()

    def _capture_ideogram_sidecar_snapshot(self, media_path: Path) -> dict[str, Any]:
        preferred_path = ideogram_caption_path(media_path)
        legacy_path = legacy_ideogram_caption_path(media_path)
        sidecar_path = (
            preferred_path
            if preferred_path.exists()
            else legacy_path
            if legacy_path.exists() and self._legacy_path_is_ideogram_caption(legacy_path)
            else preferred_path
        )
        try:
            if sidecar_path.exists():
                return {
                    'media_path': str(media_path),
                    'path': str(sidecar_path),
                    'exists': True,
                    'text': sidecar_path.read_text(encoding='utf-8'),
                }
        except OSError:
            pass
        return {
            'media_path': str(media_path),
            'path': str(preferred_path),
            'exists': False,
            'text': '',
        }

    def add_ideogram_sidecar_to_undo_stack(
        self,
        media_path: Path,
        action_name: str,
        should_ask_for_confirmation: bool,
    ):
        self.undo_stack.append(HistoryItem(
            action_name,
            [],
            should_ask_for_confirmation,
            ideogram_sidecar_snapshots=[
                self._capture_ideogram_sidecar_snapshot(Path(media_path))
            ],
        ))
        self.redo_stack.clear()
        self.update_undo_and_redo_actions_requested.emit()

    def _resolve_history_snapshot_image(self, snapshot: dict[str, Any]) -> tuple[Image | None, int | None]:
        target_image = snapshot.get('image')
        target_path = str(snapshot.get('path') or '')

        if target_image is not None:
            try:
                image_path = str(getattr(target_image, 'path', '') or '')
                if not target_path or image_path == target_path:
                    try:
                        index = self.images.index(target_image)
                    except ValueError:
                        index = -1
                    if index >= 0:
                        return target_image, index

                    # A proxy/paginated viewer can own a valid loaded Image
                    # instance that is not identity-present in self.images.
                    # The snapshot is still authoritative and must not be
                    # silently discarded when undo consumes the history item.
                    try:
                        loaded_row = self.get_loaded_row_for_path(target_image.path)
                    except (AttributeError, TypeError, ValueError):
                        loaded_row = -1
                    if loaded_row >= 0:
                        loaded_index = self.index(loaded_row, 0)
                        loaded_image = loaded_index.data(Qt.ItemDataRole.UserRole)
                        if loaded_image is not None:
                            return loaded_image, loaded_row
                    return target_image, None
            except ValueError:
                pass
            except Exception:
                pass

        if target_path:
            for image_index, image in enumerate(self.images):
                try:
                    if str(getattr(image, 'path', '') or '') == target_path:
                        return image, image_index
                except Exception:
                    continue

        return None, None

    def _restore_history_image_state(self, image: Image, state: dict[str, Any]):
        image.tags = state['tags']
        image.rating = state['rating']
        image.love = bool(state.get('love', False))
        image.bomb = bool(state.get('bomb', False))
        image.reaction_updated_at = state.get('reaction_updated_at')
        image.review_rank = int(state.get('review_rank', 0) or 0)
        image.review_flags = int(state.get('review_flags', 0) or 0)
        image.review_updated_at = state.get('review_updated_at')
        if ('review_stickers' in state and
                (image.review_stickers != state['review_stickers'] or
                 image.sticker_owned_flags != state['sticker_owned_flags'])):
            image.stickers_dirty = True
            image.review_stickers = state['review_stickers']
            image.sticker_owned_flags = state['sticker_owned_flags']
        image.crop = state['crop']
        image.target_dimension = state.get('target_dimension')
        image.markings = state['markings']
        image.loop_start_frame = state.get('loop_start_frame')
        image.loop_end_frame = state.get('loop_end_frame')
        self._restore_ideogram_history_state(image, state.get('ideogram_caption'))

    def _restore_ideogram_history_state(
        self,
        image: Image,
        ideogram_state: dict[str, Any] | None,
    ):
        if not ideogram_state:
            return
        preferred_path = ideogram_caption_path(image.path)
        legacy_path = legacy_ideogram_caption_path(image.path)
        paths_to_clear = [preferred_path]
        if legacy_path.exists() and self._legacy_path_is_ideogram_caption(legacy_path):
            paths_to_clear.append(legacy_path)
        for path in paths_to_clear:
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass
        if bool(ideogram_state.get('exists', False)):
            target_path = Path(str(ideogram_state.get('path') or preferred_path))
            try:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_text(
                    str(ideogram_state.get('text') or ''),
                    encoding='utf-8',
                )
            except OSError as exc:
                print(f"Failed to restore Ideogram caption sidecar: {exc}")
        self.refresh_ideogram_caption_index_for_image(image)

    def _image_index_for_media_path(self, media_path: Path) -> tuple[Image | None, int | None]:
        target_path = str(media_path)
        for image_index, image in enumerate(self.images):
            try:
                if str(getattr(image, 'path', '') or '') == target_path:
                    return image, image_index
            except Exception:
                continue
        return None, None

    def _restore_ideogram_sidecar_snapshot(self, snapshot: dict[str, Any]) -> int | None:
        media_path_text = str(snapshot.get('media_path') or '')
        if not media_path_text:
            return None
        media_path = Path(media_path_text)
        preferred_path = ideogram_caption_path(media_path)
        legacy_path = legacy_ideogram_caption_path(media_path)
        paths_to_clear = [preferred_path]
        snapshot_path = Path(str(snapshot.get('path') or preferred_path))
        if snapshot_path == legacy_path:
            paths_to_clear.append(legacy_path)
        elif legacy_path.exists() and self._legacy_path_is_ideogram_caption(legacy_path):
            paths_to_clear.append(legacy_path)
        for path in paths_to_clear:
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass
        if bool(snapshot.get('exists', False)):
            try:
                snapshot_path.parent.mkdir(parents=True, exist_ok=True)
                snapshot_path.write_text(str(snapshot.get('text') or ''), encoding='utf-8')
            except OSError as exc:
                print(f"Failed to restore Ideogram sidecar snapshot: {exc}")
        image, image_index = self._image_index_for_media_path(media_path)
        if image is not None:
            self.refresh_ideogram_caption_index_for_image(image)
        return image_index

    def _capture_paginated_tag_snapshot(
        self,
        relative_paths=None,
    ) -> dict[str, list[str]]:
        """Capture current tag state for selected paths in paginated mode."""
        snapshot: dict[str, list[str]] = {}
        if not self._db or not self._directory_path:
            return snapshot

        paths_to_capture = (
            relative_paths
            if relative_paths is not None
            else self._db.get_all_paths()
        )
        for rel_path in paths_to_capture:
            path = self._directory_path / rel_path
            try:
                snapshot[str(rel_path)] = self._read_sidecar_tags(
                    path, preserve_empty=True)
            except OSError as e:
                print(f"Error reading tags for snapshot {rel_path}: {e}")
                continue

        return snapshot

    def _restore_paginated_tag_snapshot(self, snapshot: dict[str, list[str]]):
        """Restore paginated tag history from a path->tags snapshot."""
        if not self._db or not self._directory_path:
            return

        for rel_path, tags in snapshot.items():
            path = self._directory_path / rel_path
            txt_path = path.with_suffix('.txt')
            try:
                txt_path.write_text(self.tag_separator.join(tags), encoding='utf-8')
                image_id = self._db.get_image_id(rel_path)
                if image_id:
                    normalized_tags = self._normalize_tags(tags)
                    if normalized_tags:
                        self._db.set_tags_for_image(image_id, normalized_tags)
                    else:
                        self._db.set_tags_for_image(image_id, [])
                        self._db.add_tag_to_image(image_id, '__no_tags__')

                    txt_sidecar_mtime = None
                    try:
                        txt_sidecar_mtime = float(txt_path.stat().st_mtime)
                    except OSError:
                        pass
                    self._db.set_txt_sidecar_mtime(image_id, txt_sidecar_mtime)
            except OSError as e:
                print(f"Error restoring tags for {rel_path}: {e}")

        self._reload_loaded_pages_after_paginated_tag_change()

    def _capture_paginated_review_snapshot(self, relative_paths) -> dict[str, dict[str, Any]]:
        if not self._directory_path:
            return {}
        db = self._db
        close_db = db is None
        if db is None:
            db = ImageIndexDB(self._directory_path)
        paths = [str(path) for path in relative_paths if str(path)]
        try:
            snapshot = db.get_review_states_for_paths(paths)
        finally:
            if close_db:
                try:
                    db.close()
                except Exception:
                    pass
        for rel_path in paths:
            has_db_state = rel_path in snapshot
            state = snapshot.setdefault(rel_path, {
                'rating': 0.0,
                'love': False,
                'bomb': False,
                'reaction_updated_at': None,
                'review_rank': 0,
                'review_flags': 0,
                'review_updated_at': None,
            })
            read_path = preferred_taggui_sidecar_read_path(
                self._directory_path / rel_path
            )
            meta = None
            if read_path is not None:
                try:
                    with read_path.open(encoding='UTF-8') as source:
                        loaded = json.load(source)
                    if is_taggui_metadata_dict(loaded):
                        meta = loaded
                except (OSError, UnicodeError, json.JSONDecodeError):
                    pass
            sticker_rows = meta.get('review_stickers') if isinstance(meta, dict) else None
            state['review_stickers'] = sticker_rows if isinstance(sticker_rows, list) else []
            owned_flags = meta.get('sticker_owned_flags', 0) if isinstance(meta, dict) else 0
            state['sticker_owned_flags'] = int(owned_flags) if type(owned_flags) is int else 0
            if isinstance(meta, dict) and not has_db_state:
                sidecar_reactions = extract_sidecar_reaction_state(meta) or {}
                sidecar_review = extract_sidecar_review_state(meta) or {}
                state.update({
                    'rating': float(sidecar_reactions.get('rating', 0.0) or 0.0),
                    'love': bool(sidecar_reactions.get('love', False)),
                    'bomb': bool(sidecar_reactions.get('bomb', False)),
                    'reaction_updated_at': sidecar_reactions.get('reaction_updated_at'),
                    'review_rank': int(sidecar_review.get('review_rank', 0) or 0),
                    'review_flags': int(sidecar_review.get('review_flags', 0) or 0),
                    'review_updated_at': sidecar_review.get('review_updated_at'),
                })
        return snapshot

    def _restore_paginated_review_snapshot(self, snapshot: dict[str, dict[str, Any]]):
        """Restore review state without materializing every selected thumbnail."""
        if not self._directory_path:
            return
        db = self._db
        close_db = db is None
        if db is None:
            db = ImageIndexDB(self._directory_path)
        try:
            for rel_path, state in snapshot.items():
                media_path = self._directory_path / rel_path
                rank, flags = normalize_review_state(
                    state.get('review_rank', 0),
                    state.get('review_flags', 0),
                )
                updated_at = state.get('review_updated_at')
                image_id = db.get_image_id(rel_path)
                if image_id:
                    db.set_rating(
                        image_id,
                        float(state.get('rating', 0.0) or 0.0),
                        reaction_updated_at=state.get('reaction_updated_at'),
                        timestamp_if_missing=False,
                    )
                    db.set_reactions(
                        image_id,
                        bool(state.get('love', False)),
                        bool(state.get('bomb', False)),
                        reaction_updated_at=state.get('reaction_updated_at'),
                        timestamp_if_missing=False,
                    )
                    db.set_review_state(image_id, rank, flags, updated_at)
                read_path = preferred_taggui_sidecar_read_path(media_path)
                meta = {'version': 1}
                if read_path is not None:
                    try:
                        with read_path.open(encoding='UTF-8') as source:
                            loaded = json.load(source)
                        if is_taggui_metadata_dict(loaded):
                            meta = loaded
                    except (OSError, UnicodeError, json.JSONDecodeError):
                        pass
                meta['review_rank'] = int(rank)
                meta['review_flags'] = serialize_review_flags(flags)
                meta['rating'] = float(state.get('rating', 0.0) or 0.0)
                meta['love'] = bool(state.get('love', False))
                meta['bomb'] = bool(state.get('bomb', False))
                reaction_updated_at = state.get('reaction_updated_at')
                if isinstance(reaction_updated_at, (int, float)):
                    meta['reaction_updated_at'] = float(reaction_updated_at)
                else:
                    meta.pop('reaction_updated_at', None)
                if isinstance(updated_at, (int, float)):
                    meta['review_updated_at'] = float(updated_at)
                else:
                    meta.pop('review_updated_at', None)
                if 'review_stickers' in state:
                    sticker_rows = state.get('review_stickers')
                    if isinstance(sticker_rows, list) and sticker_rows:
                        meta['review_stickers'] = sticker_rows
                        owned_flags = state.get('sticker_owned_flags', 0)
                        meta['sticker_owned_flags'] = (
                            int(owned_flags) if type(owned_flags) is int else 0
                        )
                    else:
                        meta.pop('review_stickers', None)
                        meta.pop('sticker_owned_flags', None)
                try:
                    target = taggui_sidecar_path(media_path)
                    with target.open('w', encoding='UTF-8') as destination:
                        json.dump(meta, destination)
                except OSError as exc:
                    print(f'Error restoring review state for {rel_path}: {exc}')
        finally:
            if close_db:
                try:
                    db.close()
                except Exception:
                    pass

        if self._paginated_mode:
            if not self.request_review_time_refresh():
                self._reload_loaded_pages_after_paginated_tag_change()
            self.image_history_restored.emit([
                str(self._directory_path / rel_path)
                for rel_path in snapshot
            ])
            return

        changed_indices = []
        restored_paths = []
        for index, image in enumerate(self.images):
            try:
                rel_path = str(image.path.relative_to(self._directory_path))
            except (AttributeError, ValueError):
                continue
            state = snapshot.get(rel_path)
            if state is None:
                continue
            image.review_rank, image.review_flags = normalize_review_state(
                state.get('review_rank', 0),
                state.get('review_flags', 0),
            )
            image.review_updated_at = state.get('review_updated_at')
            image.review_stickers = ReviewSticker.parse_many(
                state.get('review_stickers')
            )
            owned_flags = state.get('sticker_owned_flags', 0)
            image.sticker_owned_flags = int(owned_flags) if type(owned_flags) is int else 0
            image.stickers_dirty = False
            changed_indices.append(index)
            restored_paths.append(str(image.path))
        if changed_indices:
            self.dataChanged.emit(
                self.index(min(changed_indices)),
                self.index(max(changed_indices)),
            )
        if restored_paths:
            self.image_history_restored.emit(restored_paths)
            self.request_review_time_refresh()

    def _normalize_tags(self, tags: list[str]) -> list[str]:
        """Trim tag whitespace and drop empty entries."""
        return [tag.strip() for tag in tags if tag.strip()]

    def _read_sidecar_tags(self, image_path: Path,
                           preserve_empty: bool = False) -> list[str]:
        """Read sidecar tags from disk, optionally preserving empty entries."""
        txt_path = image_path.with_suffix('.txt')
        if not txt_path.exists():
            return []

        caption = txt_path.read_text(encoding='utf-8', errors='replace')
        if not caption:
            return []

        tags = caption.split(self.tag_separator)
        if preserve_empty:
            return tags
        return self._normalize_tags(tags)

    def write_image_tags_to_disk(self, image: Image):
        try:
            image.path.with_suffix('.txt').write_text(
                self.tag_separator.join(image.tags), encoding='utf-8',
                errors='replace')

            # Also update database if in paginated mode
            if self._paginated_mode:
                self._save_tags_to_db(image)

        except OSError:
            error_message_box = QMessageBox()
            error_message_box.setWindowTitle('Error')
            error_message_box.setIcon(QMessageBox.Icon.Critical)
            error_message_box.setText(f'Failed to save tags for {image.path}.')
            error_message_box.exec()

    def _save_tags_to_db(self, image: Image):
        """Save tags to database (for paginated mode)."""
        if not self._paginated_mode or not self._db:
            return

        # Get image ID using relative path (DB stores relative paths)
        try:
            rel_path = str(image.path.relative_to(self._directory_path))
        except ValueError:
            rel_path = image.path.name

        width = image.dimensions[0] if image.dimensions and image.dimensions[0] else 512
        height = image.dimensions[1] if image.dimensions and image.dimensions[1] else 512

        image_id = self._db.get_image_id(rel_path)
        if not image_id:
             # Attempt to self-heal by inserting/updating image info
             try:
                 print(f"[DB FIX] Inserting missing image to DB: {rel_path}")
                 stat = image.path.stat()
                 is_video = image.path.suffix.lower() in ('.mp4', '.avi', '.mov', '.mkv', '.webm')
                 self._db.save_info(
                     file_name=rel_path,
                     width=width,
                     height=height,
                     is_video=is_video,
                     mtime=stat.st_mtime,
                     rating=image.rating,
                     reaction_updated_at=getattr(image, 'reaction_updated_at', None),
                     review_rank=int(getattr(image, 'review_rank', 0) or 0),
                     review_flags=int(getattr(image, 'review_flags', 0) or 0),
                     review_updated_at=getattr(image, 'review_updated_at', None),
                 )
                 # Retry get ID
                 image_id = self._db.get_image_id(rel_path)
             except Exception as e:
                 print(f"[DB ERROR] Failed to self-heal image {rel_path}: {e}")

        if image_id:
            txt_path = image.path.with_suffix('.txt')
            txt_sidecar_mtime = None
            try:
                if txt_path.exists():
                    txt_sidecar_mtime = float(txt_path.stat().st_mtime)
            except OSError:
                txt_sidecar_mtime = None
            if image.tags:
                 self._db.set_tags_for_image(image_id, image.tags)
            else:
                 # Ensure we don't trigger re-enrichment by having at least one tag
                 self._db.set_tags_for_image(image_id, [])
                 self._db.add_tag_to_image(image_id, '__no_tags__')
            self._db.set_txt_sidecar_mtime(image_id, txt_sidecar_mtime)
            # Keep DB rating in sync with sidecar/in-memory rating.
            self._db.set_rating(
                image_id,
                float(getattr(image, 'rating', 0.0) or 0.0),
                reaction_updated_at=getattr(image, 'reaction_updated_at', None),
                timestamp_if_missing=False,
            )

    def _save_markings_to_db(self, image: Image):
        """Persist searchable markings to database in paginated mode."""
        if not self._paginated_mode or not self._db:
            return
        if not image or not getattr(image, 'path', None):
            return

        try:
            rel_path = str(image.path.relative_to(self._directory_path))
        except ValueError:
            rel_path = image.path.name

        width = image.dimensions[0] if image.dimensions and image.dimensions[0] else 512
        height = image.dimensions[1] if image.dimensions and image.dimensions[1] else 512

        image_id = self._db.get_image_id(rel_path)
        if not image_id:
            try:
                stat = image.path.stat()
                is_video = image.path.suffix.lower() in ('.mp4', '.avi', '.mov', '.mkv', '.webm')
                self._db.save_info(
                    file_name=rel_path,
                    width=width,
                    height=height,
                    is_video=is_video,
                    mtime=stat.st_mtime,
                    rating=float(getattr(image, 'rating', 0.0) or 0.0),
                    reaction_updated_at=getattr(image, 'reaction_updated_at', None),
                    review_rank=int(getattr(image, 'review_rank', 0) or 0),
                    review_flags=int(getattr(image, 'review_flags', 0) or 0),
                    review_updated_at=getattr(image, 'review_updated_at', None),
                )
                image_id = self._db.get_image_id(rel_path)
            except Exception:
                image_id = None

        if image_id:
            markings = [{
                'label': str(marking.label or ''),
                'type': marking.type.name.lower(),
                'confidence': float(getattr(marking, 'confidence', 1.0) or 1.0),
                'rect': marking.rect.getRect(),
            } for marking in image.markings if marking.type != ImageMarking.CROP]
            self._db.set_markings_for_image(image_id, markings)

    def _save_rating_to_db(self, image: Image):
        """Persist rating to DB for paginated mode."""
        if not self._paginated_mode or not self._db:
            return
        if not image or not getattr(image, "path", None):
            return

        try:
            rel_path = str(image.path.relative_to(self._directory_path))
        except ValueError:
            rel_path = image.path.name

        width = image.dimensions[0] if image.dimensions and image.dimensions[0] else 512
        height = image.dimensions[1] if image.dimensions and image.dimensions[1] else 512

        image_id = self._db.get_image_id(rel_path)
        if not image_id:
            # Self-heal missing DB row before rating write.
            try:
                stat = image.path.stat()
                is_video = image.path.suffix.lower() in ('.mp4', '.avi', '.mov', '.mkv', '.webm')
                self._db.save_info(
                    file_name=rel_path,
                    width=width,
                    height=height,
                    is_video=is_video,
                    mtime=stat.st_mtime,
                    rating=float(getattr(image, 'rating', 0.0) or 0.0),
                    reaction_updated_at=getattr(image, 'reaction_updated_at', None),
                    review_rank=int(getattr(image, 'review_rank', 0) or 0),
                    review_flags=int(getattr(image, 'review_flags', 0) or 0),
                    review_updated_at=getattr(image, 'review_updated_at', None),
                )
                image_id = self._db.get_image_id(rel_path)
            except Exception:
                image_id = None

        if image_id:
            self._db.set_rating(
                image_id,
                float(getattr(image, 'rating', 0.0) or 0.0),
                reaction_updated_at=getattr(image, 'reaction_updated_at', None),
                timestamp_if_missing=False,
            )

    def save_reactions_to_db(self, image: Image):
        """Persist love/bomb flags for one image to the DB cache."""
        if not self._db or not image or not getattr(image, "path", None):
            return
        if not self._directory_path:
            return

        try:
            rel_path = str(image.path.relative_to(self._directory_path))
        except ValueError:
            rel_path = image.path.name

        image_id = self._db.get_image_id(rel_path)
        if not image_id:
            try:
                stat = image.path.stat()
                width = image.dimensions[0] if image.dimensions and image.dimensions[0] else 512
                height = image.dimensions[1] if image.dimensions and image.dimensions[1] else 512
                is_video = image.path.suffix.lower() in ('.mp4', '.avi', '.mov', '.mkv', '.webm')
                self._db.save_info(
                    file_name=rel_path,
                    width=width,
                    height=height,
                    is_video=is_video,
                    mtime=stat.st_mtime,
                    rating=float(getattr(image, 'rating', 0.0) or 0.0),
                    reaction_updated_at=getattr(image, 'reaction_updated_at', None),
                    review_rank=int(getattr(image, 'review_rank', 0) or 0),
                    review_flags=int(getattr(image, 'review_flags', 0) or 0),
                    review_updated_at=getattr(image, 'review_updated_at', None),
                )
                image_id = self._db.get_image_id(rel_path)
            except Exception:
                image_id = None

        if image_id:
            self._db.set_reactions(
                image_id,
                bool(getattr(image, 'love', False)),
                bool(getattr(image, 'bomb', False)),
                reaction_updated_at=getattr(image, 'reaction_updated_at', None),
                timestamp_if_missing=False,
            )

    def persist_reaction_state(self, image: Image):
        """Persist reaction state to both DB and JSON sidecar."""
        if image is None:
            return
        self.save_reactions_to_db(image)
        self.write_meta_to_disk(image, refresh_review_time=True)

    def save_review_state_to_db(self, image: Image):
        """Persist structured review marks for one image to the DB cache."""
        if not self._db or not image or not getattr(image, "path", None):
            return
        if not self._directory_path:
            return

        try:
            rel_path = str(image.path.relative_to(self._directory_path))
        except ValueError:
            rel_path = image.path.name

        image_id = self._db.get_image_id(rel_path)
        if not image_id:
            try:
                stat = image.path.stat()
                width = image.dimensions[0] if image.dimensions and image.dimensions[0] else 512
                height = image.dimensions[1] if image.dimensions and image.dimensions[1] else 512
                is_video = image.path.suffix.lower() in ('.mp4', '.avi', '.mov', '.mkv', '.webm')
                self._db.save_info(
                    file_name=rel_path,
                    width=width,
                    height=height,
                    is_video=is_video,
                    mtime=stat.st_mtime,
                    rating=float(getattr(image, 'rating', 0.0) or 0.0),
                    reaction_updated_at=getattr(image, 'reaction_updated_at', None),
                    review_rank=int(getattr(image, 'review_rank', 0) or 0),
                    review_flags=int(getattr(image, 'review_flags', 0) or 0),
                    review_updated_at=getattr(image, 'review_updated_at', None),
                )
                image_id = self._db.get_image_id(rel_path)
            except Exception:
                image_id = None

        if image_id:
            self._db.set_review_state(
                image_id,
                int(getattr(image, 'review_rank', 0) or 0),
                int(getattr(image, 'review_flags', 0) or 0),
                review_updated_at=getattr(image, 'review_updated_at', None),
            )

    def persist_review_state(self, image: Image):
        """Persist review state to both DB and JSON sidecar."""
        if image is None:
            return
        self.write_meta_to_disk(image)

    def write_meta_to_disk(self, image: Image, *, notify: bool = True, refresh_review_time: bool = False):
        # Keep DB rating synchronized even when only metadata changes.
        self._save_rating_to_db(image)
        self.save_review_state_to_db(image)
        image.markings = self._deduplicate_markings(image.markings)
        sidecar_path = taggui_sidecar_path(image.path)
        does_exist = sidecar_path.exists()
        # Preserve metadata owned by other workflows when updating ratings,
        # markings, or review state. In particular, caption classifications
        # are stored under caption_workspace and must survive unrelated
        # metadata writes.
        meta: dict[str, Any] = {'version': 1}
        read_path = preferred_taggui_sidecar_read_path(image.path)
        if read_path is not None:
            try:
                with read_path.open(encoding='UTF-8') as source:
                    existing_meta = json.load(source)
                if is_taggui_metadata_dict(existing_meta):
                    meta = dict(existing_meta)
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                pass
        review_rank, review_flags = normalize_review_state(
            getattr(image, 'review_rank', 0),
            getattr(image, 'review_flags', 0),
        )
        image.review_rank = int(review_rank)
        image.review_flags = int(review_flags)
        meta.update({
            'version': 1,
            'rating': float(getattr(image, 'rating', 0.0) or 0.0),
            'love': bool(getattr(image, 'love', False)),
            'bomb': bool(getattr(image, 'bomb', False)),
            'review_rank': int(review_rank),
            'review_flags': serialize_review_flags(review_flags),
        })
        if image.stickers_dirty:
            if image.review_stickers:
                meta['review_stickers'] = [vars(sticker) for sticker in image.review_stickers]
                meta['sticker_owned_flags'] = image.sticker_owned_flags
            else:
                meta.pop('review_stickers', None)
                meta.pop('sticker_owned_flags', None)
        reaction_updated_at = getattr(image, 'reaction_updated_at', None)
        if isinstance(reaction_updated_at, (int, float)):
            meta['reaction_updated_at'] = float(reaction_updated_at)
        review_updated_at = getattr(image, 'review_updated_at', None)
        if isinstance(review_updated_at, (int, float)):
            meta['review_updated_at'] = float(review_updated_at)
        if image.crop is not None:
            meta['crop'] = image.crop.getRect()
        else:
            # The resident crop is authoritative, including explicit deletion.
            meta.pop('crop', None)
        meta['markings'] = [{'label': marking.label,
                             'type': marking.type.name,
                             'confidence': marking.confidence,
                             'rect': marking.rect.getRect()} for marking in image.markings]
        meta['loop_start_frame'] = image.loop_start_frame
        meta['loop_end_frame'] = image.loop_end_frame
        viewer_loop_markers = self._serialize_viewer_loop_markers(image)
        if viewer_loop_markers:
            meta['viewer_loop_markers'] = viewer_loop_markers
            floating_last = viewer_loop_markers.get('floating_last')
            if isinstance(floating_last, dict):
                meta['floating_last_loop_start_frame'] = floating_last.get('loop_start_frame')
                meta['floating_last_loop_end_frame'] = floating_last.get('loop_end_frame')
        if does_exist or len(meta.keys()) > 1:
            try:
                with sidecar_path.open('w', encoding='UTF-8') as meta_file:
                    json.dump(meta, meta_file)
                image.stickers_dirty = False
                with self._sidecar_meta_cache_lock:
                    self._sidecar_meta_cache.pop(str(sidecar_path), None)
            except OSError:
                error_message_box = QMessageBox()
                error_message_box.setWindowTitle('Error')
                error_message_box.setIcon(QMessageBox.Icon.Critical)
                error_message_box.setText(f'Failed to save JSON for {image.path}.')
                error_message_box.exec()
        if self._db and hasattr(self._db, 'invalidate_filter_crop_cache'):
            self._db.invalidate_filter_crop_cache(image.path)
        self._save_markings_to_db(image)
        if notify:
            self._notify_image_metadata_changed(image)
        if refresh_review_time:
            self.request_review_time_refresh()

    @staticmethod
    def _deduplicate_markings(markings: list[Marking]) -> list[Marking]:
        deduplicated = []
        seen = set()
        for marking in markings:
            if marking.type in {ImageMarking.CROP, ImageMarking.NONE}:
                continue
            rect = marking.rect.normalized()
            confidence = float(getattr(marking, 'confidence', 1.0) or 1.0)
            key = (
                str(marking.label or ''),
                marking.type,
                round(confidence, 6),
                rect.getRect(),
            )
            if key in seen:
                continue
            seen.add(key)
            deduplicated.append(Marking(
                label=str(marking.label or ''),
                type=marking.type,
                rect=rect,
                confidence=confidence,
            ))
        return deduplicated

    def restore_history_tags(self, is_undo: bool):
        if is_undo:
            source_stack = self.undo_stack
            destination_stack = self.redo_stack
        else:
            # Redo.
            source_stack = self.redo_stack
            destination_stack = self.undo_stack
        if not source_stack:
            return
        history_item = source_stack[-1]
        if history_item.should_ask_for_confirmation:
            undo_or_redo_string = 'Undo' if is_undo else 'Redo'
            reply = get_confirmation_dialog_reply(
                title=undo_or_redo_string,
                question=f'{undo_or_redo_string} '
                         f'"{history_item.action_name}"?')
            if reply != QMessageBox.StandardButton.Yes:
                return
        source_stack.pop()
        if self._paginated_mode and history_item.paginated_snapshot is not None:
            destination_stack.append(HistoryItem(
                history_item.action_name,
                [],
                history_item.should_ask_for_confirmation,
                paginated_snapshot=self._capture_paginated_tag_snapshot(
                    history_item.paginated_snapshot.keys()
                ),
                created_at_ns=history_item.created_at_ns,
            ))
            self._restore_paginated_tag_snapshot(history_item.paginated_snapshot)
            self.update_undo_and_redo_actions_requested.emit()
            return
        if history_item.paginated_review_snapshot is not None:
            destination_stack.append(HistoryItem(
                history_item.action_name,
                [],
                history_item.should_ask_for_confirmation,
                paginated_review_snapshot=self._capture_paginated_review_snapshot(
                    history_item.paginated_review_snapshot.keys()
                ),
                created_at_ns=history_item.created_at_ns,
            ))
            self._restore_paginated_review_snapshot(
                history_item.paginated_review_snapshot
            )
            self.update_undo_and_redo_actions_requested.emit()
            return
        if history_item.ideogram_sidecar_snapshots is not None:
            reverse_snapshots = []
            changed_image_indices = []
            restored_paths = []
            for snapshot in history_item.ideogram_sidecar_snapshots:
                media_path_text = str(snapshot.get('media_path') or '')
                if media_path_text:
                    reverse_snapshots.append(
                        self._capture_ideogram_sidecar_snapshot(Path(media_path_text))
                    )
                    restored_paths.append(media_path_text)
                image_index = self._restore_ideogram_sidecar_snapshot(snapshot)
                if isinstance(image_index, int):
                    changed_image_indices.append(image_index)
            if reverse_snapshots:
                destination_stack.append(HistoryItem(
                    history_item.action_name,
                    [],
                    history_item.should_ask_for_confirmation,
                    ideogram_sidecar_snapshots=reverse_snapshots,
                    created_at_ns=history_item.created_at_ns,
                ))
            if changed_image_indices:
                changed_image_indices = sorted(set(changed_image_indices))
                self.dataChanged.emit(
                    self.index(changed_image_indices[0]),
                    self.index(changed_image_indices[-1]),
                )
            if restored_paths:
                self.ideogram_sidecars_restored.emit(restored_paths)
            self.update_undo_and_redo_actions_requested.emit()
            return
        if history_item.image_snapshots is not None:
            reverse_snapshots: list[dict[str, Any]] = []
            changed_image_indices: list[int] = []
            restored_paths: list[str] = []
            filter_membership_changed = False
            review_time_changed = False
            proxy_model = getattr(self, 'proxy_image_list_model', None)
            filter_is_active = bool(
                getattr(proxy_model, 'filter', None)
            ) or bool(getattr(self, '_filter_sql', ''))
            for snapshot in history_item.image_snapshots:
                image, image_index = self._resolve_history_snapshot_image(snapshot)
                if image is None:
                    continue
                was_in_filtered_images = None
                if filter_is_active and proxy_model is not None:
                    try:
                        was_in_filtered_images = bool(
                            proxy_model.is_image_in_filtered_images(image)
                        )
                    except (AttributeError, RuntimeError, TypeError):
                        was_in_filtered_images = None
                reverse_snapshots.append({
                    'image': image,
                    'path': self._history_image_key(image),
                    'state': self._capture_history_image_state(image),
                })
                saved_state = snapshot['state']
                review_time_changed |= (
                    image.review_updated_at != saved_state.get('review_updated_at')
                    or image.reaction_updated_at != saved_state.get('reaction_updated_at')
                )
                self._restore_history_image_state(image, saved_state)
                self.write_image_tags_to_disk(image)
                # The final dataChanged emission below is enough for ordinary
                # metadata/view updates. Avoid scheduling a paginated filter
                # reset for geometry-only undo operations; that reset clears
                # the viewer overlays after the history rebuild has run.
                self.write_meta_to_disk(image, notify=False)
                self.save_reactions_to_db(image)
                restored_paths.append(self._history_image_key(image))
                if isinstance(image_index, int):
                    changed_image_indices.append(image_index)
                if (
                    was_in_filtered_images is not None
                    and proxy_model is not None
                ):
                    try:
                        is_in_filtered_images = bool(
                            proxy_model.is_image_in_filtered_images(image)
                        )
                    except (AttributeError, RuntimeError, TypeError):
                        is_in_filtered_images = was_in_filtered_images
                    filter_membership_changed |= (
                        was_in_filtered_images != is_in_filtered_images
                    )
            if reverse_snapshots:
                destination_stack.append(HistoryItem(
                    history_item.action_name,
                    [],
                    history_item.should_ask_for_confirmation,
                    image_snapshots=reverse_snapshots,
                    created_at_ns=history_item.created_at_ns,
                    data_change_roles=history_item.data_change_roles,
                ))
            if changed_image_indices:
                changed_image_indices = sorted(set(changed_image_indices))
                self.dataChanged.emit(
                    self.index(changed_image_indices[0]),
                    self.index(changed_image_indices[-1]),
                    list(history_item.data_change_roles)
                    if history_item.data_change_roles is not None and not filter_membership_changed else [],
                )
            if (
                filter_membership_changed
                and self._paginated_mode
                and self._db
                and self._filter_sql
            ):
                self._queue_paginated_metadata_refresh()
            if review_time_changed:
                self.request_review_time_refresh()
            if restored_paths:
                self.image_history_restored.emit(restored_paths)
            self.update_undo_and_redo_actions_requested.emit()
            return

        tags = [{'tags': image.tags.copy(),
                 'rating': image.rating,
                 'love': bool(getattr(image, 'love', False)),
                 'bomb': bool(getattr(image, 'bomb', False)),
                 'reaction_updated_at': getattr(image, 'reaction_updated_at', None),
                 'review_rank': int(getattr(image, 'review_rank', 0) or 0),
                 'review_flags': int(getattr(image, 'review_flags', 0) or 0),
                 'review_updated_at': getattr(image, 'review_updated_at', None),
                 'crop': QRect(image.crop) if image.crop is not None else None,
                 'markings': image.markings.copy(),
                 'loop_start_frame': image.loop_start_frame,
                 'loop_end_frame': image.loop_end_frame} for image in self.images]
        destination_stack.append(HistoryItem(
            history_item.action_name, tags,
            history_item.should_ask_for_confirmation,
            created_at_ns=history_item.created_at_ns))
        changed_image_indices = []
        for image_index, (image, history_image_tags) in enumerate(
                zip(self.images, history_item.tags)):
            if (image.tags == history_image_tags['tags'] and
                image.rating == history_image_tags['rating'] and
                bool(getattr(image, 'love', False)) == bool(history_image_tags.get('love', False)) and
                bool(getattr(image, 'bomb', False)) == bool(history_image_tags.get('bomb', False)) and
                getattr(image, 'reaction_updated_at', None) == history_image_tags.get('reaction_updated_at') and
                int(getattr(image, 'review_rank', 0) or 0) == int(history_image_tags.get('review_rank', 0) or 0) and
                int(getattr(image, 'review_flags', 0) or 0) == int(history_image_tags.get('review_flags', 0) or 0) and
                getattr(image, 'review_updated_at', None) == history_image_tags.get('review_updated_at') and
                image.crop == history_image_tags['crop'] and
                image.markings == history_image_tags['markings'] and
                image.loop_start_frame == history_image_tags.get('loop_start_frame') and
                image.loop_end_frame == history_image_tags.get('loop_end_frame')):
                continue
            changed_image_indices.append(image_index)
            image.tags = history_image_tags['tags']
            image.rating = history_image_tags['rating']
            image.love = bool(history_image_tags.get('love', False))
            image.bomb = bool(history_image_tags.get('bomb', False))
            image.reaction_updated_at = history_image_tags.get('reaction_updated_at')
            image.review_rank = int(history_image_tags.get('review_rank', 0) or 0)
            image.review_flags = int(history_image_tags.get('review_flags', 0) or 0)
            image.review_updated_at = history_image_tags.get('review_updated_at')
            image.crop = history_image_tags['crop']
            image.markings = history_image_tags['markings']
            image.loop_start_frame = history_image_tags.get('loop_start_frame')
            image.loop_end_frame = history_image_tags.get('loop_end_frame')
            self.write_image_tags_to_disk(image)
            self.write_meta_to_disk(image)
            self.save_reactions_to_db(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))
        self.update_undo_and_redo_actions_requested.emit()

    @Slot()
    def undo(self):
        """Undo the last action."""
        self.restore_history_tags(is_undo=True)

    @Slot()
    def redo(self):
        """Redo the last undone action."""
        self.restore_history_tags(is_undo=False)

    def is_image_in_scope(self, scope: Scope | str, image_index: int,
                          image: Image) -> bool:
        if scope == Scope.ALL_IMAGES:
            return True
        if scope == Scope.FILTERED_IMAGES:
            return self.proxy_image_list_model.is_image_in_filtered_images(
                image)
        if scope == Scope.SELECTED_IMAGES:
            proxy_index = self.proxy_image_list_model.mapFromSource(
                self.index(image_index))
            return self.image_list_selection_model.isSelected(proxy_index)

    def get_text_match_count(self, text: str, scope: Scope | str,
                             whole_tags_only: bool, use_regex: bool) -> int:
        """Get the number of instances of a text in all captions."""
        # In paginated mode with ALL_IMAGES scope, use database
        if self._paginated_mode and scope == Scope.ALL_IMAGES:
            return self._db.count_tag_matches(text, use_regex, whole_tags_only)

        # For other scopes or regular mode, iterate through loaded images
        match_count = 0
        for image_index, image in enumerate(self.iter_all_images()):
            if not self.is_image_in_scope(scope, image_index, image):
                continue
            if whole_tags_only:
                if use_regex:
                    match_count += len([
                        tag for tag in image.tags
                        if re.fullmatch(pattern=text, string=tag)
                    ])
                else:
                    match_count += image.tags.count(text)
            else:
                caption = self.tag_separator.join(image.tags)
                if use_regex:
                    match_count += len(re.findall(pattern=text,
                                                  string=caption))
                else:
                    match_count += caption.count(text)
        return match_count

    def find_and_replace(self, find_text: str, replace_text: str,
                         scope: Scope | str, use_regex: bool):
        """
        Find and replace arbitrary text in captions, within and across tag
        boundaries.
        """
        if not find_text:
            return
        self.add_to_undo_stack(action_name='Find and Replace',
                               should_ask_for_confirmation=True)

        # In paginated mode with ALL_IMAGES scope, use database
        if self._paginated_mode and scope == Scope.ALL_IMAGES:
            affected_count = self._find_and_replace_paginated(
                find_text, replace_text, use_regex)
            print(f"[FIND/REPLACE] Updated {affected_count} images in paginated mode")
            self._reload_loaded_pages_after_paginated_tag_change()
            return

        # For other scopes or regular mode, iterate through loaded images
        changed_image_indices = []
        for image_index, image in enumerate(self.iter_all_images()):
            if not self.is_image_in_scope(scope, image_index, image):
                continue
            caption = self.tag_separator.join(image.tags)
            if use_regex:
                if not re.search(pattern=find_text, string=caption):
                    continue
                caption = re.sub(pattern=find_text, repl=replace_text,
                                 string=caption)
            else:
                if find_text not in caption:
                    continue
                caption = caption.replace(find_text, replace_text)
            changed_image_indices.append(image_index)
            image.tags = caption.split(self.tag_separator)
            self.write_image_tags_to_disk(image)

            # In paginated mode, also update database
            if self._paginated_mode:
                self._save_tags_to_db(image)

        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))

    def count_text_transform(
        self,
        options: TextTransformOptions,
        scope: Scope | str,
    ) -> tuple[int, int]:
        """Count captions and individual replacements for Text Transform."""
        return self._text_transform_in_scope(options, scope, apply=False)

    def apply_text_transform(
        self,
        options: TextTransformOptions,
        scope: Scope | str,
    ) -> tuple[int, int]:
        """Apply a reusable replace/swap operation with one undo checkpoint."""
        self.add_to_undo_stack(
            action_name='Text Transform',
            should_ask_for_confirmation=False,
        )
        return self._text_transform_in_scope(options, scope, apply=True)

    def _text_transform_in_scope(
        self,
        options: TextTransformOptions,
        scope: Scope | str,
        *,
        apply: bool,
    ) -> tuple[int, int]:
        if self._paginated_mode and scope == Scope.ALL_IMAGES:
            return self._text_transform_paginated_all(options, apply=apply)
        if self._paginated_mode and scope != Scope.ALL_IMAGES:
            raise ValueError(
                'Selected and filtered batch scopes are unavailable for '
                'paginated folders. Use All media or the current caption.'
            )

        changed_indices = []
        changed_captions = 0
        replacement_count = 0
        for image_index, image in enumerate(self.iter_all_images()):
            if not self.is_image_in_scope(scope, image_index, image):
                continue
            caption = self.tag_separator.join(image.tags)
            updated, count_a, count_b = transform_text(caption, options)
            replacements = count_a + count_b
            if not replacements:
                continue
            changed_captions += 1
            replacement_count += replacements
            if not apply:
                continue
            image.tags = self._normalize_tags(updated.split(self.tag_separator))
            self.write_image_tags_to_disk(image)
            if self._paginated_mode:
                self._save_tags_to_db(image)
            changed_indices.append(image_index)

        if apply and changed_indices:
            self.dataChanged.emit(
                self.index(changed_indices[0]),
                self.index(changed_indices[-1]),
            )
            self.update_undo_and_redo_actions_requested.emit()
        return changed_captions, replacement_count

    def _text_transform_paginated_all(
        self,
        options: TextTransformOptions,
        *,
        apply: bool,
    ) -> tuple[int, int]:
        patterns = [options.first]
        if options.swap:
            patterns.append(options.second)
        candidate_paths = set()
        for pattern in patterns:
            candidate_paths.update(
                self._db.get_files_matching_tag_text(pattern, options.use_regex)
            )

        changed_captions = 0
        replacement_count = 0
        for rel_path in candidate_paths:
            media_path = self._directory_path / rel_path
            txt_path = media_path.with_suffix('.txt')
            if not txt_path.exists():
                continue
            try:
                caption = txt_path.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            updated, count_a, count_b = transform_text(caption, options)
            replacements = count_a + count_b
            if not replacements:
                continue
            changed_captions += 1
            replacement_count += replacements
            if not apply:
                continue
            new_tags = self._normalize_tags(updated.split(self.tag_separator))
            try:
                txt_path.write_text(updated, encoding='utf-8')
                self._sync_paginated_db_tags_for_rel_path(
                    rel_path,
                    new_tags,
                    txt_path=txt_path,
                )
            except OSError as error:
                print(f'Error applying Text Transform to {rel_path}: {error}')

        if apply and changed_captions:
            self._reload_loaded_pages_after_paginated_tag_change()
            self.update_undo_and_redo_actions_requested.emit()
        return changed_captions, replacement_count

    def _find_and_replace_paginated(self, find_text: str, replace_text: str,
                                    use_regex: bool) -> int:
        """Persist find/replace across sidecar files and DB in paginated mode."""
        files_to_process = self._db.get_files_matching_tag_text(find_text, use_regex)
        if not files_to_process:
            return 0

        affected_count = 0
        for rel_path in files_to_process:
            path = self._directory_path / rel_path
            if not path.exists():
                continue

            txt_path = path.with_suffix('.txt')
            if not txt_path.exists():
                self._sync_paginated_db_tags_for_rel_path(rel_path, [], txt_path=txt_path)
                continue

            try:
                caption = txt_path.read_text(encoding='utf-8', errors='replace')
            except OSError as e:
                print(f"Error reading tags for {rel_path}: {e}")
                continue
            current_tags_list = self._normalize_tags(caption.split(self.tag_separator)) if caption else []

            if use_regex:
                if not re.search(pattern=find_text, string=caption):
                    self._sync_paginated_db_tags_for_rel_path(
                        rel_path,
                        current_tags_list,
                        txt_path=txt_path,
                    )
                    continue
                updated_caption = re.sub(pattern=find_text, repl=replace_text,
                                         string=caption)
            else:
                if find_text not in caption:
                    self._sync_paginated_db_tags_for_rel_path(
                        rel_path,
                        current_tags_list,
                        txt_path=txt_path,
                    )
                    continue
                updated_caption = caption.replace(find_text, replace_text)

            if updated_caption == caption:
                self._sync_paginated_db_tags_for_rel_path(
                    rel_path,
                    current_tags_list,
                    txt_path=txt_path,
                )
                continue

            new_tags_list = [
                tag.strip() for tag in updated_caption.split(self.tag_separator)
                if tag.strip()
            ]

            try:
                txt_path.write_text(updated_caption, encoding='utf-8')
                self._sync_paginated_db_tags_for_rel_path(
                    rel_path,
                    new_tags_list,
                    txt_path=txt_path,
                )
                affected_count += 1
            except OSError as e:
                print(f"Error updating tags for {rel_path}: {e}")

        return affected_count

    def _apply_paginated_tag_batch_updates(self, changed_images: list[Image]):
        """Update loaded rows without rebuilding the masonry page set."""
        loaded_indexes: list[QModelIndex] = []
        for image in changed_images:
            loaded_index = self.get_loaded_index_for_reference(image)
            if not loaded_index.isValid():
                continue
            try:
                loaded_image = self.data(loaded_index, Qt.ItemDataRole.UserRole)
                if loaded_image is not None:
                    loaded_image.tags = list(image.tags)
                loaded_indexes.append(loaded_index)
            except (RuntimeError, TypeError):
                continue

        roles = [
            Qt.ItemDataRole.DecorationRole,
            Qt.ItemDataRole.ToolTipRole,
            Qt.ItemDataRole.UserRole,
        ]
        if loaded_indexes:
            first_row = min(index.row() for index in loaded_indexes)
            last_row = max(index.row() for index in loaded_indexes)
            self.dataChanged.emit(
                self.index(first_row, 0),
                self.index(last_row, 0),
                roles,
            )

        # A tag-dependent filter must be re-queried, but ordinary folder/all-
        # media views do not need a model reset just because a sidecar changed.
        if (
            self._filter_sql
            and "image_tags" in str(self._filter_sql)
            and self._db is not None
            and not getattr(self, "_metadata_filter_refresh_pending", False)
        ):
            self._metadata_filter_refresh_pending = True
            QTimer.singleShot(0, self._refresh_paginated_filter_after_metadata_change)

    def _reload_loaded_pages_after_paginated_tag_change(self):
        """Reload currently loaded pages after a paginated bulk tag update."""
        selected_paths = self._capture_selected_image_paths()
        self._advance_page_load_generation()
        self.beginResetModel()
        try:
            current_pages = list(self._pages.keys())
            self._pages.clear()
            self._page_load_order.clear()
            for page in current_pages:
                self._load_page_sync(page)
        finally:
            self.endResetModel()
        self._emit_pages_updated()
        self._restore_selected_image_paths(selected_paths)

    def _capture_selected_image_paths(self) -> tuple[Path | None, tuple[Path, ...]]:
        """Capture current and selected proxy paths before a model reset."""
        selection_model = getattr(self, "image_list_selection_model", None)
        if selection_model is None:
            return None, ()
        try:
            current = selection_model.currentIndex()
            current_image = (
                current.data(Qt.ItemDataRole.UserRole)
                if current.isValid()
                else None
            )
            current_path = (
                Path(current_image.path)
                if getattr(current_image, "path", None) is not None
                else None
            )
            selected_paths = tuple(
                Path(image.path)
                for image in (
                    index.data(Qt.ItemDataRole.UserRole)
                    for index in selection_model.selectedIndexes()
                )
                if getattr(image, "path", None) is not None
            )
            return current_path, selected_paths
        except (RuntimeError, TypeError, ValueError):
            return None, ()

    def _restore_selected_image_paths(
        self,
        selection: tuple[Path | None, tuple[Path, ...]],
    ):
        """Restore live proxy selection after reloading paginated pages."""
        current_path, selected_paths = selection
        paths = tuple(dict.fromkeys(selected_paths or (())))
        if current_path is not None and current_path not in paths:
            paths = (current_path, *paths)
        if not paths:
            return
        selection_model = getattr(self, "image_list_selection_model", None)
        proxy_model = getattr(self, "proxy_image_list_model", None)
        if selection_model is None or proxy_model is None:
            return

        def restore():
            try:
                proxy_indexes = []
                for path in paths:
                    source_row = self.get_loaded_row_for_path(path)
                    if source_row < 0:
                        continue
                    proxy_index = proxy_model.mapFromSource(self.index(source_row, 0))
                    if proxy_index.isValid():
                        proxy_indexes.append((path, proxy_index))
                if not proxy_indexes:
                    return
                selection_model.clearSelection()
                for _path, proxy_index in proxy_indexes:
                    selection_model.select(
                        proxy_index,
                        QItemSelectionModel.SelectionFlag.Select
                        | QItemSelectionModel.SelectionFlag.Rows,
                    )
                current_index = next(
                    (
                        proxy_index
                        for path, proxy_index in proxy_indexes
                        if current_path is not None and path == current_path
                    ),
                    proxy_indexes[0][1],
                )
                selection_model.setCurrentIndex(
                    current_index,
                    QItemSelectionModel.SelectionFlag.NoUpdate,
                )
            except (RuntimeError, TypeError, ValueError):
                return

        # Restore immediately for the normal path and once more after proxy
        # model-reset handlers have settled, without forcing a reload.
        restore()
        QTimer.singleShot(0, restore)

    @Slot(dict)
    def _on_paginated_maintenance_applied(self, result: dict):
        """Apply maintenance only to the folder generation that produced it."""
        if not isinstance(result, dict):
            return
        if int(result.get('generation', -1)) != int(self._path_validation_generation):
            return
        if str(result.get('directory_path') or '') != str(self._directory_path or ''):
            return
        if not self._paginated_mode:
            return

        tag_updates = int(result.get('tag_updates_count', 0) or 0)
        ideogram_updates = int(result.get('ideogram_updates_count', 0) or 0)
        reaction_updates = int(result.get('reaction_updates_count', 0) or 0)
        review_updates = int(result.get('review_updates_count', 0) or 0)
        if tag_updates > 0:
            self.sidecar_tag_migration_applied.emit(tag_updates)
        if ideogram_updates > 0:
            self.background_validation_applied.emit({
                'directory_path': str(self._directory_path),
                'added_count': 0,
                'removed_count': 0,
                'tag_updates_count': 0,
                'ideogram_updates_count': ideogram_updates,
            })
        if reaction_updates > 0:
            self.sidecar_reaction_migration_applied.emit(reaction_updates)
        if review_updates > 0:
            self.sidecar_review_migration_applied.emit(review_updates)

    @Slot(int)
    def _on_sidecar_tag_migration_applied(self, _count: int):
        """Refresh paginated views after background DB tag migration."""
        if not self._paginated_mode:
            return
        pending = self._view_prepare_owner
        if pending is not None and pending['reason'] in ('filter', 'filter_clear'):
            # Recount and select from the accepted query using the imported tags.
            # A page-only reload would cancel this request and keep its old total.
            self.prepare_ordered_view(
                reason=pending['reason'], selected_path=pending['selected_path'],
            )
            return
        if pending is None and 'image_tags' in self._filter_sql:
            self.prepare_ordered_view(reason='metadata' if self._total_count else 'filter')
            return
        self._reload_loaded_pages_after_paginated_tag_change()

    @Slot(int)
    def _on_sidecar_review_migration_applied(self, _count: int):
        """Refresh paginated views after background DB review migration."""
        if not self._paginated_mode or not self._db:
            return
        if self.request_review_time_refresh():
            return
        try:
            self._total_count = self._db.count(
                filter_sql=self._filter_sql,
                bindings=self._filter_bindings,
            )
        except Exception:
            pass
        self._reload_loaded_pages_after_paginated_tag_change()
        self.total_count_changed.emit(int(getattr(self, '_total_count', 0) or 0))

    def _sync_paginated_db_tags_for_rel_path(
        self,
        rel_path: str,
        tags: list[str],
        *,
        txt_path: Path | None = None,
    ) -> list[str]:
        """Persist the sidecar-derived tag state for one paginated image row."""
        if not self._db:
            return []

        image_id = self._db.get_image_id(rel_path)
        if not image_id:
            return []

        normalized_tags = self._normalize_tags(tags)
        if normalized_tags:
            self._db.set_tags_for_image(image_id, normalized_tags)
        else:
            self._db.set_tags_for_image(image_id, [])
            self._db.add_tag_to_image(image_id, '__no_tags__')

        if txt_path is None and self._directory_path:
            txt_path = (self._directory_path / rel_path).with_suffix('.txt')

        txt_sidecar_mtime = None
        if txt_path is not None:
            try:
                txt_sidecar_mtime = float(txt_path.stat().st_mtime)
            except OSError:
                txt_sidecar_mtime = None
        self._db.set_txt_sidecar_mtime(image_id, txt_sidecar_mtime)
        return normalized_tags

    def _apply_paginated_tag_transform(self, transform) -> tuple[int, int]:
        """
        Apply a bulk tag transform to all sidecar captions in paginated mode.

        The transform receives the current tag list and returns
        `(new_tags, changed)`.
        Returns `(changed_image_count, tag_delta)`.
        """
        files_to_process = self._db.get_all_paths() if self._db else []
        changed_image_count = 0
        tag_delta = 0

        for rel_path in files_to_process:
            path = self._directory_path / rel_path
            if not path.exists():
                continue

            txt_path = path.with_suffix('.txt')
            try:
                current_tags = self._read_sidecar_tags(path)
            except OSError as e:
                print(f"Error reading tags for {rel_path}: {e}")
                continue

            try:
                new_tags, changed = transform(list(current_tags))
            except Exception as e:
                print(f"Error transforming tags for {rel_path}: {e}")
                continue

            if not changed:
                continue

            new_tags = [tag for tag in new_tags if tag and tag.strip()]
            tag_delta += len(current_tags) - len(new_tags)

            try:
                txt_path.write_text(self.tag_separator.join(new_tags), encoding='utf-8')
                self._sync_paginated_db_tags_for_rel_path(
                    rel_path,
                    new_tags,
                    txt_path=txt_path,
                )
                changed_image_count += 1
            except OSError as e:
                print(f"Error updating tags for {rel_path}: {e}")

        return changed_image_count, tag_delta

    def sort_tags_alphabetically(self, do_not_reorder_first_tag: bool):
        """Sort the tags for each image in alphabetical order."""
        self.add_to_undo_stack(action_name='Sort Tags',
                               should_ask_for_confirmation=True)
        if self._paginated_mode:
            def transform(tags: list[str]):
                if len(tags) < 2:
                    return tags, False
                if do_not_reorder_first_tag:
                    new_tags = [tags[0]] + sorted(tags[1:])
                else:
                    new_tags = sorted(tags)
                return new_tags, new_tags != tags

            changed_count, _ = self._apply_paginated_tag_transform(transform)
            if changed_count:
                self._reload_loaded_pages_after_paginated_tag_change()
            return

        changed_image_indices = []
        for image_index, image in enumerate(self.iter_all_images()):
            if len(image.tags) < 2:
                continue
            old_caption = self.tag_separator.join(image.tags)
            if do_not_reorder_first_tag:
                first_tag = image.tags[0]
                image.tags = [first_tag] + sorted(image.tags[1:])
            else:
                image.tags.sort()
            new_caption = self.tag_separator.join(image.tags)
            if new_caption != old_caption:
                changed_image_indices.append(image_index)
                self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))

    def sort_tags_by_frequency(self, tag_counter: Counter,
                               do_not_reorder_first_tag: bool):
        """
        Sort the tags for each image by the total number of times a tag appears
        across all images.
        """
        self.add_to_undo_stack(action_name='Sort Tags',
                               should_ask_for_confirmation=True)
        if self._paginated_mode:
            def transform(tags: list[str]):
                if len(tags) < 2:
                    return tags, False
                if do_not_reorder_first_tag:
                    new_tags = [tags[0]] + sorted(
                        tags[1:], key=lambda tag: tag_counter[tag], reverse=True)
                else:
                    new_tags = sorted(tags, key=lambda tag: tag_counter[tag], reverse=True)
                return new_tags, new_tags != tags

            changed_count, _ = self._apply_paginated_tag_transform(transform)
            if changed_count:
                self._reload_loaded_pages_after_paginated_tag_change()
            return

        changed_image_indices = []
        for image_index, image in enumerate(self.iter_all_images()):
            if len(image.tags) < 2:
                continue
            old_caption = self.tag_separator.join(image.tags)
            if do_not_reorder_first_tag:
                first_tag = image.tags[0]
                image.tags = [first_tag] + sorted(
                    image.tags[1:], key=lambda tag: tag_counter[tag],
                    reverse=True)
            else:
                image.tags.sort(key=lambda tag: tag_counter[tag], reverse=True)
            new_caption = self.tag_separator.join(image.tags)
            if new_caption != old_caption:
                changed_image_indices.append(image_index)
                self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))

    def reverse_tags_order(self, do_not_reorder_first_tag: bool):
        """Reverse the order of the tags for each image."""
        self.add_to_undo_stack(action_name='Reverse Order of Tags',
                               should_ask_for_confirmation=True)
        if self._paginated_mode:
            def transform(tags: list[str]):
                if len(tags) < 2:
                    return tags, False
                if do_not_reorder_first_tag:
                    new_tags = [tags[0]] + list(reversed(tags[1:]))
                else:
                    new_tags = list(reversed(tags))
                return new_tags, new_tags != tags

            changed_count, _ = self._apply_paginated_tag_transform(transform)
            if changed_count:
                self._reload_loaded_pages_after_paginated_tag_change()
            return

        changed_image_indices = []
        for image_index, image in enumerate(self.iter_all_images()):
            if len(image.tags) < 2:
                continue
            changed_image_indices.append(image_index)
            if do_not_reorder_first_tag:
                image.tags = [image.tags[0]] + list(reversed(image.tags[1:]))
            else:
                image.tags = list(reversed(image.tags))
            self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))

    def shuffle_tags(self, do_not_reorder_first_tag: bool):
        """Shuffle the tags for each image randomly."""
        self.add_to_undo_stack(action_name='Shuffle Tags',
                               should_ask_for_confirmation=True)
        if self._paginated_mode:
            def transform(tags: list[str]):
                if len(tags) < 2:
                    return tags, False
                new_tags = list(tags)
                if do_not_reorder_first_tag:
                    first_tag, *remaining_tags = new_tags
                    random.shuffle(remaining_tags)
                    new_tags = [first_tag] + remaining_tags
                else:
                    random.shuffle(new_tags)
                return new_tags, new_tags != tags

            changed_count, _ = self._apply_paginated_tag_transform(transform)
            if changed_count:
                self._reload_loaded_pages_after_paginated_tag_change()
            return

        changed_image_indices = []
        for image_index, image in enumerate(self.iter_all_images()):
            if len(image.tags) < 2:
                continue
            changed_image_indices.append(image_index)
            if do_not_reorder_first_tag:
                first_tag, *remaining_tags = image.tags
                random.shuffle(remaining_tags)
                image.tags = [first_tag] + remaining_tags
            else:
                random.shuffle(image.tags)
            self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))

    def sort_sentences_down(self, separate_newline: bool):
        """Sort the tags so that the sentences are on the bottom."""
        self.add_to_undo_stack(action_name='Sort Sentence Tags',
                               should_ask_for_confirmation=True)
        if self._paginated_mode:
            def transform(tags: list[str]):
                sentence_tags = []
                non_sentence_tags = []
                for tag in tags:
                    if separate_newline and tag == '#newline':
                        continue
                    if tag.endswith('.'):
                        sentence_tags.append(tag)
                    else:
                        non_sentence_tags.append(tag)
                if separate_newline:
                    if len(sentence_tags) > 0:
                        non_sentence_tags.append(sentence_tags.pop())
                    for tag in sentence_tags:
                        non_sentence_tags.append('#newline')
                        non_sentence_tags.append(tag)
                else:
                    non_sentence_tags.extend(sentence_tags)
                return non_sentence_tags, non_sentence_tags != tags

            changed_count, _ = self._apply_paginated_tag_transform(transform)
            if changed_count:
                self._reload_loaded_pages_after_paginated_tag_change()
            return

        changed_image_indices = []
        for image_index, image in enumerate(self.iter_all_images()):
            changed_image_indices.append(image_index)
            sentence_tags = []
            non_sentence_tags = []
            for tag in image.tags:
                if separate_newline and tag == '#newline':
                    continue
                if tag.endswith('.'):
                    sentence_tags.append(tag)
                else:
                    non_sentence_tags.append(tag)
            if separate_newline:
                if len(sentence_tags) > 0:
                    non_sentence_tags.append(sentence_tags.pop())
                for tag in sentence_tags:
                    non_sentence_tags.append('#newline')
                    non_sentence_tags.append(tag)
            else:
                non_sentence_tags.extend(sentence_tags)
            image.tags = non_sentence_tags
            self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))

    def move_tags_to_front(self, tags_to_move: list[str]):
        """
        Move one or more tags to the front of the tags list for each image.
        """
        self.add_to_undo_stack(action_name='Move Tags to Front',
                               should_ask_for_confirmation=True)
        if self._paginated_mode:
            def transform(tags: list[str]):
                if not any(tag in tags for tag in tags_to_move):
                    return tags, False
                moved_tags = []
                for tag in tags_to_move:
                    tag_count = tags.count(tag)
                    moved_tags.extend([tag] * tag_count)
                unmoved_tags = [tag for tag in tags if tag not in moved_tags]
                new_tags = moved_tags + unmoved_tags
                return new_tags, new_tags != tags

            changed_count, _ = self._apply_paginated_tag_transform(transform)
            if changed_count:
                self._reload_loaded_pages_after_paginated_tag_change()
            return

        changed_image_indices = []
        for image_index, image in enumerate(self.iter_all_images()):
            if not any(tag in image.tags for tag in tags_to_move):
                continue
            old_caption = self.tag_separator.join(image.tags)
            moved_tags = []
            for tag in tags_to_move:
                tag_count = image.tags.count(tag)
                moved_tags.extend([tag] * tag_count)
            unmoved_tags = [tag for tag in image.tags if tag not in moved_tags]
            image.tags = moved_tags + unmoved_tags
            new_caption = self.tag_separator.join(image.tags)
            if new_caption != old_caption:
                changed_image_indices.append(image_index)
                self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))

    def remove_duplicate_tags(self) -> int:
        """
        Remove duplicate tags for each image. Return the number of removed
        tags.
        """
        self.add_to_undo_stack(action_name='Remove Duplicate Tags',
                               should_ask_for_confirmation=True)
        if self._paginated_mode:
            changed_count, removed_tag_count = self._remove_duplicate_tags_paginated()
            if changed_count:
                self._reload_loaded_pages_after_paginated_tag_change()
            return removed_tag_count

        changed_image_indices = []
        removed_tag_count = 0
        for image_index, image in enumerate(self.iter_all_images()):
            tag_count = len(image.tags)
            unique_tag_count = len(set(image.tags))
            if tag_count == unique_tag_count:
                continue
            changed_image_indices.append(image_index)
            removed_tag_count += tag_count - unique_tag_count
            # Use a dictionary instead of a set to preserve the order.
            image.tags = list(dict.fromkeys(image.tags))
            self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))
        return removed_tag_count

    def _remove_duplicate_tags_paginated(self) -> tuple[int, int]:
        """Remove duplicate tags in paginated mode without auto-cleaning empties."""
        files_to_process = self._db.get_all_paths() if self._db else []
        changed_image_count = 0
        removed_tag_count = 0

        for rel_path in files_to_process:
            path = self._directory_path / rel_path
            if not path.exists():
                continue

            try:
                raw_tags = self._read_sidecar_tags(path, preserve_empty=True)
            except OSError as e:
                print(f"Error reading tags for {rel_path}: {e}")
                continue

            if not raw_tags:
                continue

            deduped_tags = list(dict.fromkeys(raw_tags))
            if deduped_tags == raw_tags:
                continue

            removed_tag_count += len(raw_tags) - len(deduped_tags)
            txt_path = path.with_suffix('.txt')
            try:
                txt_path.write_text(self.tag_separator.join(deduped_tags), encoding='utf-8')
                self._sync_paginated_db_tags_for_rel_path(
                    rel_path,
                    deduped_tags,
                    txt_path=txt_path,
                )
                changed_image_count += 1
            except OSError as e:
                print(f"Error updating tags for {rel_path}: {e}")

        return changed_image_count, removed_tag_count

    def remove_empty_tags(self) -> int:
        """
        Remove empty tags (tags that are empty strings or only contain
        whitespace) for each image. Return the number of removed tags.
        """
        self.add_to_undo_stack(action_name='Remove Empty Tags',
                               should_ask_for_confirmation=True)
        if self._paginated_mode:
            changed_count, removed_tag_count = self._remove_empty_tags_paginated()
            if changed_count:
                self._reload_loaded_pages_after_paginated_tag_change()
            return removed_tag_count

        changed_image_indices = []
        removed_tag_count = 0
        for image_index, image in enumerate(self.iter_all_images()):
            raw_tags = []
            try:
                raw_tags = self._read_sidecar_tags(image.path, preserve_empty=True)
            except OSError:
                raw_tags = []

            if raw_tags:
                cleaned_tags = self._normalize_tags(raw_tags)
                if cleaned_tags != raw_tags:
                    changed_image_indices.append(image_index)
                    removed_tag_count += len(raw_tags) - len(cleaned_tags)
                    image.tags = cleaned_tags
                    self.write_image_tags_to_disk(image)
                    continue

            old_tag_count = len(image.tags)
            cleaned_tags = [tag for tag in image.tags if tag.strip()]
            new_tag_count = len(cleaned_tags)
            if old_tag_count == new_tag_count:
                continue
            changed_image_indices.append(image_index)
            removed_tag_count += old_tag_count - new_tag_count
            image.tags = cleaned_tags
            self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))
        return removed_tag_count

    def _remove_empty_tags_paginated(self) -> tuple[int, int]:
        """Remove empty/whitespace-only sidecar tag entries in paginated mode."""
        files_to_process = self._db.get_all_paths() if self._db else []
        changed_image_count = 0
        removed_tag_count = 0

        for rel_path in files_to_process:
            path = self._directory_path / rel_path
            if not path.exists():
                continue

            try:
                raw_tags = self._read_sidecar_tags(path, preserve_empty=True)
            except OSError as e:
                print(f"Error reading tags for {rel_path}: {e}")
                continue

            if not raw_tags:
                continue

            cleaned_tags = self._normalize_tags(raw_tags)
            if cleaned_tags == raw_tags:
                continue

            removed_tag_count += len(raw_tags) - len(cleaned_tags)
            txt_path = path.with_suffix('.txt')
            try:
                txt_path.write_text(self.tag_separator.join(cleaned_tags), encoding='utf-8')
                self._sync_paginated_db_tags_for_rel_path(
                    rel_path,
                    cleaned_tags,
                    txt_path=txt_path,
                )
                changed_image_count += 1
            except OSError as e:
                print(f"Error updating tags for {rel_path}: {e}")

        return changed_image_count, removed_tag_count

    def purge_all_tags(self) -> int:
        """
        Remove ALL tags from ALL sidecar/image records entirely.
        Return the number of removed tags.
        """
        self.add_to_undo_stack(action_name='Purge All Tags',
                               should_ask_for_confirmation=False)
        if self._paginated_mode:
            changed_count, removed_tag_count = self._purge_all_tags_paginated()
            if changed_count:
                self._reload_loaded_pages_after_paginated_tag_change()
            return removed_tag_count

        changed_image_indices = []
        removed_tag_count = 0
        for image_index, image in enumerate(self.iter_all_images()):
            raw_tags = []
            try:
                raw_tags = self._read_sidecar_tags(image.path, preserve_empty=True)
            except OSError:
                if getattr(image, 'tags', []):
                    raw_tags = image.tags

            old_tag_count = len(getattr(image, 'tags', []))
            if old_tag_count == 0 and len(raw_tags) == 0:
                continue
                
            changed_image_indices.append(image_index)
            removed_tag_count += old_tag_count if old_tag_count > 0 else len(raw_tags)
            image.tags = []
            
            txt_path = image.path.with_suffix('.txt')
            try:
                txt_path.write_text('', encoding='utf-8')
            except OSError:
                pass
                
            self.write_image_tags_to_disk(image)
            
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))
        return removed_tag_count

    def _purge_all_tags_paginated(self) -> tuple[int, int]:
        """Remove all tags from all sidecar/DB records in paginated mode."""
        files_to_process = self._db.get_all_paths() if self._db else []
        changed_image_count = 0
        removed_tag_count = 0

        for rel_path in files_to_process:
            path = self._directory_path / rel_path
            if not path.exists():
                continue

            try:
                raw_tags = self._read_sidecar_tags(path, preserve_empty=True)
            except OSError as e:
                continue

            if not raw_tags:
                continue

            removed_tag_count += len(raw_tags)
            txt_path = path.with_suffix('.txt')
            try:
                txt_path.write_text('', encoding='utf-8')
                self._sync_paginated_db_tags_for_rel_path(
                    rel_path,
                    [],
                    txt_path=txt_path,
                )
                changed_image_count += 1
            except OSError as e:
                print(f"Error purging tags for {rel_path}: {e}")

        return changed_image_count, removed_tag_count

    def resolve_image_reference(self, image_reference) -> Image | None:
        """Resolve either a Qt model index or a stable background batch item."""
        data_getter = getattr(image_reference, 'data', None)
        if callable(data_getter):
            try:
                image = data_getter(Qt.ItemDataRole.UserRole)
            except (RuntimeError, TypeError):
                image = None
            if isinstance(image, Image):
                return image
        if isinstance(image_reference, Image):
            return image_reference
        return None

    def get_loaded_index_for_reference(self, image_reference) -> QModelIndex:
        """Return a live source index when the referenced image is loaded."""
        if isinstance(image_reference, QModelIndex):
            try:
                if image_reference.isValid() and image_reference.model() is self:
                    return image_reference
            except RuntimeError:
                pass
        image = self.resolve_image_reference(image_reference)
        if image is None:
            return QModelIndex()
        row = self.get_loaded_row_for_path(image.path)
        if row < 0:
            return QModelIndex()
        index = self.index(row, 0)
        loaded_image = self.data(index, Qt.ItemDataRole.UserRole)
        if loaded_image is not None and loaded_image.path == image.path:
            return index
        return QModelIndex()

    def refresh_image_after_file_change(
        self,
        image_reference,
        *,
        dimensions: tuple[int, int] | None = None,
        refresh_filter: bool = False,
    ) -> bool:
        """Update one in-memory image after its media file was replaced."""
        image = self.resolve_image_reference(image_reference)
        if image is None or not getattr(image, 'path', None):
            return False

        loaded_index = self.get_loaded_index_for_reference(image)
        loaded_image = None
        if loaded_index.isValid():
            try:
                candidate = self.data(
                    loaded_index,
                    Qt.ItemDataRole.UserRole,
                )
                if (
                    isinstance(candidate, Image)
                    and candidate.path == image.path
                    and candidate is not image
                ):
                    loaded_image = candidate
                    # Bulk operations use fresh DB-batch objects. Copy the
                    # crop-related state into the object currently rendered
                    # by the list/viewer before notifying Qt.
                    loaded_image.crop = image.crop
                    loaded_image.markings = list(image.markings)
                    loaded_image.target_dimension = image.target_dimension
                    loaded_image.thumbnail = None
                    loaded_image.thumbnail_qimage = None
            except (RuntimeError, AttributeError):
                loaded_image = None

        target_image = loaded_image or image

        try:
            stat = target_image.path.stat()
        except OSError:
            return False

        if dimensions is None:
            dimensions = target_image.valid_dimensions()
        try:
            width, height = int(dimensions[0]), int(dimensions[1])
        except (TypeError, IndexError, ValueError):
            return False
        if width <= 0 or height <= 0:
            return False

        target_image.dimensions = (width, height)
        target_image.file_size = int(stat.st_size)
        target_image.file_type = target_image.path.suffix.lower().lstrip('.')
        target_image.mtime = float(stat.st_mtime)
        target_image.ctime = float(stat.st_ctime)
        target_image.thumbnail = None
        target_image.thumbnail_qimage = None

        if self._db and self._directory_path:
            try:
                relative_path = str(target_image.path.relative_to(self._directory_path))
            except ValueError:
                relative_path = target_image.path.name
            self._db.save_info(
                file_name=relative_path,
                width=width,
                height=height,
                is_video=bool(target_image.is_video),
                mtime=float(stat.st_mtime),
                video_metadata=getattr(target_image, 'video_metadata', None),
                rating=float(getattr(target_image, 'rating', 0.0) or 0.0),
                file_size=int(stat.st_size),
                file_type=target_image.file_type,
                ctime=float(stat.st_ctime),
                reaction_updated_at=getattr(target_image, 'reaction_updated_at', None),
                review_rank=int(getattr(target_image, 'review_rank', 0) or 0),
                review_flags=int(getattr(target_image, 'review_flags', 0) or 0),
                review_updated_at=getattr(target_image, 'review_updated_at', None),
            )

        # Crop application normally changes dimensions and thumbnails without
        # changing searchable metadata. Callers that also transform markings
        # can request the targeted SQL filter refresh.
        self._notify_image_metadata_changed(
            target_image,
            refresh_filter=bool(refresh_filter),
        )
        self._schedule_dimensions_updated()
        return True

    def update_image_tags(
        self,
        image_index,
        tags: list[str],
        *,
        refresh_filter: bool = True,
        refresh_view: bool = True,
    ):
        image = self.resolve_image_reference(image_index)
        if image is None:
            return
        if image.tags == tags:
            return
        image.tags = tags
        self.write_image_tags_to_disk(image)
        # Captioning changes searchable metadata. Refresh the active paginated
        # filter so an image that no longer matches cannot remain selectable
        # while its next batch silently resolves to zero images.
        self._notify_image_metadata_changed(
            image,
            refresh_filter=bool(refresh_filter),
            refresh_view=bool(refresh_view),
        )

    def exclude_tags_after_first(
        self,
        image_batch,
        *,
        refresh_view: bool = True,
    ) -> int:
        """Exclude every caption entry after the first for each batch image."""
        changed_images: list[Image] = []
        for batch_item in image_batch or ():
            image = getattr(batch_item, 'image', None)
            if image is None:
                data_getter = getattr(batch_item, 'data', None)
                if callable(data_getter):
                    image = data_getter(Qt.ItemDataRole.UserRole)
            if image is None or not getattr(image, 'path', None):
                continue

            entries = load_caption_workspace(image.path)
            previous_entries = None
            if entries is None:
                entries = [
                    {
                        'text': str(tag).strip(),
                        'needs_review': False,
                        'excluded': False,
                    }
                    for tag in getattr(image, 'tags', [])
                    if str(tag).strip()
                ]
            else:
                # A captioning run may have changed the normal .txt tags while
                # older excluded entries remain only in the workspace JSON.
                # Merge newly written tags before applying the bulk exclusion.
                disk_tags = self._read_sidecar_tags(image.path)
                previous_entries = normalize_caption_entries(entries)
                entries = merge_caption_entries_with_disk_tags(
                    previous_entries,
                    disk_tags,
                )
            entries = normalize_caption_entries(entries)
            if len(entries) < 2:
                continue
            changed = (
                previous_entries is not None
                and entries != previous_entries
            )
            if entries[0].get('excluded'):
                entries[0]['excluded'] = False
                changed = True
            for entry in entries[1:]:
                if not entry.get('excluded'):
                    entry['excluded'] = True
                    changed = True
            if not changed:
                continue

            try:
                needs_review_count, excluded_count = save_caption_workspace(
                    image.path,
                    entries,
                )
            except OSError as exc:
                print(f'Error saving caption classifications for {image.path}: {exc}')
                continue
            image.tags = included_caption_tags(entries)
            image.caption_needs_review_count = needs_review_count
            image.caption_excluded_count = excluded_count
            self.write_image_tags_to_disk(image)
            if self._db and self._directory_path:
                try:
                    rel_path = str(image.path.relative_to(self._directory_path))
                except ValueError:
                    rel_path = image.path.name
                image_id = self._db.get_image_id(rel_path)
                if image_id:
                    self._db.set_caption_attention_counts(
                        image_id,
                        needs_review_count,
                        excluded_count,
                    )
            changed_images.append(image)

        if changed_images:
            loaded_indices = [
                self.get_loaded_index_for_reference(image)
                for image in changed_images
            ]
            loaded_indices = [index for index in loaded_indices if index.isValid()]
            if loaded_indices:
                if refresh_view:
                    self.dataChanged.emit(
                        min(loaded_indices, key=lambda index: index.row()),
                        max(loaded_indices, key=lambda index: index.row()),
                    )
            if refresh_view and self._paginated_mode:
                self._reload_loaded_pages_after_paginated_tag_change()
        return len(changed_images)

    def include_all_caption_entries(
        self,
        image_batch,
        *,
        refresh_view: bool = True,
    ) -> int:
        """Clear caption exclusions for every selected image in a batch."""
        changed_images: list[Image] = []
        for batch_item in image_batch or ():
            image = getattr(batch_item, 'image', None)
            if image is None:
                data_getter = getattr(batch_item, 'data', None)
                if callable(data_getter):
                    image = data_getter(Qt.ItemDataRole.UserRole)
            if image is None or not getattr(image, 'path', None):
                continue

            entries = load_caption_workspace(image.path)
            if not entries:
                continue
            entries = normalize_caption_entries(entries)
            if not any(entry.get('excluded') for entry in entries):
                continue
            for entry in entries:
                entry['excluded'] = False

            try:
                needs_review_count, excluded_count = save_caption_workspace(
                    image.path,
                    entries,
                )
            except OSError as exc:
                print(f'Error saving caption classifications for {image.path}: {exc}')
                continue

            image.tags = included_caption_tags(entries)
            image.caption_needs_review_count = needs_review_count
            image.caption_excluded_count = excluded_count
            self.write_image_tags_to_disk(image)
            if self._db and self._directory_path:
                try:
                    rel_path = str(image.path.relative_to(self._directory_path))
                except ValueError:
                    rel_path = image.path.name
                image_id = self._db.get_image_id(rel_path)
                if image_id:
                    self._db.set_caption_attention_counts(
                        image_id,
                        needs_review_count,
                        excluded_count,
                    )
            changed_images.append(image)

        if changed_images:
            loaded_indices = [
                self.get_loaded_index_for_reference(image)
                for image in changed_images
            ]
            loaded_indices = [index for index in loaded_indices if index.isValid()]
            if loaded_indices and refresh_view:
                self.dataChanged.emit(
                    min(loaded_indices, key=lambda index: index.row()),
                    max(loaded_indices, key=lambda index: index.row()),
                )
            if refresh_view and self._paginated_mode:
                self._reload_loaded_pages_after_paginated_tag_change()
        return len(changed_images)

    def refresh_after_caption_batch(self):
        """Apply one deferred filter refresh after a captioning batch."""
        if (
            self._paginated_mode
            and self._db
            and self._filter_sql
            and not getattr(self, '_metadata_filter_refresh_pending', False)
        ):
            self._metadata_filter_refresh_pending = True
            QTimer.singleShot(
                0,
                self._refresh_paginated_filter_after_metadata_change,
            )
            return

        if self.rowCount() > 0:
            self.dataChanged.emit(
                self.index(0),
                self.index(self.rowCount() - 1),
                [
                    Qt.ItemDataRole.DecorationRole,
                    Qt.ItemDataRole.SizeHintRole,
                    Qt.ItemDataRole.ToolTipRole,
                    Qt.ItemDataRole.UserRole,
                ],
            )

    def update_caption_attention_counts(
        self,
        image_reference,
        needs_review_count: int,
        excluded_count: int,
        *,
        refresh_view: bool = True,
    ):
        """Persist and repaint derived caption-status summary counts."""
        image = self.resolve_image_reference(image_reference)
        if image is None:
            return
        image.caption_needs_review_count = max(0, int(needs_review_count))
        image.caption_excluded_count = max(0, int(excluded_count))
        if self._db and self._directory_path:
            try:
                rel_path = str(image.path.relative_to(self._directory_path))
            except ValueError:
                rel_path = image.path.name
            image_id = self._db.get_image_id(rel_path)
            if image_id:
                self._db.set_caption_attention_counts(
                    image_id,
                    image.caption_needs_review_count,
                    image.caption_excluded_count,
                )
        self._notify_image_metadata_changed(
            image,
            refresh_view=bool(refresh_view),
        )

    def refresh_ideogram_caption_index_for_image(self, image: Image | None):
        """Refresh DB-searchable Ideogram text for a saved structured caption."""
        if image is None or not self._db or not self._directory_path:
            return
        try:
            rel_path = str(image.path.relative_to(self._directory_path))
        except ValueError:
            rel_path = image.path.name
        self._db.set_ideogram_caption_text_for_file(rel_path, image.path)

    def refresh_search_indexes_for_image(self, image: Image | None):
        """Synchronize searchable DB state without rewriting source sidecars."""
        if image is None:
            return
        self._save_tags_to_db(image)
        self._save_markings_to_db(image)
        self._save_rating_to_db(image)
        self.save_reactions_to_db(image)
        self.save_review_state_to_db(image)
        self.refresh_ideogram_caption_index_for_image(image)
        self._notify_image_metadata_changed(image)

    def _notify_image_metadata_changed(
        self,
        image: Image | None,
        *,
        refresh_filter: bool = True,
        refresh_view: bool = True,
    ):
        """Refresh views and paginated SQL results after metadata changes."""
        if image is None:
            return

        if refresh_view:
            loaded_index = self.get_loaded_index_for_reference(image)
            if loaded_index.isValid():
                self.dataChanged.emit(
                    loaded_index,
                    loaded_index,
                    [
                        Qt.ItemDataRole.DecorationRole,
                        Qt.ItemDataRole.SizeHintRole,
                        Qt.ItemDataRole.ToolTipRole,
                        Qt.ItemDataRole.UserRole,
                    ],
                )

        if refresh_filter and self._paginated_mode and self._db and self._filter_sql:
            self._queue_paginated_metadata_refresh()

    @Slot()
    def request_review_time_refresh(self) -> bool:
        """Refresh the active review-time ordering after persisted changes."""
        if not self._paginated_mode:
            self.review_time_changed.emit()
            return True
        if self._sort_field != 'review_time' or not self._db:
            return False
        self._review_time_refresh_pending = True
        self._queue_paginated_metadata_refresh()
        return True

    def _queue_paginated_metadata_refresh(self):
        if not self._metadata_filter_refresh_pending:
            self._metadata_filter_refresh_pending = True
            QTimer.singleShot(0, self, self._refresh_paginated_filter_after_metadata_change)

    def _refresh_paginated_filter_after_metadata_change(self):
        """Requery loaded pages after a filter or sort field changes in-place."""
        self._metadata_filter_refresh_pending = False
        review_time_changed = self._review_time_refresh_pending
        self._review_time_refresh_pending = False
        if not self._paginated_mode or not self._db:
            return
        if review_time_changed and self._sort_field == 'review_time':
            self.prepare_ordered_view(reason='sort')
        elif self._filter_sql:
            self.prepare_ordered_view(reason='metadata')

    @Slot(list, object)
    def add_tags(self, tags: list[str], image_indices):
        """Add one or more tags to one or more images."""
        if not image_indices:
            return
        action_name = f'Add {pluralize("Tag", len(tags))}'
        should_ask_for_confirmation = len(image_indices) > 1
        if hasattr(image_indices, 'iter_images'):
            total = len(image_indices)
            progress = QProgressDialog(
                action_name + '…',
                'Cancel',
                0,
                max(1, total),
                QApplication.activeWindow(),
            )
            progress.setWindowModality(Qt.WindowModality.WindowModal)
            progress.setMinimumDuration(400)
            self.begin_streaming_paginated_tag_history(
                action_name,
                should_ask_for_confirmation,
            )
            changed = False
            changed_images: list[Image] = []
            for position, image in enumerate(image_indices.iter_images(), start=1):
                new_tags = [tag for tag in tags if tag not in image.tags]
                if new_tags:
                    self.record_streaming_paginated_tag_history(image)
                    image.tags.extend(new_tags)
                    self.write_image_tags_to_disk(image)
                    changed = True
                    changed_images.append(image)
                if position % 50 == 0 or position == total:
                    progress.setValue(position)
                    QApplication.processEvents()
                    if progress.wasCanceled():
                        break
            self.commit_streaming_paginated_tag_history()
            progress.close()
            if changed:
                self._apply_paginated_tag_batch_updates(changed_images)
            return
        self.add_to_undo_stack(action_name, should_ask_for_confirmation)
        for image_index in image_indices:
            image: Image = self.data(image_index, Qt.ItemDataRole.UserRole)
            # Add tags ensuring no duplicates in the image object
            new_tags_added = False
            for tag in tags:
                if tag not in image.tags:
                    image.tags.append(tag)
                    new_tags_added = True
            
            if new_tags_added:
                self.write_image_tags_to_disk(image)
        min_image_index = min(image_indices, key=lambda index: index.row())
        max_image_index = max(image_indices, key=lambda index: index.row())
        self.dataChanged.emit(min_image_index, max_image_index)

    def _rename_tags_paginated(self, old_tags: list[str], new_tag: str, scope, use_regex: bool):
        files_to_process = set()
        if use_regex:
             all_tags = [item['tag'] for item in self._db.get_all_tags()]
             pattern = old_tags[0]
             matched_tags = [t for t in all_tags if re.fullmatch(pattern, t)]
             for t in matched_tags:
                 files_to_process.update(self._db.get_files_with_tag(t))
        else:
             for tag in old_tags:
                 files_to_process.update(self._db.get_files_with_tag(tag))
        
        for rel_path in files_to_process:
             path = self._directory_path / rel_path
             if not path.exists(): continue
             
             txt_path = path.with_suffix('.txt')
             current_tags = []
             if txt_path.exists():
                 try:
                     content = txt_path.read_text(encoding='utf-8', errors='replace')
                     current_tags = [t.strip() for t in content.split(self.tag_separator) if t.strip()]
                 except Exception:
                     pass
             else:
                 self._sync_paginated_db_tags_for_rel_path(rel_path, [], txt_path=txt_path)
                 continue
            
             updated = False
             new_tags_list = []
             
             if use_regex:
                 pattern = old_tags[0]
                 for tag in current_tags:
                     if re.fullmatch(pattern, tag):
                         new_tags_list.append(new_tag)
                         updated = True
                     else:
                         new_tags_list.append(tag)
             else:
                 for tag in current_tags:
                     if tag in old_tags:
                         new_tags_list.append(new_tag)
                         updated = True
                     else:
                         new_tags_list.append(tag)
             
             if updated:
                 try:
                     txt_path.write_text(self.tag_separator.join(new_tags_list), encoding='utf-8')
                     self._sync_paginated_db_tags_for_rel_path(
                         rel_path,
                         new_tags_list,
                         txt_path=txt_path,
                     )
                 except Exception as e:
                     print(f"Error updating tags for {rel_path}: {e}")
             else:
                 self._sync_paginated_db_tags_for_rel_path(
                     rel_path,
                     current_tags,
                     txt_path=txt_path,
                 )

    def _delete_tags_paginated(self, tags: list[str], scope, use_regex: bool):
        files_to_process = set()
        if use_regex:
             all_tags = [item['tag'] for item in self._db.get_all_tags()]
             pattern = tags[0]
             matched_tags = [t for t in all_tags if re.fullmatch(pattern, t)]
             for t in matched_tags:
                 files_to_process.update(self._db.get_files_with_tag(t))
        else:
             for tag in tags:
                 files_to_process.update(self._db.get_files_with_tag(tag))

        for rel_path in files_to_process:
             path = self._directory_path / rel_path
             if not path.exists(): continue
             
             txt_path = path.with_suffix('.txt')
             current_tags = []
             if txt_path.exists():
                 try:
                     content = txt_path.read_text(encoding='utf-8', errors='replace')
                     current_tags = [t.strip() for t in content.split(self.tag_separator) if t.strip()]
                 except Exception:
                     pass
             else:
                 self._sync_paginated_db_tags_for_rel_path(rel_path, [], txt_path=txt_path)
                 continue
             
             updated = False
             new_tags_list = []
             
             if use_regex:
                 pattern = tags[0]
                 for tag in current_tags:
                     if not re.fullmatch(pattern, tag):
                         new_tags_list.append(tag)
                     else:
                         updated = True
             else:
                 for tag in current_tags:
                     if tag not in tags:
                         new_tags_list.append(tag)
                     else:
                         updated = True

             if updated:
                 try:
                     txt_path.write_text(self.tag_separator.join(new_tags_list), encoding='utf-8')
                     self._sync_paginated_db_tags_for_rel_path(
                         rel_path,
                         new_tags_list,
                         txt_path=txt_path,
                     )
                 except Exception as e:
                     print(f"Error deleting tags for {rel_path}: {e}")
             else:
                 self._sync_paginated_db_tags_for_rel_path(
                     rel_path,
                     current_tags,
                     txt_path=txt_path,
                 )

    @Slot(list, str)
    def rename_tags(self, old_tags: list[str], new_tag: str,
                    scope: Scope | str = Scope.ALL_IMAGES,
                    use_regex: bool = False):
        self.add_to_undo_stack(
            action_name=f'Rename {pluralize("Tag", len(old_tags))}',
            should_ask_for_confirmation=True)
            
        if self._paginated_mode and scope == Scope.ALL_IMAGES:
            self._rename_tags_paginated(old_tags, new_tag, scope, use_regex)
            self._reload_loaded_pages_after_paginated_tag_change()
            return
            
        changed_image_indices = []
        for image_index, image in enumerate(self.iter_all_images()):
            if not self.is_image_in_scope(scope, image_index, image):
                continue
            if use_regex:
                pattern = old_tags[0]
                if not any(re.fullmatch(pattern=pattern, string=image_tag)
                           for image_tag in image.tags):
                    continue
                image.tags = [new_tag if re.fullmatch(pattern=pattern,
                                                      string=image_tag)
                              else image_tag for image_tag in image.tags]
            else:
                if not any(old_tag in image.tags for old_tag in old_tags):
                    continue
                image.tags = [new_tag if image_tag in old_tags else image_tag
                              for image_tag in image.tags]
            changed_image_indices.append(image_index)
            self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))

    @Slot(list)
    def delete_tags(self, tags: list[str],
                    scope: Scope | str = Scope.ALL_IMAGES,
                    use_regex: bool = False):
        self.add_to_undo_stack(
            action_name=f'Delete {pluralize("Tag", len(tags))}',
            should_ask_for_confirmation=True)
            
        if self._paginated_mode and scope == Scope.ALL_IMAGES:
            self._delete_tags_paginated(tags, scope, use_regex)
            self._reload_loaded_pages_after_paginated_tag_change()
            return

        changed_image_indices = []
        for image_index, image in enumerate(self.iter_all_images()):
            if not self.is_image_in_scope(scope, image_index, image):
                continue
            if use_regex:
                pattern = tags[0]
                if not any(re.fullmatch(pattern=pattern, string=image_tag)
                           for image_tag in image.tags):
                    continue
                image.tags = [image_tag for image_tag in image.tags
                              if not re.fullmatch(pattern=pattern,
                                                  string=image_tag)]
            else:
                if not any(tag in image.tags for tag in tags):
                    continue
                image.tags = [image_tag for image_tag in image.tags
                              if image_tag not in tags]
            changed_image_indices.append(image_index)
            self.write_image_tags_to_disk(image)
        if changed_image_indices:
            self.dataChanged.emit(self.index(changed_image_indices[0]),
                                  self.index(changed_image_indices[-1]))

    def add_image_markings(self, image_index, markings: list[dict]) -> Image | None:
        from utils.auto_crop import calculate_crop_avoiding_boxes

        referenced_image = self.resolve_image_reference(image_index)
        if referenced_image is None:
            return None
        loaded_index = self.get_loaded_index_for_reference(image_index)
        loaded_image = (
            loaded_index.data(Qt.ItemDataRole.UserRole)
            if loaded_index.isValid()
            else None
        )
        # Paginated batches materialize detached Image objects. Prefer the live
        # model object when the same path is currently loaded so the viewer can
        # display generated markings immediately instead of waiting for reload.
        image = loaded_image if isinstance(loaded_image, Image) else referenced_image
        regular_markings = [
            marking for marking in markings
            if str(marking.get('type')) != 'crop out'
        ]
        crop_out_markings = [
            marking for marking in markings
            if str(marking.get('type')) == 'crop out'
        ]
        for marking in regular_markings:
            marking_type = {
                'hint': ImageMarking.HINT,
                'include': ImageMarking.INCLUDE,
                'exclude': ImageMarking.EXCLUDE}[marking['type']]
            box = marking['box']
            top_left = QPoint(floor(box[0]), floor(box[1]))
            bottom_right = QPoint(ceil(box[2]), ceil(box[3]))
            image.markings.append(Marking(label=marking['label'],
                                          type=marking_type,
                                          rect=QRect(top_left, bottom_right),
                                          confidence=marking['confidence']))
        crop_created = False
        if crop_out_markings and image.crop is None:
            crop_settings = crop_out_markings[0]
            generated_crop = calculate_crop_avoiding_boxes(
                image.valid_dimensions(),
                [marking.get('box', []) for marking in crop_out_markings],
                padding_percent=float(
                    crop_settings.get('crop_padding_percent', 1.0)
                ),
                minimum_retained_percent=float(
                    crop_settings.get(
                        'crop_minimum_retained_percent', 75.0
                    )
                ),
            )
            if generated_crop is not None:
                image.crop = generated_crop
                image.target_dimension = target_dimension.get(
                    generated_crop.size()
                )
                image.thumbnail = None
                crop_created = True
        if regular_markings or crop_created:
            if loaded_index.isValid():
                self.dataChanged.emit(loaded_index, loaded_index)
            self.write_meta_to_disk(image)
            self._save_markings_to_db(image)
        return image

    def add_image(self, image_path: Path):
        """
        Add a single image to the model. This is used for duplicating images
        without reloading the entire directory.
        """
        # Check if image is already in the list
        if any(img.path == image_path for img in self.images):
            return

        # Determine if it's a video
        video_extensions = {'.mp4', '.avi', '.mov', '.mkv', '.webm'}
        is_video = image_path.suffix.lower() in video_extensions
        video_metadata = None
        first_frame_pixmap = None

        try:
            if is_video:
                # Handle video files
                dimensions, video_metadata, first_frame_pixmap = extract_video_info(image_path)
                if dimensions is None:
                    return  # Skip if video info extraction fails
            elif str(image_path).endswith('jxl'):
                dimensions = get_jxl_size(image_path)
            else:
                dimensions = pilimage.open(image_path).size

            if not is_video:
                # Only get EXIF for images, not videos
                try:
                    with open(image_path, 'rb') as image_file:
                        exif_tags = _get_exifread_module().process_file(
                            image_file, details=False, extract_thumbnail=False,
                            stop_tag='Image Orientation')
                        if 'Image Orientation' in exif_tags:
                            orientations = (exif_tags['Image Orientation']
                                            .values)
                            if any(value in orientations
                                   for value in (5, 6, 7, 8)):
                                dimensions = (dimensions[1], dimensions[0])
                except Exception:
                    pass  # Ignore EXIF errors for duplicates
        except (ValueError, OSError):
            return  # Skip if dimensions cannot be obtained

        tags = []
        text_file_path = image_path.with_suffix('.txt')
        if text_file_path.exists():
            # `errors='replace'` inserts a replacement marker such as '?'
            # when there is malformed data.
            caption = text_file_path.read_text(encoding='utf-8',
                                               errors='replace')
            if caption:
                tags = caption.split(self.tag_separator)
                tags = [tag.strip() for tag in tags]
                tags = [tag for tag in tags if tag]

        cached_info = {}
        if self._db and self._directory_path:
            try:
                relative_path = str(image_path.relative_to(self._directory_path))
                stat = image_path.stat()
                cached_info = self._db.get_cached_info(
                    relative_path, stat.st_mtime, stat.st_size
                ) or {}
            except Exception:
                cached_info = {}

        image = Image(
            image_path,
            dimensions,
            tags,
            is_video=is_video,
            video_metadata=video_metadata,
            rating=float(cached_info.get('rating', 0.0) or 0.0),
            love=bool(cached_info.get('love', False)),
            bomb=bool(cached_info.get('bomb', False)),
            reaction_updated_at=cached_info.get('reaction_updated_at'),
            review_rank=int(cached_info.get('review_rank', 0) or 0),
            review_flags=int(cached_info.get('review_flags', 0) or 0),
            review_updated_at=cached_info.get('review_updated_at'),
        )

        json_file_path = self._preferred_sidecar_meta_path(image_path)
        meta = self._read_cached_sidecar_meta(json_file_path)
        if meta is not None:
            self._apply_image_metadata_from_meta(image, meta)

        # Insert the image in the correct sorted position
        # Use natural sort key for insertion
        insert_pos = 0
        image_key = natural_sort_key(image_path)
        for i, existing_image in enumerate(self.images):
            if natural_sort_key(existing_image.path) > image_key:
                insert_pos = i
                break
        else:
            insert_pos = len(self.images)

        self.beginInsertRows(QModelIndex(), insert_pos, insert_pos)
        self.images.insert(insert_pos, image)
        self.endInsertRows()

    def add_generated_media(self, image_path: Path) -> bool:
        """Register a known app-created media file without scanning the folder."""
        return self.add_generated_media_batch([image_path]) > 0

    def _hydrate_generated_media_sidecar_index(self, rel_paths: list[str]):
        """Restore searchable curator state for newly registered media sidecars."""
        if not self._db or not self._directory_path or not rel_paths:
            return
        reaction_updates = []
        review_updates = []
        for rel_path in rel_paths:
            image_id = self._db.get_image_id(rel_path)
            if image_id is None:
                continue
            media_path = Path(self._directory_path) / rel_path
            sidecar_path = self._preferred_sidecar_meta_path(media_path)
            if sidecar_path is None:
                continue
            meta = self._read_cached_sidecar_meta(sidecar_path)
            if not isinstance(meta, dict) or meta.get('version') != 1:
                continue

            reaction_state = extract_sidecar_reaction_state(meta)
            if reaction_state is not None:
                reaction_updates.append((
                    float(reaction_state.get('rating') or 0.0),
                    bool(reaction_state.get('love') or False),
                    bool(reaction_state.get('bomb') or False),
                    reaction_state.get('reaction_updated_at'),
                    int(image_id),
                ))

            review_state = extract_sidecar_review_state(meta)
            if review_state is not None:
                review_updates.append((
                    int(review_state.get('review_rank') or 0),
                    int(review_state.get('review_flags') or 0),
                    review_state.get('review_updated_at'),
                    int(image_id),
                ))

            markings = meta.get('markings')
            if isinstance(markings, list):
                self._db.set_markings_for_image(int(image_id), markings)

        if reaction_updates:
            self._db.import_sidecar_reactions(reaction_updates)
        if review_updates:
            self._db.import_sidecar_review_state(review_updates)

    def add_generated_media_batch(self, image_paths: list[Path]) -> int:
        """Register multiple known app-created media files without scanning the folder."""
        resolved_paths: list[Path] = []
        seen_paths: set[Path] = set()
        for raw_path in image_paths or []:
            try:
                image_path = _absolute_path_no_follow(raw_path)
            except Exception:
                continue
            if not image_path.exists() or image_path in seen_paths:
                continue
            seen_paths.add(image_path)
            resolved_paths.append(image_path)

        if not resolved_paths:
            return 0

        if not self._paginated_mode:
            existing_paths: set[Path] = set()
            for img in self.images:
                try:
                    existing_paths.add(
                        _absolute_path_no_follow(
                            getattr(img, 'path', resolved_paths[0])
                        )
                    )
                except Exception:
                    continue

            inserted_paths: list[Path] = []
            for image_path in resolved_paths:
                if image_path in existing_paths:
                    continue
                self.add_image(image_path)
                existing_paths.add(image_path)
                inserted_paths.append(image_path)

            if inserted_paths and self._db and self._directory_path:
                rel_paths: list[str] = []
                for image_path in inserted_paths:
                    try:
                        rel_path = _to_native_relative_path(
                            str(image_path.relative_to(self._directory_path))
                        )
                    except Exception:
                        continue
                    if self._db.get_image_id(rel_path) is not None:
                        continue
                    rel_paths.append(rel_path)
                if rel_paths:
                    self._db.bulk_insert_relative_paths(rel_paths, self._directory_path)
                    self._index_tags_for_relative_paths(
                        rel_paths,
                        db=self._db,
                        directory_path=self._directory_path,
                    )
                    self._index_ideogram_captions_for_relative_paths(
                        rel_paths,
                        db=self._db,
                        directory_path=self._directory_path,
                    )
                    self._hydrate_generated_media_sidecar_index(rel_paths)
                    self._db.commit()
            return len(inserted_paths)

        if not self._db or not self._directory_path:
            return 0

        rel_paths: list[str] = []
        inserted_paths: list[Path] = []
        for image_path in resolved_paths:
            try:
                rel_path = _to_native_relative_path(
                    str(image_path.relative_to(self._directory_path))
                )
            except ValueError:
                continue
            if self._db.get_image_id(rel_path) is not None:
                continue
            rel_paths.append(rel_path)
            inserted_paths.append(image_path)

        if not rel_paths:
            return 0

        self._db.bulk_insert_relative_paths(rel_paths, self._directory_path)
        self._index_tags_for_relative_paths(
            rel_paths,
            db=self._db,
            directory_path=self._directory_path,
        )
        self._index_ideogram_captions_for_relative_paths(
            rel_paths,
            db=self._db,
            directory_path=self._directory_path,
        )
        self._hydrate_generated_media_sidecar_index(rel_paths)
        self._db.commit()

        new_total = int(self._db.count(
            filter_sql=self._filter_sql,
            bindings=self._filter_bindings,
        ) or 0)
        self._reload_paginated_model_after_db_update(
            new_total=new_total,
            touched_paths=inserted_paths,
        )
        return len(inserted_paths)

    def remove_generated_media_batch(
        self, image_paths: list[Path], *, next_global_index: int | None = None,
    ) -> int:
        """Remove multiple known media files from the model and DB without reloading the folder."""
        resolved_paths: list[Path] = []
        seen_paths: set[Path] = set()
        for raw_path in image_paths or []:
            try:
                image_path = _absolute_path_no_follow(raw_path)
            except Exception:
                continue
            if image_path in seen_paths:
                continue
            seen_paths.add(image_path)
            resolved_paths.append(image_path)

        if not resolved_paths:
            return 0

        if not self._paginated_mode:
            target_paths = set(resolved_paths)
            kept_images = []
            removed_count = 0
            for image in self.images:
                try:
                    image_path = _absolute_path_no_follow(
                        getattr(image, 'path', '')
                    )
                except Exception:
                    image_path = None
                if image_path in target_paths:
                    removed_count += 1
                    continue
                kept_images.append(image)

            if removed_count <= 0:
                return 0

            self.beginResetModel()
            try:
                self.images = kept_images
            finally:
                self.endResetModel()

            if self._db and self._directory_path:
                rel_paths: list[str] = []
                for image_path in resolved_paths:
                    try:
                        rel_paths.append(_to_native_relative_path(
                            str(image_path.relative_to(self._directory_path))
                        ))
                    except Exception:
                        continue
                if rel_paths:
                    try:
                        self._db.remove_images_by_paths(rel_paths)
                    except Exception:
                        pass
            return removed_count

        if not self._db or not self._directory_path:
            return 0

        rel_paths: list[str] = []
        for image_path in resolved_paths:
            try:
                rel_paths.append(_to_native_relative_path(
                    str(image_path.relative_to(self._directory_path))
                ))
            except ValueError:
                continue

        rel_paths = sorted(set(rel_paths))
        if not rel_paths:
            return 0

        removed_count = int(self._db.remove_images_by_paths(rel_paths) or 0)
        if removed_count <= 0:
            return 0

        if next_global_index is not None:
            # The deleted path cannot be restored by rank. Prepare its successor
            # and let the browser select it only after the new pages are installed.
            self.prepare_ordered_view(
                reason='delete', target_global=next_global_index, restore_selection=False,
            )
            return removed_count

        new_total = int(self._db.count(
            filter_sql=self._filter_sql,
            bindings=self._filter_bindings,
        ) or 0)
        self._reload_paginated_model_after_db_update(new_total=new_total)
        return removed_count

    def _trigger_metadata_backfill_later(self, directory_path):
        """Run metadata backfill in a background thread to avoid blocking UI."""
        import threading
        def backfill_worker():
            try:
                from utils.image_index_db import ImageIndexDB
                db = ImageIndexDB(directory_path)
                if db.enabled:
                    # Small delay to let initial load finish completely
                    time.sleep(2.0)
                    db.backfill_missing_metadata(directory_path)
                    db.close()
            except Exception as e:
                print(f"[BACKFILL] Error: {e}")
        
        threading.Thread(target=backfill_worker, daemon=True).start()
