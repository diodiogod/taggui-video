import os

from widgets.image_list_shared import *  # noqa: F401,F403
from utils.sidecar import (
    copy_existing_json_sidecars,
    json_sidecar_paths_for_media,
    sidecar_backup_path,
)


def _normalized_file_path(path):
    """Return a case-normalized absolute path suitable for Windows matching."""
    try:
        return os.path.normcase(os.path.abspath(os.fspath(path)))
    except (OSError, TypeError, ValueError):
        return None


def _release_video_players_for_paths(main_window, target_paths) -> bool:
    """Release all live viewers that have one of the target videos loaded."""
    normalized_targets = {
        normalized
        for path in target_paths
        if (normalized := _normalized_file_path(path)) is not None
    }
    if not normalized_targets:
        return False

    iter_viewers = getattr(main_window, '_iter_all_viewers', None)
    if callable(iter_viewers):
        try:
            viewers = list(iter_viewers())
        except Exception:
            viewers = []
    else:
        image_viewer = getattr(main_window, 'image_viewer', None)
        viewers = [image_viewer] if image_viewer is not None else []

    if not viewers:
        image_viewer = getattr(main_window, 'image_viewer', None)
        viewers = [image_viewer] if image_viewer is not None else []

    released = False
    cleaned_player_ids = set()
    for viewer in viewers:
        try:
            video_player = getattr(viewer, 'video_player', None)
        except RuntimeError:
            continue
        if video_player is None or id(video_player) in cleaned_player_ids:
            continue
        loaded_path = _normalized_file_path(getattr(video_player, 'video_path', None))
        if loaded_path not in normalized_targets:
            continue
        try:
            video_player.cleanup()
        except Exception:
            continue
        cleaned_player_ids.add(id(video_player))
        released = True
    return released


