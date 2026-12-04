from widgets.image_list_shared import *  # noqa: F401,F403
from widgets.image_list_view_strategy_mixin import ImageListViewStrategyMixin
from widgets.image_list_view_recalc_mixin import ImageListViewRecalcMixin
from widgets.image_list_view_calculation_mixin import ImageListViewCalculationMixin
from widgets.image_list_view_layout_mixin import ImageListViewLayoutMixin
from widgets.image_list_view_preload_mixin import ImageListViewPreloadMixin
from widgets.image_list_view_geometry_mixin import ImageListViewGeometryMixin
from widgets.image_list_view_interaction_mixin import ImageListViewInteractionMixin
from widgets.image_list_view_scroll_mixin import ImageListViewScrollMixin
from widgets.image_list_view_paint_selection_mixin import ImageListViewPaintSelectionMixin
from widgets.image_list_view_file_ops_mixin import ImageListViewFileOpsMixin
from widgets.image_list_strict_domain_service import StrictScrollDomainService
from widgets.image_list_masonry_lifecycle_service import MasonryLifecycleService
from widgets.image_list_masonry_submission_service import MasonrySubmissionService
from widgets.image_list_masonry_window_planner_service import MasonryWindowPlannerService
from widgets.image_list_masonry_completion_service import MasonryCompletionService
from widgets.reaction_feedback_overlay import ReactionFeedbackOverlay
from PySide6.QtGui import QColor, QPainterPath, QRegion
from PySide6.QtWidgets import QProxyStyle


class ImageListScrollBarTrackStyle(QProxyStyle):
    """Paint only the native scrollbar track background."""

    TRACK_COLOR = QColor(50, 50, 50)

    def drawComplexControl(self, control, option, painter, widget=None):
        super().drawComplexControl(control, option, painter, widget)
        if control != QStyle.ComplexControl.CC_ScrollBar or option is None:
            return

        groove_rect = self.subControlRect(
            control,
            option,
            QStyle.SubControl.SC_ScrollBarGroove,
            widget,
        )
        slider_rect = self.subControlRect(
            control,
            option,
            QStyle.SubControl.SC_ScrollBarSlider,
            widget,
        )
        if not groove_rect.isValid() or groove_rect.isNull():
            return

        painter.save()
        clip_region = QRegion(groove_rect)
        if slider_rect.isValid() and not slider_rect.isNull():
            clip_region = clip_region.subtracted(QRegion(slider_rect))
        painter.setClipRegion(clip_region)
        painter.fillRect(groove_rect, self.TRACK_COLOR)
        painter.restore()

