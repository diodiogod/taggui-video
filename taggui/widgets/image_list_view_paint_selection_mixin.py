from widgets.image_list_shared import *  # noqa: F401,F403
from utils.sidecar import existing_json_sidecar_paths_for_media


class ImageListViewPaintSelectionMixin:
    def paintEvent(self, event):
        """Override paint to handle masonry layout rendering."""
        # Qt can deliver one queued paint event after modelAboutToBeReset and
        # before the view's internal indexes have been rebuilt. Do not let the
        # base item-view painter dereference that stale state.
        if getattr(self, "_model_resetting", False):
            event.accept()
            return
        if self.use_masonry and self._drag_preview_mode:
            super().paintEvent(event)
            return
        source_model = (
            self.model().sourceModel()
            if self.model() and hasattr(self.model(), 'sourceModel')
            else self.model()
        )
        if self.model() and self._virtual_list_is_active(source_model):
            self._painting = True
            try:
                painter = QPainter(self.viewport())
                painter.fillRect(self.viewport().rect(), self.palette().base())

                total_items = int(getattr(source_model, '_total_count', 0) or 0)
                if total_items <= 0:
                    return

                row_height = max(1, self._virtual_list_row_height())
                scroll_offset = int(self.verticalScrollBar().value())
                viewport_height = max(1, int(self.viewport().height()))
                first_visible = max(0, scroll_offset // row_height)
                last_visible = min(
                    total_items - 1,
                    (scroll_offset + viewport_height + row_height - 1) // row_height,
                )
                self._ensure_virtual_list_visible_range_loaded(source_model=source_model)

                delegate = self.itemDelegate()
                selected_globals = set(getattr(self, "_selected_global_rows_cache", set()))
                stable_selected_global = getattr(self, "_selected_global_index", None)
                if isinstance(stable_selected_global, int) and stable_selected_global >= 0:
                    selected_globals.add(int(stable_selected_global))
                current_global = int(getattr(self, "_current_global_row_cache", -1))
                if current_global < 0 and isinstance(stable_selected_global, int) and stable_selected_global >= 0:
                    current_global = int(stable_selected_global)

                for global_idx in range(first_visible, last_visible + 1):
                    row_rect = QRect(
                        0,
                        (global_idx * row_height) - scroll_offset,
                        max(1, int(self.viewport().width())),
                        row_height,
                    )
                    proxy_idx = self._proxy_index_from_global(global_idx)
                    if not proxy_idx.isValid():
                        painter.save()
                        painter.setPen(Qt.GlobalColor.lightGray)
                        painter.drawText(
                            row_rect.adjusted(12, 0, -12, 0),
                            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                            "Loading...",
                        )
                        painter.restore()
                        continue

                    try:
                        option = self.viewOptions()
                    except Exception:
                        option = QStyleOptionViewItem()
                        option.palette = self.palette()
                        option.font = self.font()
                    option.rect = row_rect
                    option.widget = self.viewport()
                    option.decorationSize = self.iconSize()
                    option.showDecorationSelected = True
                    option.state |= (
                        QStyle.StateFlag.State_Enabled
                        | QStyle.StateFlag.State_Active
                    )
                    if global_idx in selected_globals:
                        option.state |= QStyle.StateFlag.State_Selected
                    else:
                        option.state &= ~QStyle.StateFlag.State_Selected
                    if global_idx == current_global and self.hasFocus():
                        option.state |= QStyle.StateFlag.State_HasFocus
                    else:
                        option.state &= ~QStyle.StateFlag.State_HasFocus

                    delegate.paint(painter, option, proxy_idx)
                return
            finally:
                self._painting = False
        # THROTTLE painting during active scrolling to prevent UI blocking
        # Skip paint if we painted too recently (< 16ms ago = faster than 60fps)
        if self.use_masonry:
            import time
            current_time = time.time()
            if not hasattr(self, '_last_paint_time'):
                self._last_paint_time = 0

            # Only throttle during scrollbar-thumb dragging. Wheel scrolling
            # should paint naturally to avoid stepped/choppy movement.
            min_interval_ms = 33 if self._scrollbar_dragging else 0

            if min_interval_ms > 0:
                time_since_paint = (current_time - self._last_paint_time) * 1000
                if time_since_paint < min_interval_ms:
                    event.accept()
                    return  # Skip this paint, too soon

            self._last_paint_time = current_time

        if self.use_masonry and self._has_pending_explicit_jump_hold():
            # Cached geometry belongs to the previous destination until the
            # targeted finalize positions the new layout. Never present it as
            # clickable content underneath the requested page indicator.
            self._painted_hit_regions = {}
            painter = QPainter(self.viewport())
            painter.fillRect(self.viewport().rect(), self.palette().base())
            painter.setPen(self.palette().text().color())
            painter.drawText(self.viewport().rect(), Qt.AlignmentFlag.AlignCenter, "Loading target window...")
            painter.end()
            return

        if self.use_masonry and self._masonry_items and self.model():
            # Set flag to prevent layout changes during paint (prevents re-entrancy crash)
            self._painting = True
            try:
                import time
                paint_start = time.time()

                # Safety check: ensure model is valid
                if not self.model() or self.model().rowCount() == 0:
                    super().paintEvent(event)
                    return

                # Create the painter now, but preserve the last good backing
                # store until the current masonry window has drawable items.
                # Async page/layout handoffs can briefly produce an empty
                # geometry window; clearing first makes the list flash gray.
                painter = QPainter(self.viewport())

                # Get visible viewport rect in absolute coordinates
                scroll_offset = self.verticalScrollBar().value()
                viewport_height = self.viewport().height()
                viewport_rect = QRect(0, scroll_offset, self.viewport().width(), viewport_height)

                # Add buffer zone for smooth scrolling (render items slightly outside viewport)
                buffer = 200  # pixels
                expanded_viewport = viewport_rect.adjusted(0, -buffer, 0, buffer)

                # Use masonry layout to get only visible items (OPTIMIZATION!)
                _t_vis0 = time.time()
                visible_items = self._get_masonry_visible_items(expanded_viewport)
                _t_vis1 = time.time()
                if visible_items:
                    painter.fillRect(self.viewport().rect(), self.palette().base())

                # Keep page loading aligned with what is actually visible.
                # Paint-time fallback exists only for blind-spot recovery during drag jumps.
                source_model = self.model().sourceModel() if hasattr(self.model(), 'sourceModel') else self.model()
                if source_model and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:

                    total_items = source_model._total_count if hasattr(source_model, '_total_count') else 0
                    page_size = source_model.PAGE_SIZE if hasattr(source_model, 'PAGE_SIZE') else 1000
                    local_anchor_mode = self._use_local_anchor_masonry(source_model)
                    waiting_window_pages = getattr(self, '_strict_waiting_window_pages', None)
                    waiting_target_page = getattr(self, '_strict_waiting_target_page', None)
                    strict_wait_window_active = (
                        local_anchor_mode
                        and isinstance(waiting_target_page, int)
                        and isinstance(waiting_window_pages, tuple)
                        and len(waiting_window_pages) == 2
                        and not self._scrollbar_dragging
                    )

                    real_visible = [it for it in visible_items if it.get('index', -1) >= 0]
                    req_start = None
                    req_end = None

                    if strict_wait_window_active and total_items > 0 and page_size > 0:
                        wait_start_page = max(0, int(waiting_window_pages[0]))
                        wait_end_page = max(wait_start_page, int(waiting_window_pages[1]))
                        last_page = max(0, (total_items - 1) // page_size)
                        wait_start_page = min(wait_start_page, last_page)
                        wait_end_page = min(wait_end_page, last_page)
                        req_start = wait_start_page * page_size
                        req_end = min(total_items - 1, ((wait_end_page + 1) * page_size) - 1)
                    elif local_anchor_mode and total_items > 0 and page_size > 0:
                        # Prevent load-range thrash: drive range from scrollbar fraction.
                        total_pages = (total_items + page_size - 1) // page_size
                        last_page = max(0, total_pages - 1)
                        if self._scrollbar_dragging and self._drag_target_page is not None:
                            cur_page = max(0, min(last_page, int(self._drag_target_page)))
                        elif hasattr(self, '_current_page'):
                            cur_page = max(0, min(last_page, int(getattr(self, '_current_page', 0))))
                        else:
                            scroll_max = self.verticalScrollBar().maximum()
                            frac = max(0.0, min(1.0, (scroll_offset / scroll_max) if scroll_max > 0 else 0.0))
                            cur_page = max(0, min(last_page, int(round(frac * last_page))))
                        try:
                            buffer_pages = int(settings.value('thumbnail_eviction_pages', 3, type=int))
                        except Exception:
                            buffer_pages = 3
                        buffer_pages = max(1, min(buffer_pages, 5))
                        req_start = max(0, (cur_page - buffer_pages) * page_size)
                        req_end = min(total_items - 1, ((cur_page + buffer_pages + 1) * page_size) - 1)
                    else:
                        if real_visible:
                            real_visible.sort(key=lambda x: x['index'])
                            req_start = max(0, int(real_visible[0]['index']))
                            req_end = min(total_items - 1, int(real_visible[-1]['index']))
                        elif total_items > 0 and self._scrollbar_dragging:
                            # Blind spot while dragging: estimate by scrollbar fraction to recover quickly.
                            scroll_max = self.verticalScrollBar().maximum()
                            if scroll_max > 0:
                                scroll_fraction = max(0.0, min(1.0, scroll_offset / scroll_max))
                                est_idx = int(scroll_fraction * (total_items - 1))
                            else:
                                est_idx = 0
                            est_span = max(page_size, viewport_height // 32)
                            req_start = max(0, est_idx - (est_span // 2))
                            req_end = min(total_items - 1, est_idx + (est_span // 2))

                    strict_drag_active = local_anchor_mode and self._scrollbar_dragging
                    if req_start is not None and req_end is not None:
                        if self._scrollbar_dragging and page_size > 0:
                            self._current_page = max(0, min((total_items - 1) // page_size, req_start // page_size))
                        if (not strict_drag_active) and hasattr(source_model, 'ensure_pages_for_range'):
                            source_model.ensure_pages_for_range(req_start, req_end)

                    # If nothing is visible after a jump, force-load around current page immediately.
                    if (
                        (not strict_drag_active)
                        and (not strict_wait_window_active)
                        and not visible_items
                        and total_items > 0
                        and page_size > 0
                    ):
                        last_page = max(0, (total_items - 1) // page_size)
                        if self._scrollbar_dragging and self._drag_target_page is not None:
                            cur_page = max(0, min(last_page, int(self._drag_target_page)))
                        else:
                            cur_page = max(0, min(last_page, int(getattr(self, '_current_page', 0))))
                        force_start = max(0, (cur_page - 1) * page_size)
                        force_end = min(total_items - 1, (cur_page + 2) * page_size - 1)
                        if hasattr(source_model, 'ensure_pages_for_range'):
                            source_model.ensure_pages_for_range(force_start, force_end)

                # Auto-correct scroll bounds if needed.
                # IMPORTANT: strict mode must never hard-shrink max while dragging/relayout,
                # otherwise ownership snaps to a wrong page and viewport can go empty.
                max_allowed = self._get_masonry_total_height() - viewport_height
                if max_allowed > 0:
                    strategy = self._get_masonry_strategy(source_model)
                    strict_mode = strategy == "windowed_strict"
                    if strict_mode:
                        sb = self.verticalScrollBar()
                        keep_max = self._strict_canonical_domain_max(source_model)
                        _click_freeze = (
                            time.time()
                            < float(getattr(self, '_user_click_selection_frozen_until', 0.0) or 0.0)
                        )
                        if self._scrollbar_dragging or self._drag_preview_mode:
                            self._restore_strict_drag_domain(sb=sb, source_model=source_model)
                        elif self._active_page_drag_target() is not None:
                            # Layout completion owns the landing. Keep the
                            # scroll position used to compute this paint's tiles.
                            pass
                        elif _click_freeze:
                            # User recently clicked — update range but keep value.
                            prev_block = sb.blockSignals(True)
                            _saved = sb.value()
                            if sb.maximum() != keep_max:
                                sb.setRange(0, keep_max)
                            sb.setValue(max(0, min(_saved, keep_max)))
                            sb.blockSignals(prev_block)
                        else:
                            prev_block = sb.blockSignals(True)
                            _old_max = max(1, sb.maximum())
                            _old_val = sb.value()
                            if sb.maximum() != keep_max:
                                sb.setRange(0, keep_max)
                            # Re-anchor to locked page when domain changed.
                            _rl_page = getattr(self, '_release_page_lock_page', None)
                            _rl_live = (
                                _rl_page is not None
                                and time.time() < float(getattr(self, '_release_page_lock_until', 0.0) or 0.0)
                            )
                            if _rl_live and keep_max > 0:
                                _exact_target = (
                                    self._get_active_exact_target_global(source_model=source_model)
                                    if hasattr(self, '_get_active_exact_target_global')
                                    else None
                                )
                                _exact_scroll = (
                                    self._get_restore_anchor_scroll_value(source_model, keep_max)
                                    if _exact_target is not None and hasattr(self, '_get_restore_anchor_scroll_value')
                                    else None
                                )
                                if _exact_scroll is not None:
                                    sb.setValue(max(0, min(int(_exact_scroll), keep_max)))
                                else:
                                    _ps = int(getattr(source_model, 'PAGE_SIZE', 1000) or 1000)
                                    _lock_idx = int(_rl_page) * _ps
                                    _canonical_target = (
                                        self._get_strict_canonical_scroll_for_global(
                                            _lock_idx,
                                            source_model=source_model,
                                            domain_max=keep_max,
                                        )
                                        if hasattr(self, '_get_strict_canonical_scroll_for_global')
                                        else None
                                    )
                                    if _canonical_target is not None:
                                        sb.setValue(max(0, min(int(_canonical_target), keep_max)))
                                    else:
                                        _ti = int(getattr(source_model, '_total_count', 0) or 0)
                                        _pf = max(0.0, min(1.0, _lock_idx / max(1, _ti)))
                                        sb.setValue(max(0, min(int(round(_pf * keep_max)), keep_max)))
                            elif _old_max != keep_max and keep_max > 0:
                                # Preserve absolute scroll value (clamped).
                                sb.setValue(max(0, min(_old_val, keep_max)))
                            elif sb.value() > keep_max:
                                sb.setValue(keep_max)
                            sb.blockSignals(prev_block)
                    elif scroll_offset > max_allowed:
                        self.verticalScrollBar().setMaximum(max_allowed)
                        self.verticalScrollBar().setValue(max_allowed)

                items_painted = 0
                # Snapshot painted geometry for click hit-testing.
                # This prevents post-zoom recalc from making clicks map to
                # wrong items (the click resolves against what was painted).
                painted_hit_regions = {}

                # Paint only visible items
                source_model = self.model().sourceModel() if hasattr(self.model(), 'sourceModel') else self.model()
                is_buffered = source_model and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode

                # DEBUG: Track items that fail mapping
                skipped_count = 0
                first_skipped = []
                painted_count = 0
            
                # Snapshot cached selection state (updated via selection signals).
                # Avoid querying selectionModel() from paint; it has triggered
                # sporadic native crashes during rapid async page updates.
                selected_rows = set(getattr(self, "_selected_rows_cache", set()))
                current_row = int(getattr(self, "_current_proxy_row_cache", -1))

                real_visible_items = [it for it in visible_items if it.get('index', -1) >= 0]
                if (not visible_items or not real_visible_items) and is_buffered:
                    import time
                    resize_anchor_live = (
                        getattr(self, '_resize_anchor_page', None) is not None
                        and time.time() <= float(getattr(self, '_resize_anchor_until', 0.0) or 0.0)
                    )
                    if not resize_anchor_live:
                        painter.setPen(Qt.GlobalColor.lightGray)
                        painter.drawText(self.viewport().rect(), Qt.AlignmentFlag.AlignCenter, "Loading target window...")
                    # Strict-mode recovery: if viewport landed in spacer void after a jump,
                    # move to nearest real masonry item so painting can resume immediately.
                    strategy = self._get_masonry_strategy(source_model) if source_model else "full_compat"
                    strict_mode = strategy == "windowed_strict"
                    if strict_mode and not (self._scrollbar_dragging or self._drag_preview_mode):
                        # During release-lock, the masonry recalc is in flight and will
                        # resolve the void; snapping here would corrupt the canonical
                        # scroll value (pixel y-coords vs. canonical domain).
                        _release_lock_live = (
                            getattr(self, '_release_page_lock_page', None) is not None
                            and time.time() < float(getattr(self, '_release_page_lock_until', 0.0) or 0.0)
                        )
                        _now = time.time()
                        _strict_jump_target = getattr(self, '_strict_jump_target_global', None)
                        _strict_jump_live = (
                            isinstance(_strict_jump_target, int)
                            and _strict_jump_target >= 0
                            and _now < float(getattr(self, '_strict_jump_until', 0.0) or 0.0)
                        )
                        _restore_anchor_live = (
                            _now <= float(getattr(self, '_restore_anchor_until', 0.0) or 0.0)
                        )
                        _strict_pending_target = (
                            _release_lock_live
                            or strict_wait_window_active
                            or _strict_jump_live
                            or _restore_anchor_live
                        )
                        total_items_i = int(total_items or 0)
                        page_size_i = int(page_size or 1000)
                        if _strict_pending_target:
                            target_global = None
                            for candidate in (
                                _strict_jump_target,
                                getattr(self, '_restore_target_global_index', None),
                                getattr(self, '_selected_global_lock_value', None),
                            ):
                                if isinstance(candidate, int) and candidate >= 0:
                                    target_global = int(candidate)
                                    break
                            if (
                                target_global is None
                                and total_items_i > 0
                                and page_size_i > 0
                                and hasattr(self, '_current_page')
                            ):
                                cur_page = max(
                                    0,
                                    min((total_items_i - 1) // page_size_i, int(getattr(self, '_current_page', 0) or 0)),
                                )
                                target_global = cur_page * page_size_i
                            if (
                                isinstance(target_global, int)
                                and target_global >= 0
                            ):
                                try:
                                    sb = self.verticalScrollBar()
                                    exact_target = (
                                        self._get_active_exact_target_global(source_model=source_model)
                                        if hasattr(self, '_get_active_exact_target_global')
                                        else None
                                    )
                                    if (
                                        exact_target is not None
                                        and int(exact_target) == int(target_global)
                                        and hasattr(self, '_get_restore_anchor_scroll_value')
                                    ):
                                        snap_y = self._get_restore_anchor_scroll_value(
                                            source_model,
                                            int(sb.maximum()),
                                        )
                                    else:
                                        snap_y = (
                                            self._get_strict_canonical_scroll_for_global(
                                                target_global,
                                                source_model=source_model,
                                                domain_max=int(sb.maximum()),
                                            )
                                            if hasattr(self, '_get_strict_canonical_scroll_for_global')
                                            else None
                                        )
                                    if snap_y is not None:
                                        snap_y = max(0, min(int(snap_y), int(sb.maximum())))
                                        if int(sb.value()) != snap_y:
                                            sb.setValue(snap_y)
                                except Exception:
                                    pass
                        else:
                            real_items_all = [it for it in self._masonry_items if it.get('index', -1) >= 0]
                            if real_items_all:
                                target_item = None
                                try:
                                    if total_items_i > 0 and page_size_i > 0:
                                        cur_page = max(0, min((total_items_i - 1) // page_size_i, int(getattr(self, '_current_page', 0) or 0)))
                                        p_start = cur_page * page_size_i
                                        p_end = min(total_items_i - 1, ((cur_page + 1) * page_size_i) - 1)
                                        page_candidates = [it for it in real_items_all if p_start <= int(it.get('index', -1)) <= p_end]
                                        if page_candidates:
                                            target_item = min(page_candidates, key=lambda it: int(it.get('y', 0)))
                                except Exception:
                                    target_item = None
                                if target_item is None:
                                    target_item = min(real_items_all, key=lambda it: abs(int(it.get('y', 0)) - int(scroll_offset)))
                                try:
                                    sb = self.verticalScrollBar()
                                    snap_y = max(0, min(int(target_item.get('y', 0)), int(sb.maximum())))
                                    now = time.time()
                                    if now - float(getattr(self, '_last_strict_void_snap_ts', 0.0) or 0.0) > 0.4:
                                        self._last_strict_void_snap_ts = now
                                        sb.setValue(snap_y)
                                except Exception:
                                    pass
                for item in visible_items:
                    # Draw spacers (negative index)
                    if item['index'] < 0:
                        # Spacer tokens keep Y continuity for windowed masonry.
                        # Avoid painting a full opaque block; it can appear as a giant gray square.
                        continue

                    # Construct valid index for painting
                    # ALWAYS map global index to loaded row in masonry mode
                    if hasattr(source_model, 'get_loaded_row_for_global_index'):
                        src_row = source_model.get_loaded_row_for_global_index(item['index'])
                    else:
                        src_row = item['index']
                    
                    if src_row == -1:
                        # Not loaded or belongs to a different view state
                        skipped_count += 1
                        continue
                    
                    
                    src_index = source_model.index(src_row, 0)
                    index = self.model().mapFromSource(src_index)

                    if not index.isValid():
                        continue

                    # Adjust rect to viewport coordinates
                    visual_rect = QRect(
                        item['rect'].x(),
                        item['rect'].y() - scroll_offset,
                        item['rect'].width(),
                        item['rect'].height()
                    )

                    # Skip if completely outside viewport (after buffer)
                    if visual_rect.bottom() < -buffer or visual_rect.top() > viewport_height + buffer:
                        continue
                    
                    # Create option for delegate using QStyleOptionViewItem
                    option = QStyleOptionViewItem()
                    option.rect = visual_rect
                    option.decorationSize = QSize(item['rect'].width(), item['rect'].height())
                    option.decorationAlignment = Qt.AlignCenter
                    option.palette = self.palette()  # Set palette for stamp drawing

                    # Set state flags
                    is_selected = index.row() in selected_rows
                    is_current = (current_row >= 0) and (index.row() == current_row)

                    # DEBUG: Report skipped items (only at deep scroll to avoid spam)
                    # if skipped_count > 0 and scroll_offset > 50000:
                    #    pass
                    # print(f"[PAINT_DEBUG] scroll={scroll_offset}, visible={len(visible_items)}, painted={items_painted}, skipped={skipped_count}, first_skipped={first_skipped}")

                    # Debug: log selection state for visible items
                    # if is_selected or is_current:
                    #     print(f"[DEBUG] Painting row={item.index}, is_selected={is_selected}, is_current={is_current}")

                    if is_selected:
                        option.state |= QStyle.StateFlag.State_Selected
                    if is_current:
                        option.state |= QStyle.StateFlag.State_HasFocus



                    # ALWAYS paint using delegate (it handles placeholders now)
                    # Fast scroll optimization removed because it prevented placeholders from showing
                    self.itemDelegate().paint(painter, option, index)

                    # Draw the selection border only for selected items. The
                    # current item may be intentionally deselected after a
                    # Ctrl+click, so treating it as selected leaves a stale
                    # selection highlight on screen.
                    if is_selected:
                        painter.save()
                        pen = QPen(QColor(0, 120, 215), 4 if is_current else 2)
                        painter.setPen(pen)
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        painter.drawRect(visual_rect.adjusted(2, 2, -2, -2))
                        painter.restore()
                
                    # (Fast scroll optimization block removed)
                        # Debug: show rect for selected items
                        # print(f"[DEBUG] Painted selected item row={item.index}, visual_rect={visual_rect}, original_rect={item.rect}")

                    # Record absolute rect for click hit-testing
                    painted_hit_regions[item['index']] = QRect(
                        item['rect'].x(), item['rect'].y(),
                        item['rect'].width(), item['rect'].height(),
                    )
                    items_painted += 1

                # Commit painted snapshot so click handler uses it.
                import time as _time_mod
                self._painted_hit_regions = painted_hit_regions
                self._painted_hit_regions_time = _time_mod.time()
                self._painted_hit_regions_scroll_offset = scroll_offset

                painter.end()

            except Exception as e:
                # Catch any crashes during masonry painting to prevent segfaults
                print(f"[PAINT ERROR] Masonry paint crashed: {e}")
                import traceback
                traceback.print_exc()
                # Fall back to default painting
                super().paintEvent(event)
            finally:
                # Clear painting flag to allow layout changes again
                self._painting = False
        else:
            # Use default painting
            super().paintEvent(event)


    @Slot(Grid)
    def show_crop_size(self, grid):
        index = self.currentIndex()
        if index.isValid():
            image = index.data(Qt.ItemDataRole.UserRole)
            if grid is None:
                self.delegate.remove_label(index)
            else:
                crop_delta = grid.screen.size() - grid.visible.size()
                crop_fit = max(crop_delta.width(), crop_delta.height())
                crop_fit_text = f' (-{crop_fit})' if crop_fit > 0 else ''
                label = f'image: {image.dimensions[0]}x{image.dimensions[1]}\n'\
                        f'crop: {grid.screen.width()}x{grid.screen.height()}{crop_fit_text}\n'\
                        f'target: {grid.target.width()}x{grid.target.height()}'
                if grid.aspect_ratio is not None:
                    label += '✅' if grid.aspect_ratio[2] else ''
                    label += f'  {grid.aspect_ratio[0]}:{grid.aspect_ratio[1]}'
                self.delegate.update_label(index, label)


    def _disable_updates(self):
        """Disable widget updates during model reset."""
        self.setUpdatesEnabled(False)
        self.viewport().setUpdatesEnabled(False)


    def _enable_updates(self):
        """Re-enable widget updates after model reset."""
        # Defer re-enabling updates to next event loop iteration
        # This ensures the view's internal state is fully updated before repainting
        QTimer.singleShot(0, self, self._do_enable_updates)


    def _do_enable_updates(self):
        """Actually re-enable updates (called after event loop processes)."""
        # A deferred enable from an earlier reset must not reopen painting
        # during a newer reset. The current modelReset handler will queue a
        # fresh enable when that reset completes.
        if getattr(self, "_model_resetting", False):
            return
        self.setUpdatesEnabled(True)
        self.viewport().setUpdatesEnabled(True)

        preserve_masonry = bool(
            getattr(self, "_preserve_masonry_during_reset", False)
        )
        # Clear stale masonry data for a folder switch. A targeted metadata
        # filter refresh keeps the old geometry visible until the replacement
        # page has been recalculated, preventing a blank viewport.
        if not preserve_masonry:
            self._masonry_items = []
            self._masonry_total_height = 0
        else:
            self._masonry_index_map = None
            self._last_masonry_window_signature = None
        self._current_page = 0
        self._last_stable_scroll_value = 0
        self._strict_virtual_avg_height = 0.0
        self._strict_masonry_avg_h = 0.0
        self._strict_drag_frozen_max = 0
        self._strict_drag_frozen_until = 0.0
        self._strict_scroll_max_floor = 0

        # Reset preload state and start thumbnail loading immediately
        self._preload_index = 0
        self._preload_complete = False
        self._thumbnails_loaded.clear()
        self._thumbnail_cache_hits.clear()
        self._thumbnail_cache_misses.clear()
        # Start preloading immediately so users see progress bar right away
        QTimer.singleShot(100, self._preload_all_thumbnails)
        self._preserve_masonry_during_reset = False


    @Slot()
    def invert_selection(self):
        source_model = self.proxy_image_list_model.sourceModel()
        if (
            source_model is not None
            and getattr(source_model, '_paginated_mode', False)
        ):
            if getattr(self, '_virtual_select_all_active', False):
                current_mode = getattr(
                    self,
                    '_virtual_selection_mode',
                    'all_except',
                )
                self._virtual_selection_mode = (
                    'only' if current_mode == 'all_except' else 'all_except'
                )
            else:
                selected_paths = {}
                for index in self.selectedIndexes():
                    image = index.data(Qt.ItemDataRole.UserRole)
                    if image is None or not getattr(image, 'path', None):
                        continue
                    path_text = str(image.path)
                    selected_paths[self._virtual_selection_path_key(path_text)] = (
                        path_text
                    )
                self._virtual_select_all_active = True
                self._virtual_selection_mode = 'all_except'
                self._virtual_selection_paths = selected_paths
            self._restore_virtual_selection_for_loaded_rows()
            return

        self.clear_virtual_all_selection()
        selected_proxy_rows = {index.row() for index in self.selectedIndexes()}
        all_proxy_rows = set(range(self.proxy_image_list_model.rowCount()))
        unselected_proxy_rows = all_proxy_rows - selected_proxy_rows
        first_unselected_proxy_row = min(unselected_proxy_rows, default=0)
        item_selection = QItemSelection()
        for row in unselected_proxy_rows:
            item_selection.append(
                QItemSelectionRange(self.proxy_image_list_model.index(row, 0)))
        self.setCurrentIndex(self.model().index(first_unselected_proxy_row, 0))
        self.selectionModel().select(
            item_selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)


    @Slot()
    def selectAll(self):
        source_model = self.proxy_image_list_model.sourceModel()
        self._virtual_select_all_active = bool(
            source_model is not None
            and getattr(source_model, '_paginated_mode', False)
        )
        self._virtual_selection_mode = (
            'all_except' if self._virtual_select_all_active else None
        )
        self._virtual_selection_paths = {}
        self._apply_virtual_selection_to_loaded_rows()
        self.selection_summary_changed.emit()


    @Slot()
    def clear_virtual_all_selection(self):
        if not getattr(self, '_virtual_select_all_active', False):
            return
        self._virtual_select_all_active = False
        self._virtual_selection_mode = None
        self._virtual_selection_paths = {}
        self.selection_summary_changed.emit()


    def _selection_path_entries(self, indexes) -> tuple[tuple[str, str], ...]:
        entries = {}
        for index in indexes:
            image = index.data(Qt.ItemDataRole.UserRole)
            path = getattr(image, 'path', None) if image is not None else None
            if path is None:
                continue
            path_text = str(path)
            entries[self._virtual_selection_path_key(path_text)] = path_text
        return tuple(sorted(entries.items()))


    def _capture_selection_snapshot(self):
        """Capture selection by media path instead of volatile model row."""
        current = self.currentIndex()
        current_entries = self._selection_path_entries([current]) if current.isValid() else ()
        current_path = current_entries[0] if current_entries else None
        virtual_paths = tuple(
            sorted((getattr(self, '_virtual_selection_paths', {}) or {}).items())
        )
        return (
            bool(getattr(self, '_virtual_select_all_active', False)),
            str(getattr(self, '_virtual_selection_mode', '') or ''),
            virtual_paths,
            self._selection_path_entries(self.selectedIndexes()),
            current_path,
        )


    def _on_selection_history_changed(self, *_args):
        """Coalesce one user selection gesture into one undo entry."""
        if (
            getattr(self, '_selection_history_suspended', False)
            or getattr(self, '_model_resetting', False)
        ):
            return

        snapshot = self._capture_selection_snapshot()
        if self._selection_history_current is None:
            self._selection_history_current = snapshot
            return
        if self._selection_history_pending_before is None:
            if snapshot == self._selection_history_current:
                return
            self._selection_history_pending_before = self._selection_history_current
        self._selection_history_pending_after = snapshot
        if self._selection_history_flush_scheduled:
            return
        self._selection_history_flush_scheduled = True
        QTimer.singleShot(0, self, self._flush_selection_history_pending)


    def _flush_selection_history_pending(self):
        self._selection_history_flush_scheduled = False
        before = self._selection_history_pending_before
        after = self._selection_history_pending_after
        self._selection_history_pending_before = None
        self._selection_history_pending_after = None
        if before is None or after is None or before == after:
            return

        self._selection_history.append(before)
        del self._selection_history[:-32]
        timestamps = getattr(self, '_selection_history_timestamps', None)
        if timestamps is None:
            self._selection_history_timestamps = []
            timestamps = self._selection_history_timestamps
        timestamps.append(time.monotonic_ns())
        del timestamps[:-32]
        self._selection_redo_history.clear()
        getattr(self, '_selection_redo_timestamps', []).clear()
        self._selection_history_current = after
        self.selection_history_changed.emit()


    def _flush_selection_history(self):
        if getattr(self, '_selection_history_flush_scheduled', False):
            self._flush_selection_history_pending()


    def can_undo_selection(self) -> bool:
        self._flush_selection_history()
        return bool(getattr(self, '_selection_history', []))


    def can_redo_selection(self) -> bool:
        self._flush_selection_history()
        return bool(getattr(self, '_selection_redo_history', []))


    def selection_undo_timestamp(self) -> int:
        self._flush_selection_history()
        timestamps = getattr(self, '_selection_history_timestamps', [])
        return int(timestamps[-1]) if timestamps else 0


    def selection_redo_timestamp(self) -> int:
        self._flush_selection_history()
        timestamps = getattr(self, '_selection_redo_timestamps', [])
        return int(timestamps[-1]) if timestamps else 0


    def _restore_selection_snapshot(self, snapshot):
        virtual_active, virtual_mode, virtual_paths, selected_paths, current_path = snapshot
        selected_keys = {key for key, _path in selected_paths}
        current_key = current_path[0] if current_path else None
        model = self.model()
        selection_model = self.selectionModel()
        if model is None or selection_model is None:
            return

        self._selection_history_suspended = True
        try:
            if virtual_active:
                self._virtual_select_all_active = True
                self._virtual_selection_mode = virtual_mode or 'all_except'
                self._virtual_selection_paths = dict(virtual_paths)
                self._apply_virtual_selection_to_loaded_rows()
            else:
                self._virtual_select_all_active = False
                self._virtual_selection_mode = None
                self._virtual_selection_paths = {}
                selection_model.clearSelection()
                current_match = None
                first_selected = None
                for row in range(model.rowCount()):
                    index = model.index(row, 0)
                    path_entries = self._selection_path_entries([index])
                    path_key = path_entries[0][0] if path_entries else None
                    if path_key == current_key:
                        current_match = index
                    if path_key in selected_keys:
                        selection_model.select(index, QItemSelectionModel.Select)
                        if first_selected is None:
                            first_selected = index
                current_match = current_match or first_selected
                if current_match is not None and current_match.isValid():
                    selection_model.setCurrentIndex(
                        current_match,
                        QItemSelectionModel.NoUpdate,
                    )

            if virtual_active and current_key is not None:
                for row in range(model.rowCount()):
                    index = model.index(row, 0)
                    path_entries = self._selection_path_entries([index])
                    if path_entries and path_entries[0][0] == current_key:
                        selection_model.setCurrentIndex(
                            index,
                            QItemSelectionModel.NoUpdate,
                        )
                        break
            self._selection_history_current = snapshot
            self.viewport().update()
            self.selection_summary_changed.emit()
        finally:
            self._selection_history_suspended = False


    def undo_selection(self) -> bool:
        self._flush_selection_history()
        if not self._selection_history:
            return False
        current = self._selection_history_current or self._capture_selection_snapshot()
        target = self._selection_history.pop()
        timestamps = getattr(self, '_selection_history_timestamps', [])
        action_timestamp = timestamps.pop() if timestamps else time.monotonic_ns()
        self._selection_redo_history.append(current)
        redo_timestamps = getattr(self, '_selection_redo_timestamps', None)
        if redo_timestamps is None:
            self._selection_redo_timestamps = []
            redo_timestamps = self._selection_redo_timestamps
        redo_timestamps.append(action_timestamp)
        self._restore_selection_snapshot(target)
        self.selection_history_changed.emit()
        return True


    def redo_selection(self) -> bool:
        self._flush_selection_history()
        if not self._selection_redo_history:
            return False
        current = self._selection_history_current or self._capture_selection_snapshot()
        target = self._selection_redo_history.pop()
        redo_timestamps = getattr(self, '_selection_redo_timestamps', [])
        action_timestamp = (
            redo_timestamps.pop() if redo_timestamps else time.monotonic_ns()
        )
        self._selection_history.append(current)
        timestamps = getattr(self, '_selection_history_timestamps', None)
        if timestamps is None:
            self._selection_history_timestamps = []
            timestamps = self._selection_history_timestamps
        timestamps.append(action_timestamp)
        self._restore_selection_snapshot(target)
        self.selection_history_changed.emit()
        return True


    def has_virtual_dataset_selection(self) -> bool:
        source_model = self.proxy_image_list_model.sourceModel()
        return bool(
            getattr(self, '_virtual_select_all_active', False)
            and source_model is not None
            and getattr(source_model, '_paginated_mode', False)
        )


    def ensure_materialized_selection(self, action_name: str) -> bool:
        """Reject loaded-row-only actions while a dataset selection is active."""
        if not self.has_virtual_dataset_selection():
            return True
        QMessageBox.warning(
            self,
            'Dataset-wide Selection',
            f'{action_name} cannot safely run on a dataset-wide selection yet.\n\n'
            'No images were changed. Clear the selection and explicitly select '
            'loaded items, or use Auto-Captioner, Auto-Markings, Pipeline, or '
            'Export, which stream dataset-wide selections.',
        )
        return False


    def update_virtual_selection_for_toggle(
        self,
        proxy_index: QModelIndex,
        *,
        was_selected: bool,
    ) -> bool:
        """Record one Ctrl-click as an inclusion/exclusion in virtual state."""
        if not self.has_virtual_dataset_selection() or not proxy_index.isValid():
            return False
        image = proxy_index.data(Qt.ItemDataRole.UserRole)
        if image is None or not getattr(image, 'path', None):
            return False

        path_text = str(image.path)
        path_key = self._virtual_selection_path_key(path_text)
        path_map = dict(getattr(self, '_virtual_selection_paths', {}) or {})
        mode = getattr(self, '_virtual_selection_mode', 'all_except')
        if mode == 'only':
            if was_selected:
                path_map.pop(path_key, None)
            else:
                path_map[path_key] = path_text
        else:
            if was_selected:
                path_map[path_key] = path_text
            else:
                path_map.pop(path_key, None)
        self._virtual_selection_paths = path_map
        self.selection_summary_changed.emit()
        return True


    def set_current_index_preserving_virtual_selection(
        self,
        proxy_index: QModelIndex,
    ):
        """Move the current row without collapsing a logical dataset selection."""
        selection_model = self.selectionModel()
        if selection_model is None:
            self.setCurrentIndex(proxy_index)
            return
        if self.has_virtual_dataset_selection():
            selection_model.setCurrentIndex(
                proxy_index,
                QItemSelectionModel.SelectionFlag.NoUpdate,
            )
            self._restore_virtual_selection_for_loaded_rows()
            return
        selection_model.setCurrentIndex(
            proxy_index,
            QItemSelectionModel.SelectionFlag.ClearAndSelect,
        )


    def clearSelection(self):
        self.clear_virtual_all_selection()
        QListView.clearSelection(self)


    def _restore_virtual_selection_for_loaded_rows(self, *_args):
        if not getattr(self, '_virtual_select_all_active', False):
            return
        self._apply_virtual_selection_to_loaded_rows()
        self.selection_summary_changed.emit()


    @staticmethod
    def _virtual_selection_path_key(path) -> str:
        return str(path or '').replace('\\', '/').casefold()


    def _apply_virtual_selection_to_loaded_rows(self):
        if not getattr(self, '_virtual_select_all_active', False):
            QListView.selectAll(self)
            return

        mode = getattr(self, '_virtual_selection_mode', 'all_except')
        path_map = getattr(self, '_virtual_selection_paths', {}) or {}
        path_keys = set(path_map)
        self._applying_virtual_select_all = True
        try:
            selection_model = self.selectionModel()
            if mode == 'all_except':
                QListView.selectAll(self)
                selection_flag = QItemSelectionModel.SelectionFlag.Deselect
            else:
                QListView.clearSelection(self)
                selection_flag = QItemSelectionModel.SelectionFlag.Select

            for row in range(self.proxy_image_list_model.rowCount()):
                index = self.proxy_image_list_model.index(row, 0)
                image = index.data(Qt.ItemDataRole.UserRole)
                if image is None or not getattr(image, 'path', None):
                    continue
                if self._virtual_selection_path_key(image.path) in path_keys:
                    selection_model.select(index, selection_flag)
        finally:
            self._applying_virtual_select_all = False


    def get_selected_image_count(self) -> int:
        source_model = self.proxy_image_list_model.sourceModel()
        if (
            getattr(self, '_virtual_select_all_active', False)
            and source_model is not None
            and getattr(source_model, '_paginated_mode', False)
        ):
            total_count = int(getattr(source_model, '_total_count', 0) or 0)
            path_count = len(
                getattr(self, '_virtual_selection_paths', {}) or {}
            )
            if getattr(self, '_virtual_selection_mode', 'all_except') == 'only':
                return min(total_count, path_count)
            return max(0, total_count - path_count)
        return len(self.selectedIndexes())


    def get_selected_image_batch(self):
        source_model = self.proxy_image_list_model.sourceModel()
        if (
            source_model is not None
            and getattr(source_model, '_paginated_mode', False)
        ):
            is_virtual = getattr(self, '_virtual_select_all_active', False)
            if is_virtual:
                selection_mode = getattr(
                    self,
                    '_virtual_selection_mode',
                    'all_except',
                )
                selection_paths = tuple(
                    (getattr(self, '_virtual_selection_paths', {}) or {}).values()
                )
            else:
                selection_mode = 'only'
                selection_paths = tuple(
                    str(image.path)
                    for image in (
                        index.data(Qt.ItemDataRole.UserRole)
                        for index in self.selectedIndexes()
                    )
                    if image is not None and getattr(image, 'path', None)
                )
            batch = source_model.create_paginated_image_batch(
                selection_mode=selection_mode,
                selection_paths=selection_paths,
            )
            if batch is not None:
                return batch
        return self.get_selected_image_indices()


    def get_selected_images(self) -> list[Image]:
        selected_image_proxy_indices = self.selectedIndexes()
        selected_images = [index.data(Qt.ItemDataRole.UserRole)
                           for index in selected_image_proxy_indices]
        return selected_images


    @Slot()
    def copy_selected_image_tags(self):
        if not self.ensure_materialized_selection('Copy Tags'):
            return
        selected_images = self.get_selected_images()
        selected_image_captions = [self.tag_separator.join(image.tags)
                                   for image in selected_images]
        QApplication.clipboard().setText('\n'.join(selected_image_captions))


    def get_selected_image_indices(self) -> list[QModelIndex]:
        if self.has_virtual_dataset_selection():
            raise RuntimeError(
                'Dataset-wide selections cannot be represented as QModelIndex values; '
                'use get_selected_image_batch().'
            )
        selected_image_proxy_indices = self.selectedIndexes()
        # print(f"[DEBUG] get_selected_image_indices: proxy indices = {[idx.row() for idx in selected_image_proxy_indices]}")
        selected_image_indices = [
            self.proxy_image_list_model.mapToSource(proxy_index)
            for proxy_index in selected_image_proxy_indices]
        # print(f"[DEBUG] get_selected_image_indices: source indices = {[idx.row() for idx in selected_image_indices]}")
        return selected_image_indices


    @Slot()
    def paste_tags(self):
        selected_image_count = self.get_selected_image_count()
        if selected_image_count > 1:
            reply = get_confirmation_dialog_reply(
                title='Paste Tags',
                question=f'Paste tags to {selected_image_count} selected '
                         f'images?')
            if reply != QMessageBox.StandardButton.Yes:
                return
        tags = QApplication.clipboard().text().split(self.tag_separator)
        selected_images = self.get_selected_image_batch()
        self.tags_paste_requested.emit(tags, selected_images)


    @Slot()
    def copy_selected_image_file_names(self):
        if not self.ensure_materialized_selection('Copy File Names'):
            return
        selected_images = self.get_selected_images()
        selected_image_file_names = [image.path.name
                                     for image in selected_images]
        QApplication.clipboard().setText('\n'.join(selected_image_file_names))


    @Slot()
    def copy_selected_image_paths(self):
        if not self.ensure_materialized_selection('Copy Paths'):
            return
        selected_images = self.get_selected_images()
        selected_image_paths = [str(image.path) for image in selected_images]
        QApplication.clipboard().setText('\n'.join(selected_image_paths))


    @Slot()
    def move_selected_images(self):
        if not self.ensure_materialized_selection('Move Images'):
            return
        selected_images = self.get_selected_images()
        selected_image_count = len(selected_images)
        caption = (f'Select directory to move {selected_image_count} selected '
                   f'{pluralize("Image", selected_image_count)} and '
                   f'{pluralize("caption", selected_image_count)} to')
        move_directory_path = QFileDialog.getExistingDirectory(
            parent=self, caption=caption,
            dir=settings.value('directory_path', type=str))
        if not move_directory_path:
            return
        move_directory_path = Path(move_directory_path)

        # Check if any selected videos are currently loaded and unload them
        # Hierarchy: ImageListView -> container -> ImageList (QDockWidget) -> MainWindow
        main_window = self.parent().parent().parent()  # Get main window reference
        video_was_cleaned = False
        image_viewer = getattr(main_window, 'image_viewer', None)
        video_player = getattr(image_viewer, 'video_player', None)
        video_path = getattr(video_player, 'video_path', None)
        if video_path:
            currently_loaded_path = Path(video_path)
            # Check if we're moving the currently loaded video
            for image in selected_images:
                if image.path == currently_loaded_path:
                    # Unload the video first (stop playback and release resources)
                    video_player.cleanup()
                    video_was_cleaned = True
                    break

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

        for image in selected_images:
            try:
                image.path.replace(move_directory_path / image.path.name)
                caption_file_path = image.path.with_suffix('.txt')
                if caption_file_path.exists():
                    caption_file_path.replace(
                        move_directory_path / caption_file_path.name)
                for json_file_path in existing_json_sidecar_paths_for_media(image.path):
                    json_file_path.replace(move_directory_path / json_file_path.name)
            except OSError as e:
                QMessageBox.critical(self, 'Error',
                                     f'Failed to move {image.path} to '
                                     f'{move_directory_path}.\n{str(e)}')
        self.directory_reload_requested.emit()
