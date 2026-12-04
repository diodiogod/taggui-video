"""Manager for connecting signals in main window."""

from pathlib import Path

from PySide6.QtCore import Qt, Slot, QModelIndex, QTimer
from widgets.image_viewer import ImageMarking
from utils.settings import settings
from utils.latest_task import LatestTask
from utils.tag_count_loader import prepare_tag_counts

class SignalManager:
    """Manages signal connections for main window."""

    def __init__(self, main_window):
        """Initialize signal manager."""
        self.main_window = main_window
        self._tag_count_task = LatestTask(main_window, name='tag-counts')
        self._tag_count_task.completed.connect(self._accept_tag_counts)

    def connect_all_signals(self):
        """Connect all signals for main window components."""
        self.connect_toolbar_signals()
        self.connect_image_list_signals()
        self.connect_image_tags_editor_signals()
        self.connect_all_tags_editor_signals()
        self.connect_auto_captioner_signals()
        self.connect_auto_markings_signals()
        self.connect_pipeline_signals()
        self.connect_video_controls_signals()

    def connect_toolbar_signals(self):
        """Connect toolbar-related signals."""
        toolbar_manager = self.main_window.toolbar_manager
        image_viewer = self.main_window.image_viewer

        for toolbar in toolbar_manager.get_toolbars():
            toolbar.visibilityChanged.connect(
                lambda _visible, tm=toolbar_manager: self.main_window.menu_manager.toggle_toolbar_action.setChecked(
                    tm.any_toolbar_visible()
                )
            )
        self.main_window.menu_manager.toggle_toolbar_action.setChecked(
            toolbar_manager.any_toolbar_visible()
        )

        image_viewer.zoom.connect(self.main_window.zoom)
        toolbar_manager.main_viewer_controls_host_toggle_action.triggered.connect(
            self.main_window.toggle_main_viewer_controls_attachment
        )
        if getattr(toolbar_manager, 'reaction_controls_host_toggle_action', None) is not None:
            toolbar_manager.reaction_controls_host_toggle_action.triggered.connect(
                self.main_window.toggle_reaction_controls_attachment
            )
        toolbar_manager.zoom_fit_best_action.triggered.connect(
            lambda: (
                self.main_window.image_viewer.clear_saved_double_click_detail_zoom(),
                self.main_window.image_viewer.zoom_fit(),
            ))
        toolbar_manager.zoom_in_action.triggered.connect(
            lambda: self.main_window.image_viewer.zoom_in())
        toolbar_manager.zoom_original_action.triggered.connect(
            lambda: (
                self.main_window.image_viewer.clear_saved_double_click_detail_zoom(),
                self.main_window.image_viewer.zoom_original(),
            ))
        toolbar_manager.zoom_out_action.triggered.connect(
            lambda: self.main_window.image_viewer.zoom_out())
        if getattr(toolbar_manager, 'previous_media_action', None) is not None:
            toolbar_manager.previous_media_action.triggered.connect(
                self.main_window.go_to_previous_image
            )
        if getattr(toolbar_manager, 'next_media_action', None) is not None:
            toolbar_manager.next_media_action.triggered.connect(
                self.main_window.go_to_next_image
            )
        if getattr(toolbar_manager, 'main_viewer_fullscreen_action', None) is not None:
            toolbar_manager.main_viewer_fullscreen_action.triggered.connect(
                lambda: self.main_window.toggle_viewer_fullscreen(self.main_window.image_viewer)
            )
        if toolbar_manager.zoom_follow_mode_action is not None:
            toolbar_manager.zoom_follow_mode_action.triggered.connect(
                self.main_window.cycle_main_viewer_zoom_follow_mode)
        self._connect_reaction_controls(
            toolbar_manager.rating_widget,
            toolbar_manager.love_button,
            toolbar_manager.bomb_button,
        )
        reaction_overlay = getattr(self.main_window, '_reaction_controls_overlay', None)
        self._connect_reaction_controls(
            getattr(reaction_overlay, 'rating_widget', None),
            getattr(reaction_overlay, 'love_button', None),
            getattr(reaction_overlay, 'bomb_button', None),
        )
        menu_manager = getattr(self.main_window, 'menu_manager', None)
        self._connect_reaction_controls(
            getattr(menu_manager, 'rating_widget', None),
            getattr(menu_manager, 'love_button', None),
            getattr(menu_manager, 'bomb_button', None),
        )

        toolbar_manager.add_action_group.triggered.connect(
            lambda action: image_viewer.add_marking(
                ImageMarking.NONE if not action.isChecked() else
                ImageMarking.CROP if action == toolbar_manager.add_crop_action else
                ImageMarking.HINT if action == toolbar_manager.add_hint_action else
                ImageMarking.EXCLUDE if action == toolbar_manager.add_exclude_action else
                ImageMarking.INCLUDE))

        image_viewer.marking.connect(lambda marking:
            toolbar_manager.add_crop_action.setChecked(True) if marking == ImageMarking.CROP else
            toolbar_manager.add_hint_action.setChecked(True) if marking == ImageMarking.HINT else
            toolbar_manager.add_exclude_action.setChecked(True) if marking == ImageMarking.EXCLUDE else
            toolbar_manager.add_include_action.setChecked(True) if marking == ImageMarking.INCLUDE else
            toolbar_manager.add_action_group.checkedAction() and
                toolbar_manager.add_action_group.checkedAction().setChecked(False))

        image_viewer.scene.selectionChanged.connect(lambda:
            self.main_window.is_running and toolbar_manager.add_toggle_marking_action.setEnabled(
                image_viewer.get_selected_type() not in [ImageMarking.NONE,
                                                              ImageMarking.CROP]))

        image_viewer.accept_crop_addition.connect(toolbar_manager.add_crop_action.setEnabled)
        # Keep the split button available for folder-wide cropping while only
        # disabling the menu's current-file entry when this image has no crop.
        image_viewer.accept_crop_addition.connect(
            lambda can_add: toolbar_manager.apply_crop_current_action.setEnabled(not can_add))
        toolbar_manager.apply_crop_btn.clicked.connect(image_viewer.apply_crop_to_file)
        toolbar_manager.apply_crop_current_action.triggered.connect(
            image_viewer.apply_crop_to_file)
        toolbar_manager.apply_crop_all_action.triggered.connect(
            image_viewer.apply_all_crops_to_folder)

        image_viewer.scene.selectionChanged.connect(lambda:
            self.main_window.is_running and toolbar_manager.delete_marking_action.setEnabled(
                image_viewer.get_selected_type() != ImageMarking.NONE))

        toolbar_manager.delete_marking_action.triggered.connect(lambda: image_viewer.delete_markings())
        toolbar_manager.add_show_marking_action.toggled.connect(image_viewer.show_marking)
        toolbar_manager.add_show_marking_action.toggled.connect(toolbar_manager.add_action_group.setEnabled)
        toolbar_manager.add_show_marking_action.toggled.connect(lambda toggled:
                toolbar_manager.add_toggle_marking_action.setEnabled(toggled and
                    image_viewer.get_selected_type() != ImageMarking.NONE))
        toolbar_manager.add_show_marking_action.toggled.connect(toolbar_manager.add_show_labels_action.setEnabled)
        toolbar_manager.add_show_marking_action.toggled.connect(toolbar_manager.add_show_marking_latent_action.setEnabled)
        toolbar_manager.add_toggle_marking_action.triggered.connect(lambda: image_viewer.change_marking())
        toolbar_manager.add_show_labels_action.toggled.connect(image_viewer.show_label)
        toolbar_manager.show_ideogram_caption_action.toggled.connect(
            image_viewer.set_ideogram_caption_overlays_visible
        )
        toolbar_manager.add_show_marking_latent_action.toggled.connect(image_viewer.show_marking_latent)

        # Rating stars
        image_viewer.rating_changed.connect(
            lambda *_args: self.main_window._sync_rating_controls_from_viewer(image_viewer)
        )
        image_viewer.reaction_flags_changed.connect(
            lambda *_args: self.main_window._sync_rating_controls_from_viewer(image_viewer)
        )
        image_viewer.zoom_follow_mode_changed.connect(
            lambda mode: self.main_window.sync_zoom_follow_mode_button(image_viewer)
        )

    def _connect_reaction_controls(self, rating_widget, love_button, bomb_button):
        """Connect one set of rating/reaction widgets to the shared handlers."""
        if rating_widget is not None:
            rating_widget.rating_selected.connect(
                lambda stars, event: self.main_window.set_rating(float(stars) / 5.0, True, event)
            )
        if love_button is not None:
            love_button.filter_requested.connect(
                self.main_window.apply_reaction_filter
            )
            love_button.toggled.connect(
                lambda checked: self.main_window.set_reactions(
                    bool(checked),
                    None,
                    True,
                    changed_kind='love',
                )
            )
        if bomb_button is not None:
            bomb_button.filter_requested.connect(
                self.main_window.apply_reaction_filter
            )
            bomb_button.toggled.connect(
                lambda checked: self.main_window.set_reactions(
                    None,
                    bool(checked),
                    True,
                    changed_kind='bomb',
                )
            )

    def connect_image_list_signals(self):
        """Connect image list-related signals."""
        image_list = self.main_window.image_list
        image_list_model = self.main_window.image_list_model
        proxy_image_list_model = self.main_window.proxy_image_list_model
        image_tags_editor = self.main_window.image_tags_editor
        tag_counter_model = self.main_window.tag_counter_model
        image_list_selection_model = self.main_window.image_list_selection_model
        image_viewer = self.main_window.image_viewer
        menu_manager = self.main_window.menu_manager

        image_list.filter_line_edit.textChanged.connect(
            self.main_window.set_image_list_filter)
        image_list.filter_line_edit.apply_requested.connect(
            self.main_window.apply_image_list_filter_now)
        image_list.media_type_combo_box.currentTextChanged.connect(
            lambda _: self.main_window.delayed_filter())
        image_list_selection_model.currentChanged.connect(
            self.main_window.save_image_index)
        def safe_update_index_label(current, previous):
            if self.main_window._should_suppress_transient_drag_selection(current):
                return
            image_list.update_image_index_label(current)
        image_list_selection_model.currentChanged.connect(
            safe_update_index_label)
        def safe_load_image(current, previous):
            try:
                if self.main_window._should_suppress_transient_restore_index(current):
                    return
                if self.main_window._should_suppress_transient_drag_selection(current):
                    return
                if current.isValid():
                    # Keep lightweight metadata panels synchronized even while
                    # the viewer ignores post-click masonry remap churn.
                    self.main_window.ideogram_caption_editor.load_media(
                        current.data(Qt.ItemDataRole.UserRole)
                    )
                # Post-click freeze: ignore recalc-driven selection mutations.
                import time as _t
                view = self.main_window.image_list.list_view
                if _t.time() < float(getattr(view, '_user_click_selection_frozen_until', 0.0) or 0.0):
                    return
                if current.isValid():
                    self.main_window.get_selection_target_viewer().load_image(current)
            except Exception as e:
                print(f"[SIGNAL] ERROR in currentChanged->load_image: {e}")
                import traceback
                traceback.print_exc()

        image_list_selection_model.currentChanged.connect(safe_load_image)
        def safe_load_tags(current, previous):
            if self.main_window._should_suppress_transient_drag_selection(current):
                return
            import time as _t
            view = self.main_window.image_list.list_view
            if _t.time() < float(getattr(view, '_user_click_selection_frozen_until', 0.0) or 0.0):
                return
            image_tags_editor.load_image_tags(current)
        image_list_selection_model.currentChanged.connect(safe_load_tags)
        image_list_selection_model.selectionChanged.connect(
            lambda *_: self.main_window._sync_rating_controls_from_context()
        )
        image_list_selection_model.currentChanged.connect(
            self.main_window._sync_rating_controls_from_context
        )
        image_list_model.modelReset.connect(self._update_tag_counts)
        image_list_model.modelReset.connect(self._update_delete_button_visibility)
        image_list_model.enrichment_tags_updated.connect(self._update_tag_counts)
        image_list_model.dataChanged.connect(self._refresh_tags_for_data_change)
        def refresh_viewer_on_data_change(start: QModelIndex, end: QModelIndex, roles):
            """Reload viewer only for the live current selection to avoid stale-index crashes."""
            if roles and all(role == Qt.ItemDataRole.DecorationRole for role in roles):
                return  # Thumbnail readiness does not change the opened media.
            try:
                target_viewer = self.main_window.get_selection_target_viewer()
                if target_viewer is None:
                    return
                if getattr(target_viewer, "inhibit_reload_image", False):
                    return
                if getattr(target_viewer, "_viewer_model_resetting", False):
                    return
                current = image_list_selection_model.currentIndex()
                if not current.isValid():
                    return
                if current.model() is not proxy_image_list_model:
                    return
                source_current = proxy_image_list_model.mapToSource(current)
                if (
                    source_current.isValid()
                    and start.isValid()
                    and end.isValid()
                    and start.row() <= source_current.row() <= end.row()
                ):
                    image = current.data(Qt.ItemDataRole.UserRole)
                    target_viewer.load_image(current, False)
                    self.main_window.ideogram_caption_editor.load_media(image)
                    self.main_window.image_tags_editor.reload_ideogram_caption_for_current_image()
            except Exception as e:
                print(f"[SIGNAL] ERROR in dataChanged->load_image: {e}")

        image_list_model.dataChanged.connect(refresh_viewer_on_data_change)
        image_list_model.sidecar_reaction_migration_applied.connect(
            lambda _count: self.main_window._refresh_reaction_sort_if_active()
        )
        image_list_model.update_undo_and_redo_actions_requested.connect(
            menu_manager.update_undo_and_redo_actions)
        image_list_model.ideogram_sidecars_restored.connect(
            self._refresh_current_ideogram_after_history_restore
        )
        image_list_model.image_history_restored.connect(
            lambda paths, model=image_list_model:
                self._refresh_current_image_after_history_restore(paths, model)
        )
        image_list_model.total_count_changed.connect(
            lambda _count: image_list.update_image_index_label(
                image_list.list_view.currentIndex()))
        proxy_image_list_model.filter_changed.connect(
            lambda: image_list.update_image_index_label(
                image_list.list_view.currentIndex()))
        proxy_image_list_model.filter_changed.connect(
            self._update_filtered_tag_counts)
        proxy_image_list_model.filter_changed.connect(
            self.main_window.refresh_tag_search_highlights)
        # Connect deletion marking signals
        image_list.deletion_marking_changed.connect(self._update_delete_button_visibility)

        image_list.list_view.directory_reload_requested.connect(
            self.main_window.reload_directory)
        image_list.directory_reload_requested.connect(
            self.main_window.reload_directory)
        image_list.list_view.tags_paste_requested.connect(
            image_list_model.add_tags)
        image_list.visibilityChanged.connect(
            lambda: menu_manager.toggle_image_list_action.setChecked(
                image_list.isVisible()))
        image_viewer.crop_changed.connect(image_list.list_view.show_crop_size)
        image_viewer.directory_reload_requested.connect(
            self.main_window.reload_directory)

    def connect_image_tags_editor_signals(self):
        """Connect image tags editor-related signals."""
        image_tag_list_model = self.main_window.image_tag_list_model
        image_tags_editor = self.main_window.image_tags_editor
        image_list_model = self.main_window.image_list_model
        menu_manager = self.main_window.menu_manager

        image_tag_list_model.modelReset.connect(self.main_window.update_image_tags)
        image_tag_list_model.dataChanged.connect(self.main_window.update_image_tags)
        image_tag_list_model.rowsMoved.connect(self.main_window.update_image_tags)
        image_tags_editor.caption_workspace_changed.connect(
            self.main_window.update_caption_workspace
        )
        image_tags_editor.visibilityChanged.connect(
            lambda: menu_manager.toggle_image_tags_editor_action.setChecked(
                image_tags_editor.isVisible()))
        image_tags_editor.tag_input_box.tags_addition_requested.connect(
            image_list_model.add_tags)
        image_tags_editor.ideogram_element_selected.connect(
            self.main_window.ideogram_caption_editor.focus_element_from_caption_panel
        )
        image_tags_editor.ideogram_element_text_changed.connect(
            self.main_window.ideogram_caption_editor.update_element_text_from_caption_panel
        )
        image_tags_editor.ideogram_element_type_change_requested.connect(
            self.main_window.ideogram_caption_editor.change_element_type_from_overlay
        )
        image_tags_editor.ideogram_element_move_requested.connect(
            self.main_window.ideogram_caption_editor.move_element_from_caption_panel
        )
        image_tags_editor.ideogram_elements_delete_requested.connect(
            self.main_window.ideogram_caption_editor.delete_elements_from_caption_panel
        )
        image_tags_editor.ideogram_json_text_changed.connect(
            self.main_window.ideogram_caption_editor.update_json_from_caption_panel
        )
        image_tags_editor.ideogram_global_field_changed.connect(
            self.main_window.ideogram_caption_editor.update_global_field_from_caption_panel
        )
        image_tags_editor.ideogram_region_add_requested.connect(
            self.main_window.ideogram_caption_editor.add_region_from_caption_panel
        )
        image_tags_editor.ideogram_caption_create_requested.connect(
            self.main_window.ideogram_caption_editor.create_caption_from_caption_panel
        )
        image_tags_editor.ideogram_editor_open_requested.connect(
            self.main_window.ideogram_caption_editor.show_from_caption_panel
        )

    def connect_all_tags_editor_signals(self):
        """Connect all tags editor-related signals."""
        all_tags_editor = self.main_window.all_tags_editor
        image_list = self.main_window.image_list
        tag_counter_model = self.main_window.tag_counter_model
        image_list_model = self.main_window.image_list_model
        menu_manager = self.main_window.menu_manager

        all_tags_editor.clear_filter_button.clicked.connect(
            image_list.filter_line_edit.clear)
        image_list.filter_line_edit.textChanged.connect(
            all_tags_editor.update_clear_filter_button_visibility)
        tag_counter_model.tags_renaming_requested.connect(
            image_list_model.rename_tags)
        tag_counter_model.tags_renaming_requested.connect(
            image_list.filter_line_edit.clear)
        tag_counter_model.tags_renaming_requested.connect(
            self.main_window.apply_image_list_filter_now)
        all_tags_editor.all_tags_list.image_list_filter_requested.connect(
            self.main_window.set_image_list_filter_text)
        all_tags_editor.all_tags_list.tag_addition_requested.connect(
            self.main_window.add_tag_to_selected_images)
        all_tags_editor.all_tags_list.tags_deletion_requested.connect(
            image_list_model.delete_tags)
        all_tags_editor.all_tags_list.tags_deletion_requested.connect(
            image_list.filter_line_edit.clear)
        all_tags_editor.all_tags_list.tags_deletion_requested.connect(
            self.main_window.apply_image_list_filter_now)
        all_tags_editor.visibilityChanged.connect(
            lambda: menu_manager.toggle_all_tags_editor_action.setChecked(
                all_tags_editor.isVisible()))
        all_tags_editor.update_clear_filter_button_visibility(
            image_list.filter_line_edit.text())

    def connect_auto_captioner_signals(self):
        """Connect auto captioner-related signals."""
        auto_captioner = self.main_window.auto_captioner
        image_list_model = self.main_window.image_list_model
        image_tags_editor = self.main_window.image_tags_editor
        menu_manager = self.main_window.menu_manager

        def apply_generated_caption(image_reference, caption, tags):
            # Remote/other captioners report connection and empty-response
            # failures as an empty caption plus the image's unchanged tags.
            # Treat that as a failed item: never rewrite it or apply the
            # optional "exclude after first" projection when no new caption
            # was actually produced.
            generated_caption = str(caption or '').strip()
            current_image = image_list_model.resolve_image_reference(
                image_reference
            )
            if not generated_caption or (
                current_image is not None
                and list(tags or []) == list(getattr(current_image, 'tags', []))
            ):
                return
            image_list_model.record_streaming_paginated_tag_history(
                image_reference
            )
            image_list_model.update_image_tags(
                image_reference,
                tags,
                refresh_filter=False,
                refresh_view=False,
            )
            if getattr(
                auto_captioner,
                'caption_exclude_tags_after_first_for_current_run',
                False,
            ):
                image_list_model.exclude_tags_after_first(
                    [image_reference],
                    refresh_view=False,
                )

        auto_captioner.caption_generated.connect(apply_generated_caption)
        def reload_generated_tags_if_loaded(image_reference, *_):
            # Captioning runs can process many images in the background.  Do
            # not replace the tag panel contents for each completed image;
            # refresh only when the completed image is the one currently open
            # in the editor.
            current_reference = getattr(image_tags_editor, 'image_reference', None)
            resolver = getattr(image_list_model, 'resolve_image_reference', None)
            generated_image = (
                resolver(image_reference)
                if callable(resolver) else image_reference
            )
            if current_reference is not None and generated_image is not None:
                try:
                    if Path(current_reference.path) != Path(generated_image.path):
                        return
                except (AttributeError, TypeError, ValueError):
                    pass
            stable_loader = getattr(
                image_tags_editor,
                'load_image_tags_for_reference',
                None,
            )
            if callable(stable_loader):
                stable_loader(image_reference)
                return
            image_index = image_list_model.get_loaded_index_for_reference(
                image_reference
            )
            if image_index.isValid():
                image_tags_editor.reload_image_tags_if_changed(
                    image_index,
                    image_index,
                )

        auto_captioner.caption_generated.connect(
            reload_generated_tags_if_loaded
        )
        auto_captioner.captioning_thread_finished.connect(
            image_list_model.refresh_after_caption_batch
        )
        auto_captioner.structured_caption_generated.connect(
            lambda image_index, _caption:
            self.main_window.ideogram_caption_editor.reload_generated_caption(
                image_index.data(Qt.ItemDataRole.UserRole)
            )
        )
        auto_captioner.structured_caption_generated.connect(
            lambda *_: self.main_window.image_viewer.refresh_ideogram_caption_overlays()
        )
        auto_captioner.structured_caption_generated.connect(
            lambda *_: image_tags_editor.reload_ideogram_caption_for_current_image()
        )
        auto_captioner.structured_caption_generated.connect(
            lambda image_index, _caption:
            image_list_model.refresh_ideogram_caption_index_for_image(
                image_index.data(Qt.ItemDataRole.UserRole)
            )
        )
        auto_captioner.visibilityChanged.connect(
            lambda: menu_manager.toggle_auto_captioner_action.setChecked(
                auto_captioner.isVisible()))

    def connect_auto_markings_signals(self):
        """Connect auto markings-related signals."""
        auto_markings = self.main_window.auto_markings
        menu_manager = self.main_window.menu_manager

        auto_markings.visibilityChanged.connect(
            lambda: menu_manager.toggle_auto_markings_action.setChecked(
                auto_markings.isVisible()))
        self.main_window.ideogram_caption_editor.visibilityChanged.connect(
            lambda:
            menu_manager.toggle_ideogram_caption_editor_action.setChecked(
                self.main_window.ideogram_caption_editor.isVisible()
            )
        )
        self.main_window.ideogram_caption_editor.visibilityChanged.connect(
            lambda visible:
            self.main_window.ideogram_caption_editor.load_media(
                self.main_window.image_viewer.proxy_image_index.data(
                    Qt.ItemDataRole.UserRole
                )
                if self.main_window.image_viewer.proxy_image_index.isValid()
                else None
            )
            if visible else None
        )
        self.main_window.ideogram_caption_editor.caption_saved.connect(
            lambda *_: self.main_window.image_tags_editor.reload_ideogram_caption_for_current_image()
        )
        self.main_window.ideogram_caption_editor.caption_saved.connect(
            lambda *_:
            self.main_window.image_list_model.refresh_ideogram_caption_index_for_image(
                self.main_window.ideogram_caption_editor.current_image
            )
        )

    def connect_pipeline_signals(self):
        pipeline_editor = self.main_window.pipeline_editor
        pipeline_editor.visibilityChanged.connect(
            lambda visible:
            self.main_window.menu_manager.toggle_pipeline_editor_action.setChecked(
                visible
            )
        )

    def connect_video_controls_signals(self):
        """Connect persistent toolbar actions and lazy main-viewer video wiring."""
        viewer = self.main_window.image_viewer
        toolbar_manager = self.main_window.toolbar_manager
        video_editing_controller = self.main_window.video_editing_controller

        viewer.video_components_ready.connect(
            self.main_window._connect_viewer_video_controls
        )
        self.main_window._connect_viewer_video_controls(viewer)

        # Connect toolbar video editing controls
        toolbar_manager.fixed_marker_size_spinbox.valueChanged.connect(
            lambda value: self._on_marker_size_changed(value))

        toolbar_manager.always_show_controls_action.triggered.connect(
            toolbar_manager.cycle_main_viewer_video_controls_visibility_mode
        )

        # Connect video editing buttons
        toolbar_manager.extract_range_action.triggered.connect(
            video_editing_controller.extract_video_range)
        toolbar_manager.extract_range_rough_btn.clicked.connect(
            video_editing_controller.extract_video_range_rough)
        toolbar_manager.screenshot_frame_btn.clicked.connect(
            lambda: video_editing_controller.capture_current_video_frame()
        )
        toolbar_manager.remove_range_action.triggered.connect(
            video_editing_controller.remove_video_range)
        toolbar_manager.remove_frame_action.triggered.connect(
            video_editing_controller.remove_video_frame)
        toolbar_manager.repeat_frame_action.triggered.connect(
            video_editing_controller.repeat_video_frame)
        toolbar_manager.fix_frame_count_btn.clicked.connect(
            video_editing_controller.fix_video_frame_count)
        toolbar_manager.fix_all_folder_btn.clicked.connect(
            video_editing_controller.fix_all_folder_frame_count)
        toolbar_manager.fix_sar_btn.clicked.connect(
            video_editing_controller.fix_sar_selected)
        toolbar_manager.fix_all_sar_btn.clicked.connect(
            video_editing_controller.fix_all_sar_folder)
        toolbar_manager.apply_speed_btn.clicked.connect(
            video_editing_controller.apply_speed_change)
        toolbar_manager.change_fps_btn.clicked.connect(
            video_editing_controller.change_fps)

    def _update_loop_state(self):
        """Update video player loop state from controls."""
        video_controls = self.main_window.image_viewer.video_controls
        video_player = self.main_window.image_viewer.video_player

        is_looping = bool(video_controls.is_looping)
        loop_range = video_controls.get_loop_range()

        if not is_looping:
            video_player.set_loop(False, None, None)
            return

        if loop_range:
            video_player.set_loop(True, loop_range[0], loop_range[1])
        else:
            # No markers: enable full-video loop mode.
            video_player.set_loop(True, None, None)

    def _skip_video(self, backward: bool):
        """Skip 1 second backward or forward in video."""
        video_player = self.main_window.image_viewer.video_player
        fps = video_player.get_fps()
        if fps == 0:
            return

        frame_offset = int(fps)
        current_frame = video_player.get_current_frame_number()

        if backward:
            new_frame = max(0, current_frame - frame_offset)
        else:
            new_frame = min(video_player.get_total_frames() - 1,
                          current_frame + frame_offset)

        video_player.seek_to_frame(new_frame)

    def _on_marker_size_changed(self, value):
        """Handle marker size changes and save to settings."""
        video_controls = self.main_window.image_viewer.video_controls
        if video_controls is not None:
            setattr(video_controls, 'fixed_marker_size', value)
        settings.setValue('fixed_marker_size', value)

    def _update_delete_button_visibility(self):
        """Show/hide delete marked menu based on whether any images are marked."""
        if not hasattr(self.main_window, 'menu_manager'):
            return
        resolver = getattr(self.main_window, '_get_marked_for_deletion_total', None)
        if callable(resolver):
            try:
                count = int(resolver() or 0)
            except Exception:
                count = 0
        elif hasattr(self.main_window, 'image_list'):
            count = self.main_window.image_list.get_marked_for_deletion_count()
        else:
            count = 0
        self.main_window.menu_manager.update_delete_marked_menu(count)

    def _refresh_current_ideogram_after_history_restore(self, media_paths: list[str]):
        """Refresh active Ideogram UI after undo/redo restores sidecar files."""
        restored_paths = {str(Path(path)) for path in media_paths}
        target_viewer = self.main_window.get_selection_target_viewer()
        if target_viewer is None:
            target_viewer = self.main_window.image_viewer
        proxy_index = getattr(target_viewer, 'proxy_image_index', None)
        if proxy_index is None or not proxy_index.isValid():
            return
        image = proxy_index.data(Qt.ItemDataRole.UserRole)
        if image is None or str(getattr(image, 'path', '') or '') not in restored_paths:
            return
        target_viewer.refresh_ideogram_caption_overlays()
        self.main_window.ideogram_caption_editor.load_media(image)
        self.main_window.image_tags_editor.reload_ideogram_caption_for_current_image()

    def _refresh_current_image_after_history_restore(
        self,
        media_paths: list[str],
        source_model=None,
    ):
        """Refresh the active viewer after undo/redo restores image metadata."""
        def path_key(path) -> str:
            try:
                return str(Path(path).resolve()).casefold()
            except OSError:
                return str(Path(path)).casefold()

        restored_paths = {path_key(path) for path in media_paths if path}
        self.main_window._refresh_review_sticker_overlays(
            media_paths=media_paths,
            source_model=source_model,
        )
        target_viewer = self.main_window.get_selection_target_viewer()
        if target_viewer is None:
            target_viewer = self.main_window.image_viewer
        proxy_index = getattr(target_viewer, 'proxy_image_index', None)
        if proxy_index is None or not proxy_index.isValid():
            return
        image = proxy_index.data(Qt.ItemDataRole.UserRole)
        if image is None or path_key(getattr(image, 'path', '') or '') not in restored_paths:
            return
        # Paginated/proxy models can temporarily expose a different Image
        # instance from the one restored by history. Synchronize from the
        # source model before rebuilding the scene overlay.
        if source_model is not None:
            try:
                row = source_model.get_loaded_row_for_path(image.path)
                restored_index = source_model.index(row, 0) if row >= 0 else QModelIndex()
                restored_image = (
                    restored_index.data(Qt.ItemDataRole.UserRole)
                    if restored_index.isValid()
                    else None
                )
            except (AttributeError, RuntimeError, TypeError):
                restored_image = None
            if restored_image is not None and restored_image is not image:
                image.crop = restored_image.crop
                image.target_dimension = restored_image.target_dimension
                image.markings = restored_image.markings.copy()
        target_viewer.rebuild_marking_overlays(image)
        # A dataChanged handler may have rebuilt the scene once before the
        # history signal arrives. Run one deferred pass after proxy/index
        # bookkeeping settles so the restored geometry is visible immediately.
        QTimer.singleShot(
            0,
            target_viewer, target_viewer.rebuild_marking_overlays,
        )
        self.main_window.ideogram_caption_editor.load_media(image)
        self.main_window.image_tags_editor.reload_ideogram_caption_for_current_image()

    def _refresh_tags_for_data_change(self, start, end, roles):
        if roles and all(role == Qt.ItemDataRole.DecorationRole for role in roles):
            return  # A thumbnail repaint cannot change tags or their counts.
        self._update_tag_counts()
        self.main_window.image_tags_editor.reload_image_tags_if_changed(start, end)

    def _update_tag_counts(self):
        """Update tag counts based on current model mode (paginated (DB) vs normal)."""
        image_list_model = self.main_window.image_list_model
        tag_counter_model = self.main_window.tag_counter_model
        
        if image_list_model.is_paginated:
             self._request_tag_counts()
        else:
             # Regular in-memory counting
             tag_counter_model.count_tags(image_list_model.get_all_loaded_images())

    def _update_filtered_tag_counts(self):
        """Update current-view counts without walking only resident pages."""
        image_list_model = self.main_window.image_list_model
        proxy_model = self.main_window.proxy_image_list_model
        tag_counter_model = self.main_window.tag_counter_model
        if not (proxy_model.filter or []):
            tag_counter_model.count_tags_filtered(None)
        elif image_list_model.is_paginated:
            self._request_tag_counts()
        else:
            tag_counter_model.count_tags_filtered(proxy_model.get_list())

    def _request_tag_counts(self):
        model = self.main_window.image_list_model
        if not model._db or model._view_prepare_owner is not None:
            self._tag_count_task.cancel()
            return
        request = dict(model=model, db=model._db, directory=model._directory_path,
                       generation=model._page_load_generation,
                       sql=model._filter_sql, bindings=tuple(model._filter_bindings),
                       tokenizer=getattr(self.main_window.proxy_image_list_model,'tokenizer',None),
                       filtered=bool(self.main_window.proxy_image_list_model.filter))
        self._tag_count_task.submit(self._prepare_tag_counts, request)

    _prepare_tag_counts = staticmethod(prepare_tag_counts)

    def _accept_tag_counts(self, token, result, error):
        if error is not None or result is None:
            return
        request, all_tags, filtered = result
        model = self.main_window.image_list_model
        if (request['model'] is not model or request['db'] is not model._db
                or request['directory'] != model._directory_path
                or request['generation'] != model._page_load_generation
                or model._view_prepare_owner is not None):
            return
        counts = self.main_window.tag_counter_model
        counts.set_tags_from_db(all_tags)
        if filtered is None:
            counts.count_tags_filtered(None)
        else:
            counts.set_filtered_counts_from_db(filtered)