class ImageListView(
    ImageListViewStrategyMixin,
    ImageListViewRecalcMixin,
    ImageListViewCalculationMixin,
    ImageListViewLayoutMixin,
    ImageListViewPreloadMixin,
    ImageListViewGeometryMixin,
    ImageListViewInteractionMixin,
    ImageListViewScrollMixin,
    ImageListViewPaintSelectionMixin,
    ImageListViewFileOpsMixin,
    QListView,
):
    tags_paste_requested = Signal(list, object)
    directory_reload_requested = Signal()
    layout_ready = Signal()  # Emitted when masonry layout is fully calculated and applied
    selection_summary_changed = Signal()
    selection_history_changed = Signal()

    def __init__(self, parent, proxy_image_list_model: ProxyImageListModel,
                 tag_separator: str, image_width: int):
        super().__init__(parent)
        # Keep a stable reference to the owning ImageList dock. Layout wrappers
        # may reparent the view, so walking parentWidget() is not reliable.
        self._image_list_dock = parent
        self.proxy_image_list_model = proxy_image_list_model
        self.tag_separator = tag_separator
        self.setModel(proxy_image_list_model)
        self._virtual_select_all_active = False
        self._virtual_selection_mode = None
        self._virtual_selection_paths = {}
        self._applying_virtual_select_all = False
        self.delegate = ImageDelegate(self)
        self.setItemDelegate(self.delegate)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        # Get source model for signal connections
        source_model = proxy_image_list_model.sourceModel()

        # Clear delegate labels when model resets to avoid painting stale indexes
        source_model.modelReset.connect(self.delegate.clear_labels)
        # Re-evaluate List/Icon compatibility after each directory load/reset.
        source_model.modelReset.connect(self._update_view_mode)

        # Disable updates during model reset to prevent paint errors
        # Use source model signals since proxy may not forward modelAboutToBeReset
        source_model.modelAboutToBeReset.connect(self._disable_updates)
        source_model.modelReset.connect(self._enable_updates)
        source_model.modelReset.connect(self.clear_virtual_all_selection)

        # Recalculate masonry layout when model changes (including filter changes)
        proxy_image_list_model.modelReset.connect(self._on_proxy_layout_reset)
        proxy_image_list_model.layoutChanged.connect(self._on_layout_changed)
        proxy_image_list_model.filter_changed.connect(self._on_filter_changed)
        proxy_image_list_model.filter_changed.connect(
            self.clear_virtual_all_selection
        )

        # Handle dimension updates from enrichment (prefer local incremental reflow)
        source_model.dimensions_updated.connect(self._on_dimensions_updated)
        source_model.thumbnail_updates_ready.connect(self._on_thumbnail_updates_ready)
        
        # Handle full paginated enrichment completion (requires reloading pages)
        if hasattr(source_model, 'enrichment_complete'):
            source_model.enrichment_complete.connect(self._on_paginated_enrichment_complete)

        # Handle buffered mode page updates (avoids layoutChanged crash!)
        proxy_image_list_model.pages_updated.connect(self._on_pages_updated)
        proxy_image_list_model.pages_updated.connect(
            self._restore_virtual_selection_for_loaded_rows
        )

        # Cache status now shown in main window status bar (not floating labels here)

        self.setWordWrap(True)
        self.setDragEnabled(True)

        # Optimize viewport updates to reduce unnecessary repaints during video playback
        # Only update items that actually changed, not entire viewport
        self.viewport().setUpdatesEnabled(True)  # Ensure updates are enabled
        self.setUniformItemSizes(False)  # We use masonry, sizes vary
        # Horizontal safety padding used in masonry width math (both sides).
        # Keep small to avoid a large dead strip near the splitter.
        self._masonry_horizontal_padding = 0

        # Masonry layout for icon mode
        self.use_masonry = False
        self.use_virtual_list = False
        self._masonry_calculating = False  # Re-entry guard for layout calculation
        self._masonry_calc_future = None  # Multiprocessing future
        self._masonry_executor = ThreadPoolExecutor(max_workers=1)  # Single worker thread (ProcessPoolExecutor fails on Windows with heavy threading)
        self._masonry_items = []  # Positioned items from multiprocessing
        self._masonry_total_height = 0  # Total layout height
        self._masonry_mode_generation = 0  # Bumps when switching List/Icon mode
        self._masonry_calc_mode_generation = 0  # Generation captured at calc submission
        self._last_known_total_count = 0 # Cache for total items count to prevent collapse during model updates
        self._painting = False  # Flag to prevent layout changes during paint (prevents re-entrancy)
        self._last_stable_scroll_value = 0 # Track stable scroll position to survive layout resets
        self.verticalScrollBar().valueChanged.connect(self._on_scroll_value_changed)

        # Setup signals
        self.verticalScrollBar().valueChanged.connect(self._check_and_load_pages)
        self.horizontalScrollBar().valueChanged.connect(self._check_and_load_pages)
        source_model.layoutChanged.connect(self._on_layout_changed)
        self.proxy_image_list_model.layoutChanged.connect(self._on_layout_changed)
        # Debounce timer for masonry recalculation (separate from filter debounce)
        self._masonry_recalc_timer = QTimer(self)
        self._masonry_recalc_timer.setSingleShot(True)
        self._masonry_recalc_timer.timeout.connect(self._do_recalculate_masonry)
        self._masonry_recalc_delay = 500  # Base delay
        self._masonry_recalc_min_delay = 500
        self._masonry_recalc_max_delay = 2000  # Max delay for rapid key holds
        self._last_filter_keystroke_time = 0
        self._rapid_input_detected = False
        self._last_masonry_signal = "unknown"  # Track which signal triggered masonry
        self._user_click_selection_frozen_until = 0.0  # Post-click selection freeze
        self._selection_log_source = "program"
        self._selection_log_source_until = 0.0
        self._pending_click_commit_index = QPersistentModelIndex()
        self._selection_model_epoch = 0
        self._pending_click_commit_global = None
        self._pending_targeted_relocation_target_global = None
        self._pending_targeted_relocation_target_page = None
        self._pending_targeted_relocation_reason = None
        self._pending_targeted_relocation_until = 0.0
        self._post_jump_stabilize_until = 0.0
        self._post_jump_stabilize_target_global = None
        self._post_jump_stabilize_page = None
        self._post_jump_stabilize_reason = None
        self._post_jump_stabilize_scroll_value = None

        # Idle preloading timer for smooth scrolling
        self._idle_preload_timer = QTimer(self)
        self._idle_preload_timer.setSingleShot(True)
        self._idle_preload_timer.timeout.connect(self._preload_all_thumbnails)

        # Page indicator overlay for pagination mode
        self._page_indicator_label = None
        self._page_indicator_timer = QTimer(self)
        self._last_loaded_pages = set()  # Track which pages have thumbnails loaded
        self._scrollbar_dragging = False  # Track if user is dragging scrollbar

        # Cache status is now shown in main window status bar (removed floating labels)

        # DISABLED: Cache warming causes UI blocking
        # self._cache_warm_idle_timer = QTimer(self)
        # self._cache_warm_idle_timer.setSingleShot(True)
        # self._cache_warm_idle_timer.timeout.connect(self._start_cache_warming)

        # Idle timer for flushing cache saves (2 seconds after scroll stops)
        self._cache_flush_timer = QTimer(self)
        self._cache_flush_timer.setSingleShot(True)
        self._cache_flush_timer.timeout.connect(self._flush_cache_saves)

        # Resize debounce timer for smooth resizing with large datasets
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(self._on_resize_finished)
        self._skip_next_resize_recalc = False
        self._masonry_splitter_snapping = False
        self._suppress_masonry_snap_cycles = 0
        self._zoom_resize_snap_defer_until = 0.0
        self._zoom_resize_wait_for_ctrl_release = False
        self._last_ctrl_wheel_zoom_direction = 0
        self._zoom_resize_idle_timer = QTimer(self)
        self._zoom_resize_idle_timer.setSingleShot(True)
        self._zoom_resize_idle_timer.timeout.connect(self._on_zoom_resize_idle_finished)

        # Mouse scroll detection timer (pause loading during scroll)
        self._mouse_scroll_timer = QTimer(self)
        self._mouse_scroll_timer.setSingleShot(True)
        self._mouse_scroll_timer.timeout.connect(self._on_mouse_scroll_stopped)
        self._mouse_scrolling = False
        self._nonwheel_scroll_idle_timer = QTimer(self)
        self._nonwheel_scroll_idle_timer.setSingleShot(True)
        self._nonwheel_scroll_idle_timer.timeout.connect(self._finish_nonwheel_scrolling)
        self._page_indicator_timer.setSingleShot(True)
        self._page_indicator_timer.timeout.connect(self._fade_out_page_indicator)
        self._preload_index = 0  # Track preload progress
        self._preload_complete = False  # Track if all thumbnails loaded
        self._thumbnails_loaded = set()  # Track which thumbnails are loaded (by index)
        self._thumbnail_cache_hits = set()  # Track unique cache hits by index
        self._thumbnail_cache_misses = set()  # Track unique cache misses by index
        self._flow_log_last: dict[str, float] = {}
        self._masonry_strategy_logged = None
        self._masonry_sticky_until = 0.0
        self._masonry_sticky_page = 0
        self._last_masonry_window_signature = None
        self._drag_preview_mode = False
        self._suppress_anchor_until = 0.0
        self._suppress_masonry_auto_scroll_until = 0.0
        self._strict_jump_target_global = None
        self._strict_jump_until = 0.0
        self._pending_edge_snap = None
        self._pending_edge_snap_until = 0.0
        self._stick_to_edge = None
        self._drag_release_anchor_idx = None
        self._drag_release_anchor_until = 0.0
        self._drag_release_anchor_active = False
        self._drag_scroll_max_baseline = 0
        self._drag_target_page = None
        self._release_page_lock_page = None
        self._release_page_lock_until = 0.0
        self._strict_virtual_avg_height = 0.0
        self._strict_masonry_avg_h = 0.0  # avg_h used to BUILD current masonry items
        self._strict_drag_frozen_max = 0
        self._strict_drag_frozen_until = 0.0
        self._strict_scroll_max_floor = 0
        self._strict_enrich_wait_signature = None
        self._strict_enrich_wait_count = 0
        self._restore_target_page = None  # Set by main_window scroll restore
        self._restore_target_global_index = None
        self._restore_anchor_until = 0.0
        self._pending_explicit_jump_kind = None
        self._last_explicit_jump_kind = None
        self._last_explicit_jump_target_global = None
        self._last_explicit_jump_until = 0.0
        self._exact_jump_settle_target_global = None
        self._exact_jump_settle_until = 0.0
        self._exact_jump_settle_stable_hits = 0
        self._exact_jump_settle_token = 0
        self._exact_jump_settle_connected = False
        self._pending_target_reflow_guide_snapshot = None
        self._last_reflow_guide_target_global = None
        self._last_reflow_guide_end_rect = QRect()
        self._last_reflow_guide_time = 0.0
        self._one_shot_jump_target_global = None
        self._one_shot_jump_reason = None
        self._one_shot_jump_token = 0
        self._one_shot_jump_origin = None
        self._resize_anchor_page = None
        self._resize_anchor_target_global = None
        self._resize_anchor_until = 0.0
        self._idle_anchor_target_global = None
        self._idle_anchor_until = 0.0
        self._skip_next_resize_recalc = False
        self._selected_global_index = None  # Stable identity across buffered row shifts
        self._selected_global_lock_until = 0.0
        self._selected_global_lock_value = None
        self._painted_hit_regions = {}  # Snapshot of painted geometry for click hit-testing
        self._painted_hit_regions_time = 0.0
        self._painted_hit_regions_scroll_offset = 0  # Scroll offset when snapshot was captured
        self._selected_rows_cache: set[int] = set()
        self._selected_global_rows_cache: set[int] = set()
        self._selection_history: list = []
        self._selection_redo_history: list = []
        self._selection_history_timestamps: list[int] = []
        self._selection_redo_timestamps: list[int] = []
        self._selection_history_current = None
        self._selection_history_pending_before = None
        self._selection_history_pending_after = None
        self._selection_history_flush_scheduled = False
        self._selection_history_suspended = False
        self._current_proxy_row_cache = -1
        self._current_global_row_cache = -1
        self._model_resetting = False
        self._preserve_masonry_during_reset = False
        self._strict_drag_live_fraction = 0.0
        self._strict_range_guard = False
        self._jump_dialog_open = False
        self._spawn_drag_start_pos = None
        self._spawn_drag_index = QPersistentModelIndex()
        self._spawn_drag_active = False
        self._spawn_drag_external_only = False
        self._qt_drag_active = False
        self._active_qt_drag = None
        self._active_qt_drag_mime = None
        self._suppress_selection_commit_until_release = False
        self._spawn_drag_active_index = QPersistentModelIndex()
        self._spawn_drag_last_global_pos = QPoint()
        self._spawn_drag_origin_global_pos = QPoint()
        self._spawn_drag_poll_timer = QTimer(self)
        self._spawn_drag_poll_timer.setInterval(16)
        self._spawn_drag_poll_timer.timeout.connect(self._poll_spawn_drag_release)
        self._spawn_drag_ghost_label = None
        self._spawn_drag_ghost_size = QSize(0, 0)
        self._spawn_drag_arrow_overlay = None
        self._active_drag_preview_animations = []
        self._suppress_virtual_auto_scroll_once = False
        self._suppress_masonry_auto_scroll_once = False
        self._reaction_feedback_overlay = ReactionFeedbackOverlay(self.viewport())
        self._strict_domain_service = StrictScrollDomainService(self)
        self._masonry_lifecycle_service = MasonryLifecycleService(self)
        self._masonry_submission_service = MasonrySubmissionService(self)
        self._masonry_window_planner_service = MasonryWindowPlannerService(self)
        self._masonry_completion_service = MasonryCompletionService(self)

        # Loading progress bar for thumbnail preloading
        self._thumbnail_progress_bar = None  # Created on demand

        # Zoom settings
        # Note: Thumbnails are always generated at 512px (max quality)
        # Display size can match generation size since we have the quality
        self.min_thumbnail_size = 64
        self.max_thumbnail_size = 512  # Can display at full 512px since generated at 512px
        raw_switch_threshold = settings.value(
            'masonry_list_switch_threshold', 150, type=int)
        self.column_switch_threshold = max(
            self.min_thumbnail_size,
            min(1024, int(raw_switch_threshold))
        )
        # Prevent rapid mode thrash (List <-> Masonry) when zooming near threshold.
        self._view_mode_hysteresis_px = 30
        self._view_mode_switch_cooldown_s = 0.35
        self._last_view_mode_switch_time = 0.0

        # Load saved zoom level or use default
        # Since thumbnails are generated at 512px, default to showing them at full size
        default_display_size = 512
        self.current_thumbnail_size = settings.value('image_list_thumbnail_size', default_display_size, type=int)
        self.current_thumbnail_size = max(self.min_thumbnail_size,
                                          min(self.max_thumbnail_size, self.current_thumbnail_size))
        self._target_thumbnail_size = int(self.current_thumbnail_size)

        # Seed startup mode so hysteresis honors the mode that was active on close.
        self._apply_startup_view_mode_seed()

        # If the actual height of the image is greater than 3 times the width,
        # the image will be scaled down to fit.
        self.setIconSize(QSize(self.current_thumbnail_size, self.current_thumbnail_size * 3))

        # Set initial view mode based on size
        self._update_view_mode()
        # QProxyStyle owns its base. Passing the shared application object
        # would reparent it to this view and delete it with the browser.
        scroll_track_style = ImageListScrollBarTrackStyle(QApplication.style().name())
        scroll_track_style.setParent(self)
        self.verticalScrollBar().setStyle(scroll_track_style)
        # Connect scrollbar events to detect dragging
        self.verticalScrollBar().sliderPressed.connect(self._on_scrollbar_pressed)
        self.verticalScrollBar().sliderReleased.connect(self._on_scrollbar_released)
        self.verticalScrollBar().sliderMoved.connect(self._on_scrollbar_slider_moved)
        self.verticalScrollBar().actionTriggered.connect(self._on_scrollbar_action_triggered)
        self.verticalScrollBar().rangeChanged.connect(self._on_scrollbar_range_changed)
        self.verticalScrollBar().installEventFilter(self)

        invert_selection_action = self.addAction('Invert Selection')
        invert_selection_action.setShortcut('Ctrl+I')
        invert_selection_action.triggered.connect(self.invert_selection)
        copy_tags_action = self.addAction('Copy Tags')
        copy_tags_action.setShortcut('Ctrl+C')
        copy_tags_action.triggered.connect(
            self.copy_selected_image_tags)
        paste_tags_action = self.addAction('Paste Tags')
        paste_tags_action.setShortcut('Ctrl+V')
        paste_tags_action.triggered.connect(
            self.paste_tags)
        self.copy_file_names_action = self.addAction('Copy File Name')
        self.copy_file_names_action.setShortcut('Ctrl+Alt+C')
        self.copy_file_names_action.triggered.connect(
            self.copy_selected_image_file_names)
        self.copy_paths_action = self.addAction('Copy Path')
        self.copy_paths_action.setShortcut('Ctrl+Shift+C')
        self.copy_paths_action.triggered.connect(
            self.copy_selected_image_paths)
        self.copy_generation_prompt_action = self.addAction('Copy Positive Prompt')
        self.copy_generation_prompt_action.triggered.connect(
            lambda: self.open_selected_generation_prompt(copy_on_load=True))
        self.view_generation_prompt_action = self.addAction('View Generation Prompt...')
        self.view_generation_prompt_action.triggered.connect(
            self.open_selected_generation_prompt)
        self.move_images_action = self.addAction('Move Images to...')
        self.move_images_action.setShortcut('Ctrl+M')
        self.move_images_action.triggered.connect(
            self.move_selected_images)
        self.copy_images_action = self.addAction('Copy Images to...')
        self.copy_images_action.setShortcut('Ctrl+Shift+M')
        self.copy_images_action.triggered.connect(
            self.copy_selected_images)
        self.duplicate_images_action = self.addAction('Duplicate Images')
        self.duplicate_images_action.setShortcut('Ctrl+D')
        self.duplicate_images_action.triggered.connect(
            self.duplicate_selected_images)
        self.delete_images_action = self.addAction('Delete Images')
        # Setting the shortcut to `Del` creates a conflict with tag deletion.
        self.delete_images_action.setShortcut('Ctrl+Del')
        self.delete_images_action.triggered.connect(
            self.delete_selected_images)
        self.open_selection_masonry_wall_action = self.addAction(
            'Open in Masonry Wall'
        )
        self.open_selection_masonry_wall_action.setShortcut('Ctrl+Shift+Return')
        self.open_selection_masonry_wall_action.triggered.connect(
            self.open_selected_items_in_masonry_wall
        )
        self.open_image_action = self.addAction('Open Image in Default App')
        self.open_image_action.setShortcut('Ctrl+O')
        self.open_image_action.triggered.connect(self.open_image)
        self.open_folder_action = self.addAction('Open on Windows Explorer')
        self.open_folder_action.setShortcut('Ctrl+E')
        self.open_folder_action.triggered.connect(self.open_folder)
        self.refresh_new_media_context_action = self.addAction('Refresh New Media')
        self.refresh_new_media_context_action.triggered.connect(
            self._refresh_new_media_from_context_menu
        )
        self.restore_backup_action = self.addAction('Restore from Backup')
        self.restore_backup_action.triggered.connect(self.restore_backup)

        self.context_menu = QMenu(self)
        self.context_menu.addAction('Select All Images', self.selectAll,
                                    shortcut='Ctrl+A')
        self.context_menu.addAction(invert_selection_action)
        self.context_menu.addSeparator()
        self.context_menu.addAction(copy_tags_action)
        self.context_menu.addAction(paste_tags_action)
        self.context_menu.addAction(self.copy_file_names_action)
        self.context_menu.addAction(self.copy_paths_action)
        self.context_menu.addAction(self.copy_generation_prompt_action)
        self.context_menu.addAction(self.view_generation_prompt_action)
        self.context_menu.addSeparator()
        self.context_menu.addAction(self.refresh_new_media_context_action)
        self.context_menu.addAction(self.move_images_action)
        self.context_menu.addAction(self.copy_images_action)
        self.context_menu.addAction(self.duplicate_images_action)
        self.context_menu.addAction(self.delete_images_action)
        self.context_menu.addAction(self.open_selection_masonry_wall_action)
        self.context_menu.addAction(self.open_image_action)
        self.context_menu.addAction(self.open_folder_action)
        self.context_menu.addSeparator()
        self.context_menu.addAction(self.restore_backup_action)
        self.selectionModel().selectionChanged.connect(
            self.update_context_menu_actions)
        self.selectionModel().selectionChanged.connect(
            self._on_selection_changed_cache)
        self.selectionModel().selectionChanged.connect(
            self._on_selection_history_changed)
        self.selectionModel().currentChanged.connect(
            self._remember_selected_global_index)
        self.selectionModel().currentChanged.connect(
            self._on_current_changed_cache)
        source_model.modelAboutToBeReset.connect(self._on_model_about_to_reset)
        source_model.modelReset.connect(self._on_model_reset_complete)
        source_model.modelAboutToBeReset.connect(self._clear_selection_cache)
        source_model.modelReset.connect(self._clear_selection_cache)
        self.update_context_menu_actions()
        self._selection_history_current = self._capture_selection_snapshot()

    @Slot()
    def _on_proxy_layout_reset(self):
        self._recalculate_masonry_if_needed("modelReset")

    def _reaction_feedback_anchor_rect(self, target_global: int | None = None) -> QRect:
        viewport_rect = self.viewport().rect()
        if not viewport_rect.isValid():
            return QRect()

        def _clip(rect: QRect) -> QRect:
            if not isinstance(rect, QRect) or not rect.isValid():
                return QRect()
            clipped = rect.intersected(viewport_rect)
            return clipped if clipped.isValid() else QRect()

        def _rect_for_global(global_index: int | None) -> QRect:
            if not (isinstance(global_index, int) and global_index >= 0):
                return QRect()
            if self.use_masonry:
                rect = self._selected_masonry_viewport_rect(int(global_index))
                clipped = _clip(rect)
                if clipped.isValid():
                    return clipped
                try:
                    painted = getattr(self, "_painted_hit_regions", None) or {}
                    snap_scroll = int(getattr(self, "_painted_hit_regions_scroll_offset", 0) or 0)
                    painted_rect = painted.get(int(global_index))
                    if isinstance(painted_rect, QRect) and painted_rect.isValid():
                        return _clip(painted_rect.translated(0, -snap_scroll))
                except Exception:
                    pass
                proxy_idx = self._proxy_index_from_global(int(global_index))
                if proxy_idx.isValid():
                    clipped = _clip(self.visualRect(proxy_idx))
                    if clipped.isValid():
                        return clipped
                return QRect()

            proxy_idx = self._proxy_index_from_global(int(global_index))
            if proxy_idx.isValid():
                clipped = _clip(self.visualRect(proxy_idx))
                if clipped.isValid():
                    return clipped
            return QRect()

        candidates: list[int] = []
        if isinstance(target_global, int) and target_global >= 0:
            candidates.append(int(target_global))

        try:
            exact_target = self._get_active_exact_target_global()
        except Exception:
            exact_target = None
        if isinstance(exact_target, int) and exact_target >= 0 and exact_target not in candidates:
            candidates.append(int(exact_target))

        stable_selected = getattr(self, "_selected_global_index", None)
        if isinstance(stable_selected, int) and stable_selected >= 0 and stable_selected not in candidates:
            candidates.append(int(stable_selected))

        for candidate in candidates:
            rect = _rect_for_global(candidate)
            if rect.isValid():
                return rect

        index = self.currentIndex()
        if not index.isValid():
            return QRect()
        return _clip(self.visualRect(index))

    def _position_reaction_feedback_overlay(self, target_global: int | None = None):
        overlay = getattr(self, "_reaction_feedback_overlay", None)
        if overlay is None or not overlay.isVisible():
            return False
        anchor_rect = self._reaction_feedback_anchor_rect(target_global=target_global)
        if not anchor_rect.isValid():
            return False
        changed = overlay.reposition(anchor_rect)
        overlay.raise_()
        return changed

    def show_reaction_feedback(
        self,
        kind: str,
        *,
        enabled: bool | None = None,
        stars: float | None = None,
        target_global: int | None = None,
    ):
        overlay = getattr(self, "_reaction_feedback_overlay", None)
        if overlay is None:
            return
        anchor_rect = self._reaction_feedback_anchor_rect(target_global=target_global)
        if not anchor_rect.isValid():
            return
        overlay.show_feedback(kind, enabled=enabled, stars=stars, anchor_rect=anchor_rect)

    def keyboardSearch(self, search: str):
        """Disable Qt type-to-select; typing should not jump the media list."""
        return

    @Slot(QItemSelection, QItemSelection)
    def _on_selection_changed_cache(self, selected: QItemSelection, deselected: QItemSelection):
        """Maintain a paint-safe snapshot of selected proxy rows."""
        virtual_list_active = bool(
            hasattr(self, "_virtual_list_is_active") and self._virtual_list_is_active()
        )
        model = self.model()
        try:
            for sel_range in deselected:
                if sel_range.left() <= 0 <= sel_range.right():
                    self._selected_rows_cache.difference_update(
                        range(sel_range.top(), sel_range.bottom() + 1)
                    )
                    if virtual_list_active and model is not None:
                        for row in range(sel_range.top(), sel_range.bottom() + 1):
                            proxy_index = model.index(row, 0)
                            global_idx = self._proxy_index_to_global_index(proxy_index)
                            if global_idx >= 0:
                                self._selected_global_rows_cache.discard(int(global_idx))
            for sel_range in selected:
                if sel_range.left() <= 0 <= sel_range.right():
                    self._selected_rows_cache.update(
                        range(sel_range.top(), sel_range.bottom() + 1)
                    )
                    if virtual_list_active and model is not None:
                        for row in range(sel_range.top(), sel_range.bottom() + 1):
                            proxy_index = model.index(row, 0)
                            global_idx = self._proxy_index_to_global_index(proxy_index)
                            if global_idx >= 0:
                                self._selected_global_rows_cache.add(int(global_idx))
        except Exception:
            # Keep stale cache rather than risking crashes in selection internals.
            pass

    @Slot(QModelIndex, QModelIndex)
    def _on_current_changed_cache(self, current: QModelIndex, previous: QModelIndex):
        """Cache current proxy row for paint without touching selection model."""
        virtual_list_active = bool(
            hasattr(self, "_virtual_list_is_active") and self._virtual_list_is_active()
        )
        if virtual_list_active:
            try:
                source_model = (
                    self.model().sourceModel()
                    if self.model() and hasattr(self.model(), "sourceModel")
                    else self.model()
                )
                mapped_global = (
                    self._proxy_index_to_global_index(current)
                    if current.isValid()
                    else -1
                )
                stable_global = getattr(self, "_selected_global_index", None)
                loading_pages = bool(getattr(source_model, "_loading_pages", set()))
                if (
                    loading_pages
                    and isinstance(stable_global, int)
                    and stable_global >= 0
                    and mapped_global >= 0
                    and int(mapped_global) != int(stable_global)
                ):
                    return
            except Exception:
                pass
        try:
            self._current_proxy_row_cache = current.row() if current.isValid() else -1
        except Exception:
            self._current_proxy_row_cache = -1
        if virtual_list_active:
            try:
                self._current_global_row_cache = (
                    self._proxy_index_to_global_index(current)
                    if current.isValid()
                    else -1
                )
            except Exception:
                self._current_global_row_cache = -1

    def eventFilter(self, obj, event):
        """Intercept scrollbar track clicks to offer quick page jump popup."""
        try:
            sb = self.verticalScrollBar()
            if obj is sb and event.type() == QEvent.Type.MouseButtonPress:
                if event.button() == Qt.MouseButton.LeftButton and self._should_prompt_page_jump_from_scroll_click(event):
                    self.show_go_to_page_dialog()
                    event.accept()
                    return True
        except Exception:
            pass
        return super().eventFilter(obj, event)

    def _should_prompt_page_jump_from_scroll_click(self, event) -> bool:
        """Return True when click is on scrollbar groove (not handle/buttons)."""
        # Keep plain List mode native scrollbar interactions (track/page-step + drag).
        if not getattr(self, "use_masonry", False):
            return False

        sb = self.verticalScrollBar()
        if sb.maximum() <= 0:
            return False

        try:
            pos = event.position().toPoint()
        except Exception:
            pos = event.pos()

        from PySide6.QtWidgets import QStyleOptionSlider
        opt = QStyleOptionSlider()
        sb.initStyleOption(opt)
        style = sb.style()

        slider_rect = style.subControlRect(QStyle.CC_ScrollBar, opt, QStyle.SC_ScrollBarSlider, sb)
        if slider_rect.isValid() and slider_rect.contains(pos):
            return False

        add_line_rect = style.subControlRect(QStyle.CC_ScrollBar, opt, QStyle.SC_ScrollBarAddLine, sb)
        if add_line_rect.isValid() and add_line_rect.contains(pos):
            return False

        sub_line_rect = style.subControlRect(QStyle.CC_ScrollBar, opt, QStyle.SC_ScrollBarSubLine, sb)
        if sub_line_rect.isValid() and sub_line_rect.contains(pos):
            return False

        # Ignore clicks while dragging/previewing to keep drag physics intact.
        if getattr(self, "_scrollbar_dragging", False) or getattr(self, "_drag_preview_mode", False):
            return False

        return True

    @Slot()
    def _clear_selection_cache(self):
        self._selected_rows_cache.clear()
        self._selected_global_rows_cache.clear()
        self._current_proxy_row_cache = -1
        self._current_global_row_cache = -1

    @Slot()
    def _on_model_about_to_reset(self):
        import time as _t

        source_model = (
            self.model().sourceModel()
            if self.model() and hasattr(self.model(), 'sourceModel')
            else self.model()
        )
        self._preserve_masonry_during_reset = bool(
            getattr(source_model, '_metadata_filter_refresh_in_progress', False)
        )

        self._selection_model_epoch += 1
        try:
            self._get_masonry_incremental_service().invalidate("model_reset")
        except Exception:
            pass
        self._model_resetting = True
        pending_until = float(getattr(self, "_pending_targeted_relocation_until", 0.0) or 0.0)
        pending_restore_live = _t.time() <= pending_until
        pending_target_global = (
            getattr(self, "_pending_targeted_relocation_target_global", None)
            if pending_restore_live else
            None
        )
        pending_target_page = (
            getattr(self, "_pending_targeted_relocation_target_page", None)
            if pending_restore_live else
            None
        )
        pending_reason = (
            getattr(self, "_pending_targeted_relocation_reason", None)
            if pending_restore_live else
            None
        )
        # Reset strict/domain anchors so folder switches don't inherit stale
        # virtual heights or edge snaps from the previous dataset.
        self._pending_edge_snap = None
        self._pending_edge_snap_until = 0.0
        self._stick_to_edge = None
        self._drag_release_anchor_idx = None
        self._drag_release_anchor_until = 0.0
        self._drag_release_anchor_active = False
        self._drag_scroll_max_baseline = 0
        self._drag_target_page = None
        self._release_page_lock_page = None
        self._release_page_lock_until = 0.0
        self._strict_virtual_avg_height = 0.0
        self._strict_masonry_avg_h = 0.0
        self._strict_drag_frozen_max = 0
        self._strict_drag_frozen_until = 0.0
        self._strict_scroll_max_floor = 0
        self._strict_enrich_wait_signature = None
        self._strict_enrich_wait_count = 0
        self._strict_drag_live_fraction = 0.0
        if pending_restore_live and isinstance(pending_target_global, int) and pending_target_global >= 0:
            self._restore_target_page = int(pending_target_page) if isinstance(pending_target_page, int) else None
            self._restore_target_global_index = int(pending_target_global)
            self._restore_anchor_until = max(
                float(getattr(self, "_restore_anchor_until", 0.0) or 0.0),
                pending_until,
            )
            self._selected_global_index = int(pending_target_global)
            self._selected_global_lock_value = int(pending_target_global)
            self._selected_global_lock_until = max(
                float(getattr(self, "_selected_global_lock_until", 0.0) or 0.0),
                pending_until,
            )
        else:
            self._restore_target_page = None
            self._restore_target_global_index = None
            self._restore_anchor_until = 0.0
        self._pending_explicit_jump_kind = None
        self._last_explicit_jump_kind = None
        self._last_explicit_jump_target_global = None
        self._last_explicit_jump_until = 0.0
        self._exact_jump_settle_target_global = None
        self._exact_jump_settle_until = 0.0
        self._exact_jump_settle_stable_hits = 0
        self._exact_jump_settle_token = 0
        self._exact_jump_settle_connected = False
        self._pending_target_reflow_guide_snapshot = None
        self._last_reflow_guide_target_global = None
        self._last_reflow_guide_end_rect = QRect()
        self._last_reflow_guide_time = 0.0
        mw = self.window()
        if (
            mw is not None
            and hasattr(mw, "_restore_in_progress")
            and hasattr(mw, "_restore_target_global_rank")
        ):
            if pending_restore_live and isinstance(pending_target_global, int) and pending_target_global >= 0:
                mw._restore_in_progress = True
                mw._restore_target_global_rank = int(pending_target_global)
            else:
                mw._restore_in_progress = False
                mw._restore_target_global_rank = -1
        self._resize_anchor_page = None
        self._resize_anchor_target_global = None
        self._resize_anchor_until = 0.0
        self._idle_anchor_target_global = None
        self._idle_anchor_until = 0.0
        if pending_restore_live and isinstance(pending_target_page, int) and pending_target_page >= 0:
            self._current_page = int(pending_target_page)
        else:
            self._current_page = 0
            self._selected_global_lock_until = 0.0
            self._selected_global_lock_value = None
            self._last_stable_scroll_value = 0
        if not self._preserve_masonry_during_reset:
            self._masonry_items = []
            self._masonry_total_height = 0
        self._masonry_index_map = None
        self._painted_hit_regions = {}
        self._painted_hit_regions_time = 0.0
        self._painted_hit_regions_scroll_offset = 0
        self._last_masonry_window_signature = None
        if not pending_restore_live and not self._preserve_masonry_during_reset:
            sb = self.verticalScrollBar()
            prev_block = sb.blockSignals(True)
            try:
                sb.setRange(0, 0)
                sb.setValue(0)
            finally:
                sb.blockSignals(prev_block)
        self._clear_selection_cache()

    @Slot()
    def _on_model_reset_complete(self):
        self._model_resetting = False
        self._clear_selection_cache()
        if self._preserve_masonry_during_reset:
            self._last_masonry_window_signature = None
            self.viewport().update()
            QTimer.singleShot(
                0,
                lambda: self._recalculate_masonry_if_needed("layoutChanged"),
            )

    @Slot()
    def _on_filter_changed(self):
        # Filtering can radically change which items are present even if the
        # viewport and loaded page tuple look the same, so force a fresh
        # masonry pass instead of reusing the previous window signature.
        self._last_masonry_window_signature = None
        self._recalculate_masonry_if_needed("filter_changed")

    @Slot(QModelIndex, QModelIndex)
    def _remember_selected_global_index(self, current: QModelIndex, previous: QModelIndex):
        """Track selection by global index so buffered row insertions can't remap it."""
        if not current.isValid():
            return
        # Ignore transient remaps while masonry is being recalculated.
        if self.use_masonry and (
            getattr(self, '_masonry_calculating', False)
            or (hasattr(self, '_resize_timer') and self._resize_timer.isActive())
        ):
            return
        # Post-click freeze: user's deliberate click owns the selection.
        import time as _t
        if _t.time() < float(getattr(self, '_user_click_selection_frozen_until', 0.0) or 0.0):
            return
        try:
            proxy_model = self.model()
            source_model = (
                proxy_model.sourceModel()
                if proxy_model and hasattr(proxy_model, "sourceModel")
                else proxy_model
            )
            restore_until = float(getattr(self, '_restore_anchor_until', 0.0) or 0.0)
            restore_target = getattr(self, '_restore_target_global_index', None)
            if (
                self.use_masonry
                and _t.time() < restore_until
                and isinstance(restore_target, int)
                and restore_target >= 0
            ):
                self._selected_global_index = int(restore_target)
                return
            exact_jump_active = False
            exact_jump_target = None
            try:
                jump_kind = getattr(self, '_last_explicit_jump_kind', None)
                jump_until = float(getattr(self, '_last_explicit_jump_until', 0.0) or 0.0)
                jump_target = getattr(self, '_last_explicit_jump_target_global', None)
                if (
                    jump_kind == "index_input"
                    and _t.time() < jump_until
                    and isinstance(jump_target, int)
                    and jump_target >= 0
                ):
                    exact_jump_active = True
                    exact_jump_target = int(jump_target)
            except Exception:
                exact_jump_active = False
                exact_jump_target = None
            virtual_list_active = bool(
                hasattr(self, "_virtual_list_is_active")
                and self._virtual_list_is_active(source_model)
            )
            # During/after drag-jump, keep stable selected global until a
            # deliberate user action (click/keyboard navigation) releases it.
            lock_until = float(getattr(self, '_selected_global_lock_until', 0.0) or 0.0)
            if _t.time() < lock_until:
                locked = getattr(self, '_selected_global_lock_value', None)
                if isinstance(locked, int) and locked >= 0:
                    self._selected_global_index = int(locked)
                return

            # While dragging/previewing, currentIndex can transiently point to
            # stale proxy rows from a different loaded window; keep stable global.
            if (
                self.use_masonry
                and (
                    getattr(self, '_scrollbar_dragging', False)
                    or getattr(self, '_drag_preview_mode', False)
                )
            ):
                return

            # If buffered pages are actively loading and the proxy row didn't
            # actually change, this currentChanged is usually a remap churn signal.
            loading_pages_nonempty = False
            if source_model and hasattr(source_model, '_loading_pages'):
                try:
                    loading_pages_nonempty = bool(source_model._loading_pages)
                except Exception:
                    loading_pages_nonempty = False
            if (
                self.use_masonry
                and loading_pages_nonempty
                and previous.isValid()
                and current.isValid()
                and current.row() == previous.row()
            ):
                return

            src_idx = (
                proxy_model.mapToSource(current)
                if proxy_model and hasattr(proxy_model, "mapToSource")
                else current
            )
            if not src_idx.isValid():
                return
            if source_model and hasattr(source_model, "get_global_index_for_row"):
                global_idx = source_model.get_global_index_for_row(src_idx.row())
            else:
                global_idx = src_idx.row()
            if isinstance(global_idx, int) and global_idx >= 0:
                if exact_jump_active and int(global_idx) != int(exact_jump_target):
                    return
                prev_global = getattr(self, '_selected_global_index', None)
                enrichment_running = bool(
                    source_model is not None
                    and getattr(source_model, '_paginated_mode', False)
                    and getattr(source_model, '_enrichment_running', False)
                )
                if (
                    virtual_list_active
                    and isinstance(prev_global, int)
                    and prev_global >= 0
                ):
                    # In virtual list mode, currentIndex is still a volatile
                    # loaded-row handle. During page-window churn, do not let a
                    # remapped proxy row replace the stable selected global.
                    if int(global_idx) != int(prev_global):
                        if (
                            loading_pages_nonempty
                            or (
                                previous.isValid()
                                and current.isValid()
                                and current.row() == previous.row()
                            )
                        ):
                            return
                if (
                    self.use_masonry
                    and isinstance(prev_global, int)
                    and prev_global >= 0
                    and getattr(self, '_mouse_scrolling', False)
                    and int(global_idx) != int(prev_global)
                ):
                    return
                if (
                    self.use_masonry
                    and isinstance(prev_global, int)
                    and prev_global >= 0
                    and int(global_idx) != int(prev_global)
                    and enrichment_running
                ):
                    try:
                        self._schedule_rebind_current_index_to_selected_global()
                    except Exception:
                        pass
                    return
                # Buffered remap guard: while pages are still loading, ignore
                # suspicious large jumps that are not explicit user intent.
                if self.use_masonry and loading_pages_nonempty and source_model and hasattr(source_model, 'PAGE_SIZE'):
                    try:
                        page_size = int(getattr(source_model, 'PAGE_SIZE', 1000) or 1000)
                        if isinstance(prev_global, int) and prev_global >= 0:
                            if abs(int(global_idx) - int(prev_global)) > max(1000, page_size * 2):
                                return
                    except Exception:
                        pass
                self._selected_global_index = global_idx
        except Exception:
            pass

__all__ = ["ImageListView"]