class ImageListViewFileOpsMixin:
    def open_generation_prompt_at_index(self, index, *, copy_on_load=False):
        """Open the clicked media, independently of any current selection."""
        if not index.isValid() or index.model() is not self.model():
            return False
        image = index.data(Qt.ItemDataRole.UserRole)
        if image is None:
            return False
        from widgets.generation_prompt_dialog import open_generation_prompt
        open_generation_prompt(self._main_window_host(), image, copy_on_load=copy_on_load,
                               list_view=self, index=index)
        return True

    def open_selected_generation_prompt(self, *, copy_on_load=False):
        """Capture the selected image before starting asynchronous metadata I/O."""
        if self.get_selected_image_count() != 1:
            return
        images = self.get_selected_images()
        if len(images) != 1 or images[0] is None:
            return
        indices = self.get_selected_proxy_indices()
        index = next((item for item in indices if item.data(Qt.ItemDataRole.UserRole) is images[0]), None)
        from widgets.generation_prompt_dialog import open_generation_prompt
        open_generation_prompt(self._main_window_host(), images[0], copy_on_load=copy_on_load,
                               list_view=self, index=index)

    def get_selected_proxy_indices(self) -> list[QModelIndex]:
        """Return unique selected proxy indices in visual row order."""
        selected_indices = []
        seen_rows = set()
        for proxy_index in sorted(
            self.selectedIndexes(),
            key=lambda idx: (idx.row(), idx.column()),
        ):
            try:
                if not proxy_index.isValid():
                    continue
                row = int(proxy_index.row())
            except Exception:
                continue
            if row in seen_rows:
                continue
            seen_rows.add(row)
            selected_indices.append(self.proxy_image_list_model.index(row, 0))
        return selected_indices

    @Slot()
    def open_selected_items_in_masonry_wall(self):
        """Open the current selection in a floating masonry review wall."""
        if not self.ensure_materialized_selection('Open Selection in Masonry Wall'):
            return
        resolve_main_window = getattr(self, "_main_window_host", None)
        main_window = resolve_main_window() if callable(resolve_main_window) else self.window()
        opener = getattr(main_window, 'open_selection_masonry_wall', None)
        if not callable(opener):
            return

        selected_indices = self.get_selected_proxy_indices()
        if not selected_indices:
            return

        anchor_global_pos = QCursor.pos()
        try:
            viewport = self.viewport()
            if viewport is not None:
                local_cursor = viewport.mapFromGlobal(anchor_global_pos)
                if not viewport.rect().contains(local_cursor):
                    anchor_global_pos = viewport.mapToGlobal(viewport.rect().center())
        except Exception:
            pass

        opener(
            selected_indices,
            anchor_global_pos=anchor_global_pos,
            current_index=self.currentIndex(),
        )

    def _open_in_system_default_app(self, file_path: Path) -> bool:
        """Open a file with the OS default application."""
        import sys

        try:
            file_path = Path(file_path)
        except Exception:
            return False

        if sys.platform == 'win32':
            try:
                import ctypes

                result = ctypes.windll.shell32.ShellExecuteW(
                    None,
                    'open',
                    str(file_path),
                    None,
                    None,
                    1,  # SW_SHOWNORMAL
                )
                if int(result) > 32:
                    return True
            except Exception:
                pass

            try:
                import os

                os.startfile(str(file_path))
                return True
            except Exception:
                return False

        try:
            return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(file_path))))
        except Exception:
            return False

    @staticmethod
    def _try_retarget_existing_windows_explorer(file_path: Path) -> bool:
        """Reuse an existing Explorer window for the same folder when possible."""
        try:
            import pythoncom
            import win32com.client
            import win32con
            import win32gui
        except Exception:
            return False

        target_folder = str(file_path.parent.resolve())
        target_name = file_path.name
        pythoncom.CoInitialize()
        try:
            shell = win32com.client.Dispatch("Shell.Application")
            windows = shell.Windows()
            for window in windows:
                try:
                    document = window.Document
                    folder = document.Folder
                    current_path = str(Path(folder.Self.Path).resolve())
                    if current_path.casefold() != target_folder.casefold():
                        continue

                    item = folder.ParseName(target_name)
                    if item is None:
                        continue

                    hwnd = int(getattr(window, "HWND", 0) or 0)
                    if hwnd:
                        try:
                            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                        except Exception:
                            pass
                        try:
                            win32gui.SetForegroundWindow(hwnd)
                        except Exception:
                            pass

                    # SVSI_SELECT | SVSI_ENSUREVISIBLE | SVSI_FOCUSED
                    document.SelectItem(item, 0x1 | 0x8 | 0x10)
                    return True
                except Exception:
                    continue
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass

        return False

    def _show_in_windows_explorer(self, file_path: Path):
        """Open Explorer and select the target file."""
        import sys

        if sys.platform != 'win32':
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(file_path.parent)))
            return

        if self._try_retarget_existing_windows_explorer(file_path):
            return

        QProcess.startDetached('explorer.exe', ['/select,', str(file_path)])

    def _is_generated_derivative_media(self, path: Path) -> bool:
        """Return whether the path looks like an app-generated derivative clip/image."""
        stem = path.stem.casefold()
        return '_extract_' in stem or '_copy' in stem

    def _delete_sibling_file_safely(self, path: Path):
        """Best-effort trash/delete for sidecars belonging to a generated derivative."""
        if not path.exists():
            return
        try:
            sibling_file = QFile(str(path))
            if sibling_file.moveToTrash():
                return
            sibling_file.remove()
        except Exception:
            pass

    def _cleanup_generated_derivative_siblings(self, media_path: Path):
        """Delete sidecars/backups for generated derivative files only."""
        if not self._is_generated_derivative_media(media_path):
            return

        txt_path = media_path.with_suffix('.txt')
        media_backup_path = media_path.with_suffix(media_path.suffix + '.backup')
        sibling_paths = [txt_path, media_backup_path]
        for json_path in json_sidecar_paths_for_media(media_path):
            sibling_paths.append(json_path)
            sibling_paths.append(sidecar_backup_path(json_path))

        for sibling in sibling_paths:
            self._delete_sibling_file_safely(sibling)

    def copy_selected_images(self):
        if not self.ensure_materialized_selection('Copy Images'):
            return
        selected_images = self.get_selected_images()
        selected_image_count = len(selected_images)
        caption = (f'Select directory to copy {selected_image_count} selected '
                   f'{pluralize("Image", selected_image_count)} and '
                   f'{pluralize("caption", selected_image_count)} to')
        copy_directory_path = QFileDialog.getExistingDirectory(
            parent=self, caption=caption,
            dir=settings.value('directory_path', type=str))
        if not copy_directory_path:
            return
        copy_directory_path = Path(copy_directory_path)
        for image in selected_images:
            try:
                shutil.copy(image.path, copy_directory_path)
                caption_file_path = image.path.with_suffix('.txt')
                if caption_file_path.exists():
                    shutil.copy(caption_file_path, copy_directory_path)
            except OSError:
                QMessageBox.critical(self, 'Error',
                                     f'Failed to copy {image.path} to '
                                     f'{copy_directory_path}.')


    @Slot()
    def duplicate_selected_images(self):
        if not self.ensure_materialized_selection('Duplicate Images'):
            return
        selected_images = self.get_selected_images()
        selected_image_count = len(selected_images)
        if selected_image_count == 0:
            return

        # Get the source model to add duplicated images
        source_model = self.proxy_image_list_model.sourceModel()

        duplicated_count = 0
        created_paths = []
        for image in selected_images:
            try:
                # Generate unique name for duplicate
                original_path = image.path
                directory = original_path.parent
                stem = original_path.stem
                suffix = original_path.suffix

                # Find a unique name by appending "_copy" or "_copy2", etc.
                counter = 1
                new_stem = f"{stem}_copy"
                new_path = directory / f"{new_stem}{suffix}"
                while new_path.exists():
                    counter += 1
                    new_stem = f"{stem}_copy{counter}"
                    new_path = directory / f"{new_stem}{suffix}"

                # Copy the media file
                shutil.copyfile(original_path, new_path)
                os.utime(new_path, None)

                # Copy caption file if it exists
                caption_file_path = original_path.with_suffix('.txt')
                if caption_file_path.exists():
                    new_caption_path = new_path.with_suffix('.txt')
                    shutil.copyfile(caption_file_path, new_caption_path)
                    os.utime(new_caption_path, None)

                # Copy JSON metadata file if it exists
                copy_existing_json_sidecars(original_path, new_path)
                for new_json_path in json_sidecar_paths_for_media(new_path):
                    if new_json_path.exists():
                        os.utime(new_json_path, None)

                created_paths.append(new_path)

                duplicated_count += 1

            except OSError as e:
                QMessageBox.critical(self, 'Error',
                                     f'Failed to duplicate {image.path}: {str(e)}')

        if duplicated_count > 0:
            source_model.add_generated_media_batch(created_paths)
            self.viewport().update()


    @Slot()
    def delete_selected_images(self):
        if not self.ensure_materialized_selection('Delete Images'):
            return
        selected_images = self.get_selected_images()
        selected_image_count = len(selected_images)
        title = f'Delete {pluralize("Image", selected_image_count)}'
        question = (f'Delete {selected_image_count} selected '
                    f'{pluralize("image", selected_image_count)} and '
                    f'{"its" if selected_image_count == 1 else "their"} '
                    f'{pluralize("caption", selected_image_count)}?')
        source_model = self.proxy_image_list_model.sourceModel()
        paginated = bool(getattr(source_model, '_paginated_mode', False))
        total_rows = (source_model._total_count if paginated
                      else self.proxy_image_list_model.rowCount())
        # Proxy rows cover only resident pages. Capture positions in the full
        # displayed order before files or model mappings change.
        selected_rows_by_path = {}
        for index in self.get_selected_proxy_indices():
            image = index.data(Qt.ItemDataRole.UserRole)
            if image is None:
                continue
            row = (source_model.get_global_index_for_row(
                self.proxy_image_list_model.mapToSource(index).row())
                if paginated else index.row())
            if row >= 0:
                selected_rows_by_path[image.path] = row

        reply = get_confirmation_dialog_reply(title, question)
        if reply != QMessageBox.StandardButton.Yes:
            return
        main_window = self._main_window_host()

        # Release matching videos from the main, floating, and comparison viewers.
        target_video_paths = {
            image.path
            for image in selected_images
            if bool(getattr(image, 'is_video', False))
            or image.path.suffix.lower() in {'.mp4', '.avi', '.mov', '.mkv', '.webm'}
        }
        video_was_cleaned = (
            _release_video_players_for_paths(main_window, target_video_paths)
            if main_window is not None
            else False
        )

        # Clear thumbnails for all selected videos to release graphics resources
        for image in selected_images:
            if hasattr(image, 'is_video') and image.is_video and image.thumbnail:
                image.thumbnail = None

        # If we cleaned up a video, give Qt/Windows a moment to release file handles
        if video_was_cleaned:
            from PySide6.QtCore import QThread
            QThread.msleep(100)  # 100ms delay
            QApplication.processEvents()  # Process pending events to ensure cleanup completes

        # Force garbage collection to release any remaining file handles
        import gc
        gc.collect()

        from PySide6.QtCore import QThread
        import time

        deleted_paths = []
        for image in selected_images:
            success = False

            # Native video backends can release Windows handles asynchronously.
            is_video = (
                bool(getattr(image, 'is_video', False))
                or image.path.suffix.lower() in {'.mp4', '.avi', '.mov', '.mkv', '.webm'}
            )
            max_retries = 12 if video_was_cleaned and is_video else (3 if is_video else 1)

            for attempt in range(max_retries):
                if attempt > 0:
                    # Wait and retry
                    QThread.msleep(150)  # Wait 150ms between retries
                    QApplication.processEvents()
                    gc.collect()

                # Try Qt's moveToTrash first
                image_file = QFile(str(image.path))
                if image_file.moveToTrash():
                    success = True
                    break
                elif attempt == max_retries - 1:
                    # Last attempt - ask user for permanent deletion
                    reply = QMessageBox.question(
                        self, 'Trash Failed',
                        f'Could not move {image.path.name} to trash.\nDelete permanently?',
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No  # Default to No for safety
                    )
                    if reply == QMessageBox.Yes:
                        if image_file.remove():
                            success = True

            if not success:
                QMessageBox.critical(self, 'Error', f'Failed to delete {image.path}.')
                continue

            # Also try to delete caption file
            caption_file_path = image.path.with_suffix('.txt')
            if caption_file_path.exists():
                caption_file = QFile(caption_file_path)
                if not caption_file.moveToTrash():
                    # For caption files, try permanent deletion without asking again
                    caption_file.remove()  # Silent operation for captions

            self._cleanup_generated_derivative_siblings(image.path)
            deleted_paths.append(image.path)
        if not deleted_paths:
            return

        deleted_rows = sorted({selected_rows_by_path[path] for path in deleted_paths
                               if path in selected_rows_by_path})
        next_index = (max(0, min(deleted_rows[-1] + 1 - len(deleted_rows),
                                 total_rows - len(deleted_rows) - 1))
                      if deleted_rows else 0)

        def reload_after_deletion():
            if main_window is not None:
                main_window.post_deletion_index = next_index
            self.directory_reload_requested.emit()

        removed_count = 0
        try:
            options = {'next_global_index': next_index} if paginated else {}
            removed_count = int(source_model.remove_generated_media_batch(deleted_paths, **options) or 0)
        except Exception as e:
            print(f"[DELETE] Warning: failed to clean model/DB index: {e}")
            reload_after_deletion()
            return

        if removed_count <= 0:
            reload_after_deletion()
            return

        if paginated:
            # ordered_view_ready restores selection and viewport after reset.
            return

        if deleted_rows:
            target_row = min(next_index, max(0, self.proxy_image_list_model.rowCount() - 1))
            if self.proxy_image_list_model.rowCount() > 0:
                proxy_index = self.proxy_image_list_model.index(target_row, 0)
                if proxy_index.isValid():
                    self.setCurrentIndex(proxy_index)
                    try:
                        self.scrollTo(proxy_index)
                    except Exception:
                        pass


    @Slot()
    def open_image(self):
        if not self.ensure_materialized_selection('Open Image'):
            return
        selected_images = self.get_selected_images()
        image_path = selected_images[0].path
        self._open_in_system_default_app(image_path)


    @Slot()
    def open_folder(self):
        if not self.ensure_materialized_selection('Open Folder'):
            return
        selected_images = self.get_selected_images()
        if selected_images:
            file_path = selected_images[0].path
            self._show_in_windows_explorer(file_path)


    @Slot()
    def restore_backup(self):
        """Restore selected images/videos from their .backup files."""
        from PySide6.QtWidgets import QMessageBox
        import os
        import shutil
        import uuid

        if not self.ensure_materialized_selection('Restore Backups'):
            return
        selected_images = self.get_selected_images()
        if not selected_images:
            return

        # Find which images have backups
        images_with_backups = []
        for img in selected_images:
            backup_path = Path(str(img.path) + '.backup')
            if backup_path.exists():
                images_with_backups.append((img, backup_path))

        if not images_with_backups:
            QMessageBox.information(None, "No Backups", "No backup files found for selected images.")
            return

        # Confirm restoration
        count = len(images_with_backups)
        restore_names = '\n'.join(
            f"• {img.path.name} ← {backup_path.name}"
            for img, backup_path in images_with_backups[:10]
        )
        if count > 10:
            restore_names += f"\n• …and {count - 10} more"
        reply = QMessageBox.question(
            None,
            "Restore from Backup",
            f"Restore {count} {'file' if count == 1 else 'files'} from backup?\n\n"
            f"This will replace the current {'file' if count == 1 else 'files'} with the backup version.\n\n"
            f"{restore_names}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )

        if reply != QMessageBox.StandardButton.Yes:
            return

        # Restore files
        restored = 0
        restored_images = []
        main_window = self.window()
        video_editing_controller = getattr(main_window, 'video_editing_controller', None)
        for img, backup_path in images_with_backups:
            restore_temp_path = None
            try:
                is_video = bool(getattr(img, 'is_video', False))
                if is_video and video_editing_controller is not None:
                    video_editing_controller._prepare_video_path_for_replacement(img.path)

                restore_temp_path = img.path.with_name(
                    f'.{img.path.name}.restore-{uuid.uuid4().hex}.tmp'
                )
                shutil.copy2(str(backup_path), str(restore_temp_path))
                if restore_temp_path.stat().st_size != backup_path.stat().st_size:
                    raise OSError('Temporary restore copy size does not match the backup')
                os.replace(restore_temp_path, img.path)
                restore_temp_path = None
                for json_path in json_sidecar_paths_for_media(img.path):
                    json_backup_path = sidecar_backup_path(json_path)
                    if json_backup_path.exists():
                        shutil.copy2(str(json_backup_path), str(json_path))
                    elif json_path.exists():
                        try:
                            json_path.unlink()
                        except Exception:
                            pass
                source_model = getattr(main_window, 'image_list_model', None)
                if source_model is not None:
                    reload_sidecar = getattr(
                        source_model, 'reload_image_metadata_from_sidecar', None
                    )
                    if callable(reload_sidecar):
                        reload_sidecar(img)
                if is_video and video_editing_controller is not None:
                    try:
                        video_editing_controller._refresh_edited_video_metadata(img.path)
                    except Exception:
                        pass
                restored += 1
                restored_images.append(img)
            except Exception as e:
                QMessageBox.warning(None, "Restore Error", f"Failed to restore {img.path.name}:\n{str(e)}")
            finally:
                if restore_temp_path is not None and restore_temp_path.exists():
                    try:
                        restore_temp_path.unlink()
                    except Exception:
                        pass

        if restored > 0:
            restored_names = '\n'.join(
                f"• {img.path.name}"
                for img in restored_images[:10]
            )
            if restored > 10:
                restored_names += f"\n• …and {restored - 10} more"
            QMessageBox.information(
                None,
                "Restore Complete",
                f"Successfully restored {restored} {'file' if restored == 1 else 'files'}:\n\n"
                f"{restored_names}",
            )
            if video_editing_controller is not None:
                for img in restored_images:
                    if getattr(img, 'is_video', False):
                        try:
                            video_editing_controller._force_reload_current_video_viewer(img.path)
                        except Exception:
                            pass


    @Slot()
    def update_context_menu_actions(self):
        selected_image_count = self.get_selected_image_count()
        open_selection_wall_action_name = (
            f'Open {selected_image_count} Selected {pluralize("Item", selected_image_count)} in Masonry Wall'
        )
        copy_file_names_action_name = (
            f'Copy File {pluralize("Name", selected_image_count)}')
        copy_paths_action_name = (f'Copy '
                                  f'{pluralize("Path", selected_image_count)}')
        move_images_action_name = (
            f'Move {pluralize("Image", selected_image_count)} to...')
        copy_images_action_name = (
            f'Copy {pluralize("Image", selected_image_count)} to...')
        duplicate_images_action_name = (
            f'Duplicate {pluralize("Image", selected_image_count)}')
        delete_images_action_name = (
            f'Delete {pluralize("Image", selected_image_count)}')
        self.open_selection_masonry_wall_action.setText(
            open_selection_wall_action_name
        )
        self.copy_file_names_action.setText(copy_file_names_action_name)
        self.copy_paths_action.setText(copy_paths_action_name)
        self.move_images_action.setText(move_images_action_name)
        self.copy_images_action.setText(copy_images_action_name)
        self.duplicate_images_action.setText(duplicate_images_action_name)
        self.delete_images_action.setText(delete_images_action_name)
        self.open_selection_masonry_wall_action.setVisible(selected_image_count >= 2)
        self.open_image_action.setVisible(selected_image_count == 1)
        self.copy_generation_prompt_action.setEnabled(selected_image_count == 1)
        self.view_generation_prompt_action.setEnabled(selected_image_count == 1)
        self.open_folder_action.setVisible(selected_image_count >= 1)
        browser_label = 'Browser 2' if getattr(self, '_secondary_browser_owner', None) is not None else 'Browser 1'
        self.refresh_new_media_context_action.setText(f'Refresh New Media for {browser_label}')
        source_model = self.model().sourceModel() if self.model() and hasattr(self.model(), 'sourceModel') else self.model()
        self.refresh_new_media_context_action.setEnabled(
            bool(source_model is not None and getattr(source_model, '_paginated_mode', False))
        )

        # Check if any selected images have backups
        has_backup = False
        if selected_image_count > 0:
            selected_images = self.get_selected_images()
            has_backup = any((Path(str(img.path) + '.backup')).exists() for img in selected_images if img is not None)
        restore_action_name = f'Restore {pluralize("Backup", selected_image_count)}'
        self.restore_backup_action.setText(restore_action_name)
        self.restore_backup_action.setVisible(has_backup)


    def _show_page_indicator(self):
        """Show page indicator overlay when scrolling in pagination mode."""
        source_model = self.model().sourceModel() if self.model() and hasattr(self.model(), 'sourceModel') else self.model()
        if not source_model or not hasattr(source_model, '_paginated_mode') or not source_model._paginated_mode:
            return

        total_items = source_model._total_count if hasattr(source_model, '_total_count') else source_model.rowCount()
        if total_items <= 0:
            return

        current_page = getattr(self, '_current_page', 0)
        strategy = self._get_masonry_strategy(source_model)
        strict_drag = self.use_masonry and strategy == "windowed_strict" and self._scrollbar_dragging
        drag_rank = self._active_page_drag_target() if self.use_masonry and strategy == "windowed_strict" else None
        if getattr(self, '_stick_to_edge', None) == "top":
            current_page = 0
        elif getattr(self, '_stick_to_edge', None) == "bottom":
            current_page = max(0, (total_items - 1) // source_model.PAGE_SIZE)
        elif (
            getattr(self, '_drag_release_anchor_active', False)
            and self._drag_release_anchor_idx is not None
            and time.time() < getattr(self, '_drag_release_anchor_until', 0.0)
        ):
            current_page = max(0, min((total_items - 1) // source_model.PAGE_SIZE, self._drag_release_anchor_idx // source_model.PAGE_SIZE))
        # Track whether anchor already resolved the page (don't override).
        _anchor_resolved = (
            getattr(self, '_drag_release_anchor_active', False)
            and self._drag_release_anchor_idx is not None
            and time.time() < getattr(self, '_drag_release_anchor_until', 0.0)
        )
        if self.use_masonry and strategy == "windowed_strict":
            # Strict mode: derive page from actual visible masonry items so
            # the indicator matches what the user sees (not the formula-based
            # estimate which drifts when real item heights != masonry_avg_h).
            if strict_drag:
                current_page = self._drag_target_page
            elif drag_rank is not None:
                current_page = drag_rank // source_model.PAGE_SIZE
            elif not _anchor_resolved:
                scroll_offset = self.verticalScrollBar().value()
                viewport_rect = self.viewport().rect().translated(0, scroll_offset)
                vis_items = self._get_masonry_visible_items(viewport_rect)
                real_vis = [it for it in vis_items if it.get('index', -1) >= 0]
                if real_vis:
                    mid_idx = real_vis[len(real_vis) // 2]['index']
                    current_page = max(0, min(
                        (total_items - 1) // source_model.PAGE_SIZE,
                        mid_idx // source_model.PAGE_SIZE))
                else:
                    current_page = self._strict_page_from_position(
                        scroll_offset, source_model)
        elif self.use_masonry:
            # Non-strict masonry: prefer viewport-visible items for page indicator.
            scroll_offset = self.verticalScrollBar().value()
            viewport_rect = self.viewport().rect().translated(0, scroll_offset)
            visible_items = self._get_masonry_visible_items(viewport_rect)
            real_items = [it for it in visible_items if it.get('index', -1) >= 0]
            if real_items and getattr(self, '_stick_to_edge', None) is None and not _anchor_resolved:
                mid_idx = real_items[len(real_items) // 2]['index']
                current_page = max(0, min((total_items - 1) // source_model.PAGE_SIZE, mid_idx // source_model.PAGE_SIZE))
        else:
            # Non-masonry mode: selection-based indicator is intuitive.
            if not _anchor_resolved:
                current_idx = self.currentIndex()
                if current_idx.isValid():
                    try:
                        global_idx = current_idx.row()
                        if hasattr(self.model(), 'mapToSource'):
                            src_idx = self.model().mapToSource(current_idx)
                            if src_idx.isValid() and hasattr(source_model, 'get_global_index_for_row'):
                                mapped = source_model.get_global_index_for_row(src_idx.row())
                                if mapped >= 0:
                                    global_idx = mapped
                        current_page = max(0, min((total_items - 1) // source_model.PAGE_SIZE, global_idx // source_model.PAGE_SIZE))
                    except Exception:
                        pass

        # Use _total_count for buffered mode (rowCount only returns loaded items)
        total_pages = (total_items + source_model.PAGE_SIZE - 1) // source_model.PAGE_SIZE
        total_pages = max(1, total_pages)

        # During scrollbar drag, represent current target page from slider position.
        # Selection often remains on an old item and is misleading in this mode.
        if not strict_drag and (self._scrollbar_dragging or self._drag_preview_mode):
            if self._drag_target_page is not None:
                current_page = max(0, min(total_pages - 1, int(self._drag_target_page)))
            else:
                source_model = self.model().sourceModel() if self.model() and hasattr(self.model(), 'sourceModel') else None
                slider_pos = int(self.verticalScrollBar().sliderPosition())
                if self._use_local_anchor_masonry(source_model):
                    current_page = self._strict_page_from_position(slider_pos, source_model)
                else:
                    scroll_max = max(1, int(getattr(self, '_drag_scroll_max_baseline', self.verticalScrollBar().maximum())))
                    fraction = max(0.0, min(1.0, slider_pos / scroll_max))
                    current_page = int(round(fraction * (total_pages - 1)))
                    current_page = max(0, min(total_pages - 1, current_page))

        # Create label if needed
        if not self._page_indicator_label:
            from PySide6.QtWidgets import QLabel
            from PySide6.QtCore import Qt
            # Qt scrolls the viewport's children with its contents. Parent
            # the indicator to the view so it stays fixed over the viewport.
            self._page_indicator_label = QLabel(self)
            self._page_indicator_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self._page_indicator_label.setStyleSheet("""
                QLabel {
                    background-color: rgba(0, 0, 0, 180);
                    color: white;
                    padding: 10px 20px;
                    border-radius: 8px;
                    font-size: 16px;
                    font-weight: bold;
                }
            """)
            self._page_indicator_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # Update text and position
        current_page = max(0, min(total_pages - 1, int(current_page or 0)))
        self._page_indicator_label.setText(f"Page {current_page + 1} / {total_pages}")
        self._page_indicator_label.adjustSize()

        # Position at top-right corner
        viewport = self.viewport()
        label_x = viewport.width() - self._page_indicator_label.width() - 20
        self._page_indicator_label.move(viewport.mapTo(self, QPoint(label_x, 20)))

        # Show and reset fade timer
        fade = getattr(self, '_page_fade_animation', None)
        if fade is not None:
            fade.stop()
        self._page_indicator_label.setWindowOpacity(1.0)
        self._page_indicator_label.show()
        self._page_indicator_label.raise_()
        self._page_indicator_timer.stop()
        if not strict_drag:
            self._page_indicator_timer.start(1500)  # Fade after 1.5s


    def _fade_out_page_indicator(self):
        """Fade out page indicator after delay."""
        if not self._page_indicator_label:
            return

        from PySide6.QtCore import QPropertyAnimation, QEasingCurve

        # Animate opacity from 1.0 to 0.0
        self._page_fade_animation = QPropertyAnimation(self._page_indicator_label, b"windowOpacity")
        self._page_fade_animation.setDuration(500)  # 500ms fade
        self._page_fade_animation.setStartValue(1.0)
        self._page_fade_animation.setEndValue(0.0)
        self._page_fade_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._page_fade_animation.finished.connect(self._page_indicator_label.hide)
        self._page_fade_animation.start()

    # DISABLED: Cache warming causes UI blocking
    # def _start_cache_warming(self):
    #     """Start background cache warming after idle period."""
    #     source_model = self.model().sourceModel() if self.model() and hasattr(self.model(), 'sourceModel') else None
    #     if not source_model or not hasattr(source_model, '_paginated_mode') or not source_model._paginated_mode:
    #         return
    #
    #     # Don't start cache warming while enrichment is running (causes UI blocking)
    #     # Check if any images still need enrichment (have placeholder dimensions)
    #     if hasattr(source_model, 'images') and source_model.images:
    #         needs_enrichment = any(img.dimensions == (512, 512) for img in source_model.images[:100])  # Sample first 100
    #         if needs_enrichment:
    #             print("[CACHE WARM] Skipping - enrichment still in progress")
    #             # Retry in 5 seconds
    #             self._cache_warm_idle_timer.start(5000)
    #             return
    #
    #     # Default to 'down' if never scrolled
    #     if not hasattr(self, '_scroll_direction') or self._scroll_direction is None:
    #         self._scroll_direction = 'down'
    #         print(f"[CACHE WARM] Starting without prior scroll, defaulting to 'down'")
    #
    #     # Get visible items to determine where to start warming
    #     viewport_rect = self.viewport().rect()
    #     visible_items = self._get_masonry_visible_items(viewport_rect)
    #     if not visible_items:
    #         return
    #
    #     # Calculate start index based on scroll direction
    #     if self._scroll_direction == 'down':
    #         # Warm cache ahead (below visible area)
    #         start_idx = max(item['index'] for item in visible_items) + 1
    #     else:
    #         # Warm cache above visible area
    #         start_idx = min(item['index'] for item in visible_items) - 500
    #         start_idx = max(0, start_idx)
    #
    #     # Start cache warming in the model
    #     if hasattr(source_model, 'start_cache_warming'):
    #         source_model.start_cache_warming(start_idx, self._scroll_direction)

    # DISABLED: Cache warming causes UI blocking
    # def _stop_cache_warming(self):
    #     """Stop background cache warming immediately."""
    #     source_model = self.model().sourceModel() if self.model() and hasattr(self.model(), 'sourceModel') else None
    #     if source_model and hasattr(source_model, 'stop_cache_warming'):
    #         source_model.stop_cache_warming()


    def _flush_cache_saves(self):
        """Flush pending cache saves after truly idle (2+ seconds)."""
        source_model = self.model().sourceModel() if self.model() and hasattr(self.model(), 'sourceModel') else None
        if source_model and hasattr(source_model, 'set_scrolling_state'):
            # Tell model scrolling stopped and flush pending saves
            source_model.set_scrolling_state(False)

    # Cache status removed - now shown in main window status bar
