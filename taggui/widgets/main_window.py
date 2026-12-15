import json
import gc
import subprocess
import sys
import os
import time
import hashlib
import threading
from collections import deque
from pathlib import Path

from PySide6.QtCore import QEvent, QFile, QItemSelectionModel, QKeyCombination, QModelIndex, QPersistentModelIndex, QPoint, QPointF, QUrl, Qt, QThread, QTimer, Slot, QSize, QRect, QRectF, Signal
from PySide6.QtGui import (QAction, QActionGroup, QCloseEvent, QDesktopServices,
                           QCursor, QIcon, QKeySequence, QShortcut, QMouseEvent, QPainter, QColor, QPen, QFont)
from PySide6.QtWidgets import (QAbstractItemView, QAbstractSpinBox, QApplication, QComboBox, QFileDialog, QInputDialog, QMainWindow,
                               QMessageBox, QStackedWidget, QToolBar, QSlider, QFrame,
                               QVBoxLayout, QWidget, QSizePolicy, QHBoxLayout,
                               QLabel, QPushButton, QLineEdit, QTextEdit, QPlainTextEdit, QMenu,
                               QGraphicsView, QGraphicsTextItem)

from controllers.video_editing_controller import VideoEditingController
from controllers.marking_effects_controller import MarkingEffectsController
from controllers.toolbar_manager import ToolbarManager
from controllers.menu_manager import MenuManager
from controllers.quick_sort_controller import QuickSortController
from controllers.quick_tag_controller import QuickTagController
from controllers.signal_manager import SignalManager
from controllers.dock_drag import DockDragController
from controllers.dock_width_ratio import DockWidthRatioController
from controllers.panel_zoom import PanelZoomController
from skins.application import ApplicationSkinController, set_skin_stylesheet
from models.image_list_model import ImageListModel
from models.image_tag_list_model import ImageTagListModel
from models.proxy_image_list_model import ProxyImageListModel
from models.tag_counter_model import TagCounterModel
from utils.icons import taggui_icon
from utils.big_widgets import BigPushButton
from utils.diagnostic_logging import diagnostic_print, diagnostic_time_prefix
from utils.image import Image
from utils.caption_annotations import (
    included_caption_tags,
    save_caption_workspace,
)
from utils.key_press_forwarder import KeyPressForwarder
from utils.review_marks import (
    REVIEW_BADGE_CORNER_RADIUS_SETTINGS_KEY,
    REVIEW_BADGE_SCHEMA_SETTINGS_KEY,
    REVIEW_BADGE_FONT_SIZE_SETTINGS_KEY,
    REVIEW_BADGE_TEXT_COLOR_SETTINGS_KEY,
    ReviewFlag,
    get_review_badge_spec_for_flag,
    get_review_badge_spec_for_id,
    get_review_badge_spec_for_rank,
    get_review_shortcut_action,
    normalize_review_state,
    serialize_review_flags,
)
from utils.image_index_db import ImageIndexDB
from utils.instance_relay import remember_preferred_server_name
from utils.lazy_tokenizer import LazyTokenizer
from utils.load_options import LimitedLoadOptions
from utils.qt_event_safety import safe_event_type
from utils.search_text import tag_search_highlight
from utils.settings import DEFAULT_SETTINGS, settings, get_tag_separator
from utils.sidecar import (
    is_taggui_metadata_dict,
    preferred_taggui_sidecar_read_path,
    taggui_sidecar_path,
)
from utils.shortcut_remover import ShortcutRemover
from utils.utils import get_confirmation_dialog_reply, get_resource_path, pluralize
try:
    from version import APP_NAME, __version__
except ImportError:
    from ..version import APP_NAME, __version__
from widgets.all_tags_editor import AllTagsEditor
from widgets.auto_captioner import AutoCaptioner
from widgets.auto_markings import AutoMarkings
from widgets.image_list import ImageList
from widgets.image_tags_editor import ImageTagsEditor
from widgets.ideogram_caption_editor import IdeogramCaptionEditor
from widgets.pipeline_editor import PipelineEditor
from widgets.quick_sort_panel import QuickSortPanel
from widgets.quick_tag_panel import QuickTagPanel
from widgets.folder_tree_panel import FolderTreePanel
from widgets.image_viewer import ImageViewer
from widgets.floating_viewer_window import FloatingViewerWindow
from controllers.floating_wall_controller import FloatingWallController
from widgets.compare_drag_coordinator import CompareDragCoordinator, CompareTargetCandidate, select_best_target
from widgets.compare_drop_feedback_overlay import CompareDropFeedbackOverlay
from widgets.video_sync_coordinator import VideoSyncCoordinator
from widgets.context_switch_manager import ContextSwitchManager

TOKENIZER_DIRECTORY_PATH = Path('clip-vit-base-patch32')


def _is_media_comparison_widget(widget) -> bool:
    """Identify an existing comparison without importing its command-only UI."""
    comparison_module = sys.modules.get("widgets.media_comparison_widget")
    if comparison_module is None:
        return False
    return isinstance(widget, comparison_module.MediaComparisonWidget)


def _get_loaded_video_player(main_window):
    """Return the constructed video player, if lazy video support has created one."""
    image_viewer = getattr(main_window, 'image_viewer', None)
    return getattr(image_viewer, 'video_player', None)


def _removed_review_badge_ids(current_rank, current_flags, next_rank, next_flags):
    """Return badge types removed by a review-state transition."""
    removed = set()
    if current_rank and int(current_rank) != int(next_rank):
        spec = get_review_badge_spec_for_rank(current_rank)
        if spec is not None:
            removed.add(spec.badge_id)
    removed_flags = int(current_flags) & ~int(next_flags)
    for flag in (
        ReviewFlag.REJECT,
        ReviewFlag.WARNING,
        ReviewFlag.QUESTION,
        ReviewFlag.IDEA,
    ):
        if not (removed_flags & int(flag)):
            continue
        spec = get_review_badge_spec_for_flag(flag)
        if spec is not None:
            removed.add(spec.badge_id)
    return removed


def _last_review_sticker_rank(stickers) -> int:
    """Return the most recently placed remaining rank sticker, if any."""
    for sticker in reversed(tuple(stickers or ())):
        spec = get_review_badge_spec_for_id(sticker.badge_id)
        if spec is not None and spec.kind == 'rank' and spec.rank:
            return int(spec.rank)
    return 0


class PerfHudOverlay(QWidget):
    """Small translucent HUD with sparkline for UI timing diagnostics."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAutoFillBackground(False)
        self.setMouseTracking(True)
        self._ui_ms_samples = deque(maxlen=160)
        self._playback_ms_samples = deque(maxlen=160)
        self._lines = []
        self._mode = "ui"
        self._dragging = False
        self._resizing = False
        self._drag_offset = QPoint()
        self._resize_start_global = QPoint()
        self._resize_start_size = QSize()
        self._on_mode_changed = None
        self._on_geometry_changed = None
        self._resize_grip_px = 20
        self._title_bar_h = 28
        self.setFixedSize(360, 152)
        self.setMinimumSize(280, 120)
        self.setMaximumSize(16777215, 16777215)
        self._graph_rect = QRectF()
        self._line_rects = []
        self._last_tooltip_key = None
        self._mode_btn = QPushButton("Mode: UI", self)
        self._mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._mode_btn.setStyleSheet(
            "QPushButton { background: rgba(40,48,62,220); color: #EAF2FF; border: 1px solid rgba(160,190,255,120);"
            " border-radius: 5px; padding: 2px 8px; font-size: 10px; font-weight: 600; }"
            "QPushButton:hover { background: rgba(56,68,88,230); }"
        )
        self._mode_btn.setToolTip("Switch graph mode:\n- UI: app main-thread timing\n- Playback: video frame cadence timing")
        self._mode_btn.clicked.connect(self._cycle_mode)
        self.hide()

    def _parent_global_bounds(self):
        parent = self.parentWidget()
        if parent is None:
            return None
        try:
            return parent.frameGeometry()
        except Exception:
            return None

    def set_metrics(self, *, ui_ms: float, playback_ms: float | None, lines: list[str]):
        self._ui_ms_samples.append(float(max(0.0, ui_ms)))
        if playback_ms is not None:
            self._playback_ms_samples.append(float(max(0.0, playback_ms)))
        self._lines = list(lines)
        self.update()

    def set_mode_changed_callback(self, callback):
        self._on_mode_changed = callback

    def set_geometry_changed_callback(self, callback):
        self._on_geometry_changed = callback

    def _cycle_mode(self):
        self._mode = "playback" if self._mode == "ui" else "ui"
        self._mode_btn.setText("Mode: Playback" if self._mode == "playback" else "Mode: UI")
        if callable(self._on_mode_changed):
            try:
                self._on_mode_changed(self._mode)
            except Exception:
                pass
        self.update()

    def _graph_samples(self):
        if self._mode == "playback":
            return list(self._playback_ms_samples)
        return list(self._ui_ms_samples)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        panel_rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(QColor(12, 14, 18, 210))
        painter.setPen(QPen(QColor(130, 180, 255, 160), 1))
        painter.drawRoundedRect(panel_rect, 8, 8)

        dynamic_title_h = max(24, min(42, int(self.height() * 0.16)))
        graph_h = max(56, int(self.height() * 0.42))
        graph_rect = QRectF(10, dynamic_title_h + 2, self.width() - 20, graph_h)
        self._graph_rect = graph_rect
        painter.setBrush(QColor(0, 0, 0, 90))
        painter.setPen(QPen(QColor(180, 220, 255, 80), 1))
        painter.drawRoundedRect(graph_rect, 5, 5)

        painter.setPen(QPen(QColor(225, 236, 255, 190), 1))
        title_font_size = max(9, min(16, int(self.height() * 0.08)))
        painter.setFont(QFont("Consolas", title_font_size, QFont.Weight.Bold))
        painter.drawText(12, max(18, dynamic_title_h - 8), "Performance HUD")

        samples = self._graph_samples()
        if len(samples) >= 2:
            # Dynamic range keeps sparkline sensitive while still showing spikes.
            sorted_vals = sorted(samples)
            p95 = sorted_vals[int(max(0, min(len(sorted_vals) - 1, round(len(sorted_vals) * 0.95) - 1)))]
            if self._mode == "playback":
                ymax = max(33.3, min(3000.0, max(66.0, p95 * 1.35)))
            else:
                ymax = max(22.0, min(1200.0, max(33.3, p95 * 1.35)))
            ymin = 0.0
            step_x = graph_rect.width() / max(1, (len(samples) - 1))
            points_raw = []
            points_smooth = []
            clipped_raw_x = []
            # Exponential moving average for trend readability.
            ema = samples[0]
            alpha = 0.20
            for i, value in enumerate(samples):
                v = max(ymin, min(ymax, value))
                if value > ymax:
                    clipped_raw_x.append(graph_rect.left() + (i * step_x))
                t = (v - ymin) / (ymax - ymin)
                x = graph_rect.left() + (i * step_x)
                y = graph_rect.bottom() - (t * graph_rect.height())
                points_raw.append(QPoint(int(x), int(y)))

                ema = (alpha * value) + ((1.0 - alpha) * ema)
                ve = max(ymin, min(ymax, ema))
                te = (ve - ymin) / (ymax - ymin)
                ye = graph_rect.bottom() - (te * graph_rect.height())
                points_smooth.append(QPoint(int(x), int(ye)))

            # Reference lines: 60 FPS (16.7ms) and 30 FPS (33.3ms).
            for ref_ms, color in ((16.7, QColor(255, 255, 255, 80)), (33.3, QColor(255, 170, 80, 90))):
                if ref_ms <= ymax:
                    tr = (ref_ms - ymin) / (ymax - ymin)
                    yr = graph_rect.bottom() - (tr * graph_rect.height())
                    painter.setPen(QPen(color, 1))
                    painter.drawLine(int(graph_rect.left()) + 2, int(yr), int(graph_rect.right()) - 2, int(yr))

            # Raw line (sensitive spikes)
            painter.setPen(QPen(QColor(120, 220, 255, 180), 1))
            for i in range(1, len(points_raw)):
                painter.drawLine(points_raw[i - 1], points_raw[i])
            if clipped_raw_x:
                painter.setPen(QPen(QColor(255, 96, 96, 230), 1))
                y_top = int(graph_rect.top()) + 1
                y_mark = y_top + 6
                for x in clipped_raw_x:
                    xi = int(x)
                    painter.drawLine(xi, y_top, xi, y_mark)
            # Smoothed trend line
            painter.setPen(QPen(QColor(80, 255, 120, 235), 2))
            for i in range(1, len(points_smooth)):
                painter.drawLine(points_smooth[i - 1], points_smooth[i])
        elif self._mode == "playback":
            painter.setPen(QPen(QColor(240, 240, 240, 160), 1))
            painter.setFont(QFont("Consolas", 9))
            painter.drawText(int(graph_rect.left()) + 8, int(graph_rect.center().y()) + 4, "No playback data yet")

        painter.setPen(QPen(QColor(245, 248, 255), 1))
        info_font_size = max(8, int(self.height() * 0.075))
        # Auto-fit info text to panel width (no hard max clamp).
        if self._lines:
            test_font = QFont("Consolas", info_font_size)
            painter.setFont(test_font)
            max_line_w = max(painter.fontMetrics().horizontalAdvance(line) for line in self._lines[:4])
            allowed_w = max(140, int(self.width() - 24))
            if max_line_w > allowed_w:
                scale = allowed_w / max(1, max_line_w)
                info_font_size = max(7, int(info_font_size * scale))
            elif max_line_w < int(allowed_w * 0.70):
                grow = allowed_w / max(1, max_line_w)
                info_font_size = int(info_font_size * min(1.35, grow))
        painter.setFont(QFont("Consolas", info_font_size))
        y = int(graph_rect.bottom()) + 16
        self._line_rects = []
        for line in self._lines[:4]:
            line_h = max(16, int(info_font_size * 1.55))
            line_rect = QRectF(10, y - line_h + 4, self.width() - 20, line_h)
            self._line_rects.append(line_rect)
            painter.drawText(int(line_rect.left()) + 2, y, line)
            y += line_h

        # Resize grip hint
        grip = self.rect().adjusted(self.width() - self._resize_grip_px, self.height() - self._resize_grip_px, -2, -2)
        painter.setPen(QPen(QColor(170, 200, 255, 160), 1))
        painter.drawLine(grip.left() + 4, grip.bottom(), grip.right(), grip.top() + 4)
        painter.drawLine(grip.left() + 8, grip.bottom(), grip.right(), grip.top() + 8)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        btn_h = max(18, min(30, int(self.height() * 0.14)))
        btn_w = max(120, min(240, int(self.width() * 0.34)))
        self._mode_btn.setGeometry(self.width() - btn_w - 10, 6, btn_w, btn_h)
        mode_font_size = max(9, min(13, int(btn_h * 0.48)))
        self._mode_btn.setFont(QFont("Consolas", mode_font_size))

    def _is_in_resize_zone(self, pos: QPoint) -> bool:
        return (
            pos.x() >= self.width() - self._resize_grip_px
            and pos.y() >= self.height() - self._resize_grip_px
        )

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        if self._is_in_resize_zone(pos):
            self._resizing = True
            self._resize_start_global = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else self.mapToGlobal(pos)
            self._resize_start_size = self.size()
            event.accept()
            return
        if not self._mode_btn.geometry().contains(pos):
            self._dragging = True
            self._drag_offset = (event.globalPosition().toPoint() - self.pos()) if hasattr(event, "globalPosition") else (self.mapToGlobal(pos) - self.pos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        pos = event.position().toPoint() if hasattr(event, "position") else event.pos()
        global_pos = event.globalPosition().toPoint() if hasattr(event, "globalPosition") else self.mapToGlobal(pos)

        if self._resizing:
            delta = global_pos - self._resize_start_global
            new_w = max(self.minimumWidth(), self._resize_start_size.width() + delta.x())
            new_h = max(self.minimumHeight(), self._resize_start_size.height() + delta.y())
            parent_bounds = self._parent_global_bounds()
            if parent_bounds is not None:
                new_w = min(max(self.minimumWidth(), parent_bounds.width() - 6), new_w)
                new_h = min(max(self.minimumHeight(), parent_bounds.height() - 6), new_h)
            self.resize(new_w, new_h)
            if callable(self._on_geometry_changed):
                try:
                    self._on_geometry_changed(self.geometry())
                except Exception:
                    pass
            event.accept()
            return
        if self._dragging:
            new_pos = global_pos - self._drag_offset
            parent_bounds = self._parent_global_bounds()
            if parent_bounds is not None:
                min_x = parent_bounds.left()
                min_y = parent_bounds.top()
                max_x = parent_bounds.right() - self.width() + 1
                max_y = parent_bounds.bottom() - self.height() + 1
                new_pos.setX(max(min_x, min(max_x, new_pos.x())))
                new_pos.setY(max(min_y, min(max_y, new_pos.y())))
            self.move(new_pos)
            if callable(self._on_geometry_changed):
                try:
                    self._on_geometry_changed(self.geometry())
                except Exception:
                    pass
            event.accept()
            return

        if self._is_in_resize_zone(pos):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
            self._set_context_tooltip("resize")
        elif not self._mode_btn.geometry().contains(pos):
            self.setCursor(Qt.CursorShape.SizeAllCursor)
            self._set_context_tooltip("drag")
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self._set_context_tooltip(self._tooltip_key_for_pos(pos))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._dragging = False
        self._resizing = False
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        self._set_context_tooltip(None)
        super().leaveEvent(event)

    def _tooltip_key_for_pos(self, pos: QPoint) -> str | None:
        if self._graph_rect.contains(pos):
            return "graph"
        for idx, rect in enumerate(self._line_rects):
            if rect.contains(pos):
                return f"line{idx}"
        return "panel"

    def _set_context_tooltip(self, key: str | None):
        if key == self._last_tooltip_key:
            return
        self._last_tooltip_key = key
        tips = {
            "graph": (
                "Graph area:\n"
                "- Blue line: raw frame-time samples (spikes = stutter)\n"
                "- Green line: smoothed trend\n"
                "- White/Orange refs: ~60fps (16.7ms) and ~30fps (33.3ms)\n"
                "- Red top ticks: spike clipped above current graph scale"
            ),
            "line0": "UI ms = main UI timing.\nPB ms = playback frame-interval estimate (lower and steadier is smoother).",
            "line1": "videos = loaded video viewers.\nplaying = currently playing viewers.\nactive = controls owner.",
            "line2": "pending = queued updates waiting dispatch.\nscheduler = tick interval.",
            "line3": "dispatch/s = applied control updates per second.\ndropped/s = overwritten queued updates per second.",
            "drag": "Drag HUD by this top area.",
            "resize": "Resize HUD from this corner.",
            "panel": "Performance HUD.\nCtrl+Shift+J or Ctrl+Alt+J to show/hide.",
        }
        self.setToolTip(tips.get(key, ""))


class SelectionWallSpeedOverlay(QFrame):
    """Shared speed slider for selection masonry wall videos."""

    speed_changed = Signal(float)
    play_pause_requested = Signal()
    step_backward_requested = Signal()
    step_forward_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setObjectName("selectionWallSpeedOverlay")
        self._is_playing = True

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(14, 10, 14, 10)
        root_layout.setSpacing(8)

        transport_layout = QHBoxLayout()
        transport_layout.setContentsMargins(0, 0, 0, 0)
        transport_layout.setSpacing(8)

        self._step_back_button = QPushButton("-1f")
        self._play_pause_button = QPushButton("Pause")
        self._step_forward_button = QPushButton("+1f")
        for button in (self._step_back_button, self._play_pause_button, self._step_forward_button):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(28)
            button.setStyleSheet(
                "QPushButton { color: #F5F8FF; background: rgba(255,255,255,28);"
                " border: 1px solid rgba(180,200,255,82); border-radius: 8px; padding: 4px 10px; }"
                "QPushButton:hover { background: rgba(255,255,255,42); }"
            )
            transport_layout.addWidget(button)

        scrubber_layout = QHBoxLayout()
        scrubber_layout.setContentsMargins(0, 0, 0, 0)
        scrubber_layout.setSpacing(10)

        self._speed_slider = QSlider(Qt.Orientation.Horizontal, self)
        self._speed_slider.setRange(25, 400)
        self._speed_slider.setSingleStep(5)
        self._speed_slider.setPageStep(25)
        self._speed_slider.setFixedWidth(220)
        self._speed_slider.setStyleSheet("""
            QSlider::groove:horizontal {
                height: 7px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0.0 #3156C7,
                    stop:0.35 #3AAE90,
                    stop:1.0 #7ED957);
                border-radius: 4px;
            }
            QSlider::handle:horizontal {
                background: #F7FBFF;
                border: 1px solid rgba(18, 22, 28, 180);
                width: 16px;
                margin: -5px 0;
                border-radius: 8px;
            }
        """)

        self._value_button = QPushButton("1.00x")
        self._value_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._value_button.setToolTip("Reset masonry wall video speed")
        self._value_button.setMinimumWidth(58)
        self._value_button.setStyleSheet(
            "QPushButton { color: #D8FFE5; font-weight: 700; background: rgba(80, 170, 110, 40);"
            " border: 1px solid rgba(126, 217, 87, 110); border-radius: 8px; padding: 4px 8px; }"
            "QPushButton:hover { background: rgba(80, 170, 110, 64); }"
        )

        scrubber_layout.addWidget(self._speed_slider)
        scrubber_layout.addWidget(self._value_button)

        root_layout.addLayout(transport_layout)
        root_layout.addLayout(scrubber_layout)

        self.setStyleSheet("""
            QFrame#selectionWallSpeedOverlay {
                background: rgba(12, 15, 20, 228);
                border: 1px solid rgba(150, 190, 255, 82);
                border-radius: 12px;
            }
        """)

        self._speed_slider.valueChanged.connect(self._on_slider_value_changed)
        self._value_button.clicked.connect(lambda: self.set_speed_value(1.0, emit_signal=True))
        self._play_pause_button.clicked.connect(self.play_pause_requested.emit)
        self._step_back_button.clicked.connect(self.step_backward_requested.emit)
        self._step_forward_button.clicked.connect(self.step_forward_requested.emit)
        self.hide()

    def set_speed_value(self, speed: float, *, emit_signal: bool = False):
        clamped = max(0.25, min(4.0, float(speed)))
        self._speed_slider.blockSignals(True)
        self._speed_slider.setValue(int(round(clamped * 100.0)))
        self._speed_slider.blockSignals(False)
        self._value_button.setText(f"{clamped:.2f}x")
        if emit_signal:
            self.speed_changed.emit(clamped)

    def set_playing(self, is_playing: bool):
        self._is_playing = bool(is_playing)
        self._play_pause_button.setText("Pause" if self._is_playing else "Play")

    def show_for_screen(self, screen):
        if screen is None:
            return
        self.adjustSize()
        geometry = screen.availableGeometry()
        self.move(
            geometry.left() + max(0, (geometry.width() - self.width()) // 2),
            geometry.bottom() - self.height() - 18,
        )
        self.show()
        self.raise_()

    @Slot(int)
    def _on_slider_value_changed(self, value: int):
        speed = max(0.25, min(4.0, float(value) / 100.0))
        self._value_button.setText(f"{speed:.2f}x")
        self.speed_changed.emit(speed)


class MainWindow(QMainWindow):
    async_recenter_ready = Signal(dict)

    @staticmethod
    def _startup_delay_ms(env_name: str, default_ms: int) -> int:
        try:
            return max(0, int(os.getenv(env_name, str(default_ms)) or default_ms))
        except (TypeError, ValueError):
            return max(0, int(default_ms))

    def _log_startup_perf(self, label: str):
        origin = getattr(self, '_startup_perf_origin', None)
        if origin is None:
            return
        elapsed_ms = (time.perf_counter() - float(origin)) * 1000.0
        print(f"[STARTUP] {label}: {elapsed_ms:.0f}ms")

    def __init__(
        self,
        app: QApplication,
        startup_directory: Path | None = None,
        startup_select_path: str | None = None,
        startup_load_options: LimitedLoadOptions | None = None,
        relay_server_name: str = '',
    ):
        super().__init__()
        self._startup_perf_origin = time.perf_counter()
        self.setAcceptDrops(True)
        self.setDockNestingEnabled(True)
        self.app = app
        self._startup_directory = self._normalize_startup_directory(startup_directory)
        self._startup_select_path = str(startup_select_path) if startup_select_path else None
        self._startup_load_options = (
            startup_load_options.normalized()
            if isinstance(startup_load_options, LimitedLoadOptions)
            else None
        )
        self._startup_has_limited_scope = self._startup_load_options is not None
        self._startup_has_explicit_target = bool(
            self._startup_directory is not None
            or self._startup_select_path
        )
        self._relay_server_name = str(relay_server_name or '').strip()
        self._session_settings_prefix = self._build_session_settings_prefix(self._startup_directory)
        self.directory_path = None
        self._folder_panel_collapsed_from_handle = False
        self._folder_panel_last_width = 240
        self._folder_panel_resize_start_width = 0
        self._folder_panel_resize_total_width = 0
        self._folder_panel_outer_splitter_constraints = None
        self.is_running = True
        self._main_window_closing = False
        self.post_deletion_index = None  # Track index to focus after deletion
        self._load_session_id = 0  # Increments per load; used to ignore stale callbacks.
        self._restore_in_progress = False
        self._secondary_browser = None
        self._context_switch_manager: ContextSwitchManager | None = None
        self._restore_target_global_rank = -1
        self._directory_restore_selection_path = None
        self._current_directory_load_options: LimitedLoadOptions | None = None
        self._startup_limited_scope_remaining = 2 if self._startup_load_options is not None else 0
        self._preserve_restored_dock_layout_until = 0.0
        self._workspace_apply_pending_id = None
        self._workspace_apply_timer_active = False
        self._workspace_apply_retry_count = 0
        self._workspace_applying = False
        self._workspace_active_id = None
        self._last_non_masonry_image_list_width = 0
        self._pending_new_media_refresh_state = None
        self._pending_auto_new_media_refresh_load_id = -1
        self._async_recenter_request_id = 0
        self._pending_safe_recenter = None
        self._default_window_state = None
        self._background_workers_shutdown = False
        self._shutdown_failsafe_armed = False
        self._quick_sort_close_pending = False
        self._main_viewer_visible = True
        self._main_viewer_controls_attached = True
        self._reaction_controls_attached = True
        self._floating_hold_mode = False
        self._image_browser_splitter_drag_kind = None
        self._image_browser_splitter_drag_primary_width = 0
        self._image_browser_splitter_drag_until = 0.0
        self._image_browser_splitter_primary_constraints = None
        app.aboutToQuit.connect(lambda: setattr(self, 'is_running', False))

        # Initialize models
        self._log_startup_perf("init-start")
        image_list_image_width = settings.value(
            'image_list_image_width',
            defaultValue=DEFAULT_SETTINGS['image_list_image_width'], type=int)
        tag_separator = get_tag_separator()
        self.image_list_model = ImageListModel(image_list_image_width, tag_separator)
        tokenizer = LazyTokenizer(get_resource_path(TOKENIZER_DIRECTORY_PATH))
        self._shared_tokenizer = tokenizer
        self.proxy_image_list_model = ProxyImageListModel(
            self.image_list_model, tokenizer, tag_separator)
        self.image_list_model.proxy_image_list_model = self.proxy_image_list_model
        self.image_list_model.new_media_refresh_finished.connect(
            self._on_new_media_refresh_finished
        )
        self.image_list_model.background_validation_applied.connect(
            self._on_background_validation_applied
        )
        self.async_recenter_ready.connect(self._apply_async_recenter_result)
        self.tag_counter_model = TagCounterModel()
        self.image_tag_list_model = ImageTagListModel()
        self._log_startup_perf("models-ready")

        # Initialize controllers and managers
        self.video_editing_controller = VideoEditingController(self)
        self.marking_effects_controller = MarkingEffectsController(self)
        self.toolbar_manager = ToolbarManager(self)
        self.menu_manager = MenuManager(self)
        self.signal_manager = SignalManager(self)
        self._log_startup_perf("controllers-ready")

        # Setup window
        self.setWindowIcon(taggui_icon())
        self.setPalette(self.app.style().standardPalette())
        self.set_font_size()
        self.image_viewer = ImageViewer(self.proxy_image_list_model, is_spawned_viewer=False)
        self.image_viewer.marking_effects_controller = self.marking_effects_controller
        if sys.platform == 'win32':
            from widgets.windows_sticker_input import enable_foreground_mouse_input
            self._raw_sticker_mouse = enable_foreground_mouse_input()
        self.image_viewer.sticker_controls.edited.connect(self._commit_review_sticker)
        self.image_viewer.set_video_loop_persistence_scope('main')
        self._floating_viewers = []
        self._floating_viewer_stacking = None
        if sys.platform == 'win32' and self.app.platformName() == 'windows':
            from controllers.windows_viewer_stacking import WindowsViewerStacking
            self._floating_viewer_stacking = WindowsViewerStacking(self)
        self._floating_space_move_active = False
        self._comparison_windows = []
        self._bulk_closing_floating_viewers = False
        self._bulk_close_gc_pending = False
        self._deferred_viewer_gc_pending = False
        self._bulk_close_pending_windows = deque()
        self._bulk_close_timer = QTimer(self)
        self._bulk_close_timer.setSingleShot(False)
        self._bulk_close_timer.setInterval(0)
        self._bulk_close_timer.timeout.connect(self._drain_bulk_close_queue)
        self._floating_viewer_spawn_count = 0
        self._compare_drag_coordinator = CompareDragCoordinator(
            hold_seconds=1.0,
            movement_reset_distance=96.0,
        )
        self._compare_drag_main_feedback_delay_seconds = 1.0
        self._compare_drag_non_main_feedback_delay_seconds = 0.6
        self._compare_drop_overlay = CompareDropFeedbackOverlay(self)
        self._compare_drag_source = None
        self._compare_drag_last_target = None
        self._compare_drag_poll_timer = QTimer(self)
        self._compare_drag_poll_timer.setSingleShot(False)
        self._compare_drag_poll_timer.setInterval(16)
        self._compare_drag_poll_timer.timeout.connect(self._poll_compare_drag_cursor)
        self._active_viewer = self.image_viewer
        self._explicit_action_target_viewer = self.image_viewer
        self._rating_controls_source_viewer = self.image_viewer
        self._fullscreen_viewer = None
        self._fullscreen_window = None
        self._fullscreen_restore_state = None
        self._sync_coordinator: VideoSyncCoordinator | None = None
        self._sync_scope = 'manual'
        self._sync_viewer_ids: set[int] = set()
        self._selection_wall_sync_token = 0
        self._selection_wall_shared_speed = 1.0
        self._exclusive_video_controls_visibility = True
        self._video_controls_perf_profile = 'single'
        self._video_controls_pending_updates = {}
        self._video_controls_last_dispatch_at = {}
        self._video_controls_scheduler_timer = QTimer(self)
        self._video_controls_scheduler_timer.setSingleShot(False)
        self._video_controls_scheduler_timer.setInterval(16)
        self._video_controls_scheduler_timer.timeout.connect(self._flush_video_controls_updates)
        self._hud_dispatch_total = 0
        self._hud_overwrite_total = 0
        self._hud_playback_last_frame_ts = {}
        self._hud_playback_last_frame_global_ts = None
        self._hud_playback_ema_ms = None
        self._perf_hud = PerfHudOverlay(self)
        self._perf_hud.set_mode_changed_callback(self._on_perf_hud_mode_changed)
        self._perf_hud.set_geometry_changed_callback(self._on_perf_hud_geometry_changed)
        self._selection_wall_speed_overlay = SelectionWallSpeedOverlay(self)
        self._selection_wall_speed_overlay.speed_changed.connect(self._on_selection_wall_speed_changed)
        self._selection_wall_speed_overlay.play_pause_requested.connect(self._toggle_selection_wall_play_pause)
        self._selection_wall_speed_overlay.step_backward_requested.connect(
            lambda: self._step_selection_wall_frames(-1)
        )
        self._selection_wall_speed_overlay.step_forward_requested.connect(
            lambda: self._step_selection_wall_frames(1)
        )
        self._selection_wall_controls_active = False
        self._wall_layout = FloatingWallController(self)
        self._perf_hud_timer = QTimer(self)
        self._perf_hud_timer.setInterval(120)
        self._perf_hud_timer.timeout.connect(self._update_perf_hud)
        self._perf_hud_last_tick = time.monotonic()
        self._perf_hud_last_dispatch_total = 0
        self._perf_hud_last_overwrite_total = 0
        self._perf_hud_enabled = False
        self._perf_hud_user_placed = False
        self._perf_hud_saved_geometry = None
        self._hud_shortcut_last_toggle_at = 0.0
        self._floating_hold_shortcut_last_toggle_at = 0.0
        self._active_nav_mouse_buttons = set()
        self._display_move_windows = {}
        self._display_window_screens = {}
        self._display_change_timer = QTimer(self)
        self._display_change_timer.setSingleShot(True)
        self._display_change_timer.setInterval(500)
        self._display_change_timer.timeout.connect(self._finish_display_change)
        self._activation_context_restore_timer = QTimer(self)
        self._activation_context_restore_timer.setSingleShot(True)
        self._activation_context_restore_timer.timeout.connect(
            self._restore_active_browser_context_after_activation
        )
        self.app.applicationStateChanged.connect(self._on_application_state_changed)
        self.image_viewer.activated.connect(lambda: self.set_active_viewer(self.image_viewer))
        self.refresh_video_controls_performance_profile()
        self.image_viewer.view.customContextMenuRequested.connect(
            self._on_main_viewer_context_menu_spawn
        )
        self.image_viewer.view.viewport().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.image_viewer.view.viewport().customContextMenuRequested.connect(
            self._on_main_viewer_viewport_context_menu_spawn
        )
        self.create_central_widget()
        self._update_main_window_title()
        self._log_startup_perf("central-widget-ready")

        # Create toolbar and menus
        self.toolbar_manager.create_toolbar()
        self._main_viewer_controls_overlay = self.toolbar_manager.create_main_viewer_controls_widget(
            overlay_mode=True,
            parent=self.image_viewer,
        )
        self.image_viewer.set_main_controls_overlay(self._main_viewer_controls_overlay)
        self._reaction_controls_overlay = self.toolbar_manager.create_reaction_controls_widget(
            overlay_mode=True,
            parent=self.image_viewer,
        )
        self.image_viewer.set_reaction_controls_overlay(self._reaction_controls_overlay)
        self.rating = self.toolbar_manager.rating
        self.rating_widget = self.toolbar_manager.rating_widget
        self.love_button = self.toolbar_manager.love_button
        self.bomb_button = self.toolbar_manager.bomb_button
        self.review_controls_widget = self.toolbar_manager.review_controls_widget

        self.image_list = ImageList(self.proxy_image_list_model,
                                    tag_separator, image_list_image_width)
        self.image_list.sort_state_changed.connect(
            self._on_folder_sort_pref_changed)
        self.image_list.media_type_combo_box.currentTextChanged.connect(
            self._on_folder_media_pref_changed)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea,
                           self.image_list)
        self.folder_tree_panel = FolderTreePanel(self)
        self._folders_need_initial_layout = True
        self.addDockWidget(
            Qt.DockWidgetArea.LeftDockWidgetArea,
            self.folder_tree_panel,
        )
        self.splitDockWidget(
            self.folder_tree_panel,
            self.image_list,
            Qt.Orientation.Horizontal,
        )
        self.image_list.left_companion_toggle_requested.connect(
            self._toggle_left_folder_companion
        )
        self.image_list.left_companion_strip.resize_started.connect(
            self._start_left_folder_companion_resize
        )
        self.image_list.left_companion_strip.resize_delta.connect(
            self._resize_left_folder_companion
        )
        self.image_list.left_companion_strip.resize_finished.connect(
            self._finish_left_folder_companion_resize
        )
        for dock_signal in (
            self.folder_tree_panel.visibilityChanged,
            self.folder_tree_panel.topLevelChanged,
            self.folder_tree_panel.dockLocationChanged,
            self.image_list.visibilityChanged,
            self.image_list.topLevelChanged,
            self.image_list.dockLocationChanged,
        ):
            dock_signal.connect(
                lambda *_args: QTimer.singleShot(0, self, self._sync_left_folder_companion_handle)
            )
        self.folder_tree_panel.hide()

        # Detect dock widget resize (splitter movement)
        self.image_list.list_view.installEventFilter(self)
        self._image_list_width_ratio = DockWidthRatioController(self, self.image_list)
        self.image_tags_editor = ImageTagsEditor(
            self.proxy_image_list_model, self.tag_counter_model,
            self.image_tag_list_model, self.image_list, tokenizer,
            tag_separator)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea,
                           self.image_tags_editor)
        self.text_transform_tool = None
        self.image_tags_editor.open_text_transform_requested = (
            self.show_text_transform_tool
        )
        self.image_tags_editor.apply_last_text_transform_requested = (
            self.apply_last_text_transform
        )
        self.image_tags_editor.descriptive_text_edit.text_transform_requested = (
            self.show_text_transform_tool
        )
        self.image_tags_editor.descriptive_text_edit.apply_last_text_transform_requested = (
            self.apply_last_text_transform
        )
        self.all_tags_editor = AllTagsEditor(self.tag_counter_model)
        self.tag_counter_model.all_tags_list = (self.all_tags_editor
                                                .all_tags_list)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea,
                           self.all_tags_editor)
        self.auto_captioner = AutoCaptioner(self.image_list_model,
                                            self.image_list, self.image_viewer)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea,
                           self.auto_captioner)
        self.auto_markings = AutoMarkings(self.image_list_model,
                                          self.image_list, self)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea,
                           self.auto_markings)
        self.ideogram_caption_editor = IdeogramCaptionEditor(
            self.image_viewer,
            self,
        )
        self.addDockWidget(
            Qt.DockWidgetArea.RightDockWidgetArea,
            self.ideogram_caption_editor,
        )
        self.pipeline_editor = PipelineEditor(self)
        self.addDockWidget(
            Qt.DockWidgetArea.RightDockWidgetArea,
            self.pipeline_editor,
        )
        self.quick_sort_panel = QuickSortPanel(self)
        self.addDockWidget(
            Qt.DockWidgetArea.RightDockWidgetArea,
            self.quick_sort_panel,
        )
        self.quick_sort_controller = QuickSortController(self)
        self.quick_sort_panel.bind_controller(self.quick_sort_controller)
        self.quick_sort_controller.session_finished.connect(
            lambda _summary: self.folder_tree_panel.refresh()
        )
        self.tabifyDockWidget(self.all_tags_editor, self.auto_captioner)
        self.tabifyDockWidget(self.auto_captioner, self.auto_markings)
        self.tabifyDockWidget(
            self.auto_markings,
            self.ideogram_caption_editor,
        )
        self.tabifyDockWidget(
            self.ideogram_caption_editor,
            self.pipeline_editor,
        )
        self.tabifyDockWidget(
            self.pipeline_editor,
            self.quick_sort_panel,
        )
        self.quick_tag_panel = QuickTagPanel(self)
        self.addDockWidget(
            Qt.DockWidgetArea.RightDockWidgetArea,
            self.quick_tag_panel,
        )
        self.quick_tag_controller = QuickTagController(self)
        self.quick_tag_panel.bind_controller(self.quick_tag_controller)
        self.tabifyDockWidget(self.quick_sort_panel, self.quick_tag_panel)
        self.ideogram_caption_editor.hide()
        self.pipeline_editor.hide()
        self.quick_sort_panel.hide()
        self.quick_tag_panel.hide()
        self.all_tags_editor.raise_()
        self._install_external_drop_targets()
        # Set default widths for the dock widgets.
        # Temporarily set a size for the window so that the dock widgets can be
        # expanded to their default widths. If the window geometry was
        # previously saved, it will be restored later.
        self.resize(image_list_image_width * 8,
                    int(image_list_image_width * 4.5))
        self.resizeDocks([self.image_list, self.image_tags_editor,
                          self.all_tags_editor],
                         [int(image_list_image_width * 2.5)] * 3,
                         Qt.Orientation.Horizontal)
        # Disable some widgets until a directory is loaded
        self.image_tags_editor.tag_input_box.setDisabled(True)
        self.auto_captioner.start_cancel_button.setDisabled(True)

        # Create menus
        self.application_skin = ApplicationSkinController(self, settings)
        self.application_skin.changed.connect(self.quick_sort_panel.refresh_density)
        self.quick_sort_panel.refresh_density()
        self.panel_zoom = PanelZoomController(self, settings)
        self.menu_manager.create_menus()
        self.toolbar_manager.reset_toolbars_layout()
        self._default_window_state = self.saveState()
        self._sync_perf_hud_menu_action()
        self._log_startup_perf("menus-ready")
        rating_toolbar = self.toolbar_manager.toolbars.get('rating')
        if rating_toolbar is not None:
            rating_toolbar.topLevelChanged.connect(
                lambda *_: self._sync_reaction_controls_host()
            )
            rating_toolbar.visibilityChanged.connect(
                lambda *_: self._sync_reaction_controls_host()
            )
        self._main_viewer_controls_attached = settings.value(
            'main_viewer_controls_attached',
            True,
            type=bool,
        )
        self._reaction_controls_panel_visible = settings.value(
            'reaction_controls_panel_visible',
            True,
            type=bool,
        )
        self._reaction_controls_attached = settings.value(
            'reaction_controls_attached',
            True,
            type=bool,
        )
        self.set_main_viewer_controls_attached(
            self._main_viewer_controls_attached,
            save=False,
        )
        self.set_reaction_controls_attached(
            self._reaction_controls_attached,
            save=False,
        )
        self.set_reaction_controls_panel_visible(
            self._reaction_controls_panel_visible,
            save=False,
        )
        self._main_viewer_visible = self._session_settings_value(
            'main_viewer_visible',
            True,
            value_type=bool,
        )
        self.set_main_viewer_visible(self._main_viewer_visible, save=False)

        # Setup image list selection model
        self.image_list_selection_model = self.image_list.list_view.selectionModel()
        self.image_list_model.image_list_selection_model = self.image_list_selection_model

        # Connect all signals
        self.signal_manager.connect_all_signals()
        self.image_list.list_view.selection_history_changed.connect(
            self.menu_manager.update_undo_and_redo_actions
        )
        self.sync_zoom_follow_mode_button(self.image_viewer)
        self.app.installEventFilter(self)
        self._dock_drag = DockDragController(self, settings)
        self._dock_drag.floating_drag_finished.connect(self.image_tags_editor.finish_title_bar_drag)
        self._dock_drag.floating_drag_finished.connect(self.image_list.finish_title_bar_drag)

        # Context switch manager (secondary browser support)
        self._context_switch_manager = ContextSwitchManager(self)
        # When user clicks back in primary image list, restore primary context
        self.image_list_selection_model.currentChanged.connect(
            self._on_primary_selection_changed
        )

        # TEMP: Disable status bar to test if it fixes gray space
        # status_bar = self.statusBar()
        # status_bar.setSizeGripEnabled(False)
        # self.image_list_model.cache_warm_progress.connect(self._update_cache_status)
        # QTimer.singleShot(1000, lambda: self._update_cache_status(0, 0))

        # Unfreeze list view temporarily during user interaction
        # Re-freezes automatically after 200ms of idle if video is playing
        self.image_list.list_view.verticalScrollBar().valueChanged.connect(
            self._unfreeze_for_interaction)
        self.image_list_selection_model.currentChanged.connect(
            self._unfreeze_for_interaction)

        # Unfreeze on layout changes
        self.proxy_image_list_model.layoutChanged.connect(
            self._unfreeze_for_interaction)
        self.proxy_image_list_model.modelReset.connect(
            self._unfreeze_for_interaction)
        self.proxy_image_list_model.filter_changed.connect(
            self._unfreeze_for_interaction)

        # Unfreeze on sort change
        self.image_list.sort_state_changed.connect(
            lambda *_: self._unfreeze_for_interaction())
        # Forward any unhandled image changing key presses to the image list.
        key_press_forwarder = KeyPressForwarder(
            parent=self, target=self.image_list.list_view,
            keys_to_forward=(Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp,
                             Qt.Key.Key_PageDown, Qt.Key.Key_Home,
                             Qt.Key.Key_End))
        self.installEventFilter(key_press_forwarder)
        # Remove the Ctrl+Z shortcut from text input boxes to prevent it from
        # conflicting with the undo action.
        ctrl_z = QKeyCombination(Qt.KeyboardModifier.ControlModifier,
                                 key=Qt.Key.Key_Z)
        ctrl_y = QKeyCombination(Qt.KeyboardModifier.ControlModifier,
                                 key=Qt.Key.Key_Y)
        shortcut_remover = ShortcutRemover(parent=self,
                                           shortcuts=(ctrl_z, ctrl_y))
        self.image_list.filter_line_edit.installEventFilter(shortcut_remover)
        self.image_tags_editor.tag_input_box.installEventFilter(
            shortcut_remover)
        self.all_tags_editor.filter_line_edit.installEventFilter(
            shortcut_remover)
        # Set keyboard shortcuts.
        focus_filter_images_box_shortcut = QShortcut(
            QKeySequence('Alt+F'), self)
        focus_filter_images_box_shortcut.activated.connect(
            self.image_list.raise_)
        focus_filter_images_box_shortcut.activated.connect(
            self.image_list.filter_line_edit.setFocus)
        focus_add_tag_box_shortcut = QShortcut(QKeySequence('Alt+A'), self)
        focus_add_tag_box_shortcut.activated.connect(
            self.image_tags_editor.raise_)
        focus_add_tag_box_shortcut.activated.connect(
            self.image_tags_editor.tag_input_box.setFocus)
        focus_image_tags_list_shortcut = QShortcut(QKeySequence('Alt+I'), self)
        focus_image_tags_list_shortcut.activated.connect(
            self.image_tags_editor.raise_)
        focus_image_tags_list_shortcut.activated.connect(
            self.image_tags_editor.image_tags_list.setFocus)
        focus_image_tags_list_shortcut.activated.connect(
            self.image_tags_editor.select_first_tag)
        focus_search_tags_box_shortcut = QShortcut(QKeySequence('Alt+S'), self)
        focus_search_tags_box_shortcut.activated.connect(
            self.all_tags_editor.raise_)
        focus_search_tags_box_shortcut.activated.connect(
            self.all_tags_editor.filter_line_edit.setFocus)
        focus_caption_button_shortcut = QShortcut(QKeySequence('Alt+C'), self)
        focus_caption_button_shortcut.activated.connect(
            self.auto_captioner.raise_)
        focus_caption_button_shortcut.activated.connect(
            self.auto_captioner.start_cancel_button.setFocus)
        go_to_previous_image_shortcut = QShortcut(QKeySequence('Ctrl+Up'),
                                                  self)
        go_to_previous_image_shortcut.activated.connect(
            self.go_to_previous_image)
        go_to_next_image_shortcut = QShortcut(QKeySequence('Ctrl+Down'), self)
        go_to_next_image_shortcut.activated.connect(
            self.go_to_next_image)
        self.toggle_floating_hold_shortcut = QShortcut(QKeySequence('H'), self)
        self.toggle_floating_hold_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self.toggle_floating_hold_shortcut.activated.connect(self._toggle_floating_hold_shortcut)
        jump_to_first_untagged_image_shortcut = QShortcut(
            QKeySequence('Ctrl+J'), self)
        jump_to_first_untagged_image_shortcut.activated.connect(
            self.image_list.jump_to_first_untagged_image)
        self._exit_compare_shortcut = QShortcut(QKeySequence('Esc'), self)
        self._exit_compare_shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
        self._exit_compare_shortcut.activated.connect(self._exit_active_compare_mode)
        self._restore_after_init_scheduled = False

        self._filter_timer = QTimer()
        self._filter_timer.setSingleShot(True)
        self._filter_timer.timeout.connect(self._execute_delayed_filter)
        self._filter_delay = 250  # 250ms - balanced between responsive and smooth
        self._max_delay = 500
        self._filter_timer_running = False

        # List view freeze/unfreeze management for video playback performance
        self._list_view_frozen = False
        self._video_is_playing = False
        self._unfreeze_timer = QTimer()
        self._unfreeze_timer.setSingleShot(True)
        self._unfreeze_timer.timeout.connect(self._refreeze_after_interaction)
        settings.change.connect(self._on_setting_changed)
        self._schedule_restore_after_init()

    def _schedule_restore_after_init(self):
        """Defer startup restore until the event loop is active."""
        if self._restore_after_init_scheduled:
            return
        self._restore_after_init_scheduled = True
        QTimer.singleShot(0, self, self._restore_after_init)

    def _restore_after_init(self):
        """Run startup restore with defensive guards to keep startup stable."""
        self._restore_after_init_scheduled = False
        if self._main_window_closing:
            return
        try:
            self.restore()
            self._apply_saved_workspace_preset()
        except Exception as e:
            print(f"[RESTORE] Startup restore failed: {e}")
        finally:
            try:
                self.image_tags_editor.tag_input_box.setFocus()
            except Exception:
                pass

    def _set_list_view_updates_enabled(self, enabled: bool):
        """Keep list view and viewport update flags in sync."""
        list_view = getattr(getattr(self, 'image_list', None), 'list_view', None)
        if list_view is None:
            return
        list_view.setUpdatesEnabled(enabled)
        viewport = list_view.viewport() if hasattr(list_view, 'viewport') else None
        if viewport is not None:
            viewport.setUpdatesEnabled(enabled)
            if enabled:
                viewport.update()

    def _freeze_list_view(self):
        """Called when video playback starts."""
        self._video_is_playing = True
        # Delay freeze slightly to allow initial frame to render
        QTimer.singleShot(100, self._apply_freeze_if_idle)

    def _apply_freeze_if_idle(self):
        """Keep the static list paintable while video playback is active.

        Qt already repaints an idle item view only when it is invalidated.
        Disabling updates for the whole native viewport loses its backing store
        on some GPU/monitor paths and produces a black flash when re-enabled.
        """
        if self._list_view_frozen:
            self._set_list_view_updates_enabled(True)
            self._list_view_frozen = False

    def _unfreeze_list_view(self):
        """Called when video is paused/stopped."""
        self._video_is_playing = False
        self._unfreeze_timer.stop()
        if self._list_view_frozen:
            self._set_list_view_updates_enabled(True)
            self._list_view_frozen = False

    def _unfreeze_for_interaction(self, *args, hold_ms: int = 200, **kwargs):
        """Temporarily unfreeze during user interaction, then re-freeze after idle.

        Args:
            *args: Ignored (signals pass various argument types like QModelIndex, int, str)
            hold_ms: How long to keep unfrozen (milliseconds) before re-freezing
            **kwargs: Ignored (signals pass various keyword arguments)
        """
        # Safety check - might be called before initialization completes
        if not hasattr(self, '_list_view_frozen'):
            return

        # Unfreeze if currently frozen
        if self._list_view_frozen:
            self._set_list_view_updates_enabled(True)
            self._list_view_frozen = False
            # print("[VIDEO] List view unfrozen (user interaction)")

        # Restart timer - will re-freeze after hold_ms of no interaction
        self._unfreeze_timer.stop()
        self._unfreeze_timer.start(max(50, hold_ms))

    def _refreeze_after_interaction(self):
        """Finish an interaction without disabling the native viewport."""
        if self._list_view_frozen:
            self._set_list_view_updates_enabled(True)
            self._list_view_frozen = False

    def eventFilter(self, obj, event):
        """Filter events for list view to detect splitter resize."""
        event_type = safe_event_type(event)
        if event_type is None:
            return False

        # Observe Space before global video/Quick Sort shortcuts consume it;
        # the pointer can be over a floating viewer while focus stays elsewhere.
        space_move_active = None
        if event_type in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
                space_move_active = (
                    event_type == QEvent.Type.KeyPress
                    and event.modifiers() == Qt.KeyboardModifier.NoModifier
                    and not self._focus_widget_accepts_text()
                    and not bool(self.app.property('quick_sort_key_capture'))
                )
        elif event_type == QEvent.Type.ApplicationDeactivate:
            space_move_active = False
        if space_move_active is not None:
            self._floating_space_move_active = space_move_active
            for window in list(getattr(self, '_floating_viewers', [])):
                try:
                    window.set_space_move_active(space_move_active)
                except RuntimeError:
                    pass

        if event_type in (
            QEvent.Type.DragEnter,
            QEvent.Type.DragMove,
            QEvent.Type.Drop,
        ):
            try:
                if self._handle_external_drop_event(event_type, event):
                    return True
            except Exception:
                pass

        if event_type in (event.Type.ShortcutOverride, event.Type.KeyPress):
            # A mapping button temporarily owns all raw keyboard input while it
            # captures a destination/qualifier key. Bypass app-wide shortcuts
            # until the button releases its keyboard grab.
            if bool(self.app.property("quick_sort_key_capture")):
                return False
            quick_tag_controller = getattr(self, "quick_tag_controller", None)
            if (
                quick_tag_controller is not None
                and quick_tag_controller.handle_key_event(event, event_type)
            ):
                return True
            quick_sort_controller = getattr(self, "quick_sort_controller", None)
            if (
                quick_sort_controller is not None
                and quick_sort_controller.handle_key_event(event, event_type)
            ):
                return True
            try:
                if (
                    not event.isAutoRepeat()
                    and event.key() == Qt.Key.Key_Escape
                    and event.modifiers() == Qt.KeyboardModifier.NoModifier
                ):
                    list_view = getattr(getattr(self, "image_list", None), "list_view", None)
                    cancel_spawn_drag = getattr(list_view, "cancel_spawn_drag_gesture", None)
                    if callable(cancel_spawn_drag):
                        if event_type == event.Type.ShortcutOverride:
                            if bool(getattr(list_view, "_spawn_drag_active", False)):
                                event.accept()
                                return True
                        elif cancel_spawn_drag():
                            event.accept()
                            return True
            except Exception:
                pass
            try:
                if self._handle_global_video_key(event, event_type):
                    return True
            except Exception:
                pass
            try:
                if self._handle_global_ideogram_key(event, event_type):
                    return True
            except Exception:
                pass
            try:
                if not event.isAutoRepeat() and event.key() == Qt.Key.Key_J:
                    mods = event.modifiers()
                    has_ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
                    has_alt = bool(mods & Qt.KeyboardModifier.AltModifier)
                    has_shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
                    if has_ctrl and ((has_shift and not has_alt) or (has_alt and not has_shift)):
                        if event.type() == event.Type.ShortcutOverride:
                            event.accept()
                            return True
                        now = time.monotonic()
                        # Guard against platform-specific duplicate key deliveries.
                        if (now - self._hud_shortcut_last_toggle_at) >= 0.10:
                            self._hud_shortcut_last_toggle_at = now
                            self._toggle_perf_hud()
                        event.accept()
                        return True
            except Exception:
                pass
            try:
                if (
                    not event.isAutoRepeat()
                    and event.key() == Qt.Key.Key_H
                    and event.modifiers() == Qt.KeyboardModifier.NoModifier
                    and not self._focus_widget_accepts_text()
                ):
                    if event.type() == event.Type.ShortcutOverride:
                        event.accept()
                        return True
                    now = time.monotonic()
                    if (now - self._floating_hold_shortcut_last_toggle_at) >= 0.10:
                        self._floating_hold_shortcut_last_toggle_at = now
                        self.toggle_floating_hold_mode()
                    event.accept()
                    return True
            except Exception:
                pass
            try:
                reaction_shortcuts = {
                    Qt.Key.Key_L: 'love',
                    Qt.Key.Key_B: 'bomb',
                }
                reaction_name = reaction_shortcuts.get(event.key())
                if (
                    reaction_name is not None
                    and not event.isAutoRepeat()
                    and event.modifiers() == Qt.KeyboardModifier.NoModifier
                    and not self._focus_widget_accepts_text()
                ):
                    if event.type() == event.Type.ShortcutOverride:
                        event.accept()
                        return True
                    if self.image_viewer.sticker_controls.shortcut(
                        'reaction', reaction_name
                    ):
                        event.accept()
                        return True
                    if self._toggle_current_reaction(reaction_name):
                        event.accept()
                        return True
            except Exception:
                pass
            try:
                review_shortcut_action = (
                    None
                    if event.isAutoRepeat() or self._focus_widget_accepts_text()
                    else self._resolve_review_shortcut_action(event)
                )
                if review_shortcut_action is not None:
                    if event.type() == event.Type.ShortcutOverride:
                        event.accept()
                        return True
                    action_kind, action_value = review_shortcut_action
                    if self.image_viewer.sticker_controls.shortcut(action_kind, action_value):
                        event.accept()
                        return True
                    if action_kind == 'rank':
                        handled = self._toggle_current_review_rank(int(action_value or 0))
                    else:
                        handled = self._toggle_current_review_flag(str(action_value or ''))
                    if handled:
                        event.accept()
                        return True
            except Exception:
                pass

        if event_type in (event.Type.MouseButtonPress, event.Type.MouseButtonRelease):
            try:
                self._track_folder_panel_outer_splitter_mouse_event(event, event_type)
            except Exception:
                pass
            try:
                self._track_image_browser_splitter_mouse_event(event, event_type)
            except Exception:
                pass
            try:
                if self._handle_global_media_mouse_button(event, event_type):
                    return True
            except Exception:
                pass
        if event_type == event.Type.MouseButtonPress:
            try:
                if event.button() == Qt.MouseButton.MiddleButton:
                    if isinstance(obj, QWidget) and obj.property('video_marker_jump'):
                        # Let the clicked controls seek their own marker before
                        # the main viewer's middle-click hold-mode shortcut.
                        return False
                    focus_widget = QApplication.focusWidget()
                    if isinstance(focus_widget, (QLineEdit, QTextEdit, QPlainTextEdit)):
                        return False

                    widget = obj if isinstance(obj, QWidget) else None
                    if widget is not None:
                        # Ignore floating tool windows (they use middle-drag to move).
                        if widget.window() is self:
                            in_list = (
                                widget is self.image_list.list_view
                                or self.image_list.list_view.isAncestorOf(widget)
                            )
                            central = self.centralWidget()
                            in_central = (
                                widget is central
                                or (central is not None and central.isAncestorOf(widget))
                            )
                            if in_list or in_central:
                                self.toggle_floating_hold_mode()
                                event.accept()
                                return True
            except Exception:
                pass

        list_view = None
        try:
            if hasattr(self, 'image_list') and self.image_list is not None:
                list_view = getattr(self.image_list, 'list_view', None)
        except Exception:
            list_view = None

        if list_view is not None and obj == list_view and event_type == event.Type.Resize:
            # Resizing/splitter movement is a decisive user action: keep updates
            # enabled long enough for masonry to recalc and repaint live.
            try:
                self._unfreeze_for_interaction(hold_ms=900)
            except Exception:
                pass
        # Base QObject.eventFilter returns False; avoid forwarding into C++ here
        # during teardown/startup edge-cases where wrapped objects may be invalid.
        return False

    def _navigate_media_by_direction(self, *, forward: bool) -> bool:
        """Navigate media list in the requested direction."""
        target_dock = self._resolve_navigation_image_list()
        if target_dock is None:
            return False
        if not self._prepare_navigation_context(target_dock):
            return False
        try:
            proxy_model = getattr(target_dock, 'proxy_image_list_model', None)
            row_count = proxy_model.rowCount() if proxy_model is not None else 0
        except Exception:
            row_count = 0
        if row_count <= 0:
            return False
        target_dock.navigate_relative(1 if forward else -1)
        return True

    def _resolve_navigation_image_list(self):
        """Resolve which browser should own next/previous navigation."""
        secondary = getattr(self, '_secondary_browser', None)
        secondary_dock = getattr(secondary, 'dock', None)
        focus_widget = QApplication.focusWidget()

        try:
            if (
                secondary_dock is not None
                and secondary_dock.isVisible()
                and focus_widget is not None
                and (
                    focus_widget is secondary_dock
                    or secondary_dock.isAncestorOf(focus_widget)
                )
            ):
                return secondary_dock
        except Exception:
            pass

        try:
            primary_dock = getattr(self, 'image_list', None)
            if (
                primary_dock is not None
                and focus_widget is not None
                and (
                    focus_widget is primary_dock
                    or primary_dock.isAncestorOf(focus_widget)
                )
            ):
                return primary_dock
        except Exception:
            pass

        manager = getattr(self, '_context_switch_manager', None)
        if (
            manager is not None
            and getattr(manager, 'active_context', 'primary') == 'secondary'
            and secondary_dock is not None
            and secondary_dock.isVisible()
        ):
            return secondary_dock
        return getattr(self, 'image_list', None)

    def _prepare_navigation_context(self, target_dock) -> bool:
        """Ensure viewer/model context matches the browser being navigated."""
        manager = getattr(self, '_context_switch_manager', None)
        if manager is None:
            return target_dock is not None
        if target_dock is getattr(self, 'image_list', None):
            if getattr(manager, 'active_context', 'primary') != 'primary':
                manager.restore_primary()
            return True

        secondary = getattr(self, '_secondary_browser', None)
        secondary_dock = getattr(secondary, 'dock', None)
        if target_dock is not secondary_dock or secondary is None:
            return False

        if getattr(manager, 'active_context', 'primary') != 'secondary':
            current = getattr(secondary, '_sel', None)
            current_index = current.currentIndex() if current is not None else QModelIndex()
            if current_index.isValid():
                secondary.commit_thumbnail_click_selection(current_index)
        return True

    @Slot()
    def go_to_previous_image(self):
        self._navigate_media_by_direction(forward=False)

    @Slot()
    def go_to_next_image(self):
        self._navigate_media_by_direction(forward=True)

    def _handle_global_media_mouse_button(self, event, event_type) -> bool:
        """Map browser mouse buttons to previous/next media app-wide."""
        button = event.button()
        supported_buttons = {
            getattr(Qt.MouseButton, 'BackButton', None),
            getattr(Qt.MouseButton, 'ForwardButton', None),
            getattr(Qt.MouseButton, 'ExtraButton1', None),
            getattr(Qt.MouseButton, 'ExtraButton2', None),
        }
        supported_buttons.discard(None)
        if button not in supported_buttons:
            return False

        if QApplication.activePopupWidget() is not None:
            return False

        focus_widget = QApplication.focusWidget()
        if isinstance(focus_widget, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)):
            return False

        back_buttons = {
            getattr(Qt.MouseButton, 'BackButton', None),
            getattr(Qt.MouseButton, 'ExtraButton1', None),
        }
        back_buttons.discard(None)
        forward = button not in back_buttons

        if event_type == QEvent.Type.MouseButtonPress:
            if self._navigate_media_by_direction(forward=forward):
                self._active_nav_mouse_buttons.add(button)
                event.accept()
                return True
            return False

        if event_type == QEvent.Type.MouseButtonRelease:
            if button in self._active_nav_mouse_buttons:
                self._active_nav_mouse_buttons.discard(button)
                event.accept()
                return True
            if self._navigate_media_by_direction(forward=forward):
                event.accept()
                return True
            return False

        return False

    def _handle_global_media_navigation_key(self, key, modifiers, event_type, event) -> bool:
        """Support browser-style Back/Forward keys anywhere in the app."""
        if modifiers != Qt.KeyboardModifier.NoModifier or self._focus_widget_accepts_text():
            return False

        back_key = getattr(Qt.Key, 'Key_Back', None)
        forward_key = getattr(Qt.Key, 'Key_Forward', None)
        if key not in {back_key, forward_key}:
            return False

        if event_type == QEvent.Type.ShortcutOverride:
            event.accept()
            return True

        if event_type == QEvent.Type.KeyPress:
            if self._navigate_media_by_direction(forward=(key == forward_key)):
                event.accept()
                return True
            return False

        event.accept()
        return False

    def resizeEvent(self, event):
        """Handle window resize - unfreeze list to allow layout update."""
        super().resizeEvent(event)
        # Window resize should visibly relayout masonry even during playback.
        self._unfreeze_for_interaction(hold_ms=900)
        menu_manager = getattr(self, 'menu_manager', None)
        if menu_manager is not None:
            menu_manager.position_menu_bar_right_host()
        if self._perf_hud_enabled:
            self._reposition_perf_hud()

    def moveEvent(self, event):
        """Keep HUD anchored when the main window moves."""
        self._on_video_host_move(self)
        super().moveEvent(event)
        if self._perf_hud_enabled:
            self._reposition_perf_hud()

    def showEvent(self, event):
        """Apply any deferred workspace preset once window is visible."""
        super().showEvent(event)
        try:
            self._display_window_screens[id(self)] = self.screen()
        except RuntimeError:
            pass
        menu_manager = getattr(self, 'menu_manager', None)
        if menu_manager is not None:
            menu_manager.position_menu_bar_right_host()
        if self._perf_hud_enabled:
            self._reposition_perf_hud()
        if self._workspace_apply_pending_id:
            # Let startup restore/layout settle before touching docks.
            self._schedule_workspace_apply(700)

    @staticmethod
    def _video_viewers_for_host(window):
        if isinstance(window, MainWindow):
            return [window.image_viewer]
        viewer = getattr(window, 'viewer', None)
        if viewer is not None:
            return [viewer]
        getter = getattr(window, 'viewers', None)
        if callable(getter):
            try:
                return list(getter())
            except RuntimeError:
                return []
        return []

    def _on_video_host_move(self, window):
        """Quiesce video only when its host crosses onto another screen."""
        if not self.isVisible():
            return
        key = id(window)
        try:
            handle = window.windowHandle()
            native_screen = handle.screen() if handle is not None else window.screen()
            target_screen = QApplication.screenAt(window.frameGeometry().center()) or native_screen
        except RuntimeError:
            return
        previous_screen = self._display_window_screens.get(key, native_screen)
        self._display_window_screens[key] = target_screen
        if target_screen is previous_screen:
            if key in self._display_move_windows:
                self._display_change_timer.start()
            return

        pending = self._display_move_windows
        if key not in pending:
            viewers = self._video_viewers_for_host(window)
            guarded_viewers = []
            for viewer in viewers:
                player = getattr(viewer, 'video_player', None)
                if player is not None:
                    try:
                        if player.prepare_for_display_change():
                            guarded_viewers.append(viewer)
                    except RuntimeError:
                        continue
            if guarded_viewers:
                pending[key] = (window, guarded_viewers)
                print('[DISPLAY] Window crossed screens; rebuilding its native video surface')
        if key in pending:
            self._display_change_timer.start()

    @Slot()
    def _finish_display_change(self):
        if self._native_qt_drag_active():
            # QDrag.exec pumps Qt events inside Windows OLE. Wait before
            # releasing native renderer resources or creating their replacement.
            self._display_change_timer.start()
            return
        pending = list(self._display_move_windows.values())
        self._display_move_windows.clear()
        for _window, viewers in pending:
            for viewer in viewers:
                player = getattr(viewer, 'video_player', None)
                if player is not None:
                    try:
                        player.finish_display_change()
                    except RuntimeError:
                        continue

    def dragEnterEvent(self, event):
        """Accept external folder/media drops that can load a directory."""
        if self._handle_external_drop_event(QEvent.Type.DragEnter, event):
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        """Keep external folder/media drops accepted while hovering the window."""
        if self._handle_external_drop_event(QEvent.Type.DragMove, event):
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event):
        """Load a dropped folder or a dropped file's parent folder."""
        if not self._handle_external_drop_event(QEvent.Type.Drop, event):
            super().dropEvent(event)
        return

    def nativeEvent(self, event_type, message):
        if getattr(self, '_raw_sticker_mouse', False):
            from widgets.windows_sticker_input import handle_raw_mouse
            handle_raw_mouse(message, self.image_viewer.sticker_controls)
        return super().nativeEvent(event_type, message)

    def restoreState(self, state, version=0):
        dock_drag = getattr(self, '_dock_drag', None)
        if dock_drag is None:
            return super().restoreState(state, version)
        with dock_drag.restoring_layout():
            return super().restoreState(state, version)

    def closeEvent(self, event: QCloseEvent):
        """Save the window geometry and state before closing."""
        print("[SHUTDOWN] closeEvent triggered")
        quick_sort_controller = getattr(self, "quick_sort_controller", None)
        quick_tag_controller = getattr(self, "quick_tag_controller", None)
        if quick_tag_controller is not None and quick_tag_controller.active:
            quick_tag_controller.finish_session()
        if quick_sort_controller is not None and quick_sort_controller.active:
            quick_sort_controller.ensure_finished_before_close()
            if quick_sort_controller.active:
                # A file operation cannot be interrupted safely. Keep the app
                # alive until it completes instead of persisting the temporary
                # focused layout, then retry this close request automatically.
                self._quick_sort_close_pending = True
                quick_sort_controller.finish_session()
                event.ignore()
                return
        self._main_window_closing = True
        self._dock_drag.cancel()
        self.is_running = False
        self._wall_layout.close()
        self._arm_shutdown_failsafe()
        self.cancel_compare_drag()
        self.close_all_floating_viewers()
        self._save_image_list_dock_width()
        self._save_right_dock_width()
        self._save_main_window_layout_settings()
        # Save marker size setting
        if hasattr(self, 'toolbar_manager'):
            settings.setValue('fixed_marker_size', self.toolbar_manager.fixed_marker_size_spinbox.value())

        # Persist the already tracked selection without entering Qt's proxy or
        # selection model while native widgets are beginning teardown.
        self._save_cached_image_selection_on_close()

        self._dock_drag.flush_floating_sizes()
        settings.sync()
        print("[SHUTDOWN] Settings synced")
        self.shutdown_background_workers()

        super().closeEvent(event)
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _arm_shutdown_failsafe(self):
        """Force a clean Windows exit shortly after close to avoid native teardown crashes."""
        if not sys.platform.startswith('win'):
            return
        if os.getenv('TAGGUI_FORCE_CLEAN_EXIT_ON_CLOSE', '1') == '0':
            return
        if self._shutdown_failsafe_armed:
            return
        self._shutdown_failsafe_armed = True

        def _failsafe_exit():
            time.sleep(0.35)
            os._exit(0)

        threading.Thread(
            target=_failsafe_exit,
            name="taggui_shutdown_failsafe",
            daemon=True,
        ).start()

    def _save_main_window_layout_settings(self):
        """Persist main-window geometry, dock state, and window mode flags."""
        secondary_dock = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
        live_primary_dir = ''
        try:
            live_primary_dir = str(getattr(self, 'directory_path', '') or '')
        except Exception:
            live_primary_dir = ''
        if live_primary_dir:
            self._session_settings_set_value('directory_path', live_primary_dir)

        live_secondary_dir = ''
        try:
            secondary_model = getattr(getattr(self, '_secondary_browser', None), 'image_list_model', None)
            live_secondary_dir = str(getattr(secondary_model, '_directory_path', '') or '')
        except Exception:
            live_secondary_dir = ''
        if live_secondary_dir:
            self._session_settings_set_value('secondary_browser_directory_path', live_secondary_dir)

        secondary_restore = bool(
            secondary_dock is not None
            and not secondary_dock.isHidden()
            and str(live_secondary_dir or '').strip()
        )
        self._session_settings_set_value('secondary_browser_visible', secondary_restore)
        self._session_settings_set_value('secondary_browser_restore_on_startup', secondary_restore)
        diagnostic_print(
            "[RESTORE][Browser2] save "
            f"exists={secondary_dock is not None} "
            f"hidden={secondary_dock.isHidden() if secondary_dock is not None else 'n/a'} "
            f"visible={secondary_dock.isVisible() if secondary_dock is not None else 'n/a'} "
            f"folder='{live_secondary_dir}' restore={secondary_restore} "
            f"primary='{live_primary_dir}'",
            detail="verbose",
        )
        self._session_settings_set_value('geometry', self.saveGeometry())
        self._session_settings_set_value('window_state', self.saveState())
        self._session_settings_set_value('folders_layout_initialized', not self._folders_need_initial_layout)
        self._session_settings_set_value('main_window_is_fullscreen', self.isFullScreen())
        self._session_settings_set_value('main_window_is_maximized', self.isMaximized())
        try:
            self._session_settings_set_value('main_window_normal_geometry', self.normalGeometry())
        except Exception:
            pass

    def shutdown_background_workers(self):
        """Stop/cancel background workers so process exit is fast."""
        if self._background_workers_shutdown:
            return
        self._background_workers_shutdown = True

        # Stop UI timers that may still schedule work while closing.
        for timer_name in ('_unfreeze_timer', '_filter_timer', '_video_controls_scheduler_timer', '_perf_hud_timer', '_bulk_close_timer'):
            timer = getattr(self, timer_name, None)
            if timer is not None and hasattr(timer, 'stop'):
                try:
                    timer.stop()
                except Exception:
                    pass

        try:
            self._stop_active_sync_coordinator()
        except Exception:
            pass

        primary_viewer = getattr(self, 'image_viewer', None)
        if primary_viewer is not None:
            try:
                primary_viewer._image_decode_task.close()
                player = getattr(primary_viewer, 'video_player', None)
                if player is not None:
                    player.cleanup(force_gc=False)
            except Exception as e:
                print(f"[SHUTDOWN] Primary viewer cleanup warning: {e}")

        for owner, attribute in (
            (getattr(self,'signal_manager',None), '_tag_count_task'),
            (getattr(self,'_secondary_browser',None), '_tag_count_task'),
            (getattr(self,'folder_tree_panel',None), '_tree_task'),
        ):
            task = getattr(owner, attribute, None)
            if task is not None:
                task.close()
        secondary_model = getattr(getattr(self,'_secondary_browser',None),'image_list_model',None)
        if secondary_model is not None:
            secondary_model.shutdown_background_workers()

        # Cancel model executors first (thumbnail/page/cache queues).
        model = getattr(self, 'image_list_model', None)
        if model is not None and hasattr(model, 'shutdown_background_workers'):
            try:
                model.shutdown_background_workers()
            except Exception as e:
                print(f"[SHUTDOWN] Model worker shutdown warning: {e}")

        # Cancel masonry worker executor in list view.
        list_view = getattr(getattr(self, 'image_list', None), 'list_view', None)
        if list_view is not None:
            for timer_name in ('_resize_timer', '_masonry_recalc_timer', '_idle_preload_timer', '_mouse_scroll_timer', '_cache_flush_timer'):
                timer = getattr(list_view, timer_name, None)
                if timer is not None and hasattr(timer, 'stop'):
                    try:
                        timer.stop()
                    except Exception:
                        pass
            executor = getattr(list_view, '_masonry_executor', None)
            if executor is not None:
                try:
                    executor.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    executor.shutdown(wait=False)
                except Exception as e:
                    print(f"[SHUTDOWN] Masonry executor shutdown warning: {e}")
                setattr(list_view, '_masonry_executor', None)

    def _cleanup_window_viewer_for_shutdown(self, window):
        """Release floating/comparison viewer media backends before Qt teardown."""
        try:
            viewer = getattr(window, 'viewer', None)
        except RuntimeError:
            return
        if viewer is None:
            return
        try:
            task = getattr(viewer, '_image_decode_task', None)
            if task is not None:
                task.close()
            player = getattr(viewer, 'video_player', None)
            if player is not None:
                player.cleanup(force_gc=False)
        except Exception as e:
            print(f"[SHUTDOWN] Floating viewer cleanup warning: {e}")

    def set_font_size(self):
        font = self.app.font()
        font_size = settings.value(
            'font_size', defaultValue=DEFAULT_SETTINGS['font_size'], type=int)
        font.setPointSize(font_size)
        self.app.setFont(font)

    @Slot(str, object)
    def _on_setting_changed(self, key: str, _value):
        """Apply selected settings live without requiring restart."""
        if key == 'mpv_hardware_decoding':
            for viewer in self._iter_all_viewers():
                player = getattr(viewer, 'video_player', None)
                if player is not None:
                    player.apply_mpv_hwdec_change()
            return

        if key == 'video_training_profile':
            list_view = getattr(getattr(self, 'image_list', None), 'list_view', None)
            if list_view is not None:
                list_view.viewport().update()
            toolbar_manager = getattr(self, 'toolbar_manager', None)
            if toolbar_manager is not None:
                toolbar_manager.refresh_video_training_profile()
            return

        if key == 'review_sticker_size':
            self._refresh_review_sticker_overlays()
            return
        if key in (
            REVIEW_BADGE_SCHEMA_SETTINGS_KEY,
            REVIEW_BADGE_TEXT_COLOR_SETTINGS_KEY,
            REVIEW_BADGE_FONT_SIZE_SETTINGS_KEY,
            REVIEW_BADGE_CORNER_RADIUS_SETTINGS_KEY,
            'thumbnail_show_review_badges',
            'thumbnail_show_caption_status_badges',
            'thumbnail_show_reaction_badges',
            'thumbnail_show_star_rating_badge',
            'thumbnail_review_badge_style',
            'thumbnail_reaction_badge_position',
            'thumbnail_reaction_badge_style',
            'thumbnail_star_rating_badge_position',
            'thumbnail_star_rating_badge_style',
        ):
            self._refresh_review_badge_config()
            return

        if key == 'floating_viewer_hold_opacity':
            for window in list(getattr(self, '_floating_viewers', [])):
                if bool(getattr(window, '_frozen_passthrough_mode', False)):
                    try:
                        window.set_frozen_passthrough_mode(True)
                    except RuntimeError:
                        continue
            return

        if key == 'masonry_list_switch_threshold':
            list_view = getattr(getattr(self, 'image_list', None), 'list_view', None)
            if list_view is None:
                return
            try:
                threshold = int(_value)
            except (TypeError, ValueError):
                threshold = DEFAULT_SETTINGS['masonry_list_switch_threshold']
            threshold = max(list_view.min_thumbnail_size, min(1024, threshold))
            list_view.column_switch_threshold = threshold
            list_view._update_view_mode()
            print(f"[MASONRY] Live list auto-switch threshold: {threshold}px")
            return

        if key == 'image_list_title_strip_height':
            try:
                height = int(_value)
            except (TypeError, ValueError):
                height = DEFAULT_SETTINGS['image_list_title_strip_height']
            for dock in (
                getattr(self, 'image_list', None),
                getattr(getattr(self, '_secondary_browser', None), 'dock', None),
            ):
                if dock is not None and hasattr(dock, 'set_title_strip_height'):
                    dock.set_title_strip_height(height)
            return

        if key == 'image_list_footer_strip_height':
            try:
                height = int(_value)
            except (TypeError, ValueError):
                height = DEFAULT_SETTINGS['image_list_footer_strip_height']
            for dock in (
                getattr(self, 'image_list', None),
                getattr(getattr(self, '_secondary_browser', None), 'dock', None),
            ):
                if dock is not None and hasattr(dock, 'set_footer_strip_height'):
                    dock.set_footer_strip_height(height)
            return

        if key not in ('max_pages_in_memory', 'thumbnail_eviction_pages'):
            return

        raw_max, eviction_pages, effective_max = self.image_list_model._resolve_page_memory_limits()
        self.image_list_model.MAX_PAGES_IN_MEMORY = effective_max
        if getattr(self.image_list_model, '_paginated_mode', False):
            self.image_list_model._evict_old_pages()
        if effective_max != raw_max:
            print(
                f"[PAGINATION] Live max pages in memory: {effective_max} "
                f"(raised from {raw_max} for eviction window {eviction_pages})"
            )
        else:
            print(f"[PAGINATION] Live max pages in memory: {effective_max}")

    def create_central_widget(self):
        central_widget = QStackedWidget()
        # Put the button inside a widget so that it will not fill up the entire
        # space.
        load_directory_widget = QWidget()
        load_directory_button = BigPushButton('Load Directory...')
        load_directory_button.clicked.connect(self.select_and_load_directory)
        QVBoxLayout(load_directory_widget).addWidget(
            load_directory_button, alignment=Qt.AlignmentFlag.AlignCenter)
        self._load_directory_widget = load_directory_widget
        self._hidden_main_viewer_widget = QWidget()
        hidden_layout = QVBoxLayout(self._hidden_main_viewer_widget)
        hidden_layout.setContentsMargins(0, 0, 0, 0)
        central_widget.addWidget(load_directory_widget)
        central_widget.addWidget(self.image_viewer)
        central_widget.addWidget(self._hidden_main_viewer_widget)
        self.setCentralWidget(central_widget)

    def _set_central_content_page(self):
        """Route central stack to main viewer, hidden placeholder, or load page."""
        central = self.centralWidget()
        if central is None:
            return
        if self.directory_path is None:
            central.setVisible(True)
            central.setCurrentWidget(self._load_directory_widget)
            return
        if self._main_viewer_visible:
            central.setVisible(True)
            central.setCurrentWidget(self.image_viewer)
        else:
            # Fully collapse main-viewer area so docks (image list) can occupy
            # the full window width when viewer is hidden.
            central.setCurrentWidget(self._hidden_main_viewer_widget)
            central.setVisible(False)

    def _toggle_floating_hold_shortcut(self):
        """Toggle hold mode unless user is typing in a text field."""
        focus_widget = QApplication.focusWidget()
        if isinstance(focus_widget, (QLineEdit, QTextEdit, QPlainTextEdit)):
            return
        self.toggle_floating_hold_mode()

    def _toggle_current_reaction(self, reaction: str) -> bool:
        """Toggle one reaction flag for the active media."""
        if self._focus_widget_accepts_text():
            return False
        targets = self._rating_reaction_target_images()
        if not targets:
            return False

        reaction_name = str(reaction or '').strip().lower()
        if reaction_name == 'love':
            next_love = not all(bool(getattr(image, 'love', False)) for image in targets)
            self.set_reactions(next_love, None, True, changed_kind='love')
        elif reaction_name == 'bomb':
            next_bomb = not all(bool(getattr(image, 'bomb', False)) for image in targets)
            self.set_reactions(None, next_bomb, True, changed_kind='bomb')
        else:
            return False

        return True

    def _review_shortcut_candidates(self, event) -> list[str]:
        candidates: list[str] = []
        seen = set()

        def _add(candidate):
            text = str(candidate or '').strip()
            if not text:
                return
            lowered = text.casefold()
            if lowered in seen:
                return
            seen.add(lowered)
            candidates.append(text)

        try:
            combo_text = QKeySequence(event.keyCombination()).toString(QKeySequence.SequenceFormat.PortableText)
            _add(combo_text)
        except Exception:
            pass

        try:
            event_text = str(event.text() or '').strip()
        except Exception:
            event_text = ''
        if event_text:
            _add(event_text)
            if len(event_text) == 1 and event_text.isalpha():
                _add(event_text.upper())

        key = event.key()
        modifiers = event.modifiers()

        digit_map = {
            Qt.Key.Key_0: '0',
            Qt.Key.Key_1: '1',
            Qt.Key.Key_2: '2',
            Qt.Key.Key_3: '3',
            Qt.Key.Key_4: '4',
            Qt.Key.Key_5: '5',
            Qt.Key.Key_6: '6',
            Qt.Key.Key_7: '7',
            Qt.Key.Key_8: '8',
            Qt.Key.Key_9: '9',
        }
        digit = digit_map.get(key)
        if digit is not None:
            _add(digit)
            if modifiers == Qt.KeyboardModifier.ShiftModifier:
                _add(f'Shift+{digit}')

        special_candidates = {
            Qt.Key.Key_Exclam: ('!', 'Shift+1'),
            Qt.Key.Key_Asterisk: ('*', 'Shift+8'),
            Qt.Key.Key_Question: ('?', 'Shift+/'),
            Qt.Key.Key_Slash: ('/',),
            Qt.Key.Key_Apostrophe: ("'",),
            Qt.Key.Key_QuoteDbl: ('"',),
            Qt.Key.Key_X: ('X',),
            Qt.Key.Key_W: ('W',),
            Qt.Key.Key_I: ('I',),
        }
        for candidate in special_candidates.get(key, ()):
            _add(candidate)

        return candidates

    def _resolve_review_shortcut_action(self, event):
        for candidate in self._review_shortcut_candidates(event):
            action = get_review_shortcut_action(candidate)
            if action is not None:
                return action
        return None

    def _toggle_current_review_rank(self, rank: int) -> bool:
        """Toggle one numeric review rank for the current review target."""
        if self._focus_widget_accepts_text():
            return False
        targets = self._review_target_images()
        if not targets:
            return False

        normalized_rank, _ = normalize_review_state(rank, 0)
        if normalized_rank <= 0:
            return False

        all_same_rank = all(
            int(getattr(image, 'review_rank', 0) or 0) == int(normalized_rank)
            and (int(getattr(image, 'review_flags', 0) or 0) & int(ReviewFlag.REJECT)) == 0
            for image in targets
        )
        self.set_review_rank(0 if all_same_rank else int(normalized_rank), interactive=True)
        return True

    def _toggle_current_review_flag(self, flag_name: str) -> bool:
        """Toggle one structured review flag for the current review target."""
        if self._focus_widget_accepts_text():
            return False

        flag_map = {
            'idea': ReviewFlag.IDEA,
            'warning': ReviewFlag.WARNING,
            'question': ReviewFlag.QUESTION,
            'reject': ReviewFlag.REJECT,
        }
        flag = flag_map.get(str(flag_name or '').strip().lower())
        if flag is None:
            return False

        targets = self._review_target_images()
        if not targets:
            return False

        next_enabled = not all(
            int(getattr(image, 'review_flags', 0) or 0) & int(flag)
            for image in targets
        )
        self.set_review_flag_state(flag, next_enabled, interactive=True)
        return True

    def set_floating_hold_mode(self, enabled: bool):
        """Freeze/unfreeze existing spawned viewers as gray click-through overlays."""
        enabled = bool(enabled)
        if self._floating_hold_mode == enabled:
            return
        self._floating_hold_mode = enabled
        if enabled:
            self.cancel_compare_drag()

        live_windows = []
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                window.set_frozen_passthrough_mode(enabled)
                live_windows.append(window)
            except RuntimeError:
                continue
        self._floating_viewers = live_windows

        if enabled:
            self.set_active_viewer(self.image_viewer)

        action = getattr(getattr(self, 'menu_manager', None), 'toggle_floating_hold_action', None)
        if action is not None:
            action.blockSignals(True)
            action.setChecked(enabled)
            action.blockSignals(False)

    def toggle_floating_hold_mode(self):
        """Invert spawned-viewer hold mode."""
        self.set_floating_hold_mode(not self._floating_hold_mode)

    def set_main_viewer_visible(self, visible: bool, *, save: bool = True):
        """Show/hide anchored main viewer without detaching it."""
        self._main_viewer_visible = bool(visible)
        if not self._main_viewer_visible:
            self._pause_viewer_without_autoplay_change(self.image_viewer)
        self._set_central_content_page()
        self._sync_main_viewer_overlay_hosts()
        action = getattr(getattr(self, 'menu_manager', None), 'toggle_main_viewer_action', None)
        if action is not None:
            action.blockSignals(True)
            action.setChecked(self._main_viewer_visible)
            action.blockSignals(False)
        if save:
            self._session_settings_set_value('main_viewer_visible', self._main_viewer_visible)

    def toggle_main_viewer_controls_attachment(self):
        """Toggle whether main-viewer controls live on the viewer or toolbar."""
        self.set_main_viewer_controls_attached(not self._main_viewer_controls_attached)

    def set_main_viewer_controls_attached(self, attached: bool, *, save: bool = True):
        """Attach or detach the shared main-viewer controls overlay."""
        self._main_viewer_controls_attached = bool(attached)
        self._sync_main_viewer_overlay_hosts()
        if save:
            settings.setValue(
                'main_viewer_controls_attached',
                self._main_viewer_controls_attached,
            )

    def toggle_reaction_controls_attachment(self):
        """Toggle whether reaction controls live on the viewer or toolbar."""
        self.set_reaction_controls_attached(not self._reaction_controls_attached)

    def set_reaction_controls_attached(self, attached: bool, *, save: bool = True):
        """Attach or detach the shared reaction controls overlay."""
        self._reaction_controls_attached = bool(attached)
        self._sync_reaction_controls_host()
        if save:
            settings.setValue(
                'reaction_controls_attached',
                self._reaction_controls_attached,
            )

    def set_reaction_controls_panel_visible(self, visible: bool, *, save: bool = True):
        """Show or hide the non-overlay reaction controls host."""
        self._reaction_controls_panel_visible = bool(visible)
        self._sync_reaction_controls_host()
        if save:
            settings.setValue(
                'reaction_controls_panel_visible',
                self._reaction_controls_panel_visible,
            )

    def _sync_main_viewer_overlay_hosts(self):
        """Route overlay-hosted control clusters between viewer and toolbars."""
        self._sync_main_viewer_controls_host()
        self._sync_reaction_controls_host()

    def _sync_main_viewer_controls_host(self):
        """Route the shared main-viewer controls to overlay or toolbar fallback."""
        toolbar_mgr = getattr(self, 'toolbar_manager', None)
        if toolbar_mgr is None:
            return
        workspace_id = self._current_workspace_id() if hasattr(self, '_current_workspace_id') else 'media_viewer'
        workspace_forces_toolbar_hidden = workspace_id == 'full_masonry'
        toolbar_mgr.set_main_viewer_controls_attached(self._main_viewer_controls_attached)
        overlay = getattr(self, '_main_viewer_controls_overlay', None)
        if overlay is not None:
            overlay.set_overlay_mode(True)
        self.image_viewer.set_main_controls_overlay_attached(
            (
                self._main_viewer_controls_attached
                and bool(self._main_viewer_visible)
                and not workspace_forces_toolbar_hidden
            )
        )
        viewer_toolbar = toolbar_mgr.toolbars.get('viewer')
        if viewer_toolbar is not None:
            viewer_toolbar.setVisible(
                (
                    ((not self._main_viewer_controls_attached) or (not bool(self._main_viewer_visible)))
                    and not workspace_forces_toolbar_hidden
                )
            )

    def _sync_reaction_controls_host(self):
        """Route the shared reaction controls to overlay or toolbar fallback."""
        toolbar_mgr = getattr(self, 'toolbar_manager', None)
        if toolbar_mgr is None:
            return
        menu_mgr = getattr(self, 'menu_manager', None)
        workspace_id = self._current_workspace_id() if hasattr(self, '_current_workspace_id') else 'media_viewer'
        workspace_forces_toolbar_hidden = workspace_id == 'full_masonry'
        toolbar_mgr.set_reaction_controls_attached(self._reaction_controls_attached)
        overlay = getattr(self, '_reaction_controls_overlay', None)
        if overlay is not None:
            overlay.set_overlay_mode(True)
        self.image_viewer.set_reaction_controls_overlay_attached(
            (
                self._reaction_controls_attached
                and bool(self._main_viewer_visible)
                and not workspace_forces_toolbar_hidden
            )
        )
        overlay_active = bool(
            self._reaction_controls_attached
            and bool(self._main_viewer_visible)
            and not workspace_forces_toolbar_hidden
        )
        rating_toolbar = toolbar_mgr.toolbars.get('rating')
        if rating_toolbar is not None:
            rating_toolbar.setVisible(False)
        if menu_mgr is not None:
            menu_mgr.set_reaction_controls_visible(
                self._reaction_controls_panel_visible and (not overlay_active)
            )

    def _update_main_window_title(self, selected_media_path: str | Path | None = None):
        """Show loaded root folder plus selected media path in the window title."""
        base_title = f"{APP_NAME} v{__version__}"
        folder_name = self.directory_path.name if self.directory_path else None
        if folder_name:
            base_title = f"{base_title} - {folder_name}"
        display_path = None
        if selected_media_path:
            try:
                media_path = Path(selected_media_path)
                if self.directory_path is not None:
                    try:
                        display_path = str(media_path.relative_to(self.directory_path))
                    except Exception:
                        display_path = media_path.name
                else:
                    display_path = media_path.name
            except Exception:
                display_path = str(selected_media_path)
        if display_path:
            self.setWindowTitle(f"{base_title} - {display_path}")
        else:
            self.setWindowTitle(base_title)

    def _install_external_drop_targets(self):
        """Mark main interactive surfaces as able to receive external drops."""
        candidate_widgets = [
            self,
            self.centralWidget(),
            self.image_viewer,
            getattr(self.image_viewer, 'view', None),
            (
                self.image_viewer.view.viewport()
                if getattr(self.image_viewer, 'view', None) is not None
                else None
            ),
            self.image_list,
            self.image_list.widget() if self.image_list is not None else None,
            self.image_list.list_view if self.image_list is not None else None,
            (
                self.image_list.list_view.viewport()
                if getattr(self.image_list, 'list_view', None) is not None
                else None
            ),
        ]
        for widget in candidate_widgets:
            if widget is None:
                continue
            try:
                widget.setAcceptDrops(True)
            except Exception:
                continue

    def _handle_external_drop_event(self, event_type, event) -> bool:
        """Handle external folder/media drag events anywhere in the main app."""
        # Ignore internal drags (e.g., from ImageListView)
        if hasattr(event, 'source') and event.source() is not None:
            return False

        mime_data = event.mimeData() if hasattr(event, 'mimeData') else None
        drop_target = self._resolve_external_drop_target(mime_data)
        if drop_target is None:
            return False

        if event_type in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
            event.acceptProposedAction()
            return True

        if event_type != QEvent.Type.Drop:
            return False

        directory_path, select_path = drop_target
        current_directory = getattr(self, 'directory_path', None)
        if (
            select_path
            and current_directory is not None
            and directory_path == current_directory.resolve()
            and self._select_media_by_path(Path(select_path))
        ):
            event.acceptProposedAction()
            return True

        self.load_directory(
            directory_path,
            save_path_to_settings=True,
            select_path=select_path,
        )
        event.acceptProposedAction()
        return True

    def _supported_external_drop_suffixes(self) -> set[str]:
        """Return local media suffixes that should trigger folder loading."""
        image_suffixes_string = settings.value(
            'image_list_file_formats',
            defaultValue=DEFAULT_SETTINGS['image_list_file_formats'],
            type=str,
        )
        image_suffixes = set()
        for suffix in image_suffixes_string.split(','):
            normalized = suffix.strip().lower()
            if not normalized:
                continue
            if not normalized.startswith('.'):
                normalized = '.' + normalized
            image_suffixes.add(normalized)
        video_suffixes = {'.mp4', '.avi', '.mov', '.mkv', '.webm'}
        return image_suffixes | video_suffixes

    def _resolve_external_drop_target(self, mime_data) -> tuple[Path, str | None] | None:
        """Map a drop to a folder load target and an optional file to select."""
        if mime_data is None or not mime_data.hasUrls():
            return None

        local_paths: list[Path] = []
        for url in mime_data.urls():
            try:
                if not url.isLocalFile():
                    continue
                path = Path(url.toLocalFile()).expanduser()
                if path.exists():
                    local_paths.append(path.resolve())
            except Exception:
                continue

        if not local_paths:
            return None

        directory_paths = [path for path in local_paths if path.is_dir()]
        if directory_paths:
            return directory_paths[0], None

        supported_suffixes = self._supported_external_drop_suffixes()
        file_paths = [
            path for path in local_paths
            if path.is_file() and path.suffix.lower() in supported_suffixes
        ]
        if not file_paths:
            return None

        parent_directory = file_paths[0].parent.resolve()
        if any(path.parent.resolve() != parent_directory for path in file_paths):
            return None
        return parent_directory, str(file_paths[0])

    def _select_media_by_path(self, media_path: Path) -> bool:
        """Select an already-loaded media item by absolute path."""
        try:
            source_row = self.image_list_model.get_index_for_path(media_path.resolve())
        except Exception:
            source_row = -1
        if source_row < 0:
            return False

        source_index = self.image_list_model.index(source_row, 0)
        proxy_index = self.proxy_image_list_model.mapFromSource(source_index)
        if not proxy_index.isValid():
            return False

        view = self.image_list.list_view
        selection_model = view.selectionModel()
        if selection_model is not None:
            selection_model.setCurrentIndex(
                proxy_index,
                QItemSelectionModel.SelectionFlag.ClearAndSelect,
            )
        else:
            view.setCurrentIndex(proxy_index)
        try:
            view.scrollTo(proxy_index, QAbstractItemView.ScrollHint.PositionAtCenter)
        except Exception:
            view.scrollTo(proxy_index)
        return True

    def _folder_view_settings_prefix(self, path: Path | None = None) -> str:
        """Stable per-folder key prefix for UI view preferences."""
        folder_path = (path or self.directory_path)
        if folder_path is None:
            return ""
        cached = getattr(self, '_last_folder_settings_prefix', None)
        if cached is not None and folder_path == cached[0]:
            return cached[1]
        try:
            normalized = str(folder_path.resolve()).replace("\\", "/").lower()
        except Exception:
            normalized = str(folder_path).replace("\\", "/").lower()
        digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:20]
        prefix = f"folder_view_prefs/{digest}"
        self._last_folder_settings_prefix = (folder_path, prefix)
        return prefix

    def _get_folder_view_preferences(self, path: Path) -> tuple[str, str, str, int]:
        """Load folder-specific sort/media preferences."""
        prefix = self._folder_view_settings_prefix(path)
        if not prefix:
            return "", "", "", 0
        sort_value = str(settings.value(f"{prefix}/sort", "", type=str) or "").strip()
        sort_dir_value = str(settings.value(f"{prefix}/sort_dir", "", type=str) or "").strip().upper()
        if sort_dir_value not in {"ASC", "DESC"}:
            sort_dir_value = ""
        media_value = str(settings.value(f"{prefix}/media_type", "", type=str) or "").strip()
        if media_value not in {"All", "Images", "Videos"}:
            media_value = ""
        random_seed_value = int(settings.value(f"{prefix}/random_seed", 0, type=int) or 0)
        if random_seed_value < 0:
            random_seed_value = 0
        return sort_value, sort_dir_value, media_value, random_seed_value

    def _normalize_startup_directory(self, path: Path | None) -> Path | None:
        if path is None:
            return None
        try:
            return path.expanduser().resolve()
        except Exception:
            return path

    def _build_session_settings_prefix(self, path: Path | None) -> str:
        if path is None:
            return ''
        normalized = str(path).replace("\\", "/").lower()
        digest = hashlib.sha1(normalized.encode('utf-8')).hexdigest()
        return f"startup_sessions/{digest}/"

    def _repo_root_path(self) -> Path:
        return Path(__file__).resolve().parents[2]

    def _folder_integration_script_path(self, action: str) -> Path | None:
        if sys.platform.startswith('win'):
            script_name = (
                'register_explorer_context_menu.ps1'
                if action == 'register'
                else 'unregister_explorer_context_menu.ps1'
            )
            return self._repo_root_path() / 'scripts' / 'windows' / script_name
        return None

    def _session_settings_key(self, key: str) -> str:
        prefix = getattr(self, '_session_settings_prefix', '')
        return f"{prefix}{key}" if prefix else key

    def _session_settings_contains(self, key: str) -> bool:
        scoped_key = self._session_settings_key(key)
        return settings.contains(scoped_key) or (
            bool(getattr(self, '_session_settings_prefix', ''))
            and settings.contains(key)
        )

    def _session_settings_value(
        self,
        key: str,
        default_value=None,
        *,
        value_type=None,
        fallback_to_global: bool = True,
    ):
        scoped_key = self._session_settings_key(key)
        if settings.contains(scoped_key):
            if value_type is not None:
                return settings.value(scoped_key, default_value, type=value_type)
            return settings.value(scoped_key, default_value)
        if fallback_to_global and bool(getattr(self, '_session_settings_prefix', '')):
            if value_type is not None:
                return settings.value(key, default_value, type=value_type)
            return settings.value(key, default_value)
        if value_type is not None:
            return settings.value(scoped_key, default_value, type=value_type)
        return settings.value(scoped_key, default_value)

    def _session_settings_set_value(self, key: str, value):
        settings.setValue(self._session_settings_key(key), value)
        if (
            bool(getattr(self, '_session_settings_prefix', ''))
            and not bool(getattr(self, '_startup_has_explicit_target', False))
            and key in {
                'directory_path',
                'secondary_browser_directory_path',
                'secondary_browser_visible',
                'secondary_browser_restore_on_startup',
                'last_selected_path',
            }
        ):
            settings.setValue(key, value)

    def install_file_manager_integration(self):
        self._run_file_manager_integration_script('register')

    def uninstall_file_manager_integration(self):
        self._run_file_manager_integration_script('unregister')

    def show_file_manager_integration_info(self):
        if sys.platform.startswith('win'):
            message = (
                'TagGUI can install Windows Explorer folder integration for this portable copy.\n\n'
                'The installed menu adds:\n'
                '- Open in Current TagGUI Window\n'
                '- Open in New TagGUI Window\n\n'
                'Current-window launches reuse the last active TagGUI window and replace Browser 1 only.'
            )
        elif sys.platform.startswith('linux'):
            message = (
                'TagGUI supports cross-window folder reuse on Linux internally, but file-manager '
                'integration is not implemented yet in this repository.'
            )
        else:
            message = 'File-manager integration is not implemented for this platform.'
        QMessageBox.information(self, 'Folder Integration', message)

    def _run_file_manager_integration_script(self, action: str):
        script_path = self._folder_integration_script_path(action)
        if script_path is None:
            QMessageBox.information(
                self,
                'Folder Integration',
                'File-manager integration is not implemented for this platform yet.',
            )
            return

        if not script_path.is_file():
            QMessageBox.warning(
                self,
                'Script Not Found',
                f'Could not find the integration script:\n{script_path}',
            )
            return

        verb = 'install' if action == 'register' else 'remove'
        try:
            creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
            result = subprocess.run(
                [
                    'powershell',
                    '-NoProfile',
                    '-ExecutionPolicy',
                    'Bypass',
                    '-File',
                    str(script_path),
                ],
                capture_output=True,
                text=True,
                check=False,
                cwd=str(self._repo_root_path()),
                creationflags=creation_flags,
            )
        except Exception as exc:
            QMessageBox.critical(
                self,
                'Integration Failed',
                f'Could not {verb} the file-manager integration.\n\n{exc}',
            )
            return

        stdout = (result.stdout or '').strip()
        stderr = (result.stderr or '').strip()
        details = '\n'.join(part for part in (stdout, stderr) if part)
        if result.returncode == 0:
            if action == 'register':
                message = (
                    'File-manager integration was installed successfully.\n\n'
                    'You can now use the TagGUI submenu from your file manager.'
                )
            else:
                message = 'File-manager integration was removed successfully.'
            QMessageBox.information(
                self,
                'Integration Updated',
                message,
            )
            return

        QMessageBox.critical(
            self,
            'Integration Failed',
            details or f'The file-manager integration script failed with exit code {result.returncode}.',
        )

    def _current_workspace_id(self) -> str:
        """Return the active workspace id with a safe fallback."""
        presets = {preset["id"] for preset in self.get_workspace_presets()}
        live_workspace_id = str(getattr(self, '_workspace_active_id', '') or '').strip()
        if live_workspace_id in presets:
            return live_workspace_id
        workspace_id = str(
            self._session_settings_value('workspace_preset', 'media_viewer', value_type=str)
            or 'media_viewer'
        ).strip()
        if workspace_id not in presets:
            workspace_id = 'media_viewer'
        return workspace_id

    def _image_list_dock_width_settings_key(self) -> str:
        workspace_id = self._current_workspace_id()
        viewer_mode = "viewer" if bool(getattr(self, '_main_viewer_visible', True)) else "list_only"
        return self._session_settings_key(
            f"workspace_layout/{workspace_id}/{viewer_mode}/image_list_dock_width"
        )

    def _right_dock_width_settings_key(self) -> str:
        workspace_id = self._current_workspace_id()
        viewer_mode = "viewer" if bool(getattr(self, '_main_viewer_visible', True)) else "list_only"
        return self._session_settings_key(
            f"workspace_layout/{workspace_id}/{viewer_mode}/right_dock_width"
        )

    def _primary_visible_right_dock(self):
        for dock_name in (
            'image_tags_editor',
            'all_tags_editor',
            'auto_captioner',
            'auto_markings',
            'ideogram_caption_editor',
            'pipeline_editor',
            'quick_sort_panel',
            'quick_tag_panel',
        ):
            dock = getattr(self, dock_name, None)
            if dock is None:
                continue
            try:
                if dock.isVisible() and not dock.isFloating():
                    return dock
            except Exception:
                continue
        return None

    def _save_image_list_dock_width(self):
        dock = getattr(self, 'image_list', None)
        if dock is None or dock.isFloating() or not dock.isVisible():
            return
        if not bool(getattr(self, '_main_viewer_visible', True)):
            return
        width = int(dock.width() or 0)
        if width < 120:
            return
        settings.setValue(self._image_list_dock_width_settings_key(), width)

    def _save_right_dock_width(self):
        dock = self._primary_visible_right_dock()
        if dock is None:
            return
        if not bool(getattr(self, '_main_viewer_visible', True)):
            return
        width = int(dock.width() or 0)
        if width < 120:
            return
        settings.setValue(self._right_dock_width_settings_key(), width)

    def _restore_saved_image_list_dock_width(self) -> bool:
        dock = getattr(self, 'image_list', None)
        if dock is None or dock.isFloating() or not dock.isVisible():
            return False
        if not bool(getattr(self, '_main_viewer_visible', True)):
            return False
        target_width = int(settings.value(
            self._image_list_dock_width_settings_key(),
            0,
            type=int,
        ) or 0)
        if target_width < 120:
            return False
        self.resizeDocks([dock], [target_width], Qt.Orientation.Horizontal)
        self._preserve_restored_dock_layout_until = max(
            float(getattr(self, '_preserve_restored_dock_layout_until', 0.0) or 0.0),
            time.time() + 2.5,
        )
        return True

    def _restore_saved_right_dock_width(self) -> bool:
        dock = self._primary_visible_right_dock()
        if dock is None:
            return False
        if not bool(getattr(self, '_main_viewer_visible', True)):
            return False
        target_width = int(settings.value(
            self._right_dock_width_settings_key(),
            0,
            type=int,
        ) or 0)
        if target_width < 120:
            return False
        self.resizeDocks([dock], [target_width], Qt.Orientation.Horizontal)
        self._preserve_restored_dock_layout_until = max(
            float(getattr(self, '_preserve_restored_dock_layout_until', 0.0) or 0.0),
            time.time() + 2.5,
        )
        return True

    def _schedule_restore_image_list_dock_width(self, delay_ms: int = 0):
        """Reapply the saved left-dock width after startup/folder-load layout churn."""
        def _apply():
            try:
                self._restore_saved_image_list_dock_width()
            except Exception as e:
                print(f"[RESTORE] Failed to restore image-list dock width: {e}")

        QTimer.singleShot(max(0, int(delay_ms)), self, _apply)

    def _schedule_restore_right_dock_width(self, delay_ms: int = 0):
        """Reapply the saved right-dock width after startup/folder-load layout churn."""
        def _apply():
            try:
                self._restore_saved_right_dock_width()
            except Exception as e:
                print(f"[RESTORE] Failed to restore right dock width: {e}")

        QTimer.singleShot(max(0, int(delay_ms)), self, _apply)

    def _save_folder_view_preferences(self, *,
                                      sort_value: str | None = None,
                                      sort_dir_value: str | None = None,
                                      media_value: str | None = None):
        """Persist sort/media choices for the currently loaded folder."""
        if self.directory_path is None:
            return
        prefix = self._folder_view_settings_prefix(self.directory_path)
        if not prefix:
            return
        sort_text = str(sort_value if sort_value is not None else self.image_list.sort_combo_box.currentText())
        sort_dir = str(
            sort_dir_value
            if sort_dir_value is not None
            else self.image_list.current_sort_direction()
        )
        media_text = str(media_value if media_value is not None else self.image_list.media_type_combo_box.currentText())
        random_seed = (
            int(self.image_list.current_random_seed() or 0)
            if sort_text == 'Random'
            else 0
        )
        settings.setValue(f"{prefix}/sort", sort_text)
        settings.setValue(f"{prefix}/sort_dir", sort_dir)
        settings.setValue(f"{prefix}/media_type", media_text)
        settings.setValue(f"{prefix}/random_seed", random_seed)
        settings.setValue(f"{prefix}/path", str(self.directory_path))

    def _save_folder_last_selected_path(self, image_path: Path):
        """Persist last selected image path for current folder."""
        if self.directory_path is None:
            return
        prefix = self._folder_view_settings_prefix(self.directory_path)
        if not prefix:
            return
        settings.setValue(f"{prefix}/last_selected_path", str(image_path))

    def _get_folder_last_selected_path(self, path: Path) -> str | None:
        """Load folder-specific last selected image path if present."""
        prefix = self._folder_view_settings_prefix(path)
        if not prefix:
            return None
        value = str(settings.value(f"{prefix}/last_selected_path", "", type=str) or "").strip()
        return value or None

    def _apply_folder_view_preferences(self, path: Path):
        """Apply folder-specific sort/media values to combo boxes."""
        sort_pref, sort_dir_pref, media_pref, random_seed_pref = self._get_folder_view_preferences(path)
        media_combo = self.image_list.media_type_combo_box

        if sort_pref:
            valid_sorts = {
                self.image_list.sort_combo_box.itemText(i)
                for i in range(self.image_list.sort_combo_box.count())
            }
            if sort_pref in valid_sorts:
                self.image_list.set_sort_state(
                    sort_pref,
                    sort_dir_pref,
                    preserve_selection=False,
                    apply_sort=False,
                    emit_signal=False,
                    random_seed=random_seed_pref if sort_pref == 'Random' else None,
                    remember_random_seed_history=False,
                )

        if media_pref:
            if media_pref in {"All", "Images", "Videos"} and media_combo.currentText() != media_pref:
                prev = media_combo.blockSignals(True)
                try:
                    media_combo.setCurrentText(media_pref)
                finally:
                    media_combo.blockSignals(prev)

    @Slot(str, str)
    def _on_folder_sort_pref_changed(self, sort_text: str, sort_dir: str):
        self._save_folder_view_preferences(sort_value=sort_text, sort_dir_value=sort_dir)

    @Slot(str)
    def _on_folder_media_pref_changed(self, media_text: str):
        self._save_folder_view_preferences(media_value=media_text)

    def get_active_viewer(self) -> ImageViewer:
        """Return the viewer targeted by selection/toolbar actions."""
        viewer = getattr(self, '_active_viewer', None)
        if viewer is None:
            return self.image_viewer
        try:
            _ = viewer.view
        except RuntimeError:
            return self.image_viewer
        return viewer

    def _set_explicit_action_target_viewer(self, viewer: ImageViewer | None):
        """Remember the last viewer explicitly clicked by the user."""
        target = viewer or self.image_viewer
        try:
            _ = target.view
        except RuntimeError:
            target = self.image_viewer
        except Exception:
            target = self.image_viewer
        self._explicit_action_target_viewer = target
        self._rating_controls_source_viewer = (
            target if target is not self.image_viewer else None
        )

    def _get_explicit_action_target_viewer(self) -> ImageViewer:
        """Return the last explicitly clicked viewer, falling back to the active viewer."""
        viewer = getattr(self, '_explicit_action_target_viewer', None)
        if viewer is None:
            return self.get_active_viewer()
        try:
            _ = viewer.view
        except RuntimeError:
            return self.get_active_viewer()
        except Exception:
            return self.get_active_viewer()
        return viewer

    def _is_comparison_viewer(self, viewer: ImageViewer | None) -> bool:
        if viewer is None:
            return False
        checker = getattr(viewer, "is_compare_mode_active", None)
        if callable(checker):
            try:
                if checker():
                    return True
            except Exception:
                pass
        for comp_window in list(getattr(self, "_comparison_windows", [])):
            try:
                viewers = comp_window.viewers() if hasattr(comp_window, "viewers") else []
            except RuntimeError:
                continue
            except Exception:
                continue
            for comp_viewer in viewers:
                if comp_viewer is viewer:
                    return True
        return False

    def get_selection_target_viewer(self) -> ImageViewer:
        """Return viewer that should receive image-list selection loads."""
        # Browser selection is always supposed to drive the anchored main viewer.
        # Spawned floating viewers and compare views are snapshots and should not
        # start following later thumbnail clicks.
        return self.image_viewer

    def _image_to_global_rank(self, image: Image | None) -> int | None:
        if image is None:
            return None
        source_model = getattr(self, "image_list_model", None)
        if source_model is None:
            return None
        try:
            return int(source_model.images.index(image))
        except ValueError:
            pass
        except Exception:
            return None
        target_path = str(getattr(image, "path", "") or "")
        if not target_path:
            return None
        try:
            for idx, candidate in enumerate(getattr(source_model, "images", []) or []):
                if str(getattr(candidate, "path", "") or "") == target_path:
                    return int(idx)
        except Exception:
            return None
        return None

    def _show_reaction_feedback(
        self,
        kind: str,
        *,
        enabled: bool | None = None,
        stars: float | None = None,
        target_global: int | None = None,
    ):
        """Route reaction feedback to the visible host."""
        if bool(getattr(self, '_main_viewer_visible', True)):
            target = getattr(self, '_rating_controls_source_viewer', None)
            if target is None:
                target = self._get_explicit_action_target_viewer()
            if target is not None and hasattr(target, 'show_reaction_feedback'):
                target.show_reaction_feedback(kind, enabled=enabled, stars=stars)
                return
        list_view = getattr(getattr(self, 'image_list', None), 'list_view', None)
        if list_view is not None and hasattr(list_view, 'show_reaction_feedback'):
            try:
                self._unfreeze_for_interaction(hold_ms=1500)
            except Exception:
                pass
            list_view.show_reaction_feedback(
                kind,
                enabled=enabled,
                stars=stars,
                target_global=target_global,
            )

    def _focus_widget_accepts_text(self) -> bool:
        """Return True when the current focus should keep raw key input."""
        if QApplication.activePopupWidget() is not None:
            return True
        focus_widget = QApplication.focusWidget()
        if focus_widget is None:
            return False
        if isinstance(
            focus_widget,
            (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox, QComboBox),
        ):
            return True

        graphics_view = (
            focus_widget
            if isinstance(focus_widget, QGraphicsView)
            else focus_widget.parentWidget()
        )
        while graphics_view is not None and not isinstance(
            graphics_view,
            QGraphicsView,
        ):
            graphics_view = graphics_view.parentWidget()
        if isinstance(graphics_view, QGraphicsView):
            focused_item = graphics_view.scene().focusItem()
            return (
                isinstance(focused_item, QGraphicsTextItem)
                and bool(
                    focused_item.textInteractionFlags()
                    & Qt.TextInteractionFlag.TextEditorInteraction
                )
            )
        return False

    def _handle_global_ideogram_key(self, event, event_type) -> bool:
        """Route Ideogram region edit keys even when the graphics view lacks focus."""
        if event.isAutoRepeat() or self._focus_widget_accepts_text():
            return False

        viewer = self.get_active_viewer()
        if viewer is None:
            viewer = getattr(self, 'image_viewer', None)
        if viewer is None or not bool(getattr(viewer, 'ideogram_editing_enabled', False)):
            return False

        mods = event.modifiers()
        key = event.key()
        no_mods = mods == Qt.KeyboardModifier.NoModifier
        ctrl_only = bool(mods & Qt.KeyboardModifier.ControlModifier) and not bool(
            mods & (
                Qt.KeyboardModifier.AltModifier
                | Qt.KeyboardModifier.ShiftModifier
                | Qt.KeyboardModifier.MetaModifier
            )
        )

        if no_mods and key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            if event_type == event.Type.ShortcutOverride:
                if viewer.has_selected_ideogram_regions():
                    event.accept()
                    return True
                return False
            if viewer.delete_selected_ideogram_regions():
                event.accept()
                return True
            return False

        if not ctrl_only:
            return False

        if key == Qt.Key.Key_C:
            if event_type == event.Type.ShortcutOverride:
                if viewer.has_selected_ideogram_regions():
                    event.accept()
                    return True
                return False
            if viewer.copy_selected_ideogram_regions():
                event.accept()
                return True
            return False

        if key == Qt.Key.Key_D:
            if event_type == event.Type.ShortcutOverride:
                if viewer.has_selected_ideogram_regions():
                    event.accept()
                    return True
                return False
            if viewer.duplicate_selected_ideogram_regions():
                event.accept()
                return True
            return False

        if key == Qt.Key.Key_V:
            clipboard = getattr(
                getattr(self, 'ideogram_caption_editor', None),
                '_region_clipboard',
                None,
            )
            if not clipboard:
                return False
            if event_type == event.Type.ShortcutOverride:
                event.accept()
                return True
            if viewer.paste_ideogram_regions():
                event.accept()
                return True
            return False

        return False

    def _resolve_active_video_viewer(self) -> ImageViewer | None:
        """Return the active viewer when it currently owns a loaded video."""
        viewer = self.get_active_viewer()
        if viewer is None:
            return None
        try:
            if not bool(getattr(viewer, '_is_video_loaded', False)):
                return None
            player = getattr(viewer, 'video_player', None)
            if player is None or getattr(player, 'video_path', None) is None:
                return None
        except RuntimeError:
            return None
        return viewer

    def _main_viewer_has_media(self) -> bool:
        """Return True when the main viewer currently shows any image or video."""
        try:
            index = getattr(self.image_viewer, 'proxy_image_index', None)
            if index is not None and index.isValid():
                return True
        except RuntimeError:
            return False
        except Exception:
            return False
        return False

    def _viewer_is_fullscreen(self, viewer: ImageViewer | None = None) -> bool:
        target = viewer or self.image_viewer
        return target is self.image_viewer and target is getattr(self, '_fullscreen_viewer', None)

    def _sync_viewer_fullscreen_control(self, viewer: ImageViewer | None = None):
        """Compatibility no-op: fullscreen is managed by main-viewer controls now."""
        return

    def _sync_all_viewer_fullscreen_controls(self):
        """Refresh fullscreen button state for every live viewer."""
        for viewer in self._iter_all_viewers():
            self._sync_viewer_fullscreen_control(viewer)
        toolbar_mgr = getattr(self, 'toolbar_manager', None)
        if toolbar_mgr is not None and hasattr(toolbar_mgr, 'set_main_viewer_fullscreen_state'):
            toolbar_mgr.set_main_viewer_fullscreen_state(
                self._viewer_is_fullscreen(self.image_viewer)
            )

    def toggle_viewer_play_pause(self, viewer: ImageViewer | None = None) -> bool:
        """Toggle play/pause for one viewer when a video is loaded."""
        target = viewer or self.get_active_viewer()
        if target is None:
            return False
        try:
            if not bool(getattr(target, '_is_video_loaded', False)):
                return False
            player = getattr(target, 'video_player', None)
            controls = getattr(target, 'video_controls', None)
            if player is None or controls is None:
                return False
            player.toggle_play_pause()
            controls.set_playing(player.is_playing, update_auto_play=True)
            return True
        except RuntimeError:
            return False

    def toggle_active_video_play_pause(self) -> bool:
        """Toggle play/pause for the currently active video viewer."""
        target = self._resolve_active_video_viewer()
        if target is None:
            return False
        return self.toggle_viewer_play_pause(target)

    def _pause_viewer_without_autoplay_change(self, viewer: ImageViewer | None):
        """Pause one viewer without changing the saved auto-play preference."""
        if viewer is None:
            return
        try:
            if not bool(getattr(viewer, '_is_video_loaded', False)):
                return
            player = getattr(viewer, 'video_player', None)
            controls = getattr(viewer, 'video_controls', None)
            if player is None:
                return
            player.pause()
            if controls is not None:
                controls.set_playing(False, update_auto_play=False)
        except RuntimeError:
            return

    def _pause_main_viewer_for_selection_wall(self):
        """Pause the main viewer temporarily when a review wall takes over the screen."""
        self._pause_viewer_without_autoplay_change(self.image_viewer)

    def _sync_viewer_surface_geometry(self, viewer: ImageViewer | None = None):
        """Refresh external video surface geometry after viewer reparent/resize."""
        target = viewer or self.get_active_viewer()
        if target is None:
            return
        try:
            player = getattr(target, 'video_player', None)
            if player is not None:
                player.sync_external_surface_geometry()
        except RuntimeError:
            return

    def _refresh_viewer_after_fullscreen_transition(self, viewer: ImageViewer | None = None):
        """Re-arm paused/playback presentation after a fullscreen reparent."""
        target = viewer or self.get_active_viewer()
        if target is None:
            return
        try:
            player = getattr(target, 'video_player', None)
            controls = getattr(target, 'video_controls', None)
            if player is None:
                QTimer.singleShot(0, lambda: self._sync_viewer_surface_geometry(target))
                QTimer.singleShot(60, lambda: self._sync_viewer_surface_geometry(target))
                return
            is_video = bool(
                getattr(target, '_is_video_loaded', False)
                and getattr(player, 'video_path', None) is not None
            )
            if not is_video:
                QTimer.singleShot(0, lambda: self._sync_viewer_surface_geometry(target))
                QTimer.singleShot(60, lambda: self._sync_viewer_surface_geometry(target))
                return
            was_playing = bool(getattr(player, 'is_playing', False))
            if was_playing:
                player.pause()
                if controls is not None:
                    controls.set_playing(False)
                QTimer.singleShot(0, player.play)
            else:
                player.pause()
                if controls is not None:
                    controls.set_playing(False)
            QTimer.singleShot(0, lambda: self._sync_viewer_surface_geometry(target))
            QTimer.singleShot(60, lambda: self._sync_viewer_surface_geometry(target))
        except RuntimeError:
            return

    def _enter_viewer_fullscreen(self, viewer: ImageViewer) -> bool:
        """Move the main viewer into a dedicated fullscreen host."""
        if viewer is not self.image_viewer:
            return False
        if getattr(self, '_fullscreen_viewer', None) is viewer:
            return True
        if getattr(self, '_fullscreen_viewer', None) is not None:
            self._restore_fullscreen_viewer(close_window=True)

        central = self.centralWidget()
        if central is None:
            return False
        stack_index = central.indexOf(viewer)
        if stack_index >= 0:
            central.removeWidget(viewer)
        restore_state = {
            'mode': 'main',
            'stack_index': stack_index if stack_index >= 0 else 1,
        }
        # In fullscreen the toolbar is behind the app window, so always expose
        # the shared main-viewer controls as an overlay above the media.
        self.image_viewer.set_main_controls_overlay_attached(True)
        central.setCurrentWidget(self._hidden_main_viewer_widget)
        # Keep the central area alive so dock splitter widths do not rebalance
        # while the main viewer is temporarily hosted in the fullscreen window.
        central.setVisible(True)

        from widgets.fullscreen_viewer_window import FullscreenViewerWindow

        fullscreen_window = FullscreenViewerWindow(viewer)
        fullscreen_window.closing.connect(self._on_fullscreen_window_closing)
        self._fullscreen_restore_state = restore_state
        self._fullscreen_viewer = viewer
        self._fullscreen_window = fullscreen_window
        self.set_active_viewer(viewer)
        fullscreen_window.showFullScreen()
        fullscreen_window.raise_()
        fullscreen_window.activateWindow()
        self._sync_all_viewer_fullscreen_controls()
        QTimer.singleShot(0, lambda: self._refresh_viewer_after_fullscreen_transition(viewer))
        return True

    def _restore_fullscreen_viewer(self, viewer: ImageViewer | None = None, *, close_window: bool) -> bool:
        """Restore a fullscreen-hosted viewer back to its original container."""
        target = viewer or getattr(self, '_fullscreen_viewer', None)
        active_viewer = getattr(self, '_fullscreen_viewer', None)
        if target is None or active_viewer is not target:
            return False

        fullscreen_window = getattr(self, '_fullscreen_window', None)
        restore_state = getattr(self, '_fullscreen_restore_state', None) or {}
        self._fullscreen_window = None
        self._fullscreen_viewer = None
        self._fullscreen_restore_state = None

        if fullscreen_window is not None:
            try:
                layout = fullscreen_window.layout()
                if layout is not None:
                    layout.removeWidget(target)
            except RuntimeError:
                pass

        mode = restore_state.get('mode')
        if mode != 'main':
            return False
        central = self.centralWidget()
        if central is not None and central.indexOf(target) < 0:
            central.insertWidget(int(restore_state.get('stack_index', 1)), target)
        self._set_central_content_page()
        self._sync_main_viewer_overlay_hosts()

        if close_window and fullscreen_window is not None:
            try:
                fullscreen_window.close()
            except RuntimeError:
                pass

        self.set_active_viewer(target)
        self._sync_all_viewer_fullscreen_controls()
        QTimer.singleShot(0, lambda: self._refresh_viewer_after_fullscreen_transition(target))
        return True

    def _on_fullscreen_window_closing(self, viewer: ImageViewer):
        """Restore the viewer when the dedicated fullscreen host is closed."""
        self._restore_fullscreen_viewer(viewer, close_window=False)

    def toggle_viewer_fullscreen(self, viewer: ImageViewer | None = None) -> bool:
        """Toggle dedicated fullscreen for the main viewer only."""
        target = self.image_viewer
        if viewer is not None and viewer is not target:
            return False
        if not self._main_viewer_has_media():
            return False
        if self._viewer_is_fullscreen(target):
            return self._restore_fullscreen_viewer(target, close_window=True)
        return self._enter_viewer_fullscreen(target)

    def exit_active_viewer_fullscreen(self) -> bool:
        """Exit fullscreen when the main viewer is currently fullscreen."""
        target = self.image_viewer
        if not self._viewer_is_fullscreen(target):
            return False
        return self._restore_fullscreen_viewer(target, close_window=True)

    def _handle_global_video_key(self, event, event_type) -> bool:
        """Handle app-wide video shortcuts against the active viewer."""
        try:
            if event.isAutoRepeat():
                return False
            modifiers = event.modifiers()
            key = event.key()
        except Exception:
            return False

        if self._handle_global_media_navigation_key(key, modifiers, event_type, event):
            return True

        if self._focus_widget_accepts_text():
            return False

        if key == Qt.Key.Key_Space and modifiers == Qt.KeyboardModifier.NoModifier:
            if self._resolve_active_video_viewer() is None:
                return False
            if event_type == QEvent.Type.ShortcutOverride:
                event.accept()
                return True
            if event_type == QEvent.Type.KeyPress:
                if self.toggle_active_video_play_pause():
                    event.accept()
                    return True
            return False

        if key == Qt.Key.Key_F and modifiers == Qt.KeyboardModifier.NoModifier:
            if not self._main_viewer_has_media():
                return False
            if event_type == QEvent.Type.ShortcutOverride:
                event.accept()
                return True
            if event_type == QEvent.Type.KeyPress:
                if self.toggle_viewer_fullscreen():
                    event.accept()
                    return True
            return False

        if key == Qt.Key.Key_Escape and modifiers == Qt.KeyboardModifier.NoModifier:
            if not self._viewer_is_fullscreen(self.image_viewer):
                return False
            if event_type == QEvent.Type.ShortcutOverride:
                event.accept()
                return True
            if event_type == QEvent.Type.KeyPress:
                if self.exit_active_viewer_fullscreen():
                    event.accept()
                    return True
            return False

        if (
            self._viewer_is_fullscreen(self.image_viewer)
            and self._main_viewer_has_media()
            and modifiers == Qt.KeyboardModifier.NoModifier
            and key in (
                Qt.Key.Key_Left,
                Qt.Key.Key_Up,
                Qt.Key.Key_Right,
                Qt.Key.Key_Down,
            )
        ):
            if event_type == QEvent.Type.ShortcutOverride:
                event.accept()
                return True
            if event_type == QEvent.Type.KeyPress:
                if key in (Qt.Key.Key_Left, Qt.Key.Key_Up):
                    self.go_to_previous_image()
                else:
                    self.go_to_next_image()
                event.accept()
                return True
            return False

        return False

    def set_active_viewer(self, viewer: ImageViewer | None):
        """Set active viewer target used for image-list selection loading."""
        target = viewer or self.image_viewer
        try:
            _ = target.view
        except RuntimeError:
            target = self.image_viewer
        except Exception:
            target = self.image_viewer
        self._promote_floating_window_for_viewer(target)
        if getattr(self, '_active_viewer', None) is target:
            self._sync_rating_controls_from_viewer(target)
            if self._exclusive_video_controls_visibility:
                self._sync_active_viewer_controls_visibility(target)
            return
        self._active_viewer = target

        self._sync_rating_controls_from_viewer(target)

        live_windows = []
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                window.set_active(window.viewer is target)
                live_windows.append(window)
            except RuntimeError:
                pass
        self._floating_viewers = live_windows

        if self._exclusive_video_controls_visibility:
            self._sync_active_viewer_controls_visibility(target)
        self.refresh_video_controls_performance_profile()
        self._sync_viewer_fullscreen_control(target)

    def _promote_floating_window_for_viewer(self, viewer: ImageViewer | None):
        """Track floating-window activation order so later entries are topmost."""
        target_viewer = viewer
        promoted_window = None
        live_windows = []
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                if window.viewer is target_viewer:
                    promoted_window = window
                    continue
                live_windows.append(window)
            except RuntimeError:
                continue
        if promoted_window is not None:
            live_windows.append(promoted_window)
        self._floating_viewers = live_windows

    def _sync_active_viewer_controls_visibility(self, active_viewer: ImageViewer | None):
        """Show controls for one active viewer and hide controls for all others."""
        if active_viewer is None:
            return
        global_pos = QCursor.pos()
        for viewer in self._iter_all_viewers():
            try:
                if not getattr(viewer, '_is_video_loaded', False):
                    continue
                if viewer is active_viewer:
                    if getattr(viewer, 'video_controls_never_show', False):
                        viewer._controls_hide_timer.stop()
                        viewer.video_controls.setVisible(False)
                        viewer._controls_visible = False
                        if hasattr(viewer, '_controls_hover_inside'):
                            viewer._controls_hover_inside = False
                        continue
                    if viewer.video_controls_auto_hide:
                        pointer_in_zone = False
                        try:
                            pointer_in_zone = bool(viewer.is_pointer_in_controls_zone(global_pos))
                        except Exception:
                            pointer_in_zone = False
                        if pointer_in_zone:
                            viewer._show_controls_temporarily()
                        else:
                            viewer._controls_hide_timer.stop()
                            viewer.video_controls.setVisible(False)
                            viewer._controls_visible = False
                            if hasattr(viewer, '_controls_hover_inside'):
                                viewer._controls_hover_inside = False
                    else:
                        viewer._show_controls_permanent()
                else:
                    viewer._controls_hide_timer.stop()
                    viewer.video_controls.setVisible(False)
                    viewer._controls_visible = False
                    if hasattr(viewer, '_controls_hover_inside'):
                        viewer._controls_hover_inside = False
            except RuntimeError:
                continue
            except Exception:
                continue

    def _current_viewer_image(self, viewer: ImageViewer | None = None):
        target = viewer or self.get_active_viewer()
        if target is None or getattr(target, '_viewer_model_resetting', False):
            return None
        # Prefer the stable Python object captured when the media was loaded.
        # Dereferencing QPersistentModelIndex.data() during a modal focus event
        # can enter Qt with an index whose model is being reset and crash before
        # Python can catch an exception.
        current_media = getattr(target, 'current_media', None)
        if current_media is not None:
            return current_media
        # An empty cache means no safely loaded media is available. Do not fall
        # back to the persistent index here: this method is called from native
        # focus events precisely while that index may be transitioning.
        return None

    def _current_list_image(self):
        """Return the image for the list view's current index, if any."""
        selection_model = getattr(self, "image_list_selection_model", None)
        if selection_model is None:
            return None
        try:
            current_index = selection_model.currentIndex()
        except Exception:
            return None
        if not current_index.isValid():
            return None
        try:
            return current_index.data(Qt.ItemDataRole.UserRole)
        except Exception:
            return None

    def _selected_list_images(self) -> list[Image]:
        list_view = getattr(getattr(self, 'image_list', None), 'list_view', None)
        if list_view is None or not hasattr(list_view, 'get_selected_images'):
            return []
        try:
            selected_images = list_view.get_selected_images()
        except Exception:
            return []

        unique_images: list[Image] = []
        seen_ids: set[int] = set()
        for image in selected_images:
            if image is None:
                continue
            image_id = id(image)
            if image_id in seen_ids:
                continue
            seen_ids.add(image_id)
            unique_images.append(image)
        return unique_images

    def _resolve_list_view_for_proxy_model(self, proxy_model):
        """Return the browser list view that owns one proxy model, if any."""
        if proxy_model is None:
            return None
        try:
            if proxy_model is getattr(self, 'proxy_image_list_model', None):
                return getattr(getattr(self, 'image_list', None), 'list_view', None)
        except Exception:
            pass
        secondary = getattr(self, '_secondary_browser', None)
        try:
            if secondary is not None and proxy_model is getattr(secondary, 'proxy_image_list_model', None):
                return getattr(getattr(secondary, 'dock', None), 'list_view', None)
        except Exception:
            pass
        return None

    def _iter_image_list_docks(self):
        """Yield primary and secondary image-list docks that can own deletion marks."""
        primary = getattr(self, 'image_list', None)
        if primary is not None:
            yield primary
        secondary = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
        if secondary is not None:
            yield secondary

    def _get_marked_for_deletion_total(self) -> int:
        """Return the combined deletion-mark count across visible browser docks."""
        total = 0
        for dock in self._iter_image_list_docks():
            counter = getattr(dock, 'get_marked_for_deletion_count', None)
            if not callable(counter):
                continue
            try:
                total += int(counter() or 0)
            except Exception:
                continue
        return total

    def _resolve_delete_marked_target_dock(self):
        """Return the browser dock that should own delete/unmark marked actions."""
        primary = getattr(self, 'image_list', None)
        secondary = getattr(getattr(self, '_secondary_browser', None), 'dock', None)

        primary_count = 0
        secondary_count = 0
        try:
            if primary is not None:
                primary_count = int(primary.get_marked_for_deletion_count() or 0)
        except Exception:
            primary_count = 0
        try:
            if secondary is not None:
                secondary_count = int(secondary.get_marked_for_deletion_count() or 0)
        except Exception:
            secondary_count = 0

        manager = getattr(self, '_context_switch_manager', None)
        active_context = getattr(manager, 'active_context', 'primary') if manager is not None else 'primary'

        if active_context == 'secondary' and secondary is not None and secondary_count > 0:
            return secondary
        if primary is not None and primary_count > 0:
            return primary
        if secondary is not None and secondary_count > 0:
            return secondary
        return primary

    def unmark_all_marked_images_globally(self):
        """Clear deletion marks across both browser docks."""
        changed = False
        for dock in self._iter_image_list_docks():
            counter = getattr(dock, 'get_marked_for_deletion_count', None)
            clearer = getattr(dock, 'unmark_all_images', None)
            if not callable(counter) or not callable(clearer):
                continue
            try:
                if int(counter() or 0) <= 0:
                    continue
            except Exception:
                continue
            clearer()
            changed = True
        if changed and hasattr(self, 'signal_manager'):
            try:
                self.signal_manager._update_delete_button_visibility()
            except Exception:
                pass

    def delete_marked_images_globally(self, target_docks=None):
        """Delete marked images across one or both browser docks with one confirmation."""
        docks = []
        candidates = target_docks if target_docks is not None else list(self._iter_image_list_docks())
        for dock in candidates:
            if dock is None or dock in docks:
                continue
            docks.append(dock)

        dock_infos = []
        total_marked = 0
        for dock in docks:
            collector = getattr(dock, 'collect_marked_for_deletion', None)
            compute_focus = getattr(dock, 'compute_post_delete_focus_index', None)
            if not callable(collector):
                continue
            try:
                marked_images, marked_indices = collector()
            except Exception:
                continue
            if not marked_images:
                continue
            total_marked += len(marked_images)
            focus_index = compute_focus(marked_indices) if callable(compute_focus) else None
            dock_infos.append({
                'dock': dock,
                'images': list(marked_images),
                'focus_index': focus_index,
            })

        if total_marked <= 0:
            return

        title = f'Delete {pluralize("Image", total_marked)}'
        question = (
            f'Delete {total_marked} marked {pluralize("image", total_marked)} and '
            f'{"its" if total_marked == 1 else "their"} {pluralize("caption", total_marked)}?'
        )
        reply = get_confirmation_dialog_reply(title, question)
        if reply != QMessageBox.StandardButton.Yes:
            return

        unique_images_by_path = {}
        for info in dock_infos:
            for image in info['images']:
                try:
                    unique_images_by_path.setdefault(Path(image.path), image)
                except Exception:
                    continue

        if not unique_images_by_path:
            return

        target_video_paths = {
            os.path.normcase(os.path.abspath(os.fspath(path)))
            for path, image in unique_images_by_path.items()
            if bool(getattr(image, 'is_video', False))
            or path.suffix.lower() in {'.mp4', '.avi', '.mov', '.mkv', '.webm'}
        }
        video_was_cleaned = False
        cleaned_player_ids = set()
        for viewer in self._iter_all_viewers():
            try:
                video_player = getattr(viewer, 'video_player', None)
                video_path = getattr(video_player, 'video_path', None)
                normalized_video_path = (
                    os.path.normcase(os.path.abspath(os.fspath(video_path)))
                    if video_path else None
                )
            except (OSError, TypeError, ValueError, RuntimeError):
                continue
            if (
                video_player is None
                or normalized_video_path not in target_video_paths
                or id(video_player) in cleaned_player_ids
            ):
                continue
            try:
                video_player.cleanup()
                cleaned_player_ids.add(id(video_player))
                video_was_cleaned = True
            except Exception:
                pass

        for info in dock_infos:
            for image in info['images']:
                try:
                    if bool(getattr(image, 'is_video', False)) and getattr(image, 'thumbnail', None):
                        image.thumbnail = None
                except Exception:
                    continue

        if video_was_cleaned:
            QThread.msleep(100)
            QApplication.processEvents()

        deleted_paths = []
        import gc
        # Native video backends may release their Windows file handle shortly
        # after cleanup returns. Allow a bounded grace period before offering
        # permanent deletion; both trash and unlink fail while that handle lives.
        max_retries = 12 if video_was_cleaned else 3
        for path in list(unique_images_by_path.keys()):
            success = False
            for attempt in range(max_retries):
                if attempt > 0:
                    QThread.msleep(150)
                    QApplication.processEvents()
                    gc.collect()

                image_file = QFile(str(path))
                if image_file.moveToTrash():
                    success = True
                    break
                if attempt == max_retries - 1:
                    diagnostic_print(
                        f"[DELETE] Trash failed for {path}: {image_file.errorString()}",
                        detail="essential",
                    )
                    reply = QMessageBox.question(
                        self,
                        'Trash Failed',
                        f'Could not move {path.name} to trash.\nDelete permanently?',
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No,
                    )
                    if reply == QMessageBox.Yes and image_file.remove():
                        success = True

            if not success:
                QMessageBox.critical(self, 'Error', f'Failed to delete {path}.')
                continue

            caption_file_path = path.with_suffix('.txt')
            if caption_file_path.exists():
                caption_file = QFile(caption_file_path)
                if not caption_file.moveToTrash():
                    caption_file.remove()
            deleted_paths.append(path)

        if not deleted_paths:
            return

        deleted_path_set = set(deleted_paths)
        for info in dock_infos:
            dock = info['dock']
            source_model = None
            try:
                source_model = dock.proxy_image_list_model.sourceModel()
            except Exception:
                source_model = None
            dock_deleted_paths = []
            for image in info['images']:
                try:
                    image_path = Path(image.path)
                except Exception:
                    continue
                if image_path in deleted_path_set:
                    dock_deleted_paths.append(image_path)
            if not dock_deleted_paths:
                continue

            removed_count = 0
            try:
                if source_model is None:
                    raise RuntimeError('missing source model')
                removed_count = int(source_model.remove_generated_media_batch(dock_deleted_paths) or 0)
            except Exception as e:
                print(f"[DELETE] Warning: failed to clean model/DB index: {e}")
                try:
                    dock.directory_reload_requested.emit()
                except Exception:
                    pass
                continue

            if removed_count <= 0:
                try:
                    dock.directory_reload_requested.emit()
                except Exception:
                    pass
                continue

            for image in info['images']:
                try:
                    if Path(image.path) in deleted_path_set:
                        image.marked_for_deletion = False
                except Exception:
                    continue
            try:
                dock.deletion_marking_changed.emit()
            except Exception:
                pass
            try:
                dock.list_view.viewport().update()
            except Exception:
                pass
            focus_proxy_row = getattr(dock, 'focus_proxy_row', None)
            if callable(focus_proxy_row):
                try:
                    focus_proxy_row(info.get('focus_index'))
                except Exception:
                    pass

        if hasattr(self, 'signal_manager'):
            try:
                self.signal_manager._update_delete_button_visibility()
            except Exception:
                pass

    def _target_context_from_viewer(self, viewer: ImageViewer | None):
        """Resolve image/model/view context for one viewer."""
        target_viewer = viewer or self._get_explicit_action_target_viewer()
        image = self._current_viewer_image(target_viewer)
        proxy_model = getattr(target_viewer, 'proxy_image_list_model', None)
        source_model = None
        if proxy_model is not None and hasattr(proxy_model, 'sourceModel'):
            try:
                source_model = proxy_model.sourceModel()
            except Exception:
                source_model = None
        list_view = self._resolve_list_view_for_proxy_model(proxy_model)
        return {
            'images': [image] if image is not None else [],
            'source_model': source_model,
            'proxy_model': proxy_model,
            'list_view': list_view,
            'viewer': target_viewer,
        }

    def _should_prefer_active_viewer_target(self) -> bool:
        """Return True when rating/reaction/review actions should target the active viewer image."""
        active_viewer = self._get_explicit_action_target_viewer()
        if active_viewer is not None and active_viewer is not self.image_viewer:
            return True
        manager = getattr(self, '_context_switch_manager', None)
        if manager is not None and getattr(manager, 'active_context', 'primary') == 'secondary':
            return True
        return False

    def _rating_reaction_target_context(self) -> dict:
        """Resolve target context for rating/love/bomb actions."""
        source_viewer = getattr(self, '_rating_controls_source_viewer', None)
        if source_viewer is not None:
            try:
                _ = source_viewer.view
                if source_viewer is not self.image_viewer:
                    return self._target_context_from_viewer(source_viewer)
            except RuntimeError:
                self._rating_controls_source_viewer = None
            except Exception:
                self._rating_controls_source_viewer = None

        if self._should_prefer_active_viewer_target():
            return self._target_context_from_viewer(self._get_explicit_action_target_viewer())

        selected_images = self._selected_list_images()
        if selected_images:
            return {
                'images': selected_images,
                'source_model': self.image_list_model,
                'proxy_model': self.proxy_image_list_model,
                'list_view': getattr(getattr(self, 'image_list', None), 'list_view', None),
                'viewer': self.get_active_viewer(),
            }

        image = self._current_list_image() or self._current_viewer_image()
        return {
            'images': [image] if image is not None else [],
            'source_model': self.image_list_model,
            'proxy_model': self.proxy_image_list_model,
            'list_view': getattr(getattr(self, 'image_list', None), 'list_view', None),
            'viewer': self.get_active_viewer(),
        }

    def _rating_reaction_target_images(self) -> list[Image]:
        return list(self._rating_reaction_target_context().get('images') or [])

    def _review_target_images(self) -> list[Image]:
        # Toggle decisions and persistence must resolve the same owner, even
        # when hover changed the active viewer since the last explicit click.
        return list(self._review_target_context().get('images') or [])

    def _review_target_context(self) -> dict:
        """Resolve target context for review badge actions."""
        active_viewer = self._get_explicit_action_target_viewer()
        if bool(getattr(active_viewer, '_selection_masonry_wall_viewer', False)):
            return self._target_context_from_viewer(active_viewer)
        return self._rating_reaction_target_context()

    @staticmethod
    def _ensure_materialized_target_selection(
        target_context: dict,
        action_name: str,
    ) -> bool:
        list_view = target_context.get('list_view')
        guard = getattr(list_view, 'ensure_materialized_selection', None)
        return not callable(guard) or bool(guard(action_name))

    def _apply_virtual_review_selection(
        self,
        target_context: dict,
        *,
        action_name: str,
        transform,
    ) -> bool:
        """Apply a review mutation to a complete paginated selection."""
        list_view = target_context.get('list_view')
        if list_view is None or not bool(list_view.has_virtual_dataset_selection()):
            return False
        source_model = target_context.get('source_model')
        if source_model is None:
            return True
        batch = list_view.get_selected_image_batch()
        if not hasattr(batch, 'iter_images'):
            return True
        total = len(batch)
        progress = QProgressDialog(
            action_name + '…',
            'Cancel',
            0,
            max(1, total),
            self,
        )
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(400)
        source_model.begin_streaming_paginated_review_history(
            action_name,
            should_ask_for_confirmation=total > 1,
        )
        changed = 0
        updated_at = time.time()
        for position, image in enumerate(batch.iter_images(), start=1):
            current_rank, current_flags = normalize_review_state(
                getattr(image, 'review_rank', 0),
                getattr(image, 'review_flags', 0),
            )
            next_rank, next_flags = transform(current_rank, current_flags)
            next_rank, next_flags = normalize_review_state(next_rank, next_flags)
            rank_clear_requested = (
                action_name == 'Change review rank'
                and current_rank > 0
                and next_rank == 0
                and not (next_flags & int(ReviewFlag.REJECT))
            )
            removed_badge_ids = _removed_review_badge_ids(
                current_rank, current_flags, next_rank, next_flags
            )
            current_stickers = tuple(getattr(image, 'review_stickers', ()) or ())
            next_stickers = tuple(
                sticker for sticker in current_stickers
                if sticker.badge_id not in removed_badge_ids
            )
            if rank_clear_requested:
                next_rank, next_flags = normalize_review_state(
                    _last_review_sticker_rank(next_stickers), next_flags
                )
            current_owned_flags = int(getattr(image, 'sticker_owned_flags', 0) or 0)
            next_owned_flags = current_owned_flags & int(next_flags)
            stickers_changed = (
                next_stickers != current_stickers
                or next_owned_flags != current_owned_flags
            )
            if (current_rank, current_flags) != (next_rank, next_flags) or stickers_changed:
                source_model.record_streaming_paginated_review_history(image)
                if stickers_changed:
                    image.review_stickers = next_stickers
                    image.sticker_owned_flags = next_owned_flags
                    image.stickers_dirty = True
                image.review_rank = int(next_rank)
                image.review_flags = int(next_flags)
                image.review_updated_at = updated_at
                source_model.persist_review_state(image)
                changed += 1
            if position % 50 == 0 or position == total:
                progress.setValue(position)
                QApplication.processEvents()
                if progress.wasCanceled():
                    break
        source_model.commit_streaming_paginated_review_history()
        progress.close()
        if changed:
            if not source_model.request_review_time_refresh():
                source_model._reload_loaded_pages_after_paginated_tag_change()
            self._refresh_review_sticker_overlays(source_model=source_model)
            proxy_model = target_context.get('proxy_model')
            active_filter = getattr(proxy_model, 'filter', None)
            if self._filter_uses_review(active_filter):
                proxy_model.set_filter(active_filter)
            self._force_immediate_review_badge_repaint()
        return True

    def _apply_virtual_metadata_selection(
        self,
        target_context: dict,
        *,
        action_name: str,
        updates_for_image,
    ) -> bool:
        """Apply rating/reaction updates to a complete paginated selection."""
        list_view = target_context.get('list_view')
        if list_view is None or not bool(list_view.has_virtual_dataset_selection()):
            return False
        source_model = target_context.get('source_model')
        if source_model is None:
            return True
        batch = list_view.get_selected_image_batch()
        if not hasattr(batch, 'iter_images'):
            return True
        total = len(batch)
        progress = QProgressDialog(
            action_name + '…', 'Cancel', 0, max(1, total), self
        )
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(400)
        source_model.begin_streaming_paginated_review_history(
            action_name,
            should_ask_for_confirmation=total > 1,
        )
        changed = 0
        sticker_changed_paths = []
        for position, image in enumerate(batch.iter_images(), start=1):
            updates = dict(updates_for_image(image) or {})
            if updates:
                source_model.record_streaming_paginated_review_history(image)
                for name, value in updates.items():
                    setattr(image, name, value)
                source_model.write_meta_to_disk(image)
                if 'love' in updates or 'bomb' in updates:
                    source_model.save_reactions_to_db(image)
                if 'review_stickers' in updates:
                    sticker_changed_paths.append(str(getattr(image, 'path', '') or ''))
                changed += 1
            if position % 50 == 0 or position == total:
                progress.setValue(position)
                QApplication.processEvents()
                if progress.wasCanceled():
                    break
        source_model.commit_streaming_paginated_review_history()
        progress.close()
        if changed:
            if not source_model.request_review_time_refresh():
                source_model._reload_loaded_pages_after_paginated_tag_change()
            if sticker_changed_paths:
                self._refresh_review_sticker_overlays(
                    media_paths=sticker_changed_paths,
                    source_model=source_model,
                )
            proxy_model = target_context.get('proxy_model')
            active_filter = getattr(proxy_model, 'filter', None)
            if (
                self._filter_uses_star_rating(active_filter)
                or self._filter_uses_reactions(active_filter)
            ):
                proxy_model.set_filter(active_filter)
            self._refresh_reaction_sort_if_active(
                source_model=source_model,
                sync_rating=True,
                sync_reactions=True,
            )
            self._force_immediate_review_badge_repaint()
            self._sync_rating_controls_from_context()
        return True

    def _apply_review_rank_from_viewer(self, viewer: ImageViewer | None, rank: int):
        if viewer is None:
            return
        self._activate_floating_action_target(viewer)
        self._toggle_current_review_rank(rank)

    def _apply_review_flag_from_viewer(self, viewer: ImageViewer | None, flag_name: str):
        if viewer is None:
            return
        self._activate_floating_action_target(viewer)
        self._toggle_current_review_flag(flag_name)

    def _set_rating_controls_value(self, rating: float, *, mixed: bool = False):
        self.rating = float(rating or 0.0)
        stars = self.rating * 5.0
        if self.rating_widget is not None:
            self.rating_widget.set_mixed_state(bool(mixed))
            self.rating_widget.set_rating(stars)
        menu_manager = getattr(self, 'menu_manager', None)
        menu_rating_widget = getattr(menu_manager, 'rating_widget', None)
        if menu_rating_widget is not None:
            menu_rating_widget.set_mixed_state(bool(mixed))
            menu_rating_widget.set_rating(stars)
        overlay = getattr(self, '_reaction_controls_overlay', None)
        overlay_rating_widget = getattr(overlay, 'rating_widget', None)
        if overlay_rating_widget is not None:
            overlay_rating_widget.set_mixed_state(bool(mixed))
            overlay_rating_widget.set_rating(stars)

    def _set_reaction_controls_value(
        self,
        love: bool,
        bomb: bool,
        *,
        love_mixed: bool = False,
        bomb_mixed: bool = False,
    ):
        def _update_button(button, checked: bool, mixed: bool):
            if button is None:
                return
            blocker = button.blockSignals(True)
            button.setChecked(bool(checked) if not mixed else False)
            button.blockSignals(blocker)
            button.set_mixed_state(bool(mixed))

        _update_button(self.love_button, bool(love), bool(love_mixed))
        _update_button(self.bomb_button, bool(bomb), bool(bomb_mixed))
        menu_manager = getattr(self, 'menu_manager', None)
        _update_button(getattr(menu_manager, 'love_button', None), bool(love), bool(love_mixed))
        _update_button(getattr(menu_manager, 'bomb_button', None), bool(bomb), bool(bomb_mixed))

        overlay = getattr(self, '_reaction_controls_overlay', None)
        _update_button(getattr(overlay, 'love_button', None), bool(love), bool(love_mixed))
        _update_button(getattr(overlay, 'bomb_button', None), bool(bomb), bool(bomb_mixed))

    def _set_review_controls_value(self, review_rank: int, review_flags: int, *, mixed: bool = False):
        widget = getattr(self, 'review_controls_widget', None)
        if widget is not None:
            widget.set_state(int(review_rank or 0), int(review_flags or 0), mixed=bool(mixed))

    def _commit_review_sticker(
        self,
        model,
        image,
        stickers,
        owned_flags,
        rank,
        flags,
        action,
        love=None,
        bomb=None,
    ):
        self._commit_review_state_changes(
            [(image, rank, flags)], action_name=action, source_model=model,
            proxy_model=self.image_viewer.proxy_image_list_model,
            sticker_change=(stickers, owned_flags),
            reaction_change=(love, bomb),
        )

    def _commit_review_state_changes(
        self,
        changed_states: list[tuple[Image, int, int]],
        *,
        action_name: str,
        source_model=None,
        proxy_model=None,
        list_view=None,
        sticker_change=None,
        reaction_change=None,
    ) -> bool:
        if not changed_states:
            return False

        owner_model = source_model or self.image_list_model
        owner_proxy_model = proxy_model or self.proxy_image_list_model
        owner_list_view = list_view or self._resolve_list_view_for_proxy_model(owner_proxy_model)
        if owner_model is None:
            return False

        # Sticker changes repaint badges and update scene overlays directly.
        # An unspecified role means every field changed and reloads the media.
        data_change_roles = (Qt.ItemDataRole.DecorationRole,) if sticker_change is not None else None
        active_filter = getattr(owner_proxy_model, 'filter', None)
        sticker_filter_membership = {}
        if (sticker_change is not None and active_filter
                and (self._filter_uses_review(active_filter)
                     or self._filter_uses_reactions(active_filter))):
            for image, next_rank, next_flags in changed_states:
                review_changed = (image.review_rank, image.review_flags) != (next_rank, next_flags)
                reaction_changed = reaction_change is not None and any(
                    value is not None and bool(getattr(image, name)) != bool(value)
                    for name, value in zip(('love', 'bomb'), reaction_change)
                )
                if review_changed or reaction_changed:
                    sticker_filter_membership[id(image)] = owner_proxy_model.is_image_in_filtered_images(image)

        changed_images = [image for image, _, _ in changed_states]
        if len(changed_images) == 1:
            owner_model.add_image_to_undo_stack(
                changed_images[0],
                action_name=action_name,
                should_ask_for_confirmation=False,
                data_change_roles=data_change_roles,
            )
        else:
            owner_model.add_images_to_undo_stack(
                changed_images,
                action_name=action_name,
                should_ask_for_confirmation=False,
                data_change_roles=data_change_roles,
            )

        review_updated_at = time.time()
        review_time_changed = False
        reaction_changed_images = []
        for image, next_rank, next_flags in changed_states:
            current_rank, current_flags = normalize_review_state(
                getattr(image, 'review_rank', 0),
                getattr(image, 'review_flags', 0),
            )
            rank_clear_requested = (
                action_name == 'Change review rank'
                and current_rank > 0
                and int(next_rank) == 0
                and not (int(next_flags) & int(ReviewFlag.REJECT))
            )
            removed_badge_ids = _removed_review_badge_ids(
                current_rank, current_flags, next_rank, next_flags
            )
            if sticker_change is not None:
                image.review_stickers, image.sticker_owned_flags = sticker_change
                image.stickers_dirty = True
            else:
                remaining_stickers = tuple(
                    sticker for sticker in image.review_stickers
                    if sticker.badge_id not in removed_badge_ids
                )
                if rank_clear_requested:
                    next_rank, next_flags = normalize_review_state(
                        _last_review_sticker_rank(remaining_stickers), next_flags
                    )
                remaining_owned_flags = image.sticker_owned_flags & int(next_flags)
                if (
                    remaining_stickers != image.review_stickers
                    or remaining_owned_flags != image.sticker_owned_flags
                ):
                    image.review_stickers = remaining_stickers
                    image.sticker_owned_flags = remaining_owned_flags
                    image.stickers_dirty = True
            image.review_rank = int(next_rank)
            image.review_flags = int(next_flags)
            if sticker_change is None or (current_rank, current_flags) != (int(next_rank), int(next_flags)):
                image.review_updated_at = review_updated_at
                review_time_changed = True
            reaction_changed = False
            if reaction_change is not None:
                next_love, next_bomb = reaction_change
                if next_love is not None and bool(image.love) != bool(next_love):
                    image.love = bool(next_love)
                    reaction_changed = True
                if next_bomb is not None and bool(image.bomb) != bool(next_bomb):
                    image.bomb = bool(next_bomb)
                    reaction_changed = True
                if reaction_changed:
                    image.reaction_updated_at = review_updated_at
                    reaction_changed_images.append(image)
            # SQL-backed review filters must see the new state before they
            # rebuild. The deferred full persistence below also writes the
            # sidecar, but would otherwise leave this refresh one event behind.
            if sticker_change is not None:
                # One sidecar write, without the generic metadata notification
                # that reloads viewers and rebuilds every active SQL filter.
                owner_model.write_meta_to_disk(image, notify=False)
            elif image.stickers_dirty:
                owner_model.persist_review_state(image)
            else:
                try:
                    owner_model.save_review_state_to_db(image)
                except Exception:
                    pass
                QTimer.singleShot(
                    0,
                    lambda img=image, model=owner_model: model.persist_review_state(img),
                )
            if reaction_changed:
                try:
                    owner_model.save_reactions_to_db(image)
                except Exception:
                    pass

        self._emit_image_rows_changed(
            changed_images,
            source_model=owner_model,
            proxy_model=owner_proxy_model,
            list_view=owner_list_view,
            roles=data_change_roles,
        )
        if reaction_changed_images:
            self._refresh_reaction_sort_if_active(
                reaction_changed_images,
                source_model=owner_model,
                sync_reactions=True,
            )
            self._sync_rating_controls_from_context()
        self._refresh_review_ui_for_images(changed_images, source_model=owner_model)
        refresh_filter = sticker_change is None or any(
            was_visible != owner_proxy_model.is_image_in_filtered_images(image)
            for image in changed_images
            if (was_visible := sticker_filter_membership.get(id(image))) is not None
        )
        if refresh_filter and self._filter_uses_review(active_filter):
            if owner_proxy_model is self.proxy_image_list_model:
                self._arm_masonry_refresh_anchor()
            self._cover_list_during_filtered_relayout(owner_list_view)
            owner_proxy_model.set_filter(active_filter)
        elif (refresh_filter and reaction_changed_images
              and self._filter_uses_reactions(active_filter)):
            if owner_proxy_model is self.proxy_image_list_model:
                self._arm_masonry_refresh_anchor()
            owner_proxy_model.set_filter(active_filter)
        if sticker_change is not None and refresh_filter:
            # Reusing the same SQL predicate is a no-op in set_filter().
            # Requery only when this edit actually changes its result set.
            owner_model._notify_image_metadata_changed(changed_images[0], refresh_view=False)
        if review_time_changed or reaction_changed_images:
            owner_model.request_review_time_refresh()
        return True

    def _cover_list_during_filtered_relayout(self, list_view, timeout_ms: int = 500):
        """Preserve the last painted frame until filtered masonry is ready."""
        if list_view is None:
            return
        try:
            viewport = list_view.viewport()
            snapshot = viewport.grab()
            if snapshot.isNull():
                return
            previous = getattr(list_view, '_filter_transition_cover', None)
            if previous is not None:
                previous.hide()
                previous.deleteLater()
            cover = QLabel(viewport)
            cover.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            cover.setPixmap(snapshot)
            cover.setGeometry(viewport.rect())
            cover.show()
            cover.raise_()
            list_view._filter_transition_cover = cover

            finished = [False]

            def finish_cover():
                if finished[0]:
                    return
                finished[0] = True
                try:
                    list_view.layout_ready.disconnect(finish_cover)
                except Exception:
                    pass
                if getattr(list_view, '_filter_transition_cover', None) is cover:
                    list_view._filter_transition_cover = None
                cover.hide()
                cover.deleteLater()
                viewport.update()

            list_view.layout_ready.connect(finish_cover)
            QTimer.singleShot(max(100, int(timeout_ms)), finish_cover)
        except (RuntimeError, AttributeError):
            return

    def clear_review_marks_for_scope(self, scope: str, interactive: bool = False):
        if not interactive:
            return

        normalized_scope = str(scope or '').strip().lower()
        if normalized_scope == 'folder':
            action_name = 'Clear folder review marks'
            directory_path = getattr(self.image_list_model, '_directory_path', None)
            if directory_path is None:
                return
            reply = get_confirmation_dialog_reply(
                title='Clear Folder Badges',
                question=(
                    'Clear all review badges from the current folder?\n\n'
                    'This will remove review badges from every image and video in this folder.'
                ),
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

            review_updated_at = time.time()

            loaded_by_rel_path: dict[str, Image] = {}
            loaded_images = []
            try:
                loaded_images.extend(
                    image for image in self.image_list_model.iter_all_images()
                    if image is not None
                )
            except Exception:
                pass
            if bool(getattr(self.image_list_model, '_paginated_mode', False)):
                for page_images in getattr(self.image_list_model, '_pages', {}).values():
                    for image in page_images or []:
                        if image is not None:
                            loaded_images.append(image)

            seen_loaded_ids = set()
            for image in loaded_images:
                try:
                    key = id(image)
                    if key in seen_loaded_ids:
                        continue
                    seen_loaded_ids.add(key)
                except Exception:
                    pass
                if image is None or not getattr(image, 'path', None):
                    continue
                try:
                    rel_path = str(image.path.relative_to(directory_path))
                except Exception:
                    rel_path = image.path.name
                loaded_by_rel_path[rel_path] = image

            model = self.image_list_model
            db = getattr(model, '_db', None)
            close_db = db is None
            if db is None:
                db = ImageIndexDB(directory_path)
            try:
                rel_paths = list(db.get_all_paths() or [])
            except Exception:
                rel_paths = []
            finally:
                if close_db:
                    try:
                        db.close()
                    except Exception:
                        pass
            rel_paths = list(dict.fromkeys((*rel_paths, *loaded_by_rel_path.keys())))
            snapshot = model._capture_paginated_review_snapshot(rel_paths)
            for rel_path, image in loaded_by_rel_path.items():
                state = snapshot.setdefault(rel_path, {})
                state.update({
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
            before_snapshot = {}
            cleared_snapshot = {}
            for rel_path, state in snapshot.items():
                current_rank, current_flags = normalize_review_state(
                    state.get('review_rank', 0),
                    state.get('review_flags', 0),
                )
                removed_badge_ids = _removed_review_badge_ids(
                    current_rank, current_flags, 0, 0
                )
                sticker_rows = state.get('review_stickers')
                sticker_rows = sticker_rows if isinstance(sticker_rows, list) else []
                remaining_stickers = [
                    sticker for sticker in sticker_rows
                    if not isinstance(sticker, dict)
                    or sticker.get('badge_id') not in removed_badge_ids
                ]
                owned_flags = int(state.get('sticker_owned_flags', 0) or 0)
                if not (
                    current_rank or current_flags
                    or remaining_stickers != sticker_rows
                    or owned_flags
                ):
                    continue
                before_snapshot[rel_path] = state
                cleared_state = dict(state)
                cleared_state.update({
                    'review_rank': 0,
                    'review_flags': 0,
                    'review_updated_at': float(review_updated_at),
                    'review_stickers': remaining_stickers,
                    'sticker_owned_flags': 0,
                })
                cleared_snapshot[rel_path] = cleared_state
            snapshot = before_snapshot
            if snapshot:
                model.add_paginated_review_snapshot_to_undo_stack(
                    action_name,
                    snapshot,
                    should_ask_for_confirmation=False,
                )
                model._restore_paginated_review_snapshot(cleared_snapshot)
            self._refresh_review_badge_config()
            self._force_immediate_review_badge_repaint()
            return
        else:
            target_context = self._review_target_context()
            if self._apply_virtual_review_selection(
                target_context,
                action_name='Clear review marks',
                transform=lambda _rank, _flags: (0, 0),
            ):
                return
            if not self._ensure_materialized_target_selection(
                target_context,
                'Clear Review Marks',
            ):
                return
            targets = list(target_context.get('images') or [])
            action_name = 'Clear review marks'

        changed_states: list[tuple[Image, int, int]] = []
        for image in targets:
            current_rank, current_flags = normalize_review_state(
                getattr(image, 'review_rank', 0),
                getattr(image, 'review_flags', 0),
            )
            if current_rank or current_flags:
                changed_states.append((image, 0, 0))

        self._commit_review_state_changes(
            changed_states,
            action_name=action_name,
            source_model=(target_context.get('source_model') if normalized_scope != 'folder' else None),
            proxy_model=(target_context.get('proxy_model') if normalized_scope != 'folder' else None),
            list_view=(target_context.get('list_view') if normalized_scope != 'folder' else None),
        )

    def _force_immediate_review_badge_repaint(self):
        """Queue badge repaints without invalidating masonry or flashing the viewport."""
        source_models = [getattr(self, 'image_list_model', None)]
        secondary = getattr(self, '_secondary_browser', None)
        secondary_model = getattr(secondary, 'image_list_model', None)
        if secondary_model is not None and secondary_model not in source_models:
            source_models.append(secondary_model)

        for source_model in source_models:
            if source_model is not None and hasattr(source_model, 'thumbnail_updates_ready'):
                try:
                    source_model.thumbnail_updates_ready.emit()
                except Exception:
                    pass
        list_views = [getattr(getattr(self, 'image_list', None), 'list_view', None)]
        secondary_list_view = getattr(getattr(secondary, 'dock', None), 'list_view', None)
        if secondary_list_view is not None and secondary_list_view not in list_views:
            list_views.append(secondary_list_view)

        for list_view in list_views:
            if list_view is None:
                continue
            try:
                list_view.viewport().update()
            except Exception:
                pass

    def _emit_image_rows_changed(
        self, images: list[Image], *, source_model=None, proxy_model=None,
        list_view=None, roles=None,
    ):
        source_model = source_model or self.image_list_model
        if source_model is None:
            return

        changed_rows: list[int] = []
        for image in images:
            if image is None:
                continue
            try:
                changed_rows.append(source_model.images.index(image))
            except ValueError:
                continue
            except Exception:
                continue

        if not changed_rows:
            return

        changed_rows = sorted(set(changed_rows))
        source_model.dataChanged.emit(
            source_model.index(changed_rows[0]),
            source_model.index(changed_rows[-1]),
            list(roles) if roles is not None else [],
        )
        proxy_model = proxy_model or getattr(self, 'proxy_image_list_model', None)
        updated_proxy_rects = []
        if proxy_model is not None and hasattr(proxy_model, 'mapFromSource'):
            for row in changed_rows:
                try:
                    source_index = source_model.index(int(row), 0)
                    proxy_index = proxy_model.mapFromSource(source_index)
                    if proxy_index.isValid():
                        proxy_model.dataChanged.emit(proxy_index, proxy_index, list(roles) if roles is not None else [])
                        updated_proxy_rects.append(proxy_index)
                except Exception:
                    continue
        try:
            list_view = list_view or self._resolve_list_view_for_proxy_model(proxy_model)
            if list_view is None:
                return
            delegate = getattr(list_view, 'delegate', None)
            if delegate is not None and hasattr(delegate, 'clear_labels'):
                try:
                    delegate.clear_labels()
                except Exception:
                    pass
            viewport = list_view.viewport()
            for proxy_index in updated_proxy_rects:
                rect = list_view.visualRect(proxy_index)
                if rect.isValid():
                    viewport.update(rect)
        except Exception:
            pass

    @staticmethod
    def _review_media_path_key(path) -> str:
        try:
            return str(Path(path).resolve()).casefold()
        except (OSError, TypeError, ValueError):
            return str(path or '').casefold()

    @staticmethod
    def _loaded_review_image_for_path(source_model, fallback_image):
        if source_model is None or fallback_image is None:
            return fallback_image
        try:
            row = source_model.get_loaded_row_for_path(fallback_image.path)
            index = source_model.index(row, 0) if row >= 0 else QModelIndex()
            image = index.data(Qt.ItemDataRole.UserRole) if index.isValid() else None
            if image is not None and image.path == fallback_image.path:
                return image
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
        return fallback_image

    def _refresh_review_sticker_overlays(
        self,
        images: list[Image] | None = None,
        *,
        media_paths=None,
        source_model=None,
    ):
        changed_by_path = None
        if images is not None:
            changed_by_path = {
                self._review_media_path_key(image.path): image
                for image in images
                if image is not None and getattr(image, 'path', None) is not None
            }
        path_keys = (
            {self._review_media_path_key(path) for path in (media_paths or ()) if path}
            if media_paths is not None
            else None
        )
        viewers = [getattr(self, 'image_viewer', None)]
        viewers.extend(
            getattr(window, 'viewer', None)
            for window in list(getattr(self, '_floating_viewers', []))
        )
        for viewer in viewers:
            try:
                controls = getattr(viewer, 'sticker_controls', None)
                image = getattr(viewer, 'current_media', None)
                if controls is None or image is None:
                    continue
                proxy_model = getattr(viewer, 'proxy_image_list_model', None)
                viewer_source_model = (
                    proxy_model.sourceModel()
                    if proxy_model is not None and hasattr(proxy_model, 'sourceModel')
                    else None
                )
                if source_model is not None and viewer_source_model is not source_model:
                    continue
                path_key = self._review_media_path_key(getattr(image, 'path', None))
                if changed_by_path is not None:
                    image = changed_by_path.get(path_key)
                    if image is None:
                        continue
                elif path_keys is not None:
                    if path_key not in path_keys:
                        continue
                    image = self._loaded_review_image_for_path(source_model, image)
                elif source_model is not None:
                    image = self._loaded_review_image_for_path(source_model, image)
                controls.refresh(image)
            except (RuntimeError, AttributeError, TypeError, ValueError):
                continue

    def _refresh_review_ui_for_images(
        self,
        images: list[Image],
        *,
        source_model=None,
    ):
        changed_paths = {
            str(getattr(image, 'path', '') or '')
            for image in images
            if image is not None
        }
        if not changed_paths:
            return
        self._refresh_review_sticker_overlays(
            images,
            source_model=source_model,
        )
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                viewer = getattr(window, 'viewer', None)
                image = self._current_viewer_image(viewer)
                if image is None:
                    continue
                if str(getattr(image, 'path', '') or '') not in changed_paths:
                    continue
                refresh_overlay = getattr(window, 'refresh_review_slots_overlay', None)
                if callable(refresh_overlay):
                    refresh_overlay()
            except RuntimeError:
                continue
            except Exception:
                continue
        self._sync_review_controls_from_context()

    def _refresh_review_badge_config(self):
        self._refresh_review_sticker_overlays()
        widget = getattr(self, 'review_controls_widget', None)
        if widget is not None and hasattr(widget, 'refresh_badge_specs'):
            try:
                widget.refresh_badge_specs()
            except Exception:
                pass

        list_view = getattr(getattr(self, 'image_list', None), 'list_view', None)
        if list_view is not None:
            try:
                delegate = getattr(list_view, 'delegate', None)
                if delegate is not None and hasattr(delegate, 'refresh_thumbnail_badge_settings'):
                    delegate.refresh_thumbnail_badge_settings()
                if delegate is not None and hasattr(delegate, 'clear_labels'):
                    delegate.clear_labels()
            except Exception:
                pass
            try:
                list_view._last_masonry_window_signature = None
            except Exception:
                pass
            try:
                list_view.viewport().update()
            except Exception:
                pass

        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                refresh_overlay = getattr(window, 'refresh_review_slots_overlay', None)
                if callable(refresh_overlay):
                    refresh_overlay()
            except RuntimeError:
                continue
            except Exception:
                continue

        source_model = getattr(self, 'image_list_model', None)
        if source_model is not None and hasattr(source_model, 'thumbnail_updates_ready'):
            try:
                source_model.thumbnail_updates_ready.emit()
            except Exception:
                pass

        self._sync_review_controls_from_context()

    def _sync_rating_controls_from_context(self, *_args):
        if self._should_prefer_active_viewer_target():
            viewer = self._get_explicit_action_target_viewer()
            self._sync_rating_controls_from_viewer(viewer)
            return
        self._rating_controls_source_viewer = None
        selected_images = self._selected_list_images()
        current_list_image = self._current_list_image()
        if len(selected_images) > 1:
            rating_values = {
                round(float(getattr(image, 'rating', 0.0) or 0.0), 6)
                for image in selected_images
            }
            love_values = {bool(getattr(image, 'love', False)) for image in selected_images}
            bomb_values = {bool(getattr(image, 'bomb', False)) for image in selected_images}
            rating_mixed = len(rating_values) > 1
            love_mixed = len(love_values) > 1
            bomb_mixed = len(bomb_values) > 1
            rating_value = next(iter(rating_values)) if not rating_mixed and rating_values else 0.0
            love_value = next(iter(love_values)) if not love_mixed and love_values else False
            bomb_value = next(iter(bomb_values)) if not bomb_mixed and bomb_values else False
            self._set_rating_controls_value(float(rating_value or 0.0), mixed=rating_mixed)
            self._set_reaction_controls_value(
                bool(love_value),
                bool(bomb_value),
                love_mixed=love_mixed,
                bomb_mixed=bomb_mixed,
            )
            self._sync_review_controls_from_context()
            return

        image = None
        if selected_images:
            image = selected_images[0]
            if (
                current_list_image is not None
                and image is not None
                and str(getattr(current_list_image, 'path', '') or '') != str(getattr(image, 'path', '') or '')
            ):
                image = current_list_image
        else:
            image = current_list_image or self._current_viewer_image()
        if image is None:
            self._set_rating_controls_value(0.0, mixed=False)
            self._set_reaction_controls_value(False, False)
            self._set_review_controls_value(0, 0, mixed=False)
            return
        self._set_rating_controls_value(float(getattr(image, 'rating', 0.0) or 0.0), mixed=False)
        self._set_reaction_controls_value(
            bool(getattr(image, 'love', False)),
            bool(getattr(image, 'bomb', False)),
        )
        self._sync_review_controls_from_context()

    def _sync_rating_controls_from_viewer(self, viewer: ImageViewer | None = None):
        target_viewer = viewer or self.get_active_viewer()
        try:
            explicit_viewer = self._get_explicit_action_target_viewer()
        except Exception:
            explicit_viewer = target_viewer
        if target_viewer is not self.image_viewer or explicit_viewer is self.image_viewer:
            self._rating_controls_source_viewer = target_viewer
        image = self._current_viewer_image(target_viewer)
        if image is None:
            self._set_rating_controls_value(0.0, mixed=False)
            self._set_reaction_controls_value(False, False)
            self._set_review_controls_value(0, 0, mixed=False)
            return
        self._set_rating_controls_value(
            float(getattr(image, 'rating', 0.0) or 0.0),
            mixed=False,
        )
        self._set_reaction_controls_value(
            bool(getattr(image, 'love', False)),
            bool(getattr(image, 'bomb', False)),
        )
        self._set_review_controls_value(
            int(getattr(image, 'review_rank', 0) or 0),
            int(getattr(image, 'review_flags', 0) or 0),
            mixed=False,
        )

    def _sync_review_controls_from_context(self, *_args):
        widget = getattr(self, 'review_controls_widget', None)
        if widget is None:
            return

        targets = self._review_target_images()
        if not targets:
            self._set_review_controls_value(0, 0, mixed=False)
            return

        if len(targets) > 1:
            rank_values = {int(getattr(image, 'review_rank', 0) or 0) for image in targets}
            flag_values = {int(getattr(image, 'review_flags', 0) or 0) for image in targets}
            mixed = len(rank_values) > 1 or len(flag_values) > 1
            rank_value = next(iter(rank_values)) if len(rank_values) == 1 else 0
            flag_value = next(iter(flag_values)) if len(flag_values) == 1 else 0
            self._set_review_controls_value(rank_value, flag_value, mixed=mixed)
            return

        image = targets[0]
        self._set_review_controls_value(
            int(getattr(image, 'review_rank', 0) or 0),
            int(getattr(image, 'review_flags', 0) or 0),
            mixed=False,
        )

    def _activate_floating_action_target(self, viewer: ImageViewer):
        """Make a floating viewer both the displayed state source and action target."""
        self._set_explicit_action_target_viewer(viewer)
        self.set_active_viewer(viewer)

    def _connect_floating_viewer(self, viewer: ImageViewer):
        """Bind floating viewer signals to existing main-window slots."""
        viewer.activated.connect(
            lambda current_viewer=viewer: self._activate_floating_action_target(current_viewer)
        )
        viewer.interaction_clicked.connect(
            lambda current_viewer=viewer: self._activate_floating_action_target(current_viewer)
        )
        viewer.rating_changed.connect(lambda *_args, current_viewer=viewer: self._sync_rating_controls_from_viewer(current_viewer))
        viewer.reaction_flags_changed.connect(lambda *_args, current_viewer=viewer: self._sync_rating_controls_from_viewer(current_viewer))
        viewer.crop_changed.connect(self.image_list.list_view.show_crop_size)
        viewer.directory_reload_requested.connect(self.reload_directory)
        viewer.video_components_ready.connect(self._connect_viewer_video_controls)
        self._connect_viewer_video_controls(viewer)

    def _connect_viewer_video_controls(self, viewer: ImageViewer):
        """Connect one viewer's controls to its own video player."""
        if bool(getattr(viewer, '_video_components_connected', False)):
            return
        video_player = getattr(viewer, 'video_player', None)
        video_controls = getattr(viewer, 'video_controls', None)
        if video_player is None or video_controls is None:
            return
        viewer._video_components_connected = True

        video_player.playback_started.connect(self._freeze_list_view)
        video_player.playback_paused.connect(self._unfreeze_list_view)

        def on_play_pause_requested():
            toggled = self.toggle_viewer_play_pause(viewer)
            if not toggled:
                return

        video_controls.play_pause_requested.connect(on_play_pause_requested)

        def on_stop_requested():
            video_player.stop()
            if (
                self._sync_scope == 'selection_wall'
                and bool(getattr(viewer, '_selection_masonry_wall_viewer', False))
            ):
                self._remove_viewer_from_selection_wall_sync(viewer)

        video_controls.stop_requested.connect(on_stop_requested)
        video_controls.frame_changed.connect(video_player.seek_to_frame)
        video_controls.timeline_slider.scrub_started.connect(video_player.begin_timeline_scrub)
        video_controls.timeline_slider.sliderReleased.connect(video_player.end_timeline_scrub)
        video_controls.marker_preview_requested.connect(video_player.seek_to_frame)
        video_controls.skip_back_btn.clicked.connect(
            lambda checked=False, current_viewer=viewer: current_viewer.handle_video_controls_skip_button_step('backward')
        )
        video_controls.skip_forward_btn.clicked.connect(
            lambda checked=False, current_viewer=viewer: current_viewer.handle_video_controls_skip_button_step('forward')
        )
        video_player.frame_changed.connect(
            lambda frame, time_ms: self._queue_video_controls_update(viewer, frame, time_ms)
        )
        video_player.playback_started.connect(
            lambda: video_controls.set_playing(True)
        )
        video_player.playback_started.connect(
            lambda current_viewer=viewer: (
                self._refresh_selection_wall_speed_overlay()
                if bool(getattr(current_viewer, '_selection_masonry_wall_viewer', False))
                else None
            )
        )
        video_player.playback_paused.connect(
            lambda: video_controls.set_playing(False)
        )
        video_player.playback_paused.connect(
            lambda current_viewer=viewer: (
                self._refresh_selection_wall_speed_overlay()
                if bool(getattr(current_viewer, '_selection_masonry_wall_viewer', False))
                else None
            )
        )
        video_player.playback_finished.connect(
            lambda: video_controls.set_playing(False)
        )
        video_player.playback_finished.connect(
            lambda current_viewer=viewer: (
                self._refresh_selection_wall_speed_overlay()
                if bool(getattr(current_viewer, '_selection_masonry_wall_viewer', False))
                else None
            )
        )
        video_controls.loop_toggled.connect(
            lambda enabled: self._apply_loop_state_to_viewer_player(viewer)
        )
        video_controls.loop_start_set.connect(
            lambda: self._apply_loop_state_to_viewer_player(viewer)
        )
        video_controls.loop_end_set.connect(
            lambda: self._apply_loop_state_to_viewer_player(viewer)
        )
        video_controls.loop_reset.connect(
            lambda: self._apply_loop_state_to_viewer_player(viewer)
        )
        video_controls.loop_history_changed.connect(
            self.menu_manager.update_undo_and_redo_actions
        )
        video_controls.speed_changed.connect(video_player.set_playback_speed)
        video_controls.mute_toggled.connect(video_player.set_muted)
        video_controls.volume_changed.connect(video_player.set_volume)
        video_controls.screenshot_requested.connect(
            lambda: self.video_editing_controller.capture_current_video_frame(viewer=viewer)
        )
        if hasattr(video_controls, 'set_exact_frame_resolver'):
            video_controls.set_exact_frame_resolver(video_player.resolve_exact_frame_for_marker)
        video_controls.fixed_marker_size = self.toolbar_manager.fixed_marker_size_spinbox.value()

    def _queue_video_controls_update(self, viewer: ImageViewer, frame: int, time_ms: float):
        """Queue latest frame update for centralized controls scheduler."""
        now = time.monotonic()
        try:
            if bool(getattr(viewer.video_player, 'is_playing', False)):
                self._hud_playback_last_frame_global_ts = now
                last_ts = self._hud_playback_last_frame_ts.get(viewer)
                if last_ts is not None:
                    dt_ms = (now - last_ts) * 1000.0
                    if 1.0 <= dt_ms <= 3000.0:
                        if self._hud_playback_ema_ms is None:
                            self._hud_playback_ema_ms = dt_ms
                        else:
                            self._hud_playback_ema_ms = (0.22 * dt_ms) + (0.78 * self._hud_playback_ema_ms)
                self._hud_playback_last_frame_ts[viewer] = now
            else:
                self._hud_playback_last_frame_ts.pop(viewer, None)
        except Exception:
            pass

        # While user scrubs timeline, bypass scheduler throttles for that viewer
        # so seek preview stays responsive. Multi-view throttles remain intact for
        # all other viewers.
        try:
            controls = viewer.video_controls
            scrub_fn = getattr(controls, 'is_timeline_scrubbing', None)
            is_scrubbing = bool(scrub_fn()) if callable(scrub_fn) else bool(scrub_fn)
            if is_scrubbing:
                controls.update_position(int(frame), float(time_ms))
                self._hud_dispatch_total += 1
                self._video_controls_last_dispatch_at[viewer] = now
                self._video_controls_pending_updates.pop(viewer, None)
                return
        except RuntimeError:
            self._video_controls_pending_updates.pop(viewer, None)
            return
        except Exception:
            pass

        if viewer in self._video_controls_pending_updates:
            self._hud_overwrite_total += 1
        self._video_controls_pending_updates[viewer] = (int(frame), float(time_ms))
        if not self._video_controls_scheduler_timer.isActive():
            self._video_controls_scheduler_timer.start()

    def _controls_dispatch_min_gap(self, *, is_active_owner: bool, is_playing: bool) -> float:
        """Return minimum dispatch interval per viewer/profile."""
        if not is_playing:
            return 0.0
        profile = getattr(self, '_video_controls_perf_profile', 'single')
        if profile == 'dual':
            return 0.018 if is_active_owner else 0.065
        if profile == 'multi':
            return 0.026 if is_active_owner else 0.11
        if profile == 'heavy':
            return 0.040 if is_active_owner else 0.16
        return 0.0 if is_active_owner else 0.045

    def _flush_video_controls_updates(self):
        """Dispatch queued controls updates with active-viewer prioritization."""
        if not self._video_controls_pending_updates:
            self._video_controls_scheduler_timer.stop()
            return

        now = time.monotonic()
        active_viewer = self.get_active_viewer()
        to_remove = []
        for viewer, payload in list(self._video_controls_pending_updates.items()):
            try:
                controls = viewer.video_controls
                player = viewer.video_player
            except RuntimeError:
                to_remove.append(viewer)
                continue

            frame, time_ms = payload
            is_active_owner = viewer is active_viewer
            is_playing = bool(getattr(player, 'is_playing', False))
            try:
                scrub_fn = getattr(controls, 'is_timeline_scrubbing', None)
                is_scrubbing = bool(scrub_fn()) if callable(scrub_fn) else bool(scrub_fn)
            except Exception:
                is_scrubbing = False
            min_gap = self._controls_dispatch_min_gap(
                is_active_owner=is_active_owner,
                is_playing=is_playing,
            )
            if is_scrubbing:
                min_gap = 0.0
            last_dispatch = float(self._video_controls_last_dispatch_at.get(viewer, 0.0))
            if (now - last_dispatch) < min_gap:
                continue

            # When a viewer isn't active and its controls are hidden, keep queued
            # latest position but skip dispatch to avoid needless UI churn.
            if (not is_active_owner) and (not controls.isVisible()):
                continue

            controls.update_position(frame, time_ms)
            self._hud_dispatch_total += 1
            self._video_controls_last_dispatch_at[viewer] = now
            to_remove.append(viewer)

        for viewer in to_remove:
            self._video_controls_pending_updates.pop(viewer, None)

        if not self._video_controls_pending_updates:
            self._video_controls_scheduler_timer.stop()

    def _active_viewer_label(self) -> str:
        active = self.get_active_viewer()
        if active is self.image_viewer:
            return "main"
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                if window.viewer is active:
                    slot = getattr(window, 'slot_id', '?')
                    return f"spawn:{slot}"
            except RuntimeError:
                continue
        return "unknown"

    def _update_perf_hud(self):
        if not self._perf_hud_enabled:
            return
        now = time.monotonic()
        ui_ms = (now - self._perf_hud_last_tick) * 1000.0
        self._perf_hud_last_tick = now

        dispatch_delta = self._hud_dispatch_total - self._perf_hud_last_dispatch_total
        overwrite_delta = self._hud_overwrite_total - self._perf_hud_last_overwrite_total
        self._perf_hud_last_dispatch_total = self._hud_dispatch_total
        self._perf_hud_last_overwrite_total = self._hud_overwrite_total
        hz = max(0.01, self._perf_hud_timer.interval() / 1000.0)

        loaded = 0
        playing = 0
        for viewer in self._iter_all_viewers():
            try:
                if bool(getattr(viewer, '_is_video_loaded', False)):
                    loaded += 1
                if bool(getattr(viewer.video_player, 'is_playing', False)):
                    playing += 1
            except RuntimeError:
                continue
            except Exception:
                continue

        if loaded <= 0:
            self._hud_playback_last_frame_global_ts = None
            self._hud_playback_ema_ms = None

        pb_ema = self._hud_playback_ema_ms
        gap_ms = None
        if self._hud_playback_last_frame_global_ts is not None:
            gap_ms = max(0.0, (now - self._hud_playback_last_frame_global_ts) * 1000.0)

        # Playback graph behavior (stutter-focused):
        # - While playing, show cadence EMA and surface large frame gaps as spikes.
        # - While paused/stopped, do not add new playback samples.
        playback_ms = None
        if playing > 0:
            if gap_ms is not None and gap_ms > 260.0:
                playback_ms = min(3000.0, gap_ms)
            elif isinstance(pb_ema, (int, float)):
                playback_ms = max(0.0, float(pb_ema))
            elif gap_ms is not None:
                playback_ms = min(3000.0, gap_ms)
        else:
            self._hud_playback_last_frame_global_ts = None

        pb_text = f"{playback_ms:5.1f}ms" if isinstance(playback_ms, (int, float)) else " n/a "
        lines = [
            f"UI {ui_ms:5.1f}ms  PB(playback) {pb_text}  profile={self._video_controls_perf_profile}",
            f"videos={loaded}  playing={playing}  active={self._active_viewer_label()}",
            f"pending={len(self._video_controls_pending_updates)}  scheduler={self._video_controls_scheduler_timer.interval()}ms",
            f"dispatch={dispatch_delta / hz:5.1f}/s   dropped={overwrite_delta / hz:5.1f}/s",
            "Ctrl+Shift+J / Ctrl+Alt+J HUD  |  Ctrl+J jump first untagged",
        ]
        self._perf_hud.set_metrics(ui_ms=ui_ms, playback_ms=playback_ms, lines=lines)

    def _on_perf_hud_mode_changed(self, mode: str):
        # Reserved for future persistence; no-op for now.
        _ = mode

    def _on_perf_hud_geometry_changed(self, rect):
        if rect is None:
            return
        self._perf_hud_user_placed = True
        self._perf_hud_saved_geometry = rect

    def _reposition_perf_hud(self):
        if not self._perf_hud:
            return
        if self._perf_hud_user_placed and self._perf_hud_saved_geometry is not None:
            self._perf_hud.raise_()
            return
        margin = 14
        top_left = self.mapToGlobal(self.rect().topLeft())
        x = top_left.x() + self.width() - self._perf_hud.width() - margin
        y = top_left.y() + margin + 40
        self._perf_hud.move(max(top_left.x() + margin, x), y)
        self._perf_hud.raise_()

    def _toggle_perf_hud(self):
        self.set_perf_hud_visible(not self._perf_hud_enabled)

    def _sync_perf_hud_menu_action(self):
        action = getattr(getattr(self, 'menu_manager', None), 'toggle_perf_hud_action', None)
        if action is None:
            return
        was_blocked = action.blockSignals(True)
        action.setChecked(bool(self._perf_hud_enabled))
        action.blockSignals(was_blocked)

    def set_perf_hud_visible(self, visible: bool):
        visible = bool(visible)
        if visible == self._perf_hud_enabled:
            self._sync_perf_hud_menu_action()
            return
        self._perf_hud_enabled = visible
        if self._perf_hud_enabled:
            self._perf_hud_last_tick = time.monotonic()
            self._perf_hud_last_dispatch_total = self._hud_dispatch_total
            self._perf_hud_last_overwrite_total = self._hud_overwrite_total
            if self._perf_hud_saved_geometry is not None:
                self._perf_hud.setGeometry(self._perf_hud_saved_geometry)
                self._perf_hud_user_placed = True
            else:
                self._reposition_perf_hud()
            self._perf_hud.show()
            self._perf_hud.raise_()
            self._perf_hud_timer.start()
        else:
            self._perf_hud_timer.stop()
            self._perf_hud.hide()
        self._sync_perf_hud_menu_action()

    def _skip_viewer_video(self, viewer: ImageViewer, backward: bool):
        """Skip one second on a specific viewer's video."""
        player = viewer.video_player
        fps = player.get_fps()
        if fps <= 0:
            return

        frame_offset = int(fps)
        current_frame = player.get_current_frame_number()
        total_frames = max(1, int(player.get_total_frames()))

        if backward:
            new_frame = max(0, current_frame - frame_offset)
        else:
            new_frame = min(total_frames - 1, current_frame + frame_offset)
        player.seek_to_frame(new_frame)

    def _capture_viewer_video_state(self, viewer: ImageViewer) -> dict | None:
        """Capture speed/loop state from an already-loaded video viewer."""
        try:
            if not getattr(viewer, '_is_video_loaded', False):
                return None
            video_path = getattr(viewer.video_player, 'video_path', None)
            if video_path is None:
                return None
            loop_state = viewer.video_controls.get_loop_state()
            return {
                'video_path': Path(video_path),
                'speed': viewer.video_controls.get_speed_value(),
                'loop_start': loop_state.get('start_frame'),
                'loop_end': loop_state.get('end_frame'),
                'loop_enabled': bool(loop_state.get('enabled', False)),
            }
        except Exception:
            return None

    def _apply_inherited_video_state(self, viewer: ImageViewer, source_state: dict | None):
        """Apply source viewer speed/loop state to a spawned viewer when paths match."""
        if not source_state:
            return
        try:
            if not getattr(viewer, '_is_video_loaded', False):
                return
            target_path = getattr(viewer.video_player, 'video_path', None)
            if target_path is None:
                return
            if Path(target_path) != source_state.get('video_path'):
                return
            viewer.video_controls.set_speed_value(source_state.get('speed', 1.0), emit_signal=True)

            # Keep persisted floating-scope loop markers when present.
            if viewer.video_controls.get_loop_range() is None:
                viewer.video_controls.apply_loop_state(
                    source_state.get('loop_start'),
                    source_state.get('loop_end'),
                    source_state.get('loop_enabled', False),
                    save=False,
                    emit_signals=True,
                )
        except Exception as e:
            print(f"[VIEWER] Inheritance warning: {e}")

    def _iter_selection_wall_windows(self):
        """Yield live floating windows that belong to the selection masonry wall."""
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                if bool(getattr(window, '_selection_masonry_wall_window', False)):
                    yield window
            except RuntimeError:
                continue

    def _window_is_selection_masonry_wall_member(self, window: QWidget | None) -> bool:
        """True when the given window belongs to the current masonry wall group."""
        if window is None:
            return False
        try:
            return bool(getattr(window, '_selection_masonry_wall_window', False))
        except RuntimeError:
            return False
        except Exception:
            return False

    def selection_masonry_wall_controls_active_for_window(self, window: QWidget | None) -> bool:
        """Return the current live controls state for one masonry-wall window."""
        return (
            self._window_is_selection_masonry_wall_member(window)
            and bool(getattr(self, '_selection_wall_controls_active', False))
        )

    def set_selection_masonry_wall_controls_enabled_for_window(
        self,
        window: QWidget | None,
        enabled: bool,
    ):
        """Toggle live controls for the current masonry wall from a wall window menu."""
        if not self._window_is_selection_masonry_wall_member(window):
            return
        self._set_selection_masonry_wall_controls_enabled(bool(enabled))

    def _set_selection_masonry_wall_controls_enabled(self, enabled: bool):
        """Enable or disable the live controls for the current masonry wall."""
        self._selection_wall_controls_active = bool(enabled)

        for window in self._iter_selection_wall_windows():
            try:
                if hasattr(window, 'set_review_slots_enabled'):
                    window.set_review_slots_enabled(bool(enabled))
            except RuntimeError:
                continue
            except Exception:
                continue

        self._selection_wall_sync_token = int(getattr(self, '_selection_wall_sync_token', 0) or 0) + 1

        if not enabled:
            if getattr(self, '_sync_scope', '') == 'selection_wall':
                self._stop_active_sync_coordinator()
            self._refresh_selection_wall_speed_overlay()
            return

        loaded_video_viewers = []
        for viewer in self._selection_wall_video_viewers():
            try:
                if getattr(viewer, '_is_video_loaded', False) and getattr(viewer.video_player, 'video_path', None):
                    self._apply_selection_wall_shared_speed_to_viewer(viewer)
                    loaded_video_viewers.append(viewer)
            except RuntimeError:
                continue
            except Exception:
                continue

        if len(loaded_video_viewers) >= 2:
            self._start_video_sync_for_viewers(loaded_video_viewers, scope='selection_wall')
        elif len(loaded_video_viewers) == 1:
            try:
                loaded_video_viewers[0].video_player.play()
            except Exception:
                pass

        self._refresh_selection_wall_speed_overlay()

    def _clear_selection_masonry_wall_state(self, *, stop_sync: bool = True):
        """Remove masonry-wall flags and overlays from all current floating windows."""
        self._wall_layout.cancel()
        if stop_sync and getattr(self, '_sync_scope', '') == 'selection_wall':
            self._stop_active_sync_coordinator()

        self._selection_wall_controls_active = False
        self._selection_wall_sync_token = int(getattr(self, '_selection_wall_sync_token', 0) or 0) + 1

        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                window._selection_masonry_wall_window = False
                window._selection_masonry_wall_has_video = False
                viewer = getattr(window, 'viewer', None)
                if viewer is not None:
                    viewer._selection_masonry_wall_viewer = False
                    viewer._selection_masonry_wall_has_video = False
                if hasattr(window, 'set_review_slots_enabled'):
                    window.set_review_slots_enabled(False)
            except RuntimeError:
                continue
            except Exception:
                continue

        for window in list(getattr(self, '_comparison_windows', [])):
            try:
                window._selection_masonry_wall_window = False
                window._selection_masonry_wall_has_video = False
            except RuntimeError:
                continue
            except Exception:
                continue

        self._refresh_selection_wall_speed_overlay()

    def _mark_floating_window_as_selection_masonry_wall(
        self,
        window: FloatingViewerWindow | None,
        *,
        has_video: bool | None = None,
        enable_review_slots: bool = True,
    ):
        """Mark one floating viewer window as part of the active masonry wall."""
        if window is None:
            return
        try:
            viewer = getattr(window, 'viewer', None)
            if viewer is None:
                return
            if has_video is None:
                image = self._current_viewer_image(viewer)
                has_video = bool(
                    getattr(image, 'is_video', False)
                    or bool(getattr(viewer, '_is_video_loaded', False))
                )
            window._selection_masonry_wall_window = True
            window._selection_masonry_wall_has_video = bool(has_video)
            viewer._selection_masonry_wall_viewer = True
            viewer._selection_masonry_wall_has_video = bool(has_video)
            if hasattr(window, 'set_review_slots_enabled'):
                window.set_review_slots_enabled(bool(enable_review_slots))
        except RuntimeError:
            return
        except Exception:
            return

    def _selection_wall_video_viewers(self) -> list[ImageViewer]:
        """Collect live selection-wall viewers that correspond to video items."""
        viewers = []
        for window in self._iter_selection_wall_windows():
            try:
                viewer = getattr(window, 'viewer', None)
                if viewer is None:
                    continue
                if bool(getattr(viewer, '_selection_masonry_wall_has_video', False)):
                    viewers.append(viewer)
            except RuntimeError:
                continue
        return viewers

    def _selection_wall_any_playing(self) -> bool:
        """Return the wall's global play state, including while seeks settle."""
        coordinator = getattr(self, '_sync_coordinator', None)
        if coordinator is not None and getattr(self, '_sync_scope', '') == 'selection_wall':
            return not coordinator.is_paused()
        for viewer in self._selection_wall_video_viewers():
            try:
                player = getattr(viewer, 'video_player', None)
                if player is not None and bool(getattr(player, 'is_playing', False)):
                    return True
            except RuntimeError:
                continue
        return False

    def _apply_selection_wall_shared_speed_to_viewer(self, viewer: ImageViewer):
        """Push current wall speed into one wall video viewer."""
        try:
            if not bool(getattr(viewer, '_selection_masonry_wall_has_video', False)):
                return
            controls = getattr(viewer, 'video_controls', None)
            if controls is None:
                return
            controls.set_speed_value(float(self._selection_wall_shared_speed), emit_signal=True)
        except Exception:
            pass

    def _refresh_selection_wall_speed_overlay(self):
        """Show shared speed overlay only while a masonry wall has at least one video."""
        if not bool(getattr(self, '_selection_wall_controls_active', False)):
            self._selection_wall_shared_speed = 1.0
            self._selection_wall_speed_overlay.hide()
            return

        video_viewers = self._selection_wall_video_viewers()
        if not video_viewers:
            self._selection_wall_shared_speed = 1.0
            self._selection_wall_speed_overlay.hide()
            return

        app_state = QApplication.instance().applicationState() if QApplication.instance() is not None else Qt.ApplicationState.ApplicationInactive
        if app_state != Qt.ApplicationState.ApplicationActive:
            self._selection_wall_speed_overlay.hide()
            return

        reference_speed = None
        for viewer in video_viewers:
            try:
                controls = getattr(viewer, 'video_controls', None)
                if controls is None:
                    continue
                reference_speed = float(controls.get_speed_value())
                break
            except Exception:
                continue
        if reference_speed is None:
            reference_speed = float(getattr(self, '_selection_wall_shared_speed', 1.0) or 1.0)

        self._selection_wall_shared_speed = max(0.25, min(4.0, reference_speed))
        self._selection_wall_speed_overlay.set_speed_value(self._selection_wall_shared_speed, emit_signal=False)
        self._selection_wall_speed_overlay.set_playing(self._selection_wall_any_playing())

        anchor_screen = None
        for window in self._iter_selection_wall_windows():
            try:
                anchor_screen = QApplication.screenAt(window.frameGeometry().center())
                if anchor_screen is not None:
                    break
            except Exception:
                continue
        if anchor_screen is None:
            anchor_screen = QApplication.primaryScreen()

        if anchor_screen is None:
            self._selection_wall_speed_overlay.hide()
            return

        self._selection_wall_speed_overlay.show_for_screen(anchor_screen)

    @Slot(float)
    def _on_selection_wall_speed_changed(self, speed: float):
        """Apply the shared masonry-wall speed to every wall video viewer."""
        self._selection_wall_shared_speed = max(0.25, min(4.0, float(speed)))
        for viewer in self._selection_wall_video_viewers():
            self._apply_selection_wall_shared_speed_to_viewer(viewer)
        coordinator = getattr(self, '_sync_coordinator', None)
        if coordinator is not None and getattr(self, '_sync_scope', '') == 'selection_wall':
            notifier = getattr(coordinator, 'notify_playback_timing_changed', None)
            if callable(notifier):
                try:
                    notifier()
                except Exception:
                    pass
        self._refresh_selection_wall_speed_overlay()

    @Slot()
    def _toggle_selection_wall_play_pause(self):
        """Pause or resume all selection-wall videos without ejecting them from sync."""
        video_viewers = self._selection_wall_video_viewers()
        if not video_viewers:
            self._refresh_selection_wall_speed_overlay()
            return

        should_pause = self._selection_wall_any_playing()
        coordinator = getattr(self, '_sync_coordinator', None)
        if coordinator is not None and getattr(self, '_sync_scope', '') == 'selection_wall':
            pause_setter = getattr(coordinator, 'set_paused', None)
            if callable(pause_setter):
                try:
                    pause_setter(should_pause)
                except Exception:
                    pass
        else:
            for viewer in video_viewers:
                try:
                    player = getattr(viewer, 'video_player', None)
                    controls = getattr(viewer, 'video_controls', None)
                    if player is None:
                        continue
                    if should_pause:
                        player.pause()
                        if controls is not None:
                            controls.set_playing(False, update_auto_play=False)
                    elif not bool(getattr(player, 'is_playing', False)):
                        player.play()
                        if controls is not None:
                            controls.set_playing(True, update_auto_play=False)
                except Exception:
                    continue
        self._refresh_selection_wall_speed_overlay()

    def _step_selection_wall_frames(self, step: int):
        """Step every wall video by one frame after pausing the shared cycle."""
        frame_step = -1 if int(step) < 0 else 1
        video_viewers = self._selection_wall_video_viewers()
        if not video_viewers:
            self._refresh_selection_wall_speed_overlay()
            return

        coordinator = getattr(self, '_sync_coordinator', None)
        if coordinator is not None and getattr(self, '_sync_scope', '') == 'selection_wall':
            pause_setter = getattr(coordinator, 'set_paused', None)
            if callable(pause_setter):
                try:
                    pause_setter(True)
                except Exception:
                    pass

        for viewer in video_viewers:
            try:
                player = getattr(viewer, 'video_player', None)
                controls = getattr(viewer, 'video_controls', None)
                if player is None:
                    continue
                total_frames = max(1, int(player.get_total_frames()))
                current_frame = int(player.get_current_frame_number())
                target_frame = max(0, min(total_frames - 1, current_frame + frame_step))
                player.pause()
                player.seek_to_frame(target_frame)
                if controls is not None:
                    controls.set_playing(False, update_auto_play=False)
            except Exception:
                continue
        self._refresh_selection_wall_speed_overlay()

    @Slot(Qt.ApplicationState)
    def _on_application_state_changed(self, state):
        """Update video rendering and floating wall controls on app activation."""
        app_active = state == Qt.ApplicationState.ApplicationActive
        stack_floating_viewers = self._floating_viewer_stacking is not None and settings.value(
            'floating_viewers_above_taggui', DEFAULT_SETTINGS['floating_viewers_above_taggui'], type=bool
        )
        if not self._native_qt_drag_active():
            for viewer in self._iter_all_viewers():
                player = getattr(viewer, 'video_player', None)
                if player is not None:
                    try:
                        player.set_application_render_active(app_active)
                        host = viewer.window()
                        if (not app_active and isinstance(host, FloatingViewerWindow) and host.isVisible()
                                and (stack_floating_viewers or host.is_always_on_top())):
                            # Resume after the existing display-settle delay. A
                            # floating viewer can still be visible after deactivation.
                            player.set_application_render_active(True)
                    except RuntimeError:
                        pass
        if not app_active:
            self._activation_context_restore_timer.stop()
            self._selection_wall_speed_overlay.hide()
            return
        self._remember_instance_as_preferred_target()
        self._refresh_selection_wall_speed_overlay()
        self._activation_context_restore_timer.start(0)

    def _restore_active_browser_context_after_activation(self):
        """Re-sync the anchored viewer after minimize/restore activation."""
        if self._main_window_closing:
            return
        if self._native_qt_drag_active():
            # Restoring the selection can replace the loaded media. Do it
            # after the native drop completes, including callbacks queued earlier.
            self._activation_context_restore_timer.start(150)
            return
        manager = getattr(self, '_context_switch_manager', None)
        if manager is None:
            return

        if getattr(manager, 'active_context', 'primary') == 'secondary':
            secondary = getattr(self, '_secondary_browser', None)
            secondary_dock = getattr(secondary, 'dock', None)
            selection_model = getattr(secondary, '_sel', None)
            if (
                secondary is not None
                and secondary_dock is not None
                and secondary_dock.isVisible()
                and selection_model is not None
            ):
                current = selection_model.currentIndex()
                if current.isValid():
                    secondary.commit_thumbnail_click_selection(current)
                    return

        current = self.image_list_selection_model.currentIndex()
        if current.isValid():
            try:
                self.image_list.update_image_index_label(current)
            except Exception:
                pass
            try:
                self.ideogram_caption_editor.load_media(
                    current.data(Qt.ItemDataRole.UserRole)
                )
            except Exception:
                pass
            try:
                self.get_selection_target_viewer().load_image(current, False)
            except Exception:
                pass

    def showEvent(self, event):
        super().showEvent(event)
        self._remember_instance_as_preferred_target()

    def _remember_instance_as_preferred_target(self):
        relay_server_name = str(getattr(self, '_relay_server_name', '') or '').strip()
        if relay_server_name:
            remember_preferred_server_name(relay_server_name)

    @Slot(str, str)
    def handle_instance_open_request(self, directory_path: str, select_path: str = ''):
        """Handle a cross-process request to reuse this window for a folder load."""
        target_path = Path(str(directory_path or '').strip()).expanduser()
        if not target_path.is_dir():
            return
        resolved = target_path.resolve()
        target_select_path = str(select_path or '').strip() or None
        print(f"[IPC] Reusing current TagGUI window for: {resolved}")
        self._remember_instance_as_preferred_target()
        manager = getattr(self, '_context_switch_manager', None)
        if manager is not None:
            try:
                manager.restore_primary()
            except Exception:
                pass
        self.load_directory(
            resolved,
            save_path_to_settings=True,
            select_path=target_select_path,
        )
        try:
            if self.isMinimized():
                self.showNormal()
            else:
                self.show()
        except Exception:
            self.show()
        self.raise_()
        self.activateWindow()

    def _next_floating_slot_id(self) -> int:
        """Return the lowest available floating viewer slot id (1-based)."""
        used_ids = set()
        live_windows = []
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                slot_id = getattr(window, 'slot_id', None)
                if isinstance(slot_id, int) and slot_id > 0:
                    used_ids.add(slot_id)
                live_windows.append(window)
            except RuntimeError:
                continue
        self._floating_viewers = live_windows

        slot_id = 1
        while slot_id in used_ids:
            slot_id += 1
        return slot_id

    def _normalize_spawn_proxy_index(self, index_like, proxy_model=None) -> QModelIndex:
        """Return a fresh proxy index for floating-spawn operations."""
        if index_like is None:
            return QModelIndex()
        try:
            if not hasattr(index_like, 'isValid') or not index_like.isValid():
                return QModelIndex()

            target_proxy_model = proxy_model or self.proxy_image_list_model
            target_source_model = (
                target_proxy_model.sourceModel()
                if target_proxy_model is not None and hasattr(target_proxy_model, 'sourceModel')
                else None
            )
            model = index_like.model()
            row = index_like.row()
            col = index_like.column()

            if model is target_proxy_model:
                if 0 <= row < target_proxy_model.rowCount():
                    return target_proxy_model.index(row, col)
                return QModelIndex()

            if model is target_source_model:
                source_index = target_source_model.index(row, col)
                mapped = target_proxy_model.mapFromSource(source_index)
                if mapped.isValid():
                    return mapped
            return QModelIndex()
        except Exception:
            return QModelIndex()

    def _get_image_aspect_ratio_for_index(self, proxy_index: QModelIndex) -> float | None:
        """Resolve media aspect ratio for a proxy index."""
        if not proxy_index.isValid():
            return None
        try:
            image = proxy_index.data(Qt.ItemDataRole.UserRole)
            dims = getattr(image, 'dimensions', None)
            if not dims or len(dims) < 2:
                return None
            width, height = dims[0], dims[1]
            width = float(width or 0)
            height = float(height or 0)
            if width <= 0 or height <= 0:
                return None

            # For videos, apply sample aspect ratio when present.
            video_meta = getattr(image, 'video_metadata', None)
            if isinstance(video_meta, dict):
                sar_num = float(video_meta.get('sar_num') or 1.0)
                sar_den = float(video_meta.get('sar_den') or 1.0)
                if sar_num > 0 and sar_den > 0:
                    width *= sar_num / sar_den

            return width / height
        except Exception:
            return None

    def _get_initial_floating_size(
        self,
        proxy_index: QModelIndex,
        aspect_ratio_override: float | None = None,
        size_fraction: float | None = None,
    ) -> tuple[int, int]:
        """Calculate initial spawned-window size preserving media ratio."""
        try:
            base_fraction = float(size_fraction) if size_fraction is not None else 0.45
        except Exception:
            base_fraction = 0.45
        base_fraction = max(0.2, min(base_fraction, 0.9))

        base_w = max(420, int(self.width() * base_fraction))
        base_h = max(280, int(self.height() * base_fraction))

        aspect_ratio = aspect_ratio_override
        if not aspect_ratio or aspect_ratio <= 0:
            aspect_ratio = self._get_image_aspect_ratio_for_index(proxy_index)
        if not aspect_ratio or aspect_ratio <= 0:
            return (base_w, base_h)

        target_area = max(1, base_w * base_h)
        width = int((target_area * aspect_ratio) ** 0.5)
        height = int(width / aspect_ratio)

        max_w = max(120, int(self.width() * 0.9))
        max_h = max(120, int(self.height() * 0.9))
        if width > max_w or height > max_h:
            scale = min(max_w / max(1, width), max_h / max(1, height))
            width = int(width * scale)
            height = int(height * scale)

        width = max(24, width)
        height = max(24, height)
        return (width, height)

    def _clamp_spawn_top_left_to_screen(
        self,
        top_left: QPoint,
        size: QSize,
        *,
        anchor_global_pos: QPoint | None = None,
    ) -> QPoint:
        """Clamp an auto-spawned floating viewer fully inside the target screen."""
        try:
            anchor = anchor_global_pos if isinstance(anchor_global_pos, QPoint) else top_left
            screen = QApplication.screenAt(anchor)
            if screen is None:
                screen = self.screen() or QApplication.primaryScreen()
            if screen is None:
                return QPoint(top_left)
            available = screen.availableGeometry()
            if not available.isValid():
                return QPoint(top_left)

            width = max(1, int(size.width()))
            height = max(1, int(size.height()))
            max_x = max(int(available.left()), int(available.right()) - width + 1)
            max_y = max(int(available.top()), int(available.bottom()) - height + 1)
            clamped_x = max(int(available.left()), min(int(top_left.x()), max_x))
            clamped_y = max(int(available.top()), min(int(top_left.y()), max_y))
            return QPoint(clamped_x, clamped_y)
        except Exception:
            return QPoint(top_left)

    def _viewer_global_rect(self, viewer: ImageViewer) -> QRect:
        try:
            top_left = viewer.mapToGlobal(QPoint(0, 0))
            return QRect(top_left, viewer.size())
        except Exception:
            return QRect()

    def _floating_window_key(self, window: FloatingViewerWindow) -> str:
        slot = getattr(window, "slot_id", None)
        if isinstance(slot, int) and slot > 0:
            return f"floating:{slot}"
        return f"floating:{id(window)}"

    def _window_for_viewer(self, viewer: ImageViewer) -> FloatingViewerWindow | None:
        for window in list(getattr(self, "_floating_viewers", [])):
            try:
                if window.viewer is viewer:
                    return window
            except RuntimeError:
                continue
        return None

    def _resolve_compare_source_proxy_index(self) -> QModelIndex:
        source = getattr(self, "_compare_drag_source", None)
        if not isinstance(source, dict):
            return QModelIndex()
        kind = source.get("kind")
        if kind == "thumbnail":
            return self._normalize_spawn_proxy_index(
                source.get("proxy_index"),
                proxy_model=source.get("proxy_model"),
            )
        if kind == "window":
            viewer = source.get("viewer")
            if viewer is None:
                return QModelIndex()
            proxy_model = getattr(viewer, "proxy_image_list_model", None)
            checker = getattr(viewer, "is_compare_mode_active", None)
            if callable(checker):
                try:
                    if checker() and hasattr(viewer, "get_compare_base_index"):
                        return self._normalize_spawn_proxy_index(
                            viewer.get_compare_base_index(),
                            proxy_model=proxy_model,
                        )
                except Exception:
                    pass
            return self._normalize_spawn_proxy_index(
                getattr(viewer, "proxy_image_index", QModelIndex()),
                proxy_model=proxy_model,
            )
        return QModelIndex()

    def _resolve_compare_target_proxy_index(self, viewer: ImageViewer) -> QModelIndex:
        if viewer is None:
            return QModelIndex()
        proxy_model = getattr(viewer, "proxy_image_list_model", None)
        checker = getattr(viewer, "is_compare_mode_active", None)
        if callable(checker):
            try:
                if checker() and hasattr(viewer, "get_compare_base_index"):
                    return self._normalize_spawn_proxy_index(
                        viewer.get_compare_base_index(),
                        proxy_model=proxy_model,
                    )
            except Exception:
                pass
        return self._normalize_spawn_proxy_index(
            getattr(viewer, "proxy_image_index", QModelIndex()),
            proxy_model=proxy_model,
        )

    def _is_static_image_index(self, proxy_index: QModelIndex) -> bool:
        return self._media_kind_for_index(proxy_index) == "image"

    def _media_kind_for_index(self, proxy_index: QModelIndex) -> str | None:
        if not proxy_index.isValid():
            return None
        try:
            image = proxy_index.data(Qt.ItemDataRole.UserRole)
            if image is None:
                return None
            return "video" if bool(getattr(image, "is_video", False)) else "image"
        except Exception:
            return None

    def _compare_pair_kind(self, source_index: QModelIndex, target_index: QModelIndex) -> str | None:
        source_kind = self._media_kind_for_index(source_index)
        if source_kind is None:
            return None
        target_kind = self._media_kind_for_index(target_index)
        if target_kind != source_kind:
            return None
        return source_kind

    def _is_compare_pair_allowed(self, source_index: QModelIndex, target_index: QModelIndex) -> bool:
        return self._compare_pair_kind(source_index, target_index) in {"image", "video"}

    def _resolve_compare_drop_target(self, global_pos: QPoint) -> dict | None:
        source = getattr(self, "_compare_drag_source", None)
        source_window = source.get("window") if isinstance(source, dict) else None
        source_key = source.get("key") if isinstance(source, dict) else None

        candidates: list[CompareTargetCandidate] = []
        candidate_map: dict[str, dict] = {}

        for order, window in enumerate(list(getattr(self, "_floating_viewers", []))):
            try:
                if window is source_window:
                    continue
                if not window.isVisible():
                    continue
                if bool(getattr(window, "_frozen_passthrough_mode", False)):
                    continue
                rect = window.frameGeometry()
                if not rect.contains(global_pos):
                    continue
                key = self._floating_window_key(window)
                candidates.append(CompareTargetCandidate(key=key, kind="floating", order=order))
                candidate_map[key] = {
                    "key": key,
                    "kind": "floating",
                    "window": window,
                    "viewer": window.viewer,
                    "global_rect": QRect(rect),
                }
            except RuntimeError:
                continue

        for order, window in enumerate(list(getattr(self, "_comparison_windows", []))):
            try:
                if not window.isVisible():
                    continue
                rect = window.frameGeometry()
                if not rect.contains(global_pos):
                    continue
                target_viewer = getattr(window, "viewer_a", None)
                key = f"comparison:{id(window)}"
                candidates.append(CompareTargetCandidate(key=key, kind="floating", order=order))
                candidate_map[key] = {
                    "key": key,
                    "kind": "comparison",
                    "window": None,
                    "comparison_window": window,
                    "viewer": target_viewer,
                    "global_rect": QRect(rect),
                }
            except RuntimeError:
                continue

        if bool(getattr(self, "_main_viewer_visible", True)):
            main_rect = self._viewer_global_rect(self.image_viewer)
            if main_rect.isValid() and main_rect.contains(global_pos):
                key = "main"
                candidates.append(CompareTargetCandidate(key=key, kind="main", order=0))
                candidate_map[key] = {
                    "key": key,
                    "kind": "main",
                    "window": None,
                    "viewer": self.image_viewer,
                    "global_rect": QRect(main_rect),
                }

        best = select_best_target(candidates, source_key=source_key)
        if best is None:
            return None
        return candidate_map.get(best.key)

    def _compare_feedback_occlusion_rects(self, target: dict | None, source: dict | None, *, state_name: str) -> list[QRect]:
        """Return overlay holes that should hide compare feedback under foreground windows."""
        if state_name == "ready":
            return []

        occlusion_rects: list[QRect] = []
        seen_keys: set[tuple[int, int, int, int]] = set()
        target_rect = target.get("global_rect") if isinstance(target, dict) else None
        target_window = target.get("window") if isinstance(target, dict) else None
        target_kind = str(target.get("kind") or "") if isinstance(target, dict) else ""
        source_kind = str(source.get("kind") or "") if isinstance(source, dict) else ""

        if isinstance(target_rect, QRect) and target_rect.isValid() and target_kind == "floating" and isinstance(target_window, QWidget):
            passed_target = False
            live_windows = []
            for window in list(getattr(self, '_floating_viewers', [])):
                try:
                    if not window.isVisible():
                        continue
                    live_windows.append(window)
                    if window is target_window:
                        passed_target = True
                        continue
                    if not passed_target:
                        continue
                    rect = window.frameGeometry()
                    if rect.isValid() and rect.intersects(target_rect):
                        key = (rect.x(), rect.y(), rect.width(), rect.height())
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)
                        occlusion_rects.append(QRect(rect))
                except RuntimeError:
                    continue
            self._floating_viewers = live_windows

        if source_kind == "window":
            source_window = source.get("window")
            if isinstance(source_window, QWidget):
                try:
                    if source_window.isVisible():
                        source_rect = source_window.frameGeometry()
                        if source_rect.isValid():
                            key = (source_rect.x(), source_rect.y(), source_rect.width(), source_rect.height())
                            if key not in seen_keys:
                                seen_keys.add(key)
                                occlusion_rects.append(QRect(source_rect))
                except RuntimeError:
                    pass

        return occlusion_rects

    def _clear_compare_drag_session(self):
        try:
            self._compare_drag_poll_timer.stop()
        except Exception:
            pass
        self._compare_drag_coordinator.cancel_drag()
        self._compare_drag_source = None
        self._compare_drag_last_target = None
        self._compare_drop_overlay.hide_feedback()

    def begin_compare_drag_from_thumbnail(self, index_like, proxy_image_list_model=None) -> bool:
        proxy_index = self._normalize_spawn_proxy_index(index_like, proxy_model=proxy_image_list_model)
        if not proxy_index.isValid():
            return False
        proxy_model = proxy_index.model()
        self._compare_drag_source = {
            "kind": "thumbnail",
            "proxy_index": QPersistentModelIndex(proxy_index),
            "proxy_model": proxy_model,
            "key": f"thumb:{id(proxy_model)}:{proxy_index.row()}:{proxy_index.column()}",
        }
        self._compare_drag_last_target = None
        self._compare_drag_coordinator.begin_drag(self._compare_drag_source["key"])
        self.update_compare_drag_cursor(QCursor.pos())
        return True

    def begin_compare_drag_from_window(self, window: FloatingViewerWindow, global_pos: QPoint | None = None) -> bool:
        if window is None:
            return False
        try:
            viewer = window.viewer
        except RuntimeError:
            return False
        # Do not allow a viewer that is already in compare mode to become a
        # new compare source. It can still be a compare target.
        checker = getattr(viewer, "is_compare_mode_active", None)
        if callable(checker):
            try:
                if checker():
                    self._clear_compare_drag_session()
                    return False
            except Exception:
                pass
        key = self._floating_window_key(window)
        self._compare_drag_source = {
            "kind": "window",
            "window": window,
            "viewer": viewer,
            "proxy_model": getattr(viewer, "proxy_image_list_model", None),
            "key": key,
        }
        self._compare_drag_last_target = None
        self._compare_drag_coordinator.begin_drag(key)
        self.update_compare_drag_cursor(global_pos if global_pos is not None else QCursor.pos())
        try:
            self._compare_drag_poll_timer.start()
        except Exception:
            pass
        return True

    def _poll_compare_drag_cursor(self):
        if not self._compare_drag_coordinator.active:
            try:
                self._compare_drag_poll_timer.stop()
            except Exception:
                pass
            return
        source = self._compare_drag_source if isinstance(self._compare_drag_source, dict) else {}
        if source.get("kind") != "window":
            try:
                self._compare_drag_poll_timer.stop()
            except Exception:
                pass
            return
        self.update_compare_drag_cursor(QCursor.pos())

    def update_compare_drag_cursor(self, global_pos: QPoint | None):
        if not self._compare_drag_coordinator.active:
            return
        if global_pos is None:
            global_pos = QCursor.pos()
        source = self._compare_drag_source if isinstance(self._compare_drag_source, dict) else {}
        target = self._resolve_compare_drop_target(global_pos)
        if target is None:
            self._compare_drag_last_target = None
            self._compare_drag_coordinator.update_target(None, blocked=False)
            self._compare_drop_overlay.hide_feedback()
            return

        source_index = self._resolve_compare_source_proxy_index()
        target_index = self._resolve_compare_target_proxy_index(target.get("viewer"))
        target_comparison = target.get("comparison_window")
        if target_comparison is not None:
            source_kind = self._media_kind_for_index(source_index)
            blocked = source_kind != "video"
            if not blocked:
                can_add = getattr(target_comparison, "can_add_video_layer", None)
                if callable(can_add):
                    try:
                        blocked = not bool(can_add())
                    except Exception:
                        blocked = True
        else:
            pair_kind = self._compare_pair_kind(source_index, target_index)
            blocked = pair_kind is None
        is_main_target = str(target.get("kind") or "") == "main"
        target_delay_seconds = (
            max(0.0, float(getattr(self, "_compare_drag_main_feedback_delay_seconds", 1.0) or 1.0))
            if is_main_target
            else max(0.0, float(getattr(self, "_compare_drag_non_main_feedback_delay_seconds", 0.6) or 0.6))
        )
        base_hold_seconds = float(getattr(self._compare_drag_coordinator, "hold_seconds", 1.0) or 1.0)
        effective_hold_override = base_hold_seconds + target_delay_seconds
        state = self._compare_drag_coordinator.update_target(
            target.get("key"),
            blocked=blocked,
            hold_seconds_override=effective_hold_override,
            hover_pos=global_pos,
        )
        self._compare_drag_last_target = target
        if state.get("state") == "none":
            self._compare_drop_overlay.hide_feedback()
            return

        state_name = state.get("state", "none")
        progress = float(state.get("progress", 0.0) or 0.0)
        if effective_hold_override > 0.0:
            delay_ratio = max(0.0, min(1.0, target_delay_seconds / effective_hold_override))
            if progress <= delay_ratio:
                self._compare_drop_overlay.hide_feedback()
                return
            if delay_ratio < 1.0:
                progress = max(0.0, min(1.0, (progress - delay_ratio) / (1.0 - delay_ratio)))
            else:
                progress = 1.0
        rect = target.get("global_rect")
        if isinstance(rect, QRect) and rect.isValid():
            occlusion_rects = self._compare_feedback_occlusion_rects(
                target,
                source,
                state_name=state_name,
            )
            self._compare_drop_overlay.show_feedback(
                rect,
                state=state_name,
                progress=progress,
                occlusion_global_rects=occlusion_rects,
            )
            return
        self._compare_drop_overlay.hide_feedback()

    def release_compare_drag(self, global_pos: QPoint | None) -> bool:
        if not self._compare_drag_coordinator.active:
            return False

        if global_pos is None:
            global_pos = QCursor.pos()
        self.update_compare_drag_cursor(global_pos)
        result = self._compare_drag_coordinator.release_drag()
        if not bool(result.get("handled")):
            self._clear_compare_drag_session()
            return False

        target = self._compare_drag_last_target
        if not isinstance(target, dict):
            self._clear_compare_drag_session()
            return False
        target_viewer = target.get("viewer")
        target_window = target.get("window")
        if target_viewer is None:
            self._clear_compare_drag_session()
            return False

        source = self._compare_drag_source if isinstance(self._compare_drag_source, dict) else {}
        source_index = self._resolve_compare_source_proxy_index()
        target_index = self._resolve_compare_target_proxy_index(target_viewer)
        pair_kind = self._compare_pair_kind(source_index, target_index)
        target_comparison = target.get("comparison_window")
        if pair_kind is None and target_comparison is not None:
            source_kind = self._media_kind_for_index(source_index)
            if source_kind == "video":
                pair_kind = "video"
                primary_getter = getattr(target_comparison, "get_primary_proxy_index", None)
                if callable(primary_getter):
                    try:
                        primary_raw = primary_getter()
                        primary_model = primary_raw.model() if hasattr(primary_raw, "model") else None
                        primary_index = self._normalize_spawn_proxy_index(
                            primary_raw,
                            proxy_model=primary_model,
                        )
                        if primary_index.isValid():
                            target_index = primary_index
                    except Exception:
                        pass
        if pair_kind is None:
            self._clear_compare_drag_session()
            return False

        succeeded = False
        merged_into_existing_video_compare = False
        if pair_kind == "video":
            if target_comparison is not None:
                adder = getattr(target_comparison, "add_video_layer", None)
                try:
                    if callable(adder):
                        succeeded = bool(adder(source_index))
                        merged_into_existing_video_compare = bool(succeeded)
                except Exception:
                    succeeded = False
            elif not succeeded:
                reference_widget = (
                    target_window
                    if target_window is not None
                    else (target.get("comparison_window") if target.get("comparison_window") is not None else target_viewer)
                )
                try:
                    comp_window = self.spawn_media_comparison_from_indices(
                        target_index,
                        source_index,
                        reference_widget=reference_widget,
                    )
                    succeeded = comp_window is not None
                except Exception:
                    succeeded = False
        else:
            checker = getattr(target_viewer, "is_compare_mode_active", None)
            try:
                if callable(checker) and checker():
                    adder = getattr(target_viewer, "add_compare_layer", None)
                    if callable(adder):
                        succeeded = bool(adder(source_index))
                    if not succeeded:
                        replacer = getattr(target_viewer, "replace_compare_right", None)
                        if callable(replacer):
                            succeeded = bool(replacer(source_index))
                else:
                    enter = getattr(target_viewer, "enter_compare_mode", None)
                    if callable(enter):
                        succeeded = bool(
                            enter(
                                base_index=target_index,
                                incoming_index=source_index,
                                keep_split_ratio=True,
                            )
                        )
            except Exception:
                succeeded = False

        if succeeded:
            if pair_kind == "image":
                self.set_active_viewer(target_viewer)
            windows_to_close = []
            if source.get("kind") == "window":
                source_window = source.get("window")
                if source_window is not None and (
                    pair_kind == "video" or source_window is not target_window
                ):
                    windows_to_close.append(source_window)
            if (
                pair_kind == "video"
                and target_window is not None
                and not merged_into_existing_video_compare
            ):
                windows_to_close.append(target_window)

            closed_ids = set()
            for window in windows_to_close:
                try:
                    if window is None:
                        continue
                    key = id(window)
                    if key in closed_ids:
                        continue
                    closed_ids.add(key)
                    window.close()
                except Exception:
                    continue

        self._clear_compare_drag_session()
        return bool(succeeded)

    def cancel_compare_drag(self):
        self._clear_compare_drag_session()

    def _on_compare_drag_window_started(self, window: FloatingViewerWindow, global_pos: QPoint):
        self.begin_compare_drag_from_window(window, global_pos)

    def _on_compare_drag_window_moved(self, window: FloatingViewerWindow, global_pos: QPoint):
        source = self._compare_drag_source if isinstance(self._compare_drag_source, dict) else {}
        if source.get("window") is window:
            self.update_compare_drag_cursor(global_pos)

    def _on_compare_drag_window_released(self, window: FloatingViewerWindow, global_pos: QPoint):
        source = self._compare_drag_source if isinstance(self._compare_drag_source, dict) else {}
        if source.get("window") is window:
            self.release_compare_drag(global_pos)
        else:
            self.cancel_compare_drag()

    def _on_compare_drag_window_canceled(self, window: FloatingViewerWindow):
        source = self._compare_drag_source if isinstance(self._compare_drag_source, dict) else {}
        if source.get("window") is window:
            self.cancel_compare_drag()

    @Slot()
    def _exit_active_compare_mode(self):
        active = self.get_active_viewer()
        checker = getattr(active, "is_compare_mode_active", None)
        if callable(checker):
            try:
                if checker():
                    active.exit_compare_mode(reset_split=False)
                    return
            except Exception:
                pass
        for viewer in self._iter_all_viewers():
            checker = getattr(viewer, "is_compare_mode_active", None)
            if not callable(checker):
                continue
            try:
                if checker():
                    viewer.exit_compare_mode(reset_split=False)
                    return
            except Exception:
                continue

    @Slot(object)
    def _on_compare_exit_requested(self, viewer: ImageViewer):
        if viewer is None:
            return
        exit_fn = getattr(viewer, "exit_compare_mode", None)
        if callable(exit_fn):
            try:
                exit_fn(reset_split=False)
            except Exception:
                pass

    @Slot(object)
    def _on_main_viewer_context_menu_spawn(self, pos):
        """Main-view right-click behavior with compare-exit support."""
        view = self.image_viewer.view
        if view is not None and getattr(view, '_suppress_next_floating_context', False):
            return
        global_pos = view.mapToGlobal(pos) if view is not None else QCursor.pos()
        if self._viewer_is_fullscreen(self.image_viewer):
            menu = QMenu(self)
            exit_fullscreen_action = menu.addAction("Exit Fullscreen")
            selected = menu.exec(global_pos)
            if selected is exit_fullscreen_action:
                self.exit_active_viewer_fullscreen()
            return

        try:
            scene_pos = view.mapToScene(pos)
            scene_items = view.scene().items(scene_pos)
        except Exception:
            # A context click must never fall through to floating-viewer
            # creation when the scene is being rebuilt.
            return

        from widgets.marking import MarkingItem, MarkingLabel
        from widgets.ideogram_region_item import IdeogramRegionItem

        for scene_item in scene_items:
            current = scene_item
            while current is not None:
                if isinstance(current, (MarkingItem, MarkingLabel)):
                    return
                current = current.parentItem()

        if bool(getattr(self.image_viewer, 'ideogram_editing_enabled', False)):
            try:
                scene_items = view.scene().items(scene_pos)
            except Exception:
                scene_items = []
            for scene_item in scene_items:
                if not isinstance(scene_item, IdeogramRegionItem):
                    continue
                scene_item.setSelected(True)
                self.image_viewer.ideogram_element_selected.emit(
                    int(scene_item.element_index)
                )
                menu = QMenu(self)
                object_action = menu.addAction("Convert to Object region")
                text_action = menu.addAction("Convert to Text region")
                selected = menu.exec(global_pos)
                if selected is object_action:
                    self.image_viewer.ideogram_element_type_change_requested.emit(
                        int(scene_item.element_index),
                        'obj',
                    )
                elif selected is text_action:
                    self.image_viewer.ideogram_element_type_change_requested.emit(
                        int(scene_item.element_index),
                        'text',
                    )
                return

        checker = getattr(self.image_viewer, "is_compare_mode_active", None)
        compare_active = False
        if callable(checker):
            try:
                compare_active = bool(checker())
            except Exception:
                compare_active = False
        if compare_active:
            menu = QMenu(self)
            exit_action = menu.addAction("Exit compare mode")
            fit_mode_map = {}
            fit_mode_menu = menu.addMenu("Compare Fit Mode")
            current_mode = None
            get_mode = getattr(self.image_viewer, "get_compare_fit_mode", None)
            if callable(get_mode):
                try:
                    current_mode = get_mode()
                except Exception:
                    current_mode = None
            get_options = getattr(self.image_viewer, "get_compare_fit_mode_options", None)
            if callable(get_options):
                try:
                    for mode, label in get_options():
                        action = fit_mode_menu.addAction(str(label))
                        action.setCheckable(True)
                        action.setChecked(str(mode) == str(current_mode))
                        fit_mode_map[action] = str(mode)
                except Exception:
                    pass
            menu.addSeparator()
            spawn_action = menu.addAction("Spawn Floating Viewer")
            selected = menu.exec(global_pos)
            if selected is exit_action:
                self.image_viewer.exit_compare_mode(reset_split=False)
            elif selected in fit_mode_map:
                setter = getattr(self.image_viewer, "set_compare_fit_mode", None)
                if callable(setter):
                    try:
                        setter(fit_mode_map[selected], persist=True)
                    except Exception:
                        pass
            elif selected is spawn_action:
                self.spawn_floating_viewer()
            return

        self.spawn_floating_viewer()

    @Slot(object)
    def _on_main_viewer_viewport_context_menu_spawn(self, pos):
        """Bridge viewport right-click coordinates into the main-view spawn handler."""
        try:
            mapped = self.image_viewer.view.mapFrom(self.image_viewer.view.viewport(), pos)
        except Exception:
            mapped = pos
        self._on_main_viewer_context_menu_spawn(mapped)

    def _iter_all_viewers(self) -> list[ImageViewer]:
        """Return main viewer plus currently alive floating viewers."""
        viewers = [self.image_viewer]
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                viewers.append(window.viewer)
            except RuntimeError:
                continue
        alive_comparisons = []
        for window in list(getattr(self, "_comparison_windows", [])):
            try:
                for viewer in window.viewers():
                    viewers.append(viewer)
                alive_comparisons.append(window)
            except RuntimeError:
                continue
        self._comparison_windows = alive_comparisons
        return viewers

    def _iter_manual_sync_viewers(self) -> list[ImageViewer]:
        """Return viewers controlled by manual/global sync actions."""
        viewers = []
        if bool(getattr(self, '_main_viewer_visible', True)):
            viewers.append(self.image_viewer)
        for window in list(getattr(self, "_floating_viewers", [])):
            try:
                viewers.append(window.viewer)
            except RuntimeError:
                continue
        return viewers

    def _iter_window_scoped_sync_viewers(
        self,
        source_window: FloatingViewerWindow | None,
    ) -> list[ImageViewer]:
        """Return viewers that should be synced from one floating-window action."""
        viewers: list[ImageViewer] = []
        if source_window is None:
            return viewers

        selection_wall_only = bool(getattr(source_window, '_selection_masonry_wall_window', False))
        if not selection_wall_only:
            return self._iter_manual_sync_viewers()
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                if selection_wall_only and not bool(getattr(window, '_selection_masonry_wall_window', False)):
                    continue
                viewers.append(window.viewer)
            except RuntimeError:
                continue
        return viewers

    def _pause_viewers_outside_sync_group(self, synced_viewers: list[ImageViewer]):
        """Pause other playing viewers so sync groups do not fight background audio."""
        synced_ids = {id(viewer) for viewer in synced_viewers if viewer is not None}
        for viewer in self._iter_all_viewers():
            try:
                if id(viewer) in synced_ids:
                    continue
                if not bool(getattr(viewer, '_is_video_loaded', False)):
                    continue
                player = getattr(viewer, 'video_player', None)
                controls = getattr(viewer, 'video_controls', None)
                if player is None:
                    continue
                player.pause()
                if controls is not None:
                    controls.set_playing(False, update_auto_play=False)
            except RuntimeError:
                continue
            except Exception:
                continue

    def refresh_video_controls_performance_profile(self):
        """Apply dynamic controls-update profile based on how many videos are live."""
        viewers = self._iter_all_viewers()
        loaded_count = 0
        for viewer in viewers:
            try:
                if bool(getattr(viewer, '_is_video_loaded', False)):
                    loaded_count += 1
            except RuntimeError:
                continue

        if loaded_count <= 1:
            profile = 'single'
        elif loaded_count == 2:
            profile = 'dual'
        elif loaded_count <= 4:
            profile = 'multi'
        else:
            profile = 'heavy'
        self._video_controls_perf_profile = profile

        scheduler_interval_ms = {
            'single': 16,
            'dual': 20,
            'multi': 28,
            'heavy': 36,
        }.get(profile, 16)
        self._video_controls_scheduler_timer.setInterval(scheduler_interval_ms)

        active_viewer = self.get_active_viewer()
        for viewer in viewers:
            try:
                controls = getattr(viewer, 'video_controls', None)
                if controls is not None:
                    if hasattr(controls, 'set_performance_profile'):
                        controls.set_performance_profile(profile, is_active_owner=(viewer is active_viewer))
                    else:
                        controls._perf_profile = profile
            except RuntimeError:
                continue

    def _apply_loop_state_to_viewer_player(self, viewer: ImageViewer):
        """Mirror loop settings from controls to the backing video player."""
        controls = getattr(viewer, 'video_controls', None)
        player = getattr(viewer, 'video_player', None)
        if controls is None or player is None:
            return

        is_looping = bool(getattr(controls, 'is_looping', False))
        loop_range = controls.get_loop_range() if hasattr(controls, 'get_loop_range') else None

        if not is_looping:
            player.set_loop(False, None, None)
            return

        if loop_range:
            player.set_loop(True, int(loop_range[0]), int(loop_range[1]))
            return

        # No markers set: treat as full-video loop, not a marker segment.
        # This keeps backend behavior consistent and avoids false segment-end misses.
        player.set_loop(True, None, None)

    @Slot()
    def sync_video_playback(self):
        """Synchronize loaded videos using a strict startup+loop barrier coordinator."""
        self._start_video_sync_for_viewers(self._iter_manual_sync_viewers(), scope='manual')

    def sync_video_playback_from_window(self, source_window: FloatingViewerWindow | None):
        """Synchronize videos scoped to the requesting floating window group."""
        target_viewers = self._iter_window_scoped_sync_viewers(source_window)
        if not target_viewers:
            return
        selection_wall_only = bool(getattr(source_window, '_selection_masonry_wall_window', False))
        if selection_wall_only or not bool(getattr(self, '_main_viewer_visible', True)):
            self._pause_viewers_outside_sync_group(target_viewers)
        self._start_video_sync_for_viewers(
            target_viewers,
            scope='selection_wall' if selection_wall_only else 'manual',
        )

    def _clear_active_sync_state(self):
        """Forget the current sync coordinator scope and membership."""
        self._sync_scope = 'manual'
        self._sync_viewer_ids.clear()

    def realign_video_playback_from_window(self, source_window: FloatingViewerWindow):
        """Realign wall playback to the clicked video without restarting the cycle."""
        target_viewers = self._iter_window_scoped_sync_viewers(source_window)
        reference_viewer = source_window.viewer
        if not bool(getattr(reference_viewer, '_is_video_loaded', False)):
            return
        if not getattr(reference_viewer.video_player, 'video_path', None):
            return
        paused = not self._selection_wall_any_playing()
        self._pause_viewers_outside_sync_group(target_viewers)
        self._start_video_sync_for_viewers(
            target_viewers, scope='selection_wall', reference_viewer=reference_viewer,
            paused=paused,
        )
        self._refresh_selection_wall_speed_overlay()

    def _stop_active_sync_coordinator(self):
        """Stop the active sync coordinator and clear its tracked membership."""
        if self._sync_coordinator is not None:
            try:
                self._sync_coordinator.stop()
            except Exception:
                pass
            self._sync_coordinator = None
        self._clear_active_sync_state()

    def _remove_viewer_from_selection_wall_sync(self, viewer: ImageViewer | None):
        """Remove one wall viewer from active sync without resetting survivors."""
        if self._sync_scope != 'selection_wall':
            return
        if viewer is None:
            return
        viewer_id = id(viewer)
        if viewer_id not in self._sync_viewer_ids:
            return

        coordinator = self._sync_coordinator
        if coordinator is None:
            self._sync_viewer_ids.discard(viewer_id)
            return

        remaining = coordinator.remove_viewer(viewer)
        self._sync_viewer_ids.discard(viewer_id)
        if remaining >= 2:
            return
        self._stop_active_sync_coordinator()

    def _start_video_sync_for_viewers(
        self, viewers: list[ImageViewer], *, scope: str = 'manual',
        reference_viewer: ImageViewer | None = None, paused: bool = False,
    ) -> list[ImageViewer]:
        """Start the global sync coordinator for a specific viewer subset."""
        self._stop_active_sync_coordinator()

        loaded_video_viewers = []
        for viewer in viewers or []:
            try:
                if getattr(viewer, '_is_video_loaded', False) and getattr(viewer.video_player, 'video_path', None):
                    loaded_video_viewers.append(viewer)
            except RuntimeError:
                continue

        if not loaded_video_viewers:
            return []

        # Apply loop state so each player's loop markers are current.
        for viewer in loaded_video_viewers:
            try:
                self._apply_loop_state_to_viewer_player(viewer)
            except Exception as e:
                print(f"[SYNC] Loop state apply warning: {e}")

        self._sync_coordinator = VideoSyncCoordinator(loaded_video_viewers, parent=self)
        self._sync_scope = str(scope or 'manual')
        self._sync_viewer_ids = {id(viewer) for viewer in loaded_video_viewers}
        self._sync_coordinator.start(reference_viewer=reference_viewer, paused=paused)
        return loaded_video_viewers

    def _create_floating_viewer_payload(
        self,
        target_index=None,
        *,
        proxy_image_list_model=None,
        initial_size_fraction: float | None = None,
        aspect_ratio_override: float | None = None,
    ) -> dict | None:
        """Build one floating viewer/window pair without placing or showing it yet."""
        if self._viewer_is_fullscreen(self.image_viewer):
            return None

        proxy_model = proxy_image_list_model or self.proxy_image_list_model
        source_viewer = self.get_active_viewer()
        source_video_state = self._capture_viewer_video_state(source_viewer)

        target_proxy_index = self._normalize_spawn_proxy_index(target_index, proxy_model)
        if not target_proxy_index.isValid():
            if proxy_model is self.proxy_image_list_model:
                target_proxy_index = self.image_list_selection_model.currentIndex()
        target_proxy_index = self._normalize_spawn_proxy_index(target_proxy_index, proxy_model)

        viewer = ImageViewer(proxy_model, is_spawned_viewer=True)
        viewer.marking_effects_controller = self.marking_effects_controller
        viewer.set_scene_padding(0)
        self._connect_floating_viewer(viewer)

        slot_id = self._next_floating_slot_id()
        self._floating_viewer_spawn_count += 1
        viewer.set_video_loop_persistence_scope(f"floating_{slot_id}")
        title = f"Viewer {slot_id}"
        window = FloatingViewerWindow(viewer, title, parent=self)
        if self._floating_viewer_stacking is not None:
            self._floating_viewer_stacking.watch(window)
        self._wall_layout.watch(window)
        window.slot_id = slot_id
        window.activated.connect(self._activate_floating_action_target)
        window.closing.connect(self._on_floating_viewer_closed)
        window.sync_video_requested.connect(
            lambda current_window=window: self.sync_video_playback_from_window(current_window)
        )
        window.realign_video_requested.connect(
            lambda current_window=window: self.realign_video_playback_from_window(current_window)
        )
        window.close_all_requested.connect(self.close_all_floating_viewers)
        window.compare_drag_started.connect(self._on_compare_drag_window_started)
        window.compare_drag_moved.connect(self._on_compare_drag_window_moved)
        window.compare_drag_released.connect(self._on_compare_drag_window_released)
        window.compare_drag_canceled.connect(self._on_compare_drag_window_canceled)
        window.compare_exit_requested.connect(self._on_compare_exit_requested)
        window.review_rank_requested.connect(
            lambda rank, current_viewer=viewer: self._apply_review_rank_from_viewer(current_viewer, rank)
        )
        window.review_flag_requested.connect(
            lambda flag_name, current_viewer=viewer: self._apply_review_flag_from_viewer(current_viewer, flag_name)
        )

        self._floating_viewers.append(window)

        target_row = target_proxy_index.row() if target_proxy_index.isValid() else -1
        target_col = target_proxy_index.column() if target_proxy_index.isValid() else 0
        spawn_w, spawn_h = self._get_initial_floating_size(
            target_proxy_index,
            aspect_ratio_override=aspect_ratio_override,
            size_fraction=initial_size_fraction,
        )
        window.resize(spawn_w, spawn_h)

        return {
            'window': window,
            'viewer': viewer,
            'target_row': int(target_row),
            'target_col': int(target_col),
            'target_proxy_index': QPersistentModelIndex(target_proxy_index),
            'proxy_image_list_model': proxy_model,
            'source_video_state': source_video_state,
        }

    def _deferred_load_floating_viewer_payload(self, payload: dict):
        """Load media into a spawned floating viewer after its window exists."""
        viewer = payload.get('viewer')
        target_row_raw = payload.get('target_row', -1)
        target_col_raw = payload.get('target_col', 0)
        target_row = -1 if target_row_raw is None else int(target_row_raw)
        target_col = 0 if target_col_raw is None else int(target_col_raw)
        source_video_state = payload.get('source_video_state')
        target_proxy_index = payload.get('target_proxy_index', QPersistentModelIndex())
        proxy_model = payload.get('proxy_image_list_model') or self.proxy_image_list_model
        defer_performance_refresh = bool(payload.get('defer_performance_refresh', False))

        try:
            if target_row < 0:
                return

            live_target = self._normalize_spawn_proxy_index(target_proxy_index, proxy_model)
            if not live_target.isValid():
                live_target = self._normalize_spawn_proxy_index(
                    proxy_model.index(target_row, target_col),
                    proxy_model,
                )
            if not live_target.isValid():
                return

            viewer.load_image(live_target)
            self._apply_inherited_video_state(viewer, source_video_state)
            if bool(getattr(viewer, '_selection_masonry_wall_has_video', False)):
                self._apply_selection_wall_shared_speed_to_viewer(viewer)
        except RuntimeError:
            return
        except Exception as e:
            print(f"[VIEWER] Deferred spawn-load warning: {e}")
        finally:
            if bool(getattr(viewer, '_selection_masonry_wall_viewer', False)):
                self._refresh_selection_wall_speed_overlay()
            if not defer_performance_refresh:
                self.refresh_video_controls_performance_profile()

    def spawn_floating_viewer_at(
        self,
        target_index=None,
        proxy_image_list_model=None,
        spawn_global_pos: QPoint | None = None,
        initial_size_fraction: float | None = None,
        clamp_to_screen: bool = False,
        geometry_override: QRect | None = None,
        raise_window: bool = True,
        activate_window: bool = True,
        set_active: bool = True,
        load_before_show: bool = False,
        defer_performance_refresh: bool = False,
    ):
        """Create a floating viewer for a specific index and optional global position."""
        payload = self._create_floating_viewer_payload(
            target_index,
            proxy_image_list_model=proxy_image_list_model,
            initial_size_fraction=initial_size_fraction,
        )
        if not payload:
            return None

        window = payload['window']
        viewer = payload['viewer']
        payload['defer_performance_refresh'] = bool(defer_performance_refresh)

        if isinstance(geometry_override, QRect) and geometry_override.isValid():
            window.setGeometry(geometry_override)
        elif spawn_global_pos is not None:
            target_top_left = spawn_global_pos - QPoint(window.width() // 2, window.height() // 2)
            if bool(clamp_to_screen):
                target_top_left = self._clamp_spawn_top_left_to_screen(
                    target_top_left,
                    window.size(),
                    anchor_global_pos=spawn_global_pos,
                )
            window.move(target_top_left)
        else:
            offset = 32 * ((self._floating_viewer_spawn_count - 1) % 8)
            top_left = self.mapToGlobal(self.rect().topLeft())
            window.move(top_left + QPoint(120 + offset, 90 + offset))

        if bool(load_before_show):
            try:
                window.ensurePolished()
            except Exception:
                pass
            self._deferred_load_floating_viewer_payload(payload)

        window.show()
        if bool(raise_window):
            window.raise_()
        if bool(activate_window):
            window.activateWindow()
        if bool(set_active):
            self._activate_floating_action_target(viewer)

        if not bool(load_before_show):
            QTimer.singleShot(
                0,
                lambda current_payload=payload: self._deferred_load_floating_viewer_payload(current_payload),
            )
        return window

    @Slot()
    def spawn_floating_viewer(self):
        """Create a new floating viewer for the current list selection."""
        self.spawn_floating_viewer_at()

    def _resolve_selection_masonry_wall_screen(
        self,
        anchor_global_pos: QPoint | None = None,
    ):
        """Pick the screen that should host a spawned masonry wall."""
        screen = None
        if isinstance(anchor_global_pos, QPoint):
            try:
                screen = QApplication.screenAt(anchor_global_pos)
            except Exception:
                screen = None

        if screen is None:
            try:
                viewport = self.image_list.list_view.viewport()
                if viewport is not None:
                    screen = QApplication.screenAt(
                        viewport.mapToGlobal(viewport.rect().center())
                    )
            except Exception:
                screen = None

        if screen is None:
            try:
                screen = self.screen() or QApplication.primaryScreen()
            except Exception:
                screen = QApplication.primaryScreen()
        return screen

    def _iter_rearrangeable_floating_media_windows(self) -> list[QWidget]:
        """Return alive floating media windows eligible for masonry rearrange."""
        live_floating: list[QWidget] = []
        for window in list(getattr(self, "_floating_viewers", [])):
            try:
                if window is None:
                    continue
                window.geometry()
                live_floating.append(window)
            except RuntimeError:
                continue
        self._floating_viewers = live_floating

        live_comparisons: list[QWidget] = []
        for window in list(getattr(self, "_comparison_windows", [])):
            try:
                if window is None or bool(getattr(window, "_closed", False)):
                    continue
                window.geometry()
                live_comparisons.append(window)
            except RuntimeError:
                continue
        self._comparison_windows = live_comparisons
        return live_floating + live_comparisons

    def _window_arrangement_rect(self, window: QWidget) -> QRect:
        """Return the most useful pre-arrange geometry for a floating window."""
        rect = QRect()
        try:
            if hasattr(window, "isMinimized") and window.isMinimized():
                normal_rect = window.normalGeometry() if hasattr(window, "normalGeometry") else QRect()
                if isinstance(normal_rect, QRect) and normal_rect.isValid():
                    rect = QRect(normal_rect)
        except Exception:
            rect = QRect()
        if not rect.isValid():
            try:
                rect = QRect(window.geometry())
            except Exception:
                rect = QRect()
        if not rect.isValid():
            try:
                rect = QRect(0, 0, max(1, int(window.width())), max(1, int(window.height())))
            except Exception:
                rect = QRect(0, 0, 640, 480)
        return rect

    def _window_arrangement_aspect_ratio(self, window: QWidget) -> float:
        """Use the current window shape as the masonry aspect-ratio hint."""
        rect = self._window_arrangement_rect(window)
        width = max(1, int(rect.width()))
        height = max(1, int(rect.height()))
        return float(width) / float(height)

    def _snapshot_viewer_arrangement_state(self, viewer: ImageViewer) -> dict | None:
        """Capture zoom/pan state so a geometry rearrange can restore the current view."""
        try:
            view = getattr(viewer, "view", None)
            scene = getattr(viewer, "scene", None)
            if view is None or scene is None:
                return None
            viewport = view.viewport()
            viewport_rect = viewport.rect() if viewport is not None else QRect()
            scene_rect = scene.sceneRect()
            try:
                current_scale = abs(float(view.transform().m11()))
            except Exception:
                current_scale = 1.0
            if current_scale <= 0.0:
                current_scale = 1.0
            focus_scene_pos = scene_rect.center()
            try:
                if viewport_rect.isValid():
                    focus_scene_pos = view.mapToScene(viewport_rect.center())
            except Exception:
                focus_scene_pos = scene_rect.center()
            return {
                "zoom_to_fit": bool(getattr(viewer, "is_zoom_to_fit", True)),
                "scale": float(current_scale),
                "viewport_width": max(1, int(viewport_rect.width())),
                "viewport_height": max(1, int(viewport_rect.height())),
                "focus_scene_pos": QPointF(focus_scene_pos),
            }
        except RuntimeError:
            return None
        except Exception:
            return None

    def _restore_viewer_arrangement_state(
        self,
        viewer: ImageViewer,
        state: dict | None,
        *,
        allow_fit_restore: bool,
    ):
        """Restore a viewer after a masonry rearrange using the new viewport size."""
        if not state:
            return
        try:
            zoom_to_fit = bool(state.get("zoom_to_fit", True))
            if zoom_to_fit:
                if allow_fit_restore and hasattr(viewer, "zoom_fit"):
                    viewer.zoom_fit()
                return

            view = getattr(viewer, "view", None)
            if view is None:
                return
            viewport = view.viewport()
            viewport_rect = viewport.rect() if viewport is not None else QRect()
            new_w = max(1, int(viewport_rect.width()))
            new_h = max(1, int(viewport_rect.height()))
            old_w = max(1, int(state.get("viewport_width", new_w)))
            old_h = max(1, int(state.get("viewport_height", new_h)))
            scale_ratio = min(float(new_w) / float(old_w), float(new_h) / float(old_h))
            if scale_ratio <= 0.0:
                scale_ratio = 1.0

            target_scale = float(state.get("scale", 1.0) or 1.0) * scale_ratio
            target_scale = max(1e-6, min(64.0, target_scale))
            apply_zoom = getattr(viewer, "_apply_uniform_zoom_scale", None)
            if callable(apply_zoom):
                apply_zoom(
                    target_scale,
                    zoom_to_fit_state=False,
                    focus_scene_pos=state.get("focus_scene_pos"),
                    anchor_view_pos=viewport_rect.center(),
                )
        except RuntimeError:
            return
        except Exception:
            return

    def _snapshot_window_arrangement_state(self, window: QWidget) -> dict:
        """Capture the state needed to rearrange a floating media window in-place."""
        viewer_states = []
        allow_fit_restore = not _is_media_comparison_widget(window)
        candidate_viewers = []
        try:
            if isinstance(window, FloatingViewerWindow):
                candidate_viewers = [window.viewer]
            elif _is_media_comparison_widget(window):
                getter = getattr(window, "_active_viewers", None)
                candidate_viewers = getter() if callable(getter) else []
        except RuntimeError:
            candidate_viewers = []
        except Exception:
            candidate_viewers = []

        for viewer in candidate_viewers:
            state = self._snapshot_viewer_arrangement_state(viewer)
            if state is not None:
                viewer_states.append((viewer, state))
        return {
            "allow_fit_restore": bool(allow_fit_restore),
            "viewer_states": viewer_states,
        }

    def _resolve_floating_media_arrangement_screen(self, windows: list[QWidget]):
        """Choose the destination screen for the floating-window masonry rearrange."""
        active_window = QApplication.activeWindow()
        candidate_windows = []
        if active_window in windows:
            candidate_windows.append(active_window)
        for window in windows:
            try:
                if bool(window.isActiveWindow()) and window not in candidate_windows:
                    candidate_windows.append(window)
            except Exception:
                continue

        for window in candidate_windows:
            try:
                rect = self._window_arrangement_rect(window)
                screen = QApplication.screenAt(rect.center())
                if screen is not None:
                    return screen
            except Exception:
                continue
        return self._resolve_selection_masonry_wall_screen(QCursor.pos())

    def _floating_viewer_wall_gap_px(self) -> int:
        """Return the configured gap for floating-window masonry layouts."""
        try:
            gap = int(
                settings.value(
                    'floating_viewer_wall_gap_px',
                    DEFAULT_SETTINGS.get('floating_viewer_wall_gap_px', 6),
                    type=int,
                )
            )
        except Exception:
            gap = int(DEFAULT_SETTINGS.get('floating_viewer_wall_gap_px', 6) or 6)
        return max(0, min(64, gap))

    def _floating_viewer_wall_horizontal_alignment(self) -> str:
        """Return the configured horizontal alignment for floating masonry walls."""
        try:
            value = str(
                settings.value(
                    'floating_viewer_wall_alignment',
                    DEFAULT_SETTINGS.get('floating_viewer_wall_alignment', 'Top center'),
                    type=str,
                )
                or ''
            ).strip().lower().replace(' ', '_')
        except Exception:
            value = str(DEFAULT_SETTINGS.get('floating_viewer_wall_alignment', 'Top center') or 'Top center').strip().lower().replace(' ', '_')
        mapping = {
            'top_left': 'left',
            'left': 'left',
            'top_right': 'right',
            'right': 'right',
            'top_center': 'center',
            'center': 'center',
        }
        return mapping.get(value, 'center')

    def _window_screen_order_sort_key(self, window: QWidget) -> tuple[int, int, int, int]:
        """Sort windows by current on-screen order from top-left to bottom-right."""
        rect = self._window_arrangement_rect(window)
        return (
            int(rect.top()),
            int(rect.left()),
            int(rect.height()),
            int(rect.width()),
        )

    def _floating_viewer_rearrange_preserve_screen_order(self) -> bool:
        """Return whether floating-window rearrange should preserve screen order."""
        try:
            return bool(
                settings.value(
                    'floating_viewer_rearrange_preserve_screen_order',
                    DEFAULT_SETTINGS.get('floating_viewer_rearrange_preserve_screen_order', True),
                    type=bool,
                )
            )
        except Exception:
            return bool(DEFAULT_SETTINGS.get('floating_viewer_rearrange_preserve_screen_order', True))

    def arrange_floating_windows_as_masonry(
        self,
        *,
        preserve_screen_order: bool | None = None,
    ):
        """Repack all open floating media windows into one masonry layout."""
        windows = self._iter_rearrangeable_floating_media_windows()
        if not windows:
            return []

        if preserve_screen_order is None:
            preserve_screen_order = self._floating_viewer_rearrange_preserve_screen_order()
        if preserve_screen_order:
            windows = sorted(windows, key=self._window_screen_order_sort_key)

        screen = self._resolve_floating_media_arrangement_screen(windows)
        available_geometry = (
            screen.availableGeometry()
            if screen is not None else QRect(80, 80, max(640, self.width()), max(480, self.height()))
        )
        outer_margin = self._floating_viewer_wall_gap_px()
        layout_rect = available_geometry.adjusted(outer_margin, outer_margin, -outer_margin, -outer_margin)
        if not layout_rect.isValid():
            layout_rect = QRect(80, 80, max(640, self.width()), max(480, self.height()))

        rects = self._wall_layout.plan_existing(
            windows, layout_rect, preserve_order=preserve_screen_order)
        if not rects:
            self._wall_layout.show_message(
                'These sizes do not fit. Enable automatic sizing or release kept window sizes.')
            return []

        active_window = None
        app_active_window = QApplication.activeWindow()
        if app_active_window in windows:
            active_window = app_active_window
        if active_window is None:
            for window in windows:
                try:
                    if bool(window.isActiveWindow()):
                        active_window = window
                        break
                except Exception:
                    continue
        if active_window is None:
            active_window = windows[0]

        arranged_entries = []
        for window, target_rect in zip(windows, rects):
            arranged_entries.append(
                {
                    "window": window,
                    "target_rect": QRect(target_rect),
                    "state": self._snapshot_window_arrangement_state(window),
                }
            )

        for entry in arranged_entries:
            window = entry["window"]
            target_rect = entry["target_rect"]
            try:
                if hasattr(window, "isMinimized") and window.isMinimized():
                    window.showNormal()
                elif not bool(window.isVisible()):
                    window.show()
                window.setGeometry(target_rect)
            except RuntimeError:
                continue
            except Exception:
                continue

        def _restore_after_arrange():
            for entry in arranged_entries:
                state = entry["state"] or {}
                allow_fit_restore = bool(state.get("allow_fit_restore", True))
                for viewer, viewer_state in state.get("viewer_states", []):
                    self._restore_viewer_arrangement_state(
                        viewer,
                        viewer_state,
                        allow_fit_restore=allow_fit_restore,
                    )
            self._clear_selection_masonry_wall_state(stop_sync=True)
            for entry in arranged_entries:
                window = entry["window"]
                if isinstance(window, FloatingViewerWindow):
                    self._mark_floating_window_as_selection_masonry_wall(
                        window,
                        enable_review_slots=False,
                    )
                elif _is_media_comparison_widget(window):
                    try:
                        active_viewers = window._active_viewers()
                    except Exception:
                        active_viewers = []
                    try:
                        window._selection_masonry_wall_window = True
                        window._selection_masonry_wall_has_video = any(
                            bool(getattr(self._current_viewer_image(viewer), 'is_video', False))
                            or bool(getattr(viewer, '_is_video_loaded', False))
                            for viewer in active_viewers
                            if viewer is not None
                        )
                    except Exception:
                        pass
            self._set_selection_masonry_wall_controls_enabled(False)
            self._refresh_selection_wall_speed_overlay()
            try:
                if active_window is not None:
                    active_window.raise_()
                    active_window.activateWindow()
                    if isinstance(active_window, FloatingViewerWindow):
                        self._activate_floating_action_target(active_window.viewer)
                    elif _is_media_comparison_widget(active_window):
                        getter = getattr(active_window, "_active_viewers", None)
                        active_viewers = getter() if callable(getter) else []
                        if active_viewers:
                            self.set_active_viewer(active_viewers[0])
            except Exception:
                pass
            self.refresh_video_controls_performance_profile()

        QTimer.singleShot(0, self, _restore_after_arrange)
        return windows

    @Slot()
    def arrange_all_floating_windows_as_masonry(self):
        """Default floating-window masonry rearrange command."""
        return self.arrange_floating_windows_as_masonry(preserve_screen_order=None)

    def _bootstrap_selection_wall_video_sync(
        self,
        viewer_infos: list[dict],
        *,
        token: int,
        attempt: int = 0,
    ):
        """Start sync/playback once the spawned wall videos finish loading."""
        if token != int(getattr(self, '_selection_wall_sync_token', 0) or 0):
            return
        if not bool(getattr(self, '_selection_wall_controls_active', False)):
            return

        live_infos = []
        loaded_video_viewers = []
        pending_video = False

        for info in viewer_infos:
            viewer = info.get('viewer')
            window = info.get('window')
            try:
                if viewer is None or window is None:
                    continue
                if not window.isVisible():
                    continue
            except RuntimeError:
                continue

            live_infos.append(info)
            if not bool(info.get('is_video', False)):
                continue

            try:
                if getattr(viewer, '_is_video_loaded', False) and getattr(viewer.video_player, 'video_path', None):
                    self._apply_selection_wall_shared_speed_to_viewer(viewer)
                    loaded_video_viewers.append(viewer)
                else:
                    pending_video = True
            except RuntimeError:
                continue

        if pending_video and attempt < 40:
            QTimer.singleShot(
                150,
                lambda infos=list(live_infos), current_token=token, next_attempt=attempt + 1: (
                    self._bootstrap_selection_wall_video_sync(
                        infos,
                        token=current_token,
                        attempt=next_attempt,
                    )
                ),
            )
            return

        if len(loaded_video_viewers) >= 2:
            self._start_video_sync_for_viewers(loaded_video_viewers, scope='selection_wall')
            return

        if len(loaded_video_viewers) == 1:
            try:
                loaded_video_viewers[0].video_player.play()
            except Exception:
                pass

    @Slot()
    def open_selection_masonry_wall(
        self,
        selected_indices=None,
        *,
        anchor_global_pos: QPoint | None = None,
        current_index=None,
    ):
        """Open the current selection as a masonry wall of floating viewers."""
        selected_proxy_model = None
        proxy_indices = []
        seen_rows = set()

        candidates = selected_indices
        if candidates is None:
            selector = getattr(self.image_list.list_view, 'get_selected_proxy_indices', None)
            if callable(selector):
                try:
                    candidates = selector()
                except Exception:
                    candidates = None
        if candidates is None:
            candidates = []

        for index_like in candidates:
            candidate_model = None
            try:
                model = index_like.model()
                if model is not None and hasattr(model, "sourceModel") and hasattr(model, "mapFromSource"):
                    candidate_model = model
            except Exception:
                candidate_model = None
            if selected_proxy_model is None and candidate_model is not None:
                selected_proxy_model = candidate_model
            proxy_index = self._normalize_spawn_proxy_index(
                index_like,
                proxy_model=selected_proxy_model or candidate_model,
            )
            if not proxy_index.isValid():
                continue
            row = int(proxy_index.row())
            if row in seen_rows:
                continue
            seen_rows.add(row)
            proxy_indices.append(proxy_index)

        if not proxy_indices:
            return []
        selected_proxy_model = selected_proxy_model or proxy_indices[0].model()
        if len(proxy_indices) == 1:
            single_window = self.spawn_floating_viewer_at(
                target_index=proxy_indices[0],
                proxy_image_list_model=selected_proxy_model,
                spawn_global_pos=anchor_global_pos,
                clamp_to_screen=True,
            )
            return [single_window] if single_window is not None else []

        self._clear_selection_masonry_wall_state(stop_sync=True)
        self._pause_main_viewer_for_selection_wall()

        screen = self._resolve_selection_masonry_wall_screen(anchor_global_pos)
        available_geometry = (
            screen.availableGeometry()
            if screen is not None else QRect(80, 80, max(640, self.width()), max(480, self.height()))
        )
        outer_margin = self._floating_viewer_wall_gap_px()
        layout_rect = available_geometry.adjusted(outer_margin, outer_margin, -outer_margin, -outer_margin)
        if not layout_rect.isValid():
            layout_rect = QRect(80, 80, max(640, self.width()), max(480, self.height()))

        rects = self._wall_layout.plan_initial(
            [self._get_image_aspect_ratio_for_index(index) or 1.0 for index in proxy_indices],
            layout_rect,
        )
        if not rects:
            self._wall_layout.show_message('Too many windows to fit on this screen.')
            return []

        spawned_infos = []
        current_index = self._normalize_spawn_proxy_index(
            current_index if current_index is not None else proxy_indices[0],
            proxy_model=selected_proxy_model,
        )
        focus_window = None

        for item_index, (proxy_index, window_rect) in enumerate(zip(proxy_indices, rects)):
            image = proxy_index.data(Qt.ItemDataRole.UserRole)
            window = self.spawn_floating_viewer_at(
                target_index=proxy_index,
                proxy_image_list_model=selected_proxy_model,
                geometry_override=window_rect,
                raise_window=False,
                activate_window=False,
                set_active=False,
                load_before_show=False,
                defer_performance_refresh=True,
            )
            if window is None:
                continue
            self._mark_floating_window_as_selection_masonry_wall(
                window,
                has_video=bool(getattr(image, 'is_video', False)),
                enable_review_slots=True,
            )

            info = {
                'window': window,
                'viewer': window.viewer,
                'is_video': bool(getattr(image, 'is_video', False)),
                'row': int(proxy_index.row()),
            }
            spawned_infos.append(info)
            if focus_window is None and current_index.isValid() and int(current_index.row()) == int(proxy_index.row()):
                focus_window = window

        if not spawned_infos:
            return []

        if focus_window is None:
            focus_window = spawned_infos[0]['window']

        try:
            focus_window.raise_()
            focus_window.activateWindow()
            self._activate_floating_action_target(focus_window.viewer)
        except Exception:
            pass

        self._selection_wall_controls_active = True
        self._selection_wall_sync_token = int(getattr(self, '_selection_wall_sync_token', 0) or 0) + 1
        self._refresh_selection_wall_speed_overlay()
        if any(bool(info.get('is_video', False)) for info in spawned_infos):
            QTimer.singleShot(
                120,
                lambda infos=list(spawned_infos), token=self._selection_wall_sync_token: (
                    self._bootstrap_selection_wall_video_sync(
                        infos,
                        token=token,
                        attempt=0,
                    )
                ),
            )

        QTimer.singleShot(0, self.refresh_video_controls_performance_profile)

        return [info['window'] for info in spawned_infos]

    def spawn_media_comparison_from_indices(
        self,
        target_index: QModelIndex,
        source_index: QModelIndex,
        reference_widget=None,
    ) -> QWidget | None:
        """Spawn an A/B comparison window for two media indices."""
        from widgets.media_comparison_widget import MediaComparisonWidget

        def _proxy_model_for_compare_index(index_like):
            try:
                model = index_like.model()
                if model is not None and hasattr(model, "sourceModel") and hasattr(model, "mapToSource"):
                    return model
            except Exception:
                pass
            return None

        target_proxy = self._normalize_spawn_proxy_index(
            target_index,
            proxy_model=_proxy_model_for_compare_index(target_index),
        )
        source_proxy = self._normalize_spawn_proxy_index(
            source_index,
            proxy_model=_proxy_model_for_compare_index(source_index),
        )
        if not target_proxy.isValid() or not source_proxy.isValid():
            return None
        if self._compare_pair_kind(source_proxy, target_proxy) is None:
            return None

        comp_widget = MediaComparisonWidget(
            target_proxy,
            source_proxy,
            target_proxy.model() or self.proxy_image_list_model,
            parent=self,
        )

        target_size = None
        target_top_left = None
        if reference_widget is not None:
            try:
                target_size = reference_widget.size()
                target_top_left = reference_widget.mapToGlobal(QPoint(0, 0))
            except Exception:
                target_size = None
                target_top_left = None

        if target_size is not None:
            comp_widget.resize(max(400, int(target_size.width())), max(300, int(target_size.height())))
        else:
            comp_widget.resize(960, 640)

        if target_top_left is not None:
            comp_widget.move(target_top_left)
        else:
            top_left = self.mapToGlobal(self.rect().topLeft())
            comp_widget.move(top_left + QPoint(140, 100))

        self._comparison_windows.append(comp_widget)
        self._wall_layout.watch(comp_widget)
        comp_widget.closing.connect(lambda: self._on_media_comparison_closed(comp_widget))
        comp_widget.show()
        comp_widget.raise_()
        comp_widget.activateWindow()

        def _after_spawn():
            try:
                self.refresh_video_controls_performance_profile()
            except Exception:
                pass

        QTimer.singleShot(0, _after_spawn)
        return comp_widget

    def _on_media_comparison_closed(self, comp_widget: QWidget):
        closed_viewers = []
        try:
            closed_viewers = list(comp_widget.viewers())
        except Exception:
            closed_viewers = []
        had_video_resource = False

        remaining = []
        for window in list(getattr(self, "_comparison_windows", [])):
            try:
                if window is comp_widget:
                    continue
                remaining.append(window)
            except RuntimeError:
                continue
        self._comparison_windows = remaining

        for viewer in closed_viewers:
            try:
                had_video_resource = had_video_resource or bool(getattr(viewer, '_is_video_loaded', False))
            except RuntimeError:
                pass
            self._video_controls_pending_updates.pop(viewer, None)
            self._video_controls_last_dispatch_at.pop(viewer, None)
            self._hud_playback_last_frame_ts.pop(viewer, None)

        if not bool(getattr(self, '_bulk_closing_floating_viewers', False)):
            if had_video_resource:
                self._schedule_deferred_viewer_gc()
            self.refresh_video_controls_performance_profile()

    @Slot()
    def close_all_floating_viewers(self):
        """Close all spawned floating viewers."""
        windows_to_close = []
        seen_ids = set()

        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                key = id(window)
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                windows_to_close.append(window)
            except RuntimeError:
                continue
        for window in list(getattr(self, '_comparison_windows', [])):
            try:
                key = id(window)
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                windows_to_close.append(window)
            except RuntimeError:
                continue

        if not windows_to_close:
            try:
                self.set_active_viewer(self.image_viewer)
            except Exception:
                pass
            self._refresh_selection_wall_speed_overlay()
            self.refresh_video_controls_performance_profile()
            return

        if bool(getattr(self, '_main_window_closing', False)):
            self._bulk_close_timer.stop()
            self._bulk_close_pending_windows.clear()
            self._bulk_closing_floating_viewers = True
            self.cancel_compare_drag()
            self._stop_active_sync_coordinator()
            self._floating_viewers = []
            self._comparison_windows = []
            for window in windows_to_close:
                try:
                    window.setProperty('_bulk_close_mode', True)
                except Exception:
                    pass
                self._cleanup_window_viewer_for_shutdown(window)
                try:
                    window.hide()
                except Exception:
                    pass
                try:
                    window.close()
                except Exception:
                    pass
            self._bulk_closing_floating_viewers = False
            self._bulk_close_gc_pending = False
            return

        self._bulk_closing_floating_viewers = True
        self.cancel_compare_drag()
        self._stop_active_sync_coordinator()
        self._floating_viewers = []
        self._comparison_windows = []

        for window in windows_to_close:
            try:
                window.setProperty('_bulk_close_mode', True)
            except Exception:
                pass
            try:
                window.hide()
            except RuntimeError:
                continue
            self._bulk_close_pending_windows.append(window)

        self._bulk_close_gc_pending = True
        try:
            self.set_active_viewer(self.image_viewer)
        except Exception:
            pass
        self._refresh_selection_wall_speed_overlay()
        self.refresh_video_controls_performance_profile()
        if not self._bulk_close_timer.isActive():
            self._bulk_close_timer.start()

    def _drain_bulk_close_queue(self):
        processed = 0
        while self._bulk_close_pending_windows and processed < 2:
            window = self._bulk_close_pending_windows.popleft()
            processed += 1
            try:
                window.close()
            except RuntimeError:
                continue
            except Exception:
                continue

        if self._bulk_close_pending_windows:
            return

        self._bulk_close_timer.stop()
        self._bulk_closing_floating_viewers = False
        self._refresh_selection_wall_speed_overlay()
        self.refresh_video_controls_performance_profile()
        if self._bulk_close_gc_pending:
            self._bulk_close_gc_pending = False
            QTimer.singleShot(0, gc.collect)

    def _schedule_deferred_viewer_gc(self, delay_ms: int = 500):
        """Coalesce non-urgent viewer GC so close events stay responsive."""
        if self._deferred_viewer_gc_pending:
            return
        self._deferred_viewer_gc_pending = True

        def _collect():
            self._deferred_viewer_gc_pending = False
            if bool(getattr(self, '_bulk_closing_floating_viewers', False)):
                self._bulk_close_gc_pending = True
                return
            try:
                gc.collect()
            except Exception:
                pass

        QTimer.singleShot(max(0, int(delay_ms)), _collect)

    def _on_floating_viewer_closed(self, viewer: ImageViewer):
        """Cleanup when one floating viewer is closed."""
        remaining = []
        for window in list(getattr(self, '_floating_viewers', [])):
            try:
                if window.viewer is viewer:
                    continue
                remaining.append(window)
            except RuntimeError:
                continue
        self._floating_viewers = remaining
        source = self._compare_drag_source if isinstance(self._compare_drag_source, dict) else {}
        target = self._compare_drag_last_target if isinstance(self._compare_drag_last_target, dict) else {}
        if source.get("viewer") is viewer or target.get("viewer") is viewer:
            self.cancel_compare_drag()

        if self._sync_coordinator is not None and not bool(getattr(self, '_bulk_closing_floating_viewers', False)):
            if (
                self._sync_scope == 'selection_wall'
                and bool(getattr(viewer, '_selection_masonry_wall_viewer', False))
            ):
                self._remove_viewer_from_selection_wall_sync(viewer)
            else:
                self._stop_active_sync_coordinator()

        bulk_close_mode = bool(getattr(self, '_bulk_closing_floating_viewers', False))
        had_video_resource = False
        try:
            player = getattr(viewer, 'video_player', None)
            had_video_resource = bool(
                getattr(viewer, '_is_video_loaded', False)
                or (player is not None and getattr(player, 'video_path', None))
            )
            if player is not None:
                player.cleanup(force_gc=False)
        except Exception as e:
            print(f"[VIEWER] Floating viewer cleanup warning: {e}")
        self._video_controls_pending_updates.pop(viewer, None)
        self._video_controls_last_dispatch_at.pop(viewer, None)
        self._hud_playback_last_frame_ts.pop(viewer, None)

        if had_video_resource and not bulk_close_mode:
            self._schedule_deferred_viewer_gc()

        if (
            getattr(self, '_active_viewer', None) is viewer
            and not bulk_close_mode
        ):
            self.set_active_viewer(self.image_viewer)
        if not bulk_close_mode:
            self._refresh_selection_wall_speed_overlay()
            self.refresh_video_controls_performance_profile()

    @Slot()
    def zoom(self, factor):
        toolbar_mgr = self.toolbar_manager
        if toolbar_mgr.zoom_fit_best_action is None:
            return
        if factor < 0:
            toolbar_mgr.zoom_fit_best_action.setChecked(True)
            toolbar_mgr.zoom_original_action.setChecked(False)
        elif factor == 1.0:
            toolbar_mgr.zoom_fit_best_action.setChecked(False)
            toolbar_mgr.zoom_original_action.setChecked(True)
        else:
            toolbar_mgr.zoom_fit_best_action.setChecked(False)
            toolbar_mgr.zoom_original_action.setChecked(False)

    @Slot()
    def cycle_active_viewer_zoom_follow_mode(self):
        target = self.get_active_viewer()
        try:
            target.clear_saved_double_click_detail_zoom()
            target.cycle_zoom_follow_mode()
        except Exception:
            return
        self.sync_zoom_follow_mode_button(target)

    @Slot()
    def cycle_main_viewer_zoom_follow_mode(self):
        target = self.image_viewer
        try:
            target.clear_saved_double_click_detail_zoom()
            target.cycle_zoom_follow_mode()
        except Exception:
            return
        self.sync_zoom_follow_mode_button(target)

    def sync_zoom_follow_mode_button(self, viewer: ImageViewer | None = None):
        toolbar_mgr = getattr(self, 'toolbar_manager', None)
        if toolbar_mgr is None:
            return
        updater = getattr(toolbar_mgr, 'set_zoom_follow_mode_button', None)
        if not callable(updater):
            return

        target = viewer or self.image_viewer
        if target is not self.image_viewer:
            return
        mode = 'default'
        try:
            mode_getter = getattr(target, 'get_zoom_follow_mode', None)
            if callable(mode_getter):
                mode = mode_getter()
        except Exception:
            mode = 'default'
        updater(mode)

    def load_directory(self, path: Path, select_index: int = 0,
                       save_path_to_settings: bool = False,
                       select_path: str | None = None,
                       load_options: LimitedLoadOptions | None = None,
                       force_background_validation: bool = False):
        if self.image_list_model._directory_load_in_progress:
            return
        previous_directory = self.directory_path
        previous_options = self._current_directory_load_options
        previous_restore_path = getattr(self, '_directory_restore_selection_path', None)
        previous_model_view = {
            name: getattr(self.image_list_model, name)
            for name in ('_sort_field', '_sort_dir', '_media_type_sql')
        }
        ui_load_started_at = time.perf_counter()

        def _log_ui_load_stage(label: str):
            elapsed_ms = (time.perf_counter() - ui_load_started_at) * 1000.0
            print(f"[LOAD] {label}: {elapsed_ms:.0f}ms")

        self._load_session_id += 1
        load_session_id = self._load_session_id
        resolved_path = path.resolve()
        effective_load_options = load_options
        if (
            effective_load_options is None
            and self._startup_limited_scope_remaining > 0
            and self._startup_load_options is not None
        ):
            effective_load_options = self._startup_load_options
            self._startup_limited_scope_remaining = max(0, self._startup_limited_scope_remaining - 1)
            print(
                "[STARTUP] Applying startup limited folder view to restored browser: "
                f"{self._startup_load_options.describe()}"
            )
        self._current_directory_load_options = (
            effective_load_options.normalized()
            if isinstance(effective_load_options, LimitedLoadOptions)
            else None
        )
        # Capture folder restore target before model/filter churn can emit
        # transient currentChanged signals and overwrite the saved selection.
        if not select_path and self._current_directory_load_options is None:
            folder_saved_path = self._get_folder_last_selected_path(resolved_path)
            if folder_saved_path:
                select_path = folder_saved_path
        self._directory_restore_selection_path = str(select_path) if select_path else None

        # Apply the saved folder view before the model queues its first page.
        # Replaying sort/media state after pagination starts can discard that
        # background request and synchronously rebuild up to three pages on the
        # UI thread, freezing the freshly shown window.
        self._apply_folder_view_preferences(resolved_path)
        if self._current_directory_load_options is None:
            startup_sort = str(self.image_list.sort_combo_box.currentText() or 'Default')
            startup_sort_field, startup_sort_dir = self._ui_sort_to_db_sort(startup_sort)
            self.image_list_model._sort_field = startup_sort_field
            self.image_list_model._sort_dir = startup_sort_dir
        startup_media_type = str(
            self.image_list.media_type_combo_box.currentText() or 'All'
        )
        self.image_list_model.set_media_type_filter(startup_media_type)

        loaded = self.image_list_model.load_directory(
            path,
            load_options=self._current_directory_load_options,
            force_background_validation=force_background_validation,
            validate_media_path=Path(select_path) if select_path else None,
        )
        if loaded is False or self._main_window_closing:
            self.directory_path = previous_directory
            self._current_directory_load_options = previous_options
            self._directory_restore_selection_path = previous_restore_path
            for name, value in previous_model_view.items():
                setattr(self.image_list_model, name, value)
            if previous_directory is not None and not self._main_window_closing:
                self._apply_folder_view_preferences(previous_directory)
            self._update_main_window_title()
            return
        self.directory_path = resolved_path
        self._update_main_window_title()
        if save_path_to_settings:
            self._session_settings_set_value('directory_path', str(self.directory_path))
            self._add_to_recent_directories(str(self.directory_path))
        _log_ui_load_stage('model-bootstrap-returned')
        self.image_list.filter_line_edit.clear()
        # self.all_tags_editor.filter_line_edit.clear() # Keeping this

        # Track unfiltered total right after load to detect media-filter empty states.
        source_total_before_media_filter = (
            int(getattr(self.image_list_model, '_total_count', 0) or 0)
            if getattr(self.image_list_model, '_paginated_mode', False)
            else int(self.image_list_model.rowCount())
        )

        # Apply persisted media type filter (All/Images/Videos) for this folder.
        # Must call delayed_filter() directly — clear() above won't fire
        # textChanged if the field was already empty (e.g. on startup).
        media_type = self.image_list.media_type_combo_box.currentText()
        self.proxy_image_list_model.set_media_type_filter(media_type)
        self.delayed_filter()
        _log_ui_load_stage('filters-applied')
        # Folder-load fallback only: if persisted media filter empties results
        # on a non-empty folder, reset to All to avoid "looks stuck" confusion.
        if (media_type != 'All'
                and source_total_before_media_filter > 0
                and self.proxy_image_list_model.rowCount() == 0):
            print(f"[MEDIA] Persisted filter '{media_type}' returned 0 items on folder load; resetting to 'All'")
            self.image_list.media_type_combo_box.setCurrentText('All')

        # Apply saved sort order after loading unless the startup load explicitly
        # requested one.
        if (
            self._current_directory_load_options is not None
            and self._current_directory_load_options.ui_sort_label
        ):
            sort_text = self._current_directory_load_options.ui_sort_label
            self.image_list.set_sort_state(
                sort_text,
                self._current_directory_load_options.sort_dir,
                preserve_selection=False,
                apply_sort=not self._model_already_matches_ui_sort(sort_text),
                emit_signal=False,
                reapply_sort=False,
            )
        else:
            saved_sort = self.image_list.sort_combo_box.currentText()
            if saved_sort:
                if self._model_already_matches_ui_sort(saved_sort):
                    self.image_list.set_sort_state(
                        saved_sort,
                        preserve_selection=False,
                        apply_sort=False,
                        emit_signal=False,
                        reapply_sort=False,
                    )
                else:
                    self.image_list._on_sort_changed(saved_sort, preserve_selection=False)
        _log_ui_load_stage('sort-state-ready')
        self._save_folder_view_preferences()

        # A full reload already checks additions and removals. Starting another
        # additions check here can reload again before that validation runs.
        if self._current_directory_load_options is not None and not force_background_validation:
            self._schedule_auto_refresh_new_media_after_limited_load(
                load_session_id=load_session_id,
            )
            
        # Try to restore selection by path (more robust)
        self._restore_global_rank = -1
        if select_path:
            restore_path = Path(select_path)
            if (
                getattr(self.image_list_model, '_paginated_mode', False)
                and hasattr(self.image_list_model, 'get_loaded_row_for_path')
            ):
                loaded_row = self.image_list_model.get_loaded_row_for_path(restore_path)
                if loaded_row >= 0:
                    self._restore_global_rank = self.image_list_model.get_global_index_for_row(loaded_row)
                    src_idx = self.image_list_model.index(loaded_row, 0)
                    proxy_idx = self.proxy_image_list_model.mapFromSource(src_idx)
                    if proxy_idx.isValid():
                        select_index = proxy_idx.row()
                else:
                    self._request_async_recenter(
                        select_path=select_path,
                        sort_text=str(self.image_list.sort_combo_box.currentText() or ''),
                    )
            if self._restore_global_rank < 0 and not getattr(self.image_list_model, '_paginated_mode', False):
                src_row = self.image_list_model.get_index_for_path(restore_path)
                if src_row != -1:
                    # Store global rank for scroll restore (local rows shift as pages load)
                    self._restore_global_rank = self.image_list_model.get_global_index_for_row(src_row)
                    # Map source row to proxy index (considering filter/sort)
                    src_idx = self.image_list_model.index(src_row, 0)
                    proxy_idx = self.proxy_image_list_model.mapFromSource(src_idx)
                    if proxy_idx.isValid():
                        select_index = proxy_idx.row()
                        print(f"[RESTORE] Restored selection from path: {select_path} (Row {select_index})")

        # Clear the current index first to make sure that the `currentChanged`
        # signal is emitted even if the image at the index is already selected.
        self.image_list_selection_model.clearSelection()
        self.image_list_selection_model.clearCurrentIndex()
        selected_index = self.proxy_image_list_model.index(select_index, 0)
        view = self.image_list.list_view
        source_model = self.image_list_model
        _restore_global_rank = getattr(self, '_restore_global_rank', -1)
        view._selected_global_index = _restore_global_rank if _restore_global_rank >= 0 else None
        view._resize_anchor_page = None
        view._resize_anchor_target_global = None
        view._resize_anchor_until = 0.0

        def _fresh_view_index(index: QModelIndex) -> QModelIndex:
            """Re-resolve row against current model to avoid stale QModelIndex crashes."""
            model = view.model()
            if model is None or not index.isValid():
                return QModelIndex()
            if index.model() is not model:
                return QModelIndex()
            row = index.row()
            if row < 0 or row >= model.rowCount():
                return QModelIndex()
            return model.index(row, 0)

        def _set_current_and_select(index: QModelIndex) -> QModelIndex:
            """Keep current index and selected row synchronized."""
            fresh = _fresh_view_index(index)
            if not fresh.isValid():
                sel_model = view.selectionModel()
                if sel_model is not None:
                    sel_model.clearSelection()
                    sel_model.clearCurrentIndex()
                return QModelIndex()
            sel_model = view.selectionModel()
            if sel_model is not None:
                sel_model.setCurrentIndex(
                    fresh,
                    QItemSelectionModel.SelectionFlag.ClearAndSelect,
                )
            else:
                view.setCurrentIndex(fresh)
            return fresh

        is_paginated_strict = (
            getattr(source_model, '_paginated_mode', False)
            and hasattr(view, '_use_local_anchor_masonry')
            and view._use_local_anchor_masonry(source_model)
        )
        if is_paginated_strict and _restore_global_rank >= 0:
            self._restore_in_progress = True
            self._restore_target_global_rank = int(_restore_global_rank)
        else:
            view._restore_target_page = None
            view._restore_target_global_index = None
            view._restore_anchor_until = 0.0
            self._restore_in_progress = False
            self._restore_target_global_rank = -1

        if is_paginated_strict and _restore_global_rank >= 0:
            # Avoid provisional row-based selection during startup restore.
            # Row mappings can drift as pages are inserted, causing a brief
            # wrong image flash before global-rank restore settles.
            try:
                self.image_viewer.view.clear_scene()
            except Exception:
                pass
        else:
            _set_current_and_select(selected_index)
        self._set_central_content_page()
        self._schedule_restore_image_list_dock_width(0)
        self._schedule_restore_image_list_dock_width(180)
        self._schedule_restore_right_dock_width(0)
        self._schedule_restore_right_dock_width(180)

        # Scroll to selected image after layout is ready.
        # In windowed_strict paginated mode, the masonry window may not include
        # the selected item's page. We move the scrollbar to the correct page
        # so masonry recalcs for the right area, then scrollTo centers the item.
        # IMPORTANT: Never call setCurrentIndex here — that would change the
        # selection as page loads shift row numbers, breaking the image viewer.
        scroll_done = [False]

        def do_scroll():
            if scroll_done[0]:
                return
            if load_session_id != self._load_session_id:
                try:
                    self.image_list.list_view.layout_ready.disconnect(do_scroll)
                except Exception:
                    pass
                return
            scroll_done[0] = True
            try:
                self.image_list.list_view.layout_ready.disconnect(do_scroll)
            except Exception:
                pass

            if is_paginated_strict and _restore_global_rank >= 0:
                if hasattr(view, 'start_targeted_relocation'):
                    if view.start_targeted_relocation(
                        int(_restore_global_rank),
                        reason='startup_restore',
                        source_model=source_model,
                    ):
                        return
                self._restore_in_progress = False
                self._restore_target_global_rank = -1

            # Non-paginated or no restore info: simple scrollTo
            selected_index_fresh = _fresh_view_index(selected_index)
            if selected_index_fresh.isValid():
                view.scrollTo(
                    selected_index_fresh, QAbstractItemView.ScrollHint.PositionAtCenter)

        self.image_list.list_view.layout_ready.connect(do_scroll)

        # Startup restore should begin immediately; waiting for bootstrap
        # layout just delays far-page loading on large datasets.
        QTimer.singleShot(0, self, do_scroll)

        # Fallback timeout in case layout_ready doesn't fire (e.g., grid layout)
        QTimer.singleShot(2000, self, do_scroll)

        # Set focus to image list so arrow keys work immediately
        self.image_list.list_view.setFocus()

        self.menu_manager.reload_directory_action.setDisabled(False)
        self._update_refresh_new_media_action_state()
        self.image_tags_editor.tag_input_box.setDisabled(False)
        self.auto_captioner.start_cancel_button.setDisabled(False)
        _log_ui_load_stage('ui-setup-returned')
        folder_panel = getattr(self, 'folder_tree_panel', None)
        if folder_panel is not None:
            folder_panel.set_root(self.directory_path)

    def _capture_reload_restore_state(self) -> tuple[str, int, str | None]:
        """Capture filter and selection state before a directory refresh."""
        filter_text = self.image_list.filter_line_edit.text()
        select_index_key = (
            'image_index'
            if self.proxy_image_list_model.filter is None
            else 'filtered_image_index'
        )

        if self.post_deletion_index is not None:
            select_index = self.post_deletion_index
            self.post_deletion_index = None
        else:
            select_index = self._session_settings_value(select_index_key, 0, value_type=int) or 0

        select_path = self._get_folder_last_selected_path(self.directory_path)
        if not select_path and self._session_settings_contains('last_selected_path'):
            select_path = self._session_settings_value('last_selected_path', '', value_type=str)

        return filter_text, select_index, select_path

    def _ui_sort_to_db_sort(self, sort_text: str) -> tuple[str, str]:
        normalized = str(sort_text or 'Default')
        sort_map = {
            'Default': 'file_name',
            'Name': 'file_name',
            'Modified': 'mtime',
            'Created': 'ctime',
            'Review Time': 'review_time',
            'Size': 'file_size',
            'Type': 'file_type',
            'Love / Rate / Bomb': 'love_rate_bomb',
            'Random': 'RANDOM()',
        }
        sort_dir = (
            self.image_list.current_sort_direction()
            if hasattr(self.image_list, 'current_sort_direction')
            else 'ASC'
        )
        return sort_map.get(normalized, 'file_name'), str(sort_dir or 'ASC').upper()

    def _model_already_matches_ui_sort(self, sort_text: str) -> bool:
        expected_sort_field, expected_sort_dir = self._ui_sort_to_db_sort(sort_text)
        current_sort_field = str(getattr(self.image_list_model, '_sort_field', '') or '')
        current_sort_dir = str(getattr(self.image_list_model, '_sort_dir', '') or '').upper()
        return current_sort_field == expected_sort_field and current_sort_dir == expected_sort_dir

    def _request_async_recenter(self, *, select_path: str, sort_text: str):
        """Resolve a saved selection without touching Qt objects off-thread."""
        if not select_path:
            return
        if not bool(getattr(self.image_list_model, '_paginated_mode', False)):
            return
        directory_path = self.directory_path
        if directory_path is None:
            return

        self._async_recenter_request_id += 1
        request_id = int(self._async_recenter_request_id)
        load_session_id = int(self._load_session_id)
        select_path_text = str(select_path)
        sort_field, sort_dir = self._ui_sort_to_db_sort(sort_text)
        filter_sql = str(getattr(self.image_list_model, '_filter_sql', '') or '')
        filter_bindings = tuple(getattr(self.image_list_model, '_filter_bindings', ()) or ())
        random_seed = int(getattr(self.image_list_model, '_random_seed', 1234567) or 1234567)
        directory_path_obj = Path(directory_path)

        def _worker():
            result = {
                'request_id': request_id,
                'load_session_id': load_session_id,
                'directory_path': str(directory_path_obj),
                'select_path': select_path_text,
                'target_global': -1,
                'sort_field': sort_field,
                'sort_dir': sort_dir,
                'filter_sql': filter_sql,
                'filter_bindings': filter_bindings,
            }
            db = None
            try:
                db = ImageIndexDB(directory_path_obj)
                rel_candidates = self.image_list_model._restore_rel_path_candidates(
                    Path(select_path_text)
                )
                rank = -1
                for rel_path in rel_candidates:
                    rank = db.get_rank_of_image(
                        rel_path,
                        sort_field,
                        sort_dir,
                        filter_sql=filter_sql,
                        bindings=filter_bindings,
                        random_seed=random_seed,
                    )
                    if rank != -1:
                        break
                result['target_global'] = int(rank) if isinstance(rank, int) and rank >= 0 else -1
            except Exception:
                result['target_global'] = -1
            finally:
                if db is not None:
                    try:
                        db.close()
                    except Exception:
                        pass
            self.async_recenter_ready.emit(result)

        try:
            self.image_list_model._load_executor.submit(_worker)
        except Exception:
            pass

    @Slot(dict)
    def _apply_async_recenter_result(self, result: dict):
        """Load the target page, then restore by a freshly resolved path index."""
        if not isinstance(result, dict):
            return
        if int(result.get('request_id', -1) or -1) != int(self._async_recenter_request_id):
            return
        if int(result.get('load_session_id', -1) or -1) != int(self._load_session_id):
            return
        if str(result.get('directory_path') or '') != str(self.directory_path or ''):
            return
        try:
            target_global = int(result.get('target_global', -1))
        except (TypeError, ValueError):
            target_global = -1
        if target_global < 0:
            return

        current_sort = str(self.image_list.sort_combo_box.currentText() or '')
        current_sort_field, current_sort_dir = self._ui_sort_to_db_sort(current_sort)
        if (
            str(result.get('sort_field') or '') != current_sort_field
            or str(result.get('sort_dir') or '').upper() != current_sort_dir
            or str(result.get('filter_sql') or '')
            != str(getattr(self.image_list_model, '_filter_sql', '') or '')
            or tuple(result.get('filter_bindings') or ())
            != tuple(getattr(self.image_list_model, '_filter_bindings', ()) or ())
        ):
            return

        restore_path = str(result.get('select_path') or '')
        if restore_path != str(getattr(self, '_directory_restore_selection_path', '') or ''):
            return
        source_model = self.image_list_model
        page_size = max(1, int(getattr(source_model, 'PAGE_SIZE', 1000) or 1000))
        page_generation = int(getattr(source_model, '_page_load_generation', 0) or 0)
        self._pending_safe_recenter = {
            'request_id': int(result['request_id']),
            'load_session_id': int(result['load_session_id']),
            'directory_path': str(result['directory_path']),
            'select_path': restore_path,
            'target_global': target_global,
            'page_generation': page_generation,
            'deadline': time.monotonic() + 8.0,
        }
        target_page = target_global // page_size
        try:
            if source_model.get_loaded_row_for_global_index(target_global) < 0:
                source_model._request_page_load(target_page)
        except Exception:
            self._pending_safe_recenter = None
            return
        QTimer.singleShot(0, self._try_apply_safe_recenter)

    @Slot()
    def _try_apply_safe_recenter(self):
        """Apply a pending restore only after pages and masonry have settled."""
        pending = self._pending_safe_recenter
        if not isinstance(pending, dict):
            return
        if (
            int(pending.get('request_id', -1)) != int(self._async_recenter_request_id)
            or int(pending.get('load_session_id', -1)) != int(self._load_session_id)
            or str(pending.get('directory_path') or '') != str(self.directory_path or '')
            or time.monotonic() >= float(pending.get('deadline', 0.0) or 0.0)
        ):
            self._pending_safe_recenter = None
            return

        source_model = self.image_list_model
        view = self.image_list.list_view
        if int(getattr(source_model, '_page_load_generation', 0) or 0) != int(
            pending.get('page_generation', -1)
        ):
            self._pending_safe_recenter = None
            return
        layout_busy = any(
            bool(getattr(view, name, False))
            for name in (
                '_masonry_calculating',
                '_masonry_calculation_in_progress',
                '_masonry_recalc_running',
                '_layout_update_in_progress',
            )
        )
        target_global = int(pending['target_global'])
        try:
            loaded_row = int(source_model.get_loaded_row_for_global_index(target_global))
        except Exception:
            loaded_row = -1
        if layout_busy or loaded_row < 0:
            QTimer.singleShot(80, self._try_apply_safe_recenter)
            return

        try:
            source_index = source_model.index(loaded_row, 0)
            proxy_index = self.proxy_image_list_model.mapFromSource(source_index)
            if not proxy_index.isValid():
                QTimer.singleShot(80, self._try_apply_safe_recenter)
                return
            image = proxy_index.data(Qt.ItemDataRole.UserRole)
            image_path = str(getattr(image, 'path', '') or '')
            if image_path and os.path.normcase(os.path.abspath(image_path)) != os.path.normcase(
                os.path.abspath(str(pending['select_path']))
            ):
                QTimer.singleShot(80, self._try_apply_safe_recenter)
                return
            if (
                view.use_masonry
                and getattr(source_model, '_paginated_mode', False)
                and view._use_local_anchor_masonry(source_model)
            ):
                # A loaded Qt row is not necessarily in the current masonry
                # window. scrollTo alone can therefore leave the list at the
                # top while the viewer and index counter show the saved image.
                # After the existing model/path readiness checks, hand off to
                # the same asynchronous layout-and-position lifecycle as jumps.
                if view.start_targeted_relocation(
                    target_global, reason='startup_restore', source_model=source_model,
                ):
                    self._pending_safe_recenter = None
                    print(f"[RESTORE] Positioning masonry at saved rank {target_global}")
                else:
                    QTimer.singleShot(80, self._try_apply_safe_recenter)
                return
            selection_model = view.selectionModel()
            if selection_model is None:
                return
            selection_model.setCurrentIndex(
                proxy_index,
                QItemSelectionModel.SelectionFlag.ClearAndSelect,
            )
            view.scrollTo(proxy_index, QAbstractItemView.ScrollHint.PositionAtCenter)
            view._selected_global_index = target_global
            self._pending_safe_recenter = None
            print(f"[RESTORE] Safely restored selection at rank {target_global}")
        except (AttributeError, RuntimeError, TypeError):
            QTimer.singleShot(80, self._try_apply_safe_recenter)

    def _restore_directory_selection(
        self,
        *,
        select_index: int,
        select_path: str | None,
        load_session_id: int | None = None,
        allow_sync_rank_lookup: bool = True,
    ):
        """Restore the current selection after a reload or incremental refresh."""
        if load_session_id is None:
            load_session_id = self._load_session_id

        view = self.image_list.list_view
        source_model = self.image_list_model
        target_index = QModelIndex()
        restore_global_rank = -1
        if (
            select_path
            and allow_sync_rank_lookup
            and getattr(source_model, '_paginated_mode', False)
            and hasattr(source_model, 'resolve_restore_target')
        ):
            try:
                restore_target = source_model.resolve_restore_target(Path(select_path))
            except Exception:
                restore_target = None
            if isinstance(restore_target, dict):
                restore_global_rank = int(restore_target.get('target_global', -1))

        is_paginated_strict = (
            getattr(source_model, '_paginated_mode', False)
            and hasattr(view, '_use_local_anchor_masonry')
            and view._use_local_anchor_masonry(source_model)
        )

        should_defer_row_selection = bool(is_paginated_strict and restore_global_rank >= 0)

        if (
            select_path
            and not should_defer_row_selection
            and (allow_sync_rank_lookup or not getattr(source_model, '_paginated_mode', False))
        ):
            try:
                source_row = source_model.get_index_for_path(Path(select_path))
                if source_row != -1:
                    source_index = source_model.index(source_row, 0)
                    target_index = self.proxy_image_list_model.mapFromSource(source_index)
            except Exception:
                target_index = QModelIndex()
        elif (
            select_path
            and getattr(source_model, '_paginated_mode', False)
            and hasattr(source_model, 'get_loaded_row_for_path')
        ):
            try:
                loaded_row = source_model.get_loaded_row_for_path(Path(select_path))
                if loaded_row >= 0:
                    source_index = source_model.index(loaded_row, 0)
                    target_index = self.proxy_image_list_model.mapFromSource(source_index)
            except Exception:
                target_index = QModelIndex()

        if not target_index.isValid() and not (is_paginated_strict and restore_global_rank >= 0):
            if select_index >= self.proxy_image_list_model.rowCount():
                select_index = self.proxy_image_list_model.rowCount() - 1
            target_index = self.proxy_image_list_model.index(select_index, 0)

        if target_index.isValid():
            view.setCurrentIndex(target_index)

        if is_paginated_strict and restore_global_rank >= 0:
            self._restore_in_progress = True
            self._restore_target_global_rank = int(restore_global_rank)
            view._selected_global_index = int(restore_global_rank)
        else:
            self._restore_in_progress = False
            self._restore_target_global_rank = -1

        scroll_done = [False]

        def do_scroll():
            if scroll_done[0]:
                return
            if load_session_id != self._load_session_id:
                try:
                    view.layout_ready.disconnect(do_scroll)
                except Exception:
                    pass
                return
            scroll_done[0] = True
            try:
                view.layout_ready.disconnect(do_scroll)
            except Exception:
                pass
            current_model = view.model()
            fresh_target_index = QModelIndex()
            if (current_model is not None
                    and target_index.isValid()
                    and target_index.model() is current_model):
                row = target_index.row()
                if 0 <= row < current_model.rowCount():
                    fresh_target_index = current_model.index(row, 0)
            if is_paginated_strict and restore_global_rank >= 0:
                if hasattr(view, 'start_targeted_relocation'):
                    try:
                        if view.start_targeted_relocation(
                            int(restore_global_rank),
                            reason='startup_restore',
                            source_model=source_model,
                        ):
                            return
                    except Exception:
                        pass
                self._restore_in_progress = False
                self._restore_target_global_rank = -1
            if fresh_target_index.isValid():
                view.scrollTo(
                    fresh_target_index,
                    QAbstractItemView.ScrollHint.PositionAtCenter,
                )

        view.layout_ready.connect(do_scroll)
        QTimer.singleShot(2000, view, do_scroll)

    def _reload_directory_from_state(
        self,
        *,
        filter_text: str,
        select_index: int,
        select_path: str | None,
    ):
        """Reload the current directory and restore prior filter/selection state."""
        self.load_directory(
            self.directory_path,
            select_index=select_index,
            select_path=select_path,
            load_options=self._current_directory_load_options,
            force_background_validation=True,
        )
        self.image_list.filter_line_edit.setText(filter_text)
        self._restore_directory_selection(
            select_index=select_index,
            select_path=select_path,
        )

    @Slot(dict)
    def _on_background_validation_applied(self, refresh_stats: dict):
        refreshed_directory = str(refresh_stats.get('directory_path') or '')
        if not refreshed_directory or refreshed_directory != str(self.directory_path or ''):
            return
        if not bool(getattr(self.image_list_model, '_paginated_mode', False)):
            return

        current_sort = str(self.image_list.sort_combo_box.currentText() or '')
        restore_path = str(getattr(self, '_directory_restore_selection_path', '') or '').strip() or None
        select_index_key = (
            'image_index'
            if self.proxy_image_list_model.filter is None
            else 'filtered_image_index'
        )
        restore_index = settings.value(select_index_key, type=int) or 0

        if not current_sort and not restore_path:
            return

        def _current_index_is_usable() -> bool:
            try:
                current_index = self.image_list.list_view.currentIndex()
                model = self.image_list.list_view.model()
                return (
                    model is not None
                    and current_index.isValid()
                    and current_index.model() is model
                    and 0 <= current_index.row() < model.rowCount()
                )
            except Exception:
                return False

        def _replay_current_sort():
            if refreshed_directory != str(self.directory_path or ''):
                return
            if not bool(getattr(self.image_list_model, '_paginated_mode', False)):
                return
            sort_text = str(self.image_list.sort_combo_box.currentText() or current_sort)
            expected_sort_field, expected_sort_dir = self._ui_sort_to_db_sort(sort_text)
            current_sort_field = str(getattr(self.image_list_model, '_sort_field', '') or '')
            current_sort_dir = str(getattr(self.image_list_model, '_sort_dir', '') or '').upper()
            sort_already_current = (
                current_sort_field == expected_sort_field
                and current_sort_dir == expected_sort_dir
            )
            if sort_text and not sort_already_current:
                self.image_list._on_sort_changed(
                    sort_text,
                    preserve_selection=False,
                )
            if restore_path and not _current_index_is_usable():
                self._restore_directory_selection(
                    select_index=restore_index,
                    select_path=restore_path,
                    allow_sync_rank_lookup=False,
                )
                self._request_async_recenter(
                    select_path=restore_path,
                    sort_text=sort_text,
                )

        replay_delay_ms = (
            self._startup_delay_ms('TAGGUI_LIMITED_REFRESH_SORT_REPLAY_DELAY_MS', 1000)
            if getattr(self.image_list_model, '_active_load_options', None) is not None
            else self._startup_delay_ms('TAGGUI_REFRESH_SORT_REPLAY_DELAY_MS', 1000)
        )
        QTimer.singleShot(replay_delay_ms, self, _replay_current_sort)

    def _log_new_media_refresh_message(self, message: str):
        """Emit refresh diagnostics without creating UI chrome."""
        print(f"[REFRESH_NEW_UI] {message}")

    def _native_qt_drag_active(self) -> bool:
        """Return whether either browser owns an active native Qt drag loop."""
        primary_dock = getattr(self, 'image_list', None)
        secondary = getattr(self, '_secondary_browser', None)
        secondary_dock = getattr(secondary, 'dock', None) if secondary is not None else None
        for dock in (primary_dock, secondary_dock):
            view = getattr(dock, 'list_view', None) if dock is not None else None
            if view is not None and bool(getattr(view, '_qt_drag_active', False)):
                return True
        return False

    def _schedule_auto_refresh_new_media_after_limited_load(
        self,
        *,
        load_session_id: int,
    ):
        """Kick off the cheaper additions-only refresh shortly after limited loads."""
        if self._current_directory_load_options is None:
            return
        if os.getenv('TAGGUI_DISABLE_LIMITED_AUTO_NEW_MEDIA_REFRESH', '0') == '1':
            return

        self._pending_auto_new_media_refresh_load_id = int(load_session_id)
        delay_ms = self._startup_delay_ms(
            'TAGGUI_LIMITED_AUTO_NEW_MEDIA_REFRESH_DELAY_MS',
            250,
        )
        QTimer.singleShot(
            delay_ms,
            self,
            lambda expected_load_id=int(load_session_id): self._run_auto_refresh_new_media_after_limited_load(
                expected_load_id
            ),
        )

    def _run_auto_refresh_new_media_after_limited_load(self, expected_load_id: int):
        """Run the additions-only refresh if the same limited load session is still current."""
        if self._main_window_closing:
            return
        if int(expected_load_id) != int(self._load_session_id):
            return
        if int(self._pending_auto_new_media_refresh_load_id) != int(expected_load_id):
            return
        if self._current_directory_load_options is None:
            return
        if not bool(getattr(self.image_list_model, '_paginated_mode', False)):
            return
        if not getattr(self.image_list_model, '_directory_path', None):
            return
        if getattr(self.image_list_model, '_new_media_refresh_running', False):
            return

        self._pending_auto_new_media_refresh_load_id = -1
        self._log_new_media_refresh_message(
            "Running limited-mode additions refresh after folder load."
        )
        self.refresh_new_media_only('primary')

    # ─────────────────────────────────────────────────────────────────
    # Secondary Browser
    # ─────────────────────────────────────────────────────────────────

    def _on_primary_selection_changed(self, current, previous):
        """Restore primary context whenever the user clicks the primary image list."""
        if self._context_switch_manager is None:
            self._update_refresh_new_media_action_state()
            return
        if self._context_switch_manager.active_context == 'primary':
            self._update_refresh_new_media_action_state()
            return
        self._context_switch_manager.restore_primary()
        self._update_refresh_new_media_action_state()

    @Slot()
    def open_secondary_browser(self, placement: str = 'split_right'):
        """Create (or show) the secondary browser dock and optionally open a folder."""
        if not isinstance(placement, str):
            placement = 'split_right'
        if placement not in {'split_right', 'split_bottom', 'tabbed'}:
            placement = 'split_right'
        self._ensure_secondary_browser()
        self._place_secondary_browser(placement)
        self._secondary_browser.dock.show()
        self._secondary_browser.dock.raise_()
        self._session_settings_set_value('secondary_browser_visible', True)
        self._session_settings_set_value('secondary_browser_restore_on_startup', True)
        diagnostic_print(f"[RESTORE][Browser2] open placement={placement}", detail="verbose")
        # If a folder was previously opened, reload it; otherwise prompt
        saved = self._session_settings_value(
            'secondary_browser_directory_path',
            '',
            value_type=str,
        )
        if saved and Path(saved).exists():
            self._secondary_browser.load_directory(Path(saved))
        else:
            self.select_and_load_directory(target_browser='secondary')

    def _ensure_secondary_browser(self) -> bool:
        if self._secondary_browser is not None:
            diagnostic_print("[RESTORE][Browser2] ensure skipped; already exists", detail="verbose")
            return False
        diagnostic_print("[RESTORE][Browser2] ensure creating dock", detail="verbose")
        from widgets.secondary_browser import SecondaryBrowser

        self._secondary_browser = SecondaryBrowser(
            image_width=int(settings.value(
                'image_list_image_width',
                defaultValue=DEFAULT_SETTINGS['image_list_image_width'],
                type=int,
            )),
            tag_separator=get_tag_separator(),
            tokenizer=getattr(self, '_shared_tokenizer', None),
            parent=self,
            settings_prefix=self._session_settings_prefix,
        )
        self._secondary_browser.context_activated.connect(
            self._on_secondary_context_activated
        )
        self._secondary_browser.proxy_image_list_model.filter_changed.connect(
            self.refresh_tag_search_highlights
        )
        self._secondary_browser.image_list_model.new_media_refresh_finished.connect(
            self._on_new_media_refresh_finished
        )
        self._secondary_browser.image_list_model.update_undo_and_redo_actions_requested.connect(
            self.menu_manager.update_undo_and_redo_actions
        )
        self._secondary_browser.dock.list_view.selection_history_changed.connect(
            self.menu_manager.update_undo_and_redo_actions
        )
        self._secondary_browser.image_list_model.ideogram_sidecars_restored.connect(
            self.signal_manager._refresh_current_ideogram_after_history_restore
        )
        self._secondary_browser.image_list_model.image_history_restored.connect(
            lambda paths, model=self._secondary_browser.image_list_model:
                self.signal_manager._refresh_current_image_after_history_restore(
                    paths, model
                )
        )
        self._secondary_browser.dock.deletion_marking_changed.connect(
            self.signal_manager._update_delete_button_visibility
        )
        self._secondary_browser.dock.visibilityChanged.connect(
            self._on_secondary_browser_visibility_changed
        )
        self.application_skin.prepare_dock(self._secondary_browser.dock)
        self._dock_drag.floating_drag_finished.connect(self._secondary_browser.dock.finish_title_bar_drag)
        self.panel_zoom.register_browser(self._secondary_browser.dock)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self._secondary_browser.dock)
        restoring = bool(getattr(self, '_secondary_browser_restore_in_progress', False))
        if not restoring:
            self._secondary_browser.dock.hide()
        diagnostic_print(f"[RESTORE][Browser2] ensure done restoring={restoring}", detail="verbose")
        return True

    def open_secondary_browser_bottom(self):
        self.open_secondary_browser('split_bottom')

    def open_secondary_browser_tabbed(self):
        self.open_secondary_browser('tabbed')

    def _infer_secondary_browser_placement(self) -> str:
        secondary_dock = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
        primary_dock = getattr(self, 'image_list', None)
        if secondary_dock is None or primary_dock is None:
            return str(
                self._session_settings_value('secondary_browser_placement', 'split_right', value_type=str)
                or 'split_right'
            )
        try:
            if secondary_dock in self.tabifiedDockWidgets(primary_dock):
                return 'tabbed'
        except Exception:
            pass
        try:
            primary_rect = primary_dock.frameGeometry()
            secondary_rect = secondary_dock.frameGeometry()
        except Exception:
            return str(
                self._session_settings_value('secondary_browser_placement', 'split_right', value_type=str)
                or 'split_right'
            )
        if not primary_rect.isValid() or not secondary_rect.isValid():
            return str(
                self._session_settings_value('secondary_browser_placement', 'split_right', value_type=str)
                or 'split_right'
            )

        horizontal_overlap = min(primary_rect.right(), secondary_rect.right()) - max(
            primary_rect.left(),
            secondary_rect.left(),
        )
        vertical_overlap = min(primary_rect.bottom(), secondary_rect.bottom()) - max(
            primary_rect.top(),
            secondary_rect.top(),
        )
        if horizontal_overlap > vertical_overlap:
            return 'split_bottom'
        return 'split_right'

    def _saved_secondary_browser_placement(self) -> str:
        placement = str(
            self._session_settings_value('secondary_browser_placement', 'split_right', value_type=str)
            or 'split_right'
        )
        if placement not in {'split_right', 'split_bottom', 'tabbed'}:
            return 'split_right'
        return placement

    def _remember_secondary_browser_placement(self, placement: str | None = None):
        if placement not in {'split_right', 'split_bottom', 'tabbed'}:
            placement = self._infer_secondary_browser_placement()
        if placement not in {'split_right', 'split_bottom', 'tabbed'}:
            placement = 'split_right'
        self._session_settings_set_value('secondary_browser_placement', placement)

    def _place_secondary_browser(self, placement: str):
        if self._secondary_browser is None:
            return
        if placement not in {'split_right', 'split_bottom', 'tabbed'}:
            placement = self._saved_secondary_browser_placement()
        secondary_dock = self._secondary_browser.dock
        primary_dock = getattr(self, 'image_list', None)
        if primary_dock is None or not primary_dock.isVisible():
            self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, secondary_dock)
            self._remember_secondary_browser_placement(placement)
            return
        if secondary_dock.isFloating():
            secondary_dock.setFloating(False)

        if placement == 'tabbed':
            self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, secondary_dock)
            self.tabifyDockWidget(primary_dock, secondary_dock)
            self._remember_secondary_browser_placement(placement)
            return

        orientation = (
            Qt.Orientation.Vertical
            if placement == 'split_bottom'
            else Qt.Orientation.Horizontal
        )
        self.splitDockWidget(primary_dock, secondary_dock, orientation)
        base_size = primary_dock.height() if orientation == Qt.Orientation.Vertical else primary_dock.width()
        target_size = max(180, int((base_size or 360) / 2))
        self.resizeDocks(
            [primary_dock, secondary_dock],
            [target_size, target_size],
            orientation,
        )
        self._remember_secondary_browser_placement(placement)

    def _split_image_browser_docks_for_masonry_snap(self, dock):
        secondary_dock = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
        docks = [
            d for d in (getattr(self, 'image_list', None), secondary_dock)
            if d is not None
        ]
        if dock not in docks or len(docks) < 2:
            return []
        try:
            area = self.dockWidgetArea(dock)
        except Exception:
            return []
        result = []
        for candidate in docks:
            try:
                if candidate.isFloating() or not candidate.isVisible():
                    continue
                if self.dockWidgetArea(candidate) != area:
                    continue
                if candidate is not dock and candidate in self.tabifiedDockWidgets(dock):
                    continue
                result.append(candidate)
            except Exception:
                continue
        if len(result) < 2:
            return []

        return result

    def _request_coordinated_image_browser_masonry_snap(self, view, dock, target_width: int) -> bool:
        docks = self._split_image_browser_docks_for_masonry_snap(dock)
        if not docks:
            if dock is getattr(self, 'image_list', None) and self._folder_panel_is_left_of_images():
                return self._resize_image_list_preserving_folder_width(target_width)
            return False
        now = time.time()
        if now < float(getattr(self, '_coordinated_masonry_snap_applying_until', 0.0) or 0.0):
            return True

        pending = getattr(self, '_coordinated_masonry_snap_pending', None)
        if not isinstance(pending, dict):
            pending = {}
            self._coordinated_masonry_snap_pending = pending
        current_width = max(1, int(dock.width() or 1))
        requested_width = max(1, int(target_width or 1))
        splitter_kind = self._classify_image_browser_splitter_under_cursor(docks)
        primary_dock = getattr(self, 'image_list', None)
        primary_width = int(primary_dock.width() or 0) if primary_dock is not None else 0
        if splitter_kind == 'right':
            tracked_primary_width = int(getattr(self, '_image_browser_splitter_drag_primary_width', 0) or 0)
            if tracked_primary_width > 0:
                primary_width = tracked_primary_width
        pending[dock] = {
            'target_width': requested_width,
            'current_width': current_width,
            'slack': max(0, current_width - requested_width),
            'requested_at': now,
            'splitter_kind': splitter_kind,
            'primary_width': primary_width,
        }

        timer = getattr(self, '_coordinated_masonry_snap_timer', None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._apply_coordinated_image_browser_masonry_snap)
            self._coordinated_masonry_snap_timer = timer
        timer.stop()
        timer.start(90)
        return True

    def _event_global_position(self, event) -> QPoint | None:
        try:
            position = event.globalPosition()
            return position.toPoint()
        except Exception:
            pass
        try:
            return event.globalPos()
        except Exception:
            return None

    def _restore_folder_panel_outer_splitter_constraints(self):
        constraints = getattr(self, '_folder_panel_outer_splitter_constraints', None)
        if not constraints:
            return
        self._folder_panel_outer_splitter_constraints = None
        folder, old_min, old_max = constraints
        try:
            folder.setMinimumWidth(int(old_min))
            folder.setMaximumWidth(int(old_max))
        except RuntimeError:
            pass

    def _lock_folder_panel_width_for_outer_splitter_drag(self) -> bool:
        if getattr(self, '_folder_panel_outer_splitter_constraints', None):
            return True
        folder = getattr(self, 'folder_tree_panel', None)
        if folder is None or not self._folder_panel_is_left_of_images():
            return False
        try:
            width = max(1, int(folder.width() or folder.minimumWidth() or 1))
            self._folder_panel_outer_splitter_constraints = (
                folder,
                int(folder.minimumWidth() or 0),
                int(folder.maximumWidth() or 16777215),
            )
            folder.setMinimumWidth(width)
            folder.setMaximumWidth(width)
            return True
        except RuntimeError:
            self._folder_panel_outer_splitter_constraints = None
            return False

    def _is_image_list_outer_splitter_at_position(self, global_pos: QPoint | None) -> bool:
        if global_pos is None or not self._folder_panel_is_left_of_images():
            return False
        images = getattr(self, 'image_list', None)
        central = self.centralWidget()
        if images is None or central is None or not central.isVisible():
            return False
        try:
            image_top_left = images.mapToGlobal(QPoint(0, 0))
            central_top_left = central.mapToGlobal(QPoint(0, 0))
            image_right = image_top_left.x() + images.width()
            central_left = central_top_left.x()
            boundary_x = (image_right + central_left) / 2.0
            overlap_top = max(image_top_left.y(), central_top_left.y())
            overlap_bottom = min(
                image_top_left.y() + images.height(),
                central_top_left.y() + central.height(),
            )
        except RuntimeError:
            return False
        return (
            overlap_bottom - overlap_top > 24
            and overlap_top <= global_pos.y() <= overlap_bottom
            and abs(float(global_pos.x()) - boundary_x) <= 18
        )

    def _track_folder_panel_outer_splitter_mouse_event(self, event, event_type):
        if event_type == event.Type.MouseButtonPress:
            try:
                if event.button() != Qt.MouseButton.LeftButton:
                    return
            except Exception:
                return
            self._restore_folder_panel_outer_splitter_constraints()
            if self._is_image_list_outer_splitter_at_position(
                self._event_global_position(event)
            ):
                self._lock_folder_panel_width_for_outer_splitter_drag()
            return
        if event_type == event.Type.MouseButtonRelease:
            self._restore_folder_panel_outer_splitter_constraints()

    def _resize_image_list_preserving_folder_width(self, target_width: int) -> bool:
        images = getattr(self, 'image_list', None)
        folder = getattr(self, 'folder_tree_panel', None)
        if images is None or folder is None or not self._folder_panel_is_left_of_images():
            return False
        already_locked = bool(getattr(self, '_folder_panel_outer_splitter_constraints', None))
        if not self._lock_folder_panel_width_for_outer_splitter_drag():
            return False
        try:
            images.list_view._masonry_splitter_snapping = True
            self.resizeDocks(
                [images],
                [max(int(images.minimumWidth() or 1), int(target_width))],
                Qt.Orientation.Horizontal,
            )
        finally:
            if not already_locked:
                QTimer.singleShot(0, self._restore_folder_panel_outer_splitter_constraints)
        return True

    def _classify_image_browser_splitter_at_position(self, global_pos: QPoint | None, docks) -> str | None:
        if global_pos is None:
            return None
        primary_dock = getattr(self, 'image_list', None)
        secondary_dock = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
        if primary_dock not in docks or secondary_dock not in docks:
            return None
        try:
            primary_rect = primary_dock.frameGeometry()
            secondary_rect = secondary_dock.frameGeometry()
        except Exception:
            return None
        if not primary_rect.isValid() or not secondary_rect.isValid():
            return None

        vertical_overlap = min(primary_rect.bottom(), secondary_rect.bottom()) - max(
            primary_rect.top(),
            secondary_rect.top(),
        )
        if vertical_overlap < 24:
            return None
        overlap_top = max(primary_rect.top(), secondary_rect.top())
        overlap_bottom = min(primary_rect.bottom(), secondary_rect.bottom())
        if global_pos.y() < overlap_top or global_pos.y() > overlap_bottom:
            return None

        if primary_rect.left() <= secondary_rect.left():
            middle_x = (primary_rect.right() + secondary_rect.left()) / 2.0
            outer_x = float(secondary_rect.right())
        else:
            middle_x = (secondary_rect.right() + primary_rect.left()) / 2.0
            outer_x = float(secondary_rect.left())

        cursor_x = float(global_pos.x())
        middle_distance = abs(cursor_x - middle_x)
        outer_distance = abs(cursor_x - outer_x)
        if min(middle_distance, outer_distance) > 18:
            return None
        return 'right' if outer_distance < middle_distance else 'middle'

    def _restore_image_browser_splitter_primary_constraints(self):
        constraints = getattr(self, '_image_browser_splitter_primary_constraints', None)
        if not constraints:
            return
        self._image_browser_splitter_primary_constraints = None
        primary_dock, old_min, old_max = constraints
        try:
            primary_dock.setMinimumWidth(int(old_min))
            primary_dock.setMaximumWidth(int(old_max))
        except Exception:
            pass

    def _lock_primary_browser_width_for_splitter_drag(self, primary_dock):
        if getattr(self, '_image_browser_splitter_primary_constraints', None):
            return
        try:
            width = max(1, int(primary_dock.width() or primary_dock.minimumWidth() or 1))
            self._image_browser_splitter_primary_constraints = (
                primary_dock,
                int(primary_dock.minimumWidth() or 0),
                int(primary_dock.maximumWidth() or 16777215),
            )
            primary_dock.setMinimumWidth(width)
            primary_dock.setMaximumWidth(width)
        except Exception:
            self._image_browser_splitter_primary_constraints = None

    def _track_image_browser_splitter_mouse_event(self, event, event_type):
        if event_type == event.Type.MouseButtonPress:
            try:
                if event.button() != Qt.MouseButton.LeftButton:
                    return
            except Exception:
                return
            self._restore_image_browser_splitter_primary_constraints()
            self._image_browser_splitter_drag_kind = None
            self._image_browser_splitter_drag_primary_width = 0
            self._image_browser_splitter_drag_until = 0.0
            primary_dock = getattr(self, 'image_list', None)
            secondary_dock = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
            if primary_dock is None or secondary_dock is None:
                return
            docks = self._split_image_browser_docks_for_masonry_snap(primary_dock)
            if secondary_dock not in docks:
                return
            splitter_kind = self._classify_image_browser_splitter_at_position(
                self._event_global_position(event),
                docks,
            )
            if splitter_kind is None:
                return
            self._image_browser_splitter_drag_kind = splitter_kind
            self._image_browser_splitter_drag_primary_width = int(primary_dock.width() or 0)
            self._image_browser_splitter_drag_until = time.time() + 3600.0
            if splitter_kind == 'right':
                self._lock_primary_browser_width_for_splitter_drag(primary_dock)
            return

        if event_type == event.Type.MouseButtonRelease:
            if getattr(self, '_image_browser_splitter_drag_kind', None) is not None:
                self._image_browser_splitter_drag_until = time.time() + 1.0
            self._restore_image_browser_splitter_primary_constraints()

    def _classify_image_browser_splitter_under_cursor(self, docks) -> str | None:
        now = time.time()
        tracked_kind = getattr(self, '_image_browser_splitter_drag_kind', None)
        if tracked_kind in {'middle', 'right'} and now <= float(getattr(self, '_image_browser_splitter_drag_until', 0.0) or 0.0):
            return tracked_kind
        primary_dock = getattr(self, 'image_list', None)
        secondary_dock = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
        if primary_dock not in docks or secondary_dock not in docks:
            return None
        try:
            primary_rect = primary_dock.frameGeometry()
            secondary_rect = secondary_dock.frameGeometry()
            cursor_x = QCursor.pos().x()
        except Exception:
            return None
        if not primary_rect.isValid() or not secondary_rect.isValid():
            return None

        if primary_rect.left() <= secondary_rect.left():
            middle_x = (primary_rect.right() + secondary_rect.left()) / 2.0
            outer_x = float(secondary_rect.right())
        else:
            middle_x = (secondary_rect.right() + primary_rect.left()) / 2.0
            outer_x = float(secondary_rect.left())
        return 'right' if abs(cursor_x - outer_x) < abs(cursor_x - middle_x) else 'middle'

    def _resize_secondary_browser_preserving_primary_width(self, secondary_dock, target_width: int):
        primary_dock = getattr(self, 'image_list', None)
        if primary_dock is None or secondary_dock is None:
            return False
        primary_width = max(1, int(primary_dock.width() or primary_dock.minimumWidth() or 1))
        secondary_target = max(
            max(1, int(secondary_dock.minimumWidth() or 1)),
            int(target_width),
        )
        old_min = int(primary_dock.minimumWidth() or 0)
        old_max = int(primary_dock.maximumWidth() or 16777215)
        primary_dock.setMinimumWidth(primary_width)
        primary_dock.setMaximumWidth(primary_width)
        self.resizeDocks(
            [secondary_dock],
            [secondary_target],
            Qt.Orientation.Horizontal,
        )

        def _restore_primary_constraints():
            try:
                primary_dock.setMinimumWidth(old_min)
                primary_dock.setMaximumWidth(old_max)
            except Exception:
                pass

        QTimer.singleShot(0, _restore_primary_constraints)
        return True

    def _apply_coordinated_image_browser_masonry_snap(self):
        pending = getattr(self, '_coordinated_masonry_snap_pending', None)
        if not isinstance(pending, dict) or not pending:
            return
        dock = next(iter(pending.keys()))
        docks = self._split_image_browser_docks_for_masonry_snap(dock)
        if not docks:
            pending.clear()
            return

        candidates = []
        splitter_kinds = set()
        primary_widths = []
        for candidate, data in pending.items():
            if candidate not in docks or not isinstance(data, dict):
                continue
            splitter_kind = data.get('splitter_kind')
            if isinstance(splitter_kind, str):
                splitter_kinds.add(splitter_kind)
            try:
                primary_width = int(data.get('primary_width') or 0)
                if primary_width > 0:
                    primary_widths.append(primary_width)
            except Exception:
                pass
            current = max(1, int(candidate.width() or data.get('current_width') or 1))
            requested = max(1, int(data.get('target_width') or current))
            target = max(max(1, int(candidate.minimumWidth() or 1)), min(current, requested))
            slack = max(0, current - target)
            if slack <= 2:
                continue
            candidates.append((
                slack,
                float(data.get('requested_at') or 0.0),
                candidate,
                target,
            ))

        if not candidates:
            pending.clear()
            return
        splitter_kind = self._classify_image_browser_splitter_under_cursor(docks)
        if splitter_kind is None and 'right' in splitter_kinds:
            splitter_kind = 'right'
        if splitter_kind == 'right':
            primary_dock = getattr(self, 'image_list', None)
            secondary_dock = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
            if primary_dock is not None and secondary_dock is not None and primary_dock in docks and secondary_dock in docks:
                target_primary_width = max(1, int(primary_widths[0] if primary_widths else primary_dock.width() or 1))
                secondary_candidates = [
                    int(target)
                    for _, _, candidate, target in candidates
                    if candidate is secondary_dock
                ]
                if secondary_candidates:
                    secondary_width = secondary_candidates[0]
                else:
                    _, _, _, fallback_width = max(candidates, key=lambda item: (item[0], item[1]))
                    secondary_width = int(fallback_width)
                secondary_width = max(
                    max(1, int(secondary_dock.minimumWidth() or 1)),
                    secondary_width,
                )
                for candidate in docks:
                    list_view = getattr(candidate, 'list_view', None)
                    if list_view is not None:
                        setattr(list_view, '_masonry_splitter_snapping', True)
                self._coordinated_masonry_snap_applying_until = time.time() + 0.45
                self.resizeDocks(
                    [primary_dock, secondary_dock],
                    [target_primary_width, secondary_width],
                    Qt.Orientation.Horizontal,
                )
            pending.clear()
            return

        for candidate in docks:
            list_view = getattr(candidate, 'list_view', None)
            if list_view is not None:
                setattr(list_view, '_masonry_splitter_snapping', True)

        pending.clear()
        # Pick one browser for this drag cycle. Usually this is the browser
        # that was expanded and now owns the dead masonry space; the other
        # browser is left alone even if it could also report slack later.
        _, _, target_dock, target_width = max(candidates, key=lambda item: (item[0], item[1]))
        self._coordinated_masonry_snap_applying_until = time.time() + 0.45
        primary_dock = getattr(self, 'image_list', None)
        secondary_dock = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
        sibling_docks = [candidate for candidate in docks if candidate is not target_dock]
        if splitter_kind == 'middle' and len(sibling_docks) == 1:
            sibling_dock = sibling_docks[0]
            current_total = max(
                2,
                int(target_dock.width() or 0) + int(sibling_dock.width() or 0),
            )
            target_min = max(1, int(target_dock.minimumWidth() or 0))
            sibling_min = max(1, int(sibling_dock.minimumWidth() or 0))
            clamped_target = max(
                target_min,
                min(int(target_width), max(target_min, current_total - sibling_min)),
            )
            sibling_width = max(
                sibling_min,
                current_total - clamped_target,
            )
            self.resizeDocks(
                [target_dock, sibling_dock],
                [clamped_target, sibling_width],
                Qt.Orientation.Horizontal,
            )
            return
        if (
            target_dock is secondary_dock
            and primary_dock is not None
            and primary_dock in docks
            and primary_dock is not target_dock
        ):
            self._resize_secondary_browser_preserving_primary_width(target_dock, int(target_width))
            return
        self.resizeDocks([target_dock], [target_width], Qt.Orientation.Horizontal)

    @Slot()
    def close_secondary_browser(self):
        """Hide the secondary browser and restore primary context."""
        self._session_settings_set_value('secondary_browser_visible', False)
        self._session_settings_set_value('secondary_browser_restore_on_startup', False)
        diagnostic_print("[RESTORE][Browser2] close requested; restore disabled", detail="verbose")
        if self._secondary_browser is not None:
            self._secondary_browser.dock.hide()
        if self._context_switch_manager is not None:
            self._context_switch_manager.restore_primary()

    def _on_secondary_context_activated(self, ctx: dict):
        """Route secondary browser clicks to the context switch manager."""
        if self._context_switch_manager is not None:
            self._context_switch_manager.switch_to_context(ctx)
        self._update_refresh_new_media_action_state()

    def _on_secondary_browser_visibility_changed(self, visible: bool):
        app_state = QApplication.applicationState()
        window_minimized = bool(self.windowState() & Qt.WindowState.WindowMinimized)
        transient_window_hide = (
            not bool(visible)
            and not bool(getattr(self, '_main_window_closing', False))
            and (
                window_minimized
                or not self.isVisible()
                or app_state != Qt.ApplicationState.ApplicationActive
            )
        )
        if transient_window_hide:
            diagnostic_print(
                "[RESTORE][Browser2] visibility false ignored during window/app deactivation "
                f"minimized={window_minimized} app_state={app_state} main_visible={self.isVisible()}",
                detail="verbose",
            )
            return
        if (
            not bool(getattr(self, '_secondary_browser_restore_in_progress', False))
            and not bool(getattr(self, '_main_window_closing', False))
        ):
            self._session_settings_set_value('secondary_browser_visible', bool(visible))
            self._session_settings_set_value('secondary_browser_restore_on_startup', bool(visible))
            diagnostic_print(f"[RESTORE][Browser2] visibility changed visible={visible}", detail="verbose")
        else:
            diagnostic_print(
                "[RESTORE][Browser2] visibility ignored "
                f"visible={visible} restoring={bool(getattr(self, '_secondary_browser_restore_in_progress', False))} "
                f"closing={bool(getattr(self, '_main_window_closing', False))}",
                detail="verbose",
            )
        if visible:
            self._update_refresh_new_media_action_state()
            return
        if self._context_switch_manager is not None:
            self._context_switch_manager.restore_primary()
        self._update_refresh_new_media_action_state()

    def _active_directory_browser_name(self) -> str:
        manager = getattr(self, '_context_switch_manager', None)
        secondary = getattr(self, '_secondary_browser', None)
        try:
            if (
                manager is not None
                and manager.active_context == 'secondary'
                and secondary is not None
                and secondary.dock.isVisible()
            ):
                return 'secondary'
        except Exception:
            pass
        return 'primary'

    def _resolve_directory_target_browser_name(self) -> str:
        """Resolve which browser a directory load should target."""
        focus_widget = QApplication.focusWidget()
        secondary = getattr(self, '_secondary_browser', None)
        secondary_dock = getattr(secondary, 'dock', None)
        try:
            if (
                secondary_dock is not None
                and secondary_dock.isVisible()
                and focus_widget is not None
                and (
                    focus_widget is secondary_dock
                    or secondary_dock.isAncestorOf(focus_widget)
                )
            ):
                return 'secondary'
        except Exception:
            pass

        primary_dock = getattr(self, 'image_list', None)
        try:
            if (
                primary_dock is not None
                and focus_widget is not None
                and (
                    focus_widget is primary_dock
                    or primary_dock.isAncestorOf(focus_widget)
                )
            ):
                return 'primary'
        except Exception:
            pass

        return self._active_directory_browser_name()

    def _resolve_refresh_new_media_target(self) -> dict | None:
        browser_name = self._active_directory_browser_name()
        if browser_name == 'secondary':
            secondary = getattr(self, '_secondary_browser', None)
            if secondary is not None and getattr(secondary, 'dock', None) is not None:
                return {
                    'browser_name': 'secondary',
                    'dock': secondary.dock,
                    'model': secondary.image_list_model,
                    'proxy_model': secondary.proxy_image_list_model,
                }
        return {
            'browser_name': 'primary',
            'dock': getattr(self, 'image_list', None),
            'model': getattr(self, 'image_list_model', None),
            'proxy_model': getattr(self, 'proxy_image_list_model', None),
        }

    def _update_refresh_new_media_action_state(self):
        action = getattr(self.menu_manager, 'refresh_new_media_only_action', None)
        if action is None:
            return
        target = self._resolve_refresh_new_media_target() or {}
        browser_name = str(target.get('browser_name') or 'primary')
        label = 'Browser 2' if browser_name == 'secondary' else 'Browser 1'
        action.setText(f'Refresh New Media for {label}')
        model = target.get('model')
        action.setDisabled(
            bool(self._pending_new_media_refresh_state)
            or not bool(model is not None and getattr(model, '_paginated_mode', False))
        )

    def _capture_refresh_restore_state(self, target: dict) -> tuple[str, int, str | None]:
        dock = target.get('dock')
        proxy_model = target.get('proxy_model')
        if dock is None or proxy_model is None:
            return '', 0, None
        filter_widget = getattr(dock, 'filter_line_edit', None)
        filter_text = filter_widget.text() if filter_widget is not None else ''
        list_view = getattr(dock, 'list_view', None)
        current_index = list_view.currentIndex() if list_view is not None else QModelIndex()
        select_index = int(current_index.row()) if current_index.isValid() else 0
        select_path = None
        try:
            if current_index.isValid():
                image = current_index.data(Qt.ItemDataRole.UserRole)
                if image is not None and getattr(image, 'path', None) is not None:
                    select_path = str(image.path)
        except Exception:
            select_path = None
        return str(filter_text or ''), select_index, select_path

    def _restore_refresh_selection(self, target: dict, *, select_index: int, select_path: str | None):
        dock = target.get('dock')
        proxy_model = target.get('proxy_model')
        if dock is None or proxy_model is None:
            return
        list_view = getattr(dock, 'list_view', None)
        if list_view is None:
            return
        target_index = QModelIndex()
        if select_path:
            try:
                source_model = proxy_model.sourceModel()
                src_row = source_model.get_index_for_path(Path(select_path))
                if src_row >= 0:
                    src_index = source_model.index(src_row, 0)
                    target_index = proxy_model.mapFromSource(src_index)
            except Exception:
                target_index = QModelIndex()
        if not target_index.isValid() and proxy_model.rowCount() > 0:
            bounded_row = max(0, min(int(select_index or 0), proxy_model.rowCount() - 1))
            target_index = proxy_model.index(bounded_row, 0)
        if target_index.isValid():
            selection_model = list_view.selectionModel()
            if selection_model is not None:
                selection_model.setCurrentIndex(
                    target_index,
                    QItemSelectionModel.SelectionFlag.ClearAndSelect,
                )
            list_view.scrollTo(target_index, QAbstractItemView.ScrollHint.PositionAtCenter)

    def load_directory_in_active_browser(
        self,
        path: Path,
        *,
        save_path_to_settings: bool = True,
        target_browser: str | None = None,
    ):
        target = (
            target_browser
            if target_browser in {'primary', 'secondary'}
            else self._resolve_directory_target_browser_name()
        )
        if target == 'secondary' and self._secondary_browser is not None:
            resolved = path.resolve()
            self._secondary_browser.load_directory(resolved)
            self._session_settings_set_value('secondary_browser_visible', True)
            self._session_settings_set_value('secondary_browser_restore_on_startup', True)
            if save_path_to_settings:
                self._add_to_recent_directories(str(resolved))
            return
        self.load_directory(path, save_path_to_settings=save_path_to_settings)

    @Slot()
    def select_and_load_directory(self, target_browser: str | None = None):
        target = (
            target_browser
            if target_browser in {'primary', 'secondary'}
            else self._resolve_directory_target_browser_name()
        )
        if target == 'secondary':
            initial_directory = str(
                self._session_settings_value('secondary_browser_directory_path', '', value_type=str) or ''
            )
        else:
            initial_directory = (str(self.directory_path)
                                 if self.directory_path else '')
        caption = (
            'Select directory to load images from in Browser 2'
            if target == 'secondary'
            else 'Select directory to load images from'
        )
        load_directory_path = QFileDialog.getExistingDirectory(
            parent=self,
            caption=caption,
            dir=initial_directory,
        )
        if not load_directory_path:
            return
        self.load_directory_in_active_browser(
            Path(load_directory_path),
            save_path_to_settings=True,
            target_browser=target,
        )

    @Slot()
    def reload_directory(self):
        filter_text, select_index, select_path = self._capture_reload_restore_state()
        self._reload_directory_from_state(
            filter_text=filter_text,
            select_index=select_index,
            select_path=select_path,
        )
        folder_panel = getattr(self, 'folder_tree_panel', None)
        if folder_panel is not None:
            folder_panel.refresh()

    @Slot()
    def refresh_new_media_only(self, target_browser: str | None = None):
        if target_browser in {'primary', 'secondary'}:
            if target_browser == 'secondary':
                secondary = getattr(self, '_secondary_browser', None)
                if secondary is not None and getattr(secondary, 'dock', None) is not None:
                    target = {
                        'browser_name': 'secondary',
                        'dock': secondary.dock,
                        'model': secondary.image_list_model,
                        'proxy_model': secondary.proxy_image_list_model,
                    }
                else:
                    target = None
            else:
                target = {
                    'browser_name': 'primary',
                    'dock': getattr(self, 'image_list', None),
                    'model': getattr(self, 'image_list_model', None),
                    'proxy_model': getattr(self, 'proxy_image_list_model', None),
                }
        else:
            target = self._resolve_refresh_new_media_target()
        if not target:
            return
        model = target.get('model')
        dock = target.get('dock')
        if model is None or dock is None:
            return
        directory_path = getattr(model, '_directory_path', None)
        if not directory_path:
            return

        if self._pending_new_media_refresh_state or getattr(model, '_new_media_refresh_running', False):
            self._log_new_media_refresh_message("Refresh New Media Only is already running.")
            return

        filter_text, select_index, select_path = self._capture_refresh_restore_state(target)
        self._pending_new_media_refresh_state = {
            'target': dict(target),
            'browser_name': str(target.get('browser_name') or 'primary'),
            'directory_path': str(directory_path),
            'filter_text': filter_text,
            'select_index': select_index,
            'select_path': select_path,
        }
        self._update_refresh_new_media_action_state()
        refresh_new_media_action = getattr(self.menu_manager, 'refresh_new_media_only_action', None)
        if refresh_new_media_action is not None:
            refresh_new_media_action.setDisabled(True)
        QTimer.singleShot(50, self, self._begin_refresh_new_media_only)

    @Slot()
    def _begin_refresh_new_media_only(self):
        if self._main_window_closing:
            return
        pending_state = self._pending_new_media_refresh_state or {}
        target = pending_state.get('target') or self._resolve_refresh_new_media_target()
        expected_browser = str(pending_state.get('browser_name') or 'primary')
        if not target or str(target.get('browser_name') or 'primary') != expected_browser:
            target = self._resolve_refresh_new_media_target()
        model = target.get('model') if target else None
        dock = target.get('dock') if target else None
        expected_directory = str(pending_state.get('directory_path') or '')
        actual_directory = str(getattr(model, '_directory_path', '') or '')
        if model is None or dock is None or not expected_directory or actual_directory != expected_directory:
            self._pending_new_media_refresh_state = None
            self._update_refresh_new_media_action_state()
            return

        started = model.start_refresh_new_media_only_async()
        if not started:
            self._pending_new_media_refresh_state = None
            self._update_refresh_new_media_action_state()
            filter_widget = getattr(dock, 'filter_line_edit', None)
            filter_text = str(pending_state.get('filter_text') or (filter_widget.text() if filter_widget is not None else ''))
            select_index = int(pending_state.get('select_index', 0) or 0)
            select_path = pending_state.get('select_path')
            if str(target.get('browser_name')) == 'secondary':
                secondary = getattr(self, '_secondary_browser', None)
                if secondary is not None and expected_directory:
                    secondary.load_directory(Path(expected_directory))
                    if filter_widget is not None and filter_widget.text() != filter_text:
                        filter_widget.setText(filter_text)
                    self._restore_refresh_selection(target, select_index=select_index, select_path=select_path)
            else:
                self._reload_directory_from_state(
                    filter_text=filter_text,
                    select_index=select_index,
                    select_path=select_path,
                )
            return

        self._log_new_media_refresh_message("Refreshing new media in background.")

    @Slot(dict)
    def _on_new_media_refresh_finished(self, refresh_stats: dict):
        if self._main_window_closing:
            return
        if self._native_qt_drag_active():
            # QDrag.exec() pumps a nested Windows message loop. Applying this
            # result resets buffered model rows, so wait until OLE releases the
            # source view and then apply the exact same result.
            deferred_stats = dict(refresh_stats or {})
            QTimer.singleShot(
                50,
                self,
                lambda stats=deferred_stats: self._on_new_media_refresh_finished(stats),
            )
            return

        pending_state = self._pending_new_media_refresh_state or {}
        self._pending_new_media_refresh_state = None
        self._update_refresh_new_media_action_state()

        if refresh_stats.get('stale', False):
            self._log_new_media_refresh_message("Ignored stale new-media refresh result.")
            return

        expected_directory = str(pending_state.get('directory_path') or '')
        actual_directory = str(refresh_stats.get('directory_path') or '')
        browser_name = str(pending_state.get('browser_name') or 'primary')
        target = pending_state.get('target') or self._resolve_refresh_new_media_target()
        if target and str(target.get('browser_name') or 'primary') != browser_name:
            if browser_name == 'secondary':
                secondary = getattr(self, '_secondary_browser', None)
                if secondary is not None:
                    target = {
                        'browser_name': 'secondary',
                        'dock': secondary.dock,
                        'model': secondary.image_list_model,
                        'proxy_model': secondary.proxy_image_list_model,
                    }
            else:
                target = {
                    'browser_name': 'primary',
                    'dock': getattr(self, 'image_list', None),
                    'model': getattr(self, 'image_list_model', None),
                    'proxy_model': getattr(self, 'proxy_image_list_model', None),
                }
        if expected_directory and actual_directory and expected_directory != actual_directory:
            self._log_new_media_refresh_message("Ignored new-media refresh result from previous folder.")
            return

        target_model = target.get('model') if target else None
        live_directory = str(getattr(target_model, '_directory_path', '') or '')
        if actual_directory and live_directory != actual_directory:
            self._log_new_media_refresh_message("Ignored new-media refresh result after folder switch.")
            return

        dock = target.get('dock') if target else None
        filter_widget = getattr(dock, 'filter_line_edit', None) if dock is not None else None
        # Scanning may take seconds. Preserve the selection/filter visible now,
        # including a filter the user cleared, rather than restoring the state
        # that happened to be active when the scan started.
        filter_text, select_index, select_path = self._capture_refresh_restore_state(target or {})

        if not refresh_stats.get('supported', False):
            if browser_name == 'secondary':
                secondary = getattr(self, '_secondary_browser', None)
                if secondary is not None and expected_directory:
                    secondary.load_directory(Path(expected_directory))
            else:
                self._reload_directory_from_state(
                    filter_text=filter_text,
                    select_index=select_index,
                    select_path=select_path,
                )
            return

        if refresh_stats.get('requires_full_reload', False):
            removed_count = int(refresh_stats.get('removed_count', 0) or 0)
            if refresh_stats.get('error'):
                self._log_new_media_refresh_message("New media check failed. Running full reload instead.")
            else:
                self._log_new_media_refresh_message(
                    f"Detected {removed_count:,} removed or renamed {pluralize('file', removed_count)}. "
                    "Running full reload instead."
                )
            if browser_name == 'secondary':
                secondary = getattr(self, '_secondary_browser', None)
                if secondary is not None and expected_directory:
                    secondary.load_directory(Path(expected_directory))
                    if filter_widget is not None and filter_widget.text() != filter_text:
                        filter_widget.setText(filter_text)
                    if target:
                        self._restore_refresh_selection(target, select_index=select_index, select_path=select_path)
            else:
                self._reload_directory_from_state(
                    filter_text=filter_text,
                    select_index=select_index,
                    select_path=select_path,
                )
            return

        target_model = target.get('model') if target else None
        if target_model is None:
            return
        refresh_stats = target_model.apply_refresh_new_media_only_result(refresh_stats)
        added_count = int(refresh_stats.get('added_count', 0) or 0)
        tag_updates_count = int(refresh_stats.get('tag_updates_count', 0) or 0)
        elapsed_ms = int(refresh_stats.get('elapsed_ms', 0) or 0)
        refreshed_model = bool(refresh_stats.get('refreshed_model', False))

        if refreshed_model:
            if filter_widget is not None and filter_widget.text() != filter_text:
                filter_widget.setText(filter_text)
            if browser_name == 'secondary':
                if target:
                    self._restore_refresh_selection(target, select_index=select_index, select_path=select_path)
            else:
                self._restore_directory_selection(
                    select_index=select_index,
                    select_path=select_path,
                )

        if added_count > 0:
            self._log_new_media_refresh_message(
                f"Indexed {added_count:,} new media {pluralize('item', added_count)} "
                f"in {elapsed_ms / 1000:.2f}s."
            )
        elif tag_updates_count > 0:
            self._log_new_media_refresh_message(
                f"Refreshed {tag_updates_count:,} tag sidecar {pluralize('change', tag_updates_count)} "
                f"in {elapsed_ms / 1000:.2f}s."
            )
        else:
            self._log_new_media_refresh_message("No new media detected.")

    @Slot()
    def export_images_dialog(self):
        from dialogs.export_dialog import ExportDialog
        export_dialog = ExportDialog(parent=self, image_list=self.image_list)
        export_dialog.exec()
        return

    @Slot()
    def show_settings_dialog(self):
        from dialogs.settings_dialog import SettingsDialog
        settings_dialog = SettingsDialog(parent=self)
        settings_dialog.exec()

    @Slot()
    def show_tag_search_dialog(self):
        if self._resolve_directory_target_browser_name() == 'secondary':
            dock = self._secondary_browser.dock
        else:
            dock = self.image_list
        query, _ = dock.filter_line_edit.tag_search_parts()
        text, accepted = QInputDialog.getText(
            self, 'Search in Tags',
            'Find text in tags. Leave empty to clear the search.',
            QLineEdit.EchoMode.Normal, query,
        )
        if accepted:
            dock.filter_line_edit.set_tag_search(text)

    @Slot()
    def refresh_tag_search_highlights(self):
        proxy = self.image_tags_editor.proxy_image_list_model
        term = tag_search_highlight(proxy.filter)
        self.image_tags_editor.image_tags_list.delegate.set_tag_search_text(term)
        self.all_tags_editor.all_tags_list.delegate.set_tag_search_text(term)

    @Slot()
    def show_find_and_replace_dialog(self):
        from dialogs.find_and_replace_dialog import FindAndReplaceDialog
        find_and_replace_dialog = FindAndReplaceDialog(
            parent=self, image_list_model=self.image_list_model)
        find_and_replace_dialog.exec()

    @Slot()
    def show_text_transform_tool(self):
        from dialogs.text_transform_tool import TextTransformTool
        if self.text_transform_tool is None:
            self.text_transform_tool = TextTransformTool(self)
        self.text_transform_tool.capture_editor_selection()
        self.text_transform_tool.show()
        self.text_transform_tool.raise_()
        self.text_transform_tool.activateWindow()

    @Slot()
    def apply_last_text_transform(self):
        if self.text_transform_tool is None:
            from dialogs.text_transform_tool import TextTransformTool
            self.text_transform_tool = TextTransformTool(self)
        self.text_transform_tool.apply_last()

    @Slot()
    def show_batch_reorder_tags_dialog(self):
        from dialogs.batch_reorder_tags_dialog import BatchReorderTagsDialog
        batch_reorder_tags_dialog = BatchReorderTagsDialog(
            parent=self, image_list_model=self.image_list_model,
            tag_counter_model=self.tag_counter_model)
        batch_reorder_tags_dialog.exec()

    @Slot()
    def remove_duplicate_tags(self):
        removed_tag_count = self.image_list_model.remove_duplicate_tags()
        message_box = QMessageBox()
        message_box.setWindowTitle('Remove Duplicate Tags')
        message_box.setIcon(QMessageBox.Icon.Information)
        if not removed_tag_count:
            text = 'No duplicate tags were found.'
        else:
            text = (f'Removed {removed_tag_count} duplicate '
                    f'{pluralize("tag", removed_tag_count)}.')
        message_box.setText(text)
        message_box.exec()

    @Slot()
    def remove_empty_tags(self):
        removed_tag_count = self.image_list_model.remove_empty_tags()
        message_box = QMessageBox()
        message_box.setWindowTitle('Remove Empty Tags')
        message_box.setIcon(QMessageBox.Icon.Information)
        if not removed_tag_count:
            text = 'No empty tags were found.'
        else:
            text = (f'Removed {removed_tag_count} empty '
                    f'{pluralize("tag", removed_tag_count)}.')
        message_box.setText(text)
        message_box.exec()

    @Slot()
    def purge_all_tags(self):
        message_box = QMessageBox()
        message_box.setWindowTitle('Purge All Tags from Dataset')
        message_box.setIcon(QMessageBox.Icon.Warning)
        message_box.setText("Are you sure you want to permanently delete ALL tags from every image in the dataset?\n\nThis cannot be undone easily if you do not have backups.")
        message_box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        message_box.setDefaultButton(QMessageBox.StandardButton.No)
        if message_box.exec() == QMessageBox.StandardButton.Yes:
            second_warning = QMessageBox()
            second_warning.setWindowTitle('Confirm Purge')
            second_warning.setIcon(QMessageBox.Icon.Critical)
            second_warning.setText("FINAL WARNING: This will completely wipe all tags.")
            second_warning.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
            second_warning.setDefaultButton(QMessageBox.StandardButton.Cancel)
            if second_warning.exec() == QMessageBox.StandardButton.Yes:
                removed_tag_count = self.image_list_model.purge_all_tags()
                success_box = QMessageBox()
                success_box.setWindowTitle('Purge All Tags Complete')
                success_box.setIcon(QMessageBox.Icon.Information)
                if not removed_tag_count:
                    text_msg = 'No tags were found to purge.'
                else:
                    text_msg = (f'Successfully purged {removed_tag_count} '
                                f'{pluralize("tag", removed_tag_count)}.')
                success_box.setText(text_msg)
                success_box.exec()
                
                # Reapply filter to recalculate total counts and sync masonry
                self.apply_image_list_filter_now()
                if hasattr(self.image_list.list_view, '_recalculate_masonry_if_needed'):
                    self.image_list.list_view._recalculate_masonry_if_needed('purge_all_tags')
                    self.image_list.list_view.viewport().update()


    @Slot()
    def set_image_list_filter(self):
        import time
        timestamp = time.strftime("%H:%M:%S.") + f"{int(time.time() * 1000) % 1000:03d}"
        current_text = self.image_list.filter_line_edit.text()
        print(f"[{timestamp}] 🔤 KEYSTROKE: filter_text='{current_text}'")

        # Notify image list of rapid input for adaptive masonry delay
        self.image_list.list_view.on_filter_keystroke()

        # CRITICAL: Stop any filter timer on new keystroke
        if self._filter_timer.isActive():
            self._filter_timer.stop()
            print(f"[{timestamp}]   -> CANCELLED filter timer")

        # CRITICAL: Cancel any pending masonry recalculation on new keystroke
        if self.image_list.list_view._masonry_recalc_timer.isActive():
            self.image_list.list_view._masonry_recalc_timer.stop()
            print(f"[{timestamp}]   -> CANCELLED pending masonry timer")

        if hasattr(self, '_filter_timer_running') and self._filter_timer_running:
            self._filter_delay = min(self._filter_delay + 5, self._max_delay)

        self._filter_timer_running = True
        self._filter_timer.start(self._filter_delay)

        # Visual feedback - subtle opacity change (works with any theme)
        # self.image_list.filter_line_edit.setStyleSheet(
        #     "QLineEdit { opacity: 0.7; }"
        # )
        
    def _execute_delayed_filter(self):
        """Execute the actual filter and reset state"""
        self._filter_timer_running = False
        self._filter_delay = 250  # Reset to initial delay

        # Reset visual feedback
        set_skin_stylesheet(self.image_list.filter_line_edit, '', 'browser-filter')

        self.delayed_filter(restore_saved_index=False)

    @Slot()
    def apply_image_list_filter_now(self):
        """Force the current filter to apply immediately."""
        if self._filter_timer.isActive():
            self._filter_timer.stop()
            
        # Bypass masonry debounce so UI updates instantly when filter is forced
        if hasattr(self.image_list, 'list_view') and hasattr(self.image_list.list_view, '_last_filter_keystroke_time'):
            self.image_list.list_view._last_filter_keystroke_time = 0
            self.image_list.list_view._rapid_input_detected = False
            
        self._execute_delayed_filter()

    def delayed_filter(self, *, restore_saved_index: bool = True):
        filter_ = self.image_list.filter_line_edit.parse_filter_text()
        cleared_text = self.image_list.apply_image_filter(filter_)
        if filter_ is not None:
            self.image_list.filter_line_edit.remember_filter_history(
                self.image_list.filter_line_edit.text())
        # filter_changed.emit() is already called by set_filter() - don't emit twice!
        if filter_ is None:
            suppress = getattr(self.all_tags_editor.all_tags_list, '_suppress_selection_clear_on_next_empty_filter', False)
            if suppress:
                self.all_tags_editor.all_tags_list._suppress_selection_clear_on_next_empty_filter = False
            else:
                all_tags_list_selection_model = (self.all_tags_editor
                                                 .all_tags_list.selectionModel())
                all_tags_list_selection_model.clearSelection()
                # Clear the current index.
                self.all_tags_editor.all_tags_list.setCurrentIndex(QModelIndex())
            if restore_saved_index and not cleared_text:
                select_index = self._session_settings_value('image_index', 0, value_type=int) or 0
                self.image_list.list_view.setCurrentIndex(
                    self.proxy_image_list_model.index(select_index, 0))
        elif self.image_list_model._view_prepare_owner is None:
            # Paginated filters select their first result once the new view is accepted.
            self.image_list.list_view.setCurrentIndex(
                self.proxy_image_list_model.index(0, 0))

    def _debug_image_enrichment_status(self, image: Image | None) -> tuple[str, str]:
        """Return a compact enrichment status label for selection diagnostics."""
        if image is None:
            return ("unknown", "unknown")

        dims = getattr(image, "dimensions", None)
        if not dims or len(dims) != 2:
            return ("no", "missing")

        try:
            width = dims[0]
            height = dims[1]
        except Exception:
            return ("no", "invalid")

        if width is None or height is None:
            return ("no", "missing")

        try:
            width_i = int(width)
            height_i = int(height)
        except Exception:
            return ("no", "invalid")

        if width_i <= 0 or height_i <= 0:
            return ("no", f"{width_i}x{height_i}")
        if (width_i, height_i) == (512, 512):
            return ("no", "512x512")
        return ("yes", f"{width_i}x{height_i}")

    @Slot()
    def save_image_index(self, proxy_image_index: QModelIndex):
        """Save the index and path of the currently selected image."""
        if self._should_suppress_transient_restore_index(proxy_image_index):
            return
        if self._should_suppress_transient_drag_selection(proxy_image_index):
            return
        # Post-click freeze: ignore recalc-driven selection mutations.
        import time as _t
        view = self.image_list.list_view
        if _t.time() < float(getattr(view, '_user_click_selection_frozen_until', 0.0) or 0.0):
            return
        save_source = "program"
        try:
            source_until = float(getattr(view, '_selection_log_source_until', 0.0) or 0.0)
            source_value = getattr(view, '_selection_log_source', None)
            if _t.time() <= source_until and isinstance(source_value, str) and source_value.strip():
                save_source = source_value.strip()
        except Exception:
            save_source = "program"
        settings_key = ('image_index'
                        if self.proxy_image_list_model.filter is None
                        else 'filtered_image_index')
        self._session_settings_set_value(settings_key, proxy_image_index.row())

        if not proxy_image_index.isValid():
            self._update_main_window_title()
            return

        # Save path for robust restoration (independent of filter/sort)
        if proxy_image_index.isValid():
            source_index = self.proxy_image_list_model.mapToSource(
                proxy_image_index)
            if source_index.isValid():
                try:
                    # Access helper method for path (works for Normal & Paginated)
                    img = self.image_list_model.get_image_at_row(source_index.row())
                    if img:
                        self._directory_restore_selection_path = str(img.path)
                        self._save_folder_last_selected_path(img.path)
                        self._session_settings_set_value('last_selected_path', str(img.path))
                        debug_page = getattr(view, '_current_page', None)
                        try:
                            debug_page = int(debug_page) + 1
                        except Exception:
                            debug_page = "?"
                        try:
                            debug_index = self.image_list_model.get_global_index_for_row(source_index.row())
                            if not (isinstance(debug_index, int) and debug_index >= 0):
                                debug_index = int(source_index.row())
                        except Exception:
                            debug_index = int(source_index.row())
                        enriched_state, dims_state = self._debug_image_enrichment_status(img)
                        diagnostic_print(
                            f"{diagnostic_time_prefix()} [SAVE] Selected path: {img.path.name} "
                            f"| page={debug_page} | index={debug_index} "
                            f"| enriched={enriched_state} | dims={dims_state} "
                            f"| source={save_source}",
                            detail="essential",
                        )
                        if save_source == "user_click":
                            view._selection_log_source = "program"
                            view._selection_log_source_until = 0.0
                        self._update_main_window_title(img.path)
                    else:
                        self._update_main_window_title()
                except (IndexError, AttributeError):
                    self._update_main_window_title()
            else:
                self._update_main_window_title()

    def _save_cached_image_selection_on_close(self):
        """Persist selection state without dereferencing Qt model indexes."""
        view = getattr(getattr(self, 'image_list', None), 'list_view', None)
        if view is None:
            return

        rank = getattr(view, '_selected_global_index', None)
        if not (isinstance(rank, int) and rank >= 0):
            rank = getattr(view, '_current_global_row_cache', None)
        if isinstance(rank, int) and rank >= 0:
            filter_value = getattr(
                getattr(self, 'proxy_image_list_model', None),
                'filter',
                None,
            )
            settings_key = 'image_index' if filter_value is None else 'filtered_image_index'
            self._session_settings_set_value(settings_key, int(rank))

        image = getattr(getattr(self, 'image_viewer', None), 'current_media', None)
        path_value = getattr(image, 'path', None)
        if path_value is None:
            path_value = getattr(self, '_directory_restore_selection_path', None)
        if path_value:
            path = Path(path_value)
            self._directory_restore_selection_path = str(path)
            self._save_folder_last_selected_path(path)
            self._session_settings_set_value('last_selected_path', str(path))

    def _should_suppress_transient_restore_index(self, proxy_image_index: QModelIndex) -> bool:
        """Ignore intermediate selection/current changes while startup restore is settling."""
        if not getattr(self, '_restore_in_progress', False):
            return False
        target = int(getattr(self, '_restore_target_global_rank', -1) or -1)
        if target < 0:
            return False
        if not proxy_image_index.isValid():
            return True
        try:
            src_index = self.proxy_image_list_model.mapToSource(proxy_image_index)
            if not src_index.isValid():
                return True
            mapped = self.image_list_model.get_global_index_for_row(src_index.row())
            if isinstance(mapped, int) and mapped >= 0:
                return mapped != target
            return True
        except Exception:
            return True

    def _proxy_index_to_global_rank(self, proxy_image_index: QModelIndex) -> int:
        """Map proxy index to stable global rank; returns -1 on failure."""
        if not proxy_image_index.isValid():
            return -1
        try:
            src_index = self.proxy_image_list_model.mapToSource(proxy_image_index)
            if not src_index.isValid():
                return -1
            mapped = self.image_list_model.get_global_index_for_row(src_index.row())
            return int(mapped) if isinstance(mapped, int) and mapped >= 0 else -1
        except Exception:
            return -1

    def _should_suppress_transient_drag_selection(self, proxy_image_index: QModelIndex) -> bool:
        """Ignore selection churn caused by buffered page remaps during/after drag jumps."""
        view = self.image_list.list_view
        if getattr(view, '_committing_jump_selection', False):
            return True
        source_model = self.image_list_model
        paginated = bool(
            hasattr(source_model, '_paginated_mode')
            and source_model._paginated_mode
        )
        virtual_list_active = bool(
            paginated
            and hasattr(view, '_virtual_list_is_active')
            and view._virtual_list_is_active(source_model)
        )

        # Thumbnail click-drag gesture is in progress: defer main-viewer update
        # until release decides if it was a click or a drag.
        if bool(getattr(view, '_suppress_selection_commit_until_release', False)):
            # Defensive fallback: if a release event was missed, do not keep
            # suppression latched forever.
            if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
                return True
            view._suppress_selection_commit_until_release = False

        if not (
            paginated
            and (view.use_masonry or virtual_list_active)
        ):
            return False

        now = time.time()
        lock_until = float(getattr(view, '_selected_global_lock_until', 0.0) or 0.0)
        restore_until = float(getattr(view, '_restore_anchor_until', 0.0) or 0.0)
        restore_global = (
            getattr(view, '_restore_target_global_index', None)
            if now < restore_until else
            None
        )
        selected_global = (
            getattr(view, '_selected_global_lock_value', None)
            if now < lock_until else
            getattr(view, '_selected_global_index', None)
        )
        if not (isinstance(selected_global, int) and selected_global >= 0):
            selected_global = restore_global
        exact_jump_target = None
        try:
            jump_kind = getattr(view, '_last_explicit_jump_kind', None)
            jump_until = float(getattr(view, '_last_explicit_jump_until', 0.0) or 0.0)
            jump_target = getattr(view, '_last_explicit_jump_target_global', None)
            if (
                jump_kind == "index_input"
                and now < jump_until
                and isinstance(jump_target, int)
                and jump_target >= 0
            ):
                exact_jump_target = int(jump_target)
        except Exception:
            exact_jump_target = None
        if not (isinstance(selected_global, int) and selected_global >= 0):
            if exact_jump_target is None:
                return False

        # Live drag/preview: never treat current-index remaps as user selection changes.
        if getattr(view, '_scrollbar_dragging', False) or getattr(view, '_drag_preview_mode', False):
            return True

        release_active = now < float(getattr(view, '_drag_release_anchor_until', 0.0) or 0.0)
        loading_pages = bool(getattr(source_model, '_loading_pages', set()))
        enrichment_running = bool(getattr(source_model, '_enrichment_running', False))
        if virtual_list_active:
            mapped = self._proxy_index_to_global_rank(proxy_image_index)
            if mapped < 0:
                return True
            # In fixed-row virtual list mode, the stable global selection owns
            # the viewer while paginated rows are being remapped underneath.
            if loading_pages and int(mapped) != int(selected_global):
                return True
            return False

        mapped = self._proxy_index_to_global_rank(proxy_image_index)
        if mapped < 0:
            return True

        if (
            view.use_masonry
            and getattr(view, '_mouse_scrolling', False)
            and isinstance(selected_global, int)
            and selected_global >= 0
            and int(mapped) != int(selected_global)
        ):
            schedule_rebind = getattr(view, '_schedule_rebind_current_index_to_selected_global', None)
            if callable(schedule_rebind):
                try:
                    schedule_rebind()
                except Exception:
                    pass
            return True

        if isinstance(restore_global, int) and restore_global >= 0 and int(mapped) != int(restore_global):
            return True

        if exact_jump_target is not None and int(mapped) != int(exact_jump_target):
            return True

        # In masonry mode, an active drag-jump lock means "selection identity
        # is frozen until an explicit user action releases it". Keep ignoring
        # remapped current indexes even after the short release-anchor window ends.
        if now < lock_until and int(mapped) != int(selected_global):
            return True

        if enrichment_running and int(mapped) != int(selected_global):
            schedule_rebind = getattr(view, '_schedule_rebind_current_index_to_selected_global', None)
            if callable(schedule_rebind):
                try:
                    schedule_rebind()
                except Exception:
                    pass
            return True

        if not (release_active or loading_pages):
            return False

        # During drag-release stabilization, only accept current changes that still
        # point to the stable selected global.
        return int(mapped) != int(selected_global)

    def commit_thumbnail_click_selection(self, proxy_image_index: QModelIndex | None = None):
        """Apply deferred thumbnail click selection after release (not drag)."""
        index = proxy_image_index if isinstance(proxy_image_index, QModelIndex) and proxy_image_index.isValid() else self.image_list_selection_model.currentIndex()
        if not index.isValid():
            return
        self._set_explicit_action_target_viewer(self.get_selection_target_viewer())
        if self._context_switch_manager is not None and self._context_switch_manager.active_context != 'primary':
            self._context_switch_manager.restore_primary()
        try:
            self.set_active_viewer(self.get_selection_target_viewer())
        except Exception:
            pass
        view = self.image_list.list_view
        restore_freeze_until = float(
            getattr(view, '_user_click_selection_frozen_until', 0.0) or 0.0
        )
        # This is the explicit release-time commit for a deliberate click.
        # Temporarily bypass the post-click freeze so the clicked item is
        # actually persisted, then restore the freeze to block later remaps.
        view._user_click_selection_frozen_until = 0.0
        self.save_image_index(index)
        view._user_click_selection_frozen_until = restore_freeze_until
        try:
            self.image_list.update_image_index_label(index)
        except Exception:
            pass
        try:
            self.ideogram_caption_editor.load_media(
                index.data(Qt.ItemDataRole.UserRole)
            )
        except Exception:
            pass
        try:
            self.get_selection_target_viewer().load_image(index)
        except Exception:
            pass
        try:
            self.image_tags_editor.load_image_tags(index)
        except Exception:
            pass


    @Slot(float)
    def set_rating(self, rating: float, interactive: bool = False,
                   event: QMouseEvent|None = None, *, mixed: bool = False):
        """Set the rating from 0.0 to 1.0."""
        if event is not None and (event.modifiers() & Qt.ControlModifier) == Qt.ControlModifier:
            # don't set the image but instead the filter
            is_shift = (event.modifiers() & Qt.ShiftModifier) == Qt.ShiftModifier
            stars_value = float(rating or 0.0) * 5.0
            if abs(stars_value - round(stars_value)) <= 1e-6:
                value_text = str(int(round(stars_value)))
            else:
                value_text = f"{stars_value:.1f}".rstrip('0').rstrip('.')
            stars = f"stars:{'>=' if is_shift else '='}{value_text}"
            self.image_list.filter_line_edit.setText(stars)
            return

        rating = max(0.0, min(1.0, float(rating or 0.0)))
        if not interactive:
            self._set_rating_controls_value(rating, mixed=mixed)
            return

        target_context = self._rating_reaction_target_context()
        rating_updated_at = time.time()

        def _virtual_rating_updates(image):
            if abs(float(getattr(image, 'rating', 0.0) or 0.0) - rating) <= 1e-6:
                return {}
            return {
                'rating': rating,
                'reaction_updated_at': rating_updated_at,
            }

        if self._apply_virtual_metadata_selection(
            target_context,
            action_name='Change rating',
            updates_for_image=_virtual_rating_updates,
        ):
            return
        if not self._ensure_materialized_target_selection(
            target_context,
            'Change Ratings',
        ):
            return
        targets = list(target_context.get('images') or [])
        if not targets:
            return
        owner_model = target_context.get('source_model') or self.image_list_model
        owner_proxy_model = target_context.get('proxy_model') or self.proxy_image_list_model
        owner_list_view = target_context.get('list_view')

        changed_images = [
            image for image in targets
            if abs(float(getattr(image, 'rating', 0.0) or 0.0) - rating) > 1e-6
        ]
        if not changed_images:
            self._sync_rating_controls_from_context()
            return

        if len(changed_images) == 1:
            owner_model.add_image_to_undo_stack(
                changed_images[0],
                action_name='Change rating',
                should_ask_for_confirmation=False,
            )
        else:
            owner_model.add_images_to_undo_stack(
                changed_images,
                action_name='Change rating',
                should_ask_for_confirmation=False,
            )

        reaction_updated_at = time.time()
        for image in changed_images:
            image.rating = rating
            image.reaction_updated_at = reaction_updated_at
            QTimer.singleShot(
                0,
                owner_model,
                lambda img=image, model=owner_model: model.write_meta_to_disk(
                    img, refresh_review_time=True
                ),
            )

        self._emit_image_rows_changed(
            changed_images,
            source_model=owner_model,
            proxy_model=owner_proxy_model,
            list_view=owner_list_view,
        )
        feedback_target_global = self._image_to_global_rank(changed_images[0]) if changed_images else None
        self._show_reaction_feedback(
            'stars',
            stars=float(rating or 0.0) * 5.0,
            target_global=feedback_target_global,
        )
        # Avoid unnecessary proxy invalidation/layout churn in masonry mode.
        # Re-apply filter only when the active filter actually depends on rating.
        active_filter = getattr(owner_proxy_model, 'filter', None)
        if self._filter_uses_star_rating(active_filter):
            if owner_proxy_model is self.proxy_image_list_model:
                self._arm_masonry_refresh_anchor()
            owner_proxy_model.set_filter(active_filter)
        self._refresh_reaction_sort_if_active(
            changed_images,
            source_model=owner_model,
            sync_rating=True,
        )
        self._force_immediate_review_badge_repaint()
        self._sync_rating_controls_from_context()

    @Slot(str)
    def apply_reaction_filter(self, reaction: str):
        """Apply a filter that targets one reaction flag."""
        reaction_name = str(reaction or '').strip().lower()
        if reaction_name not in {'love', 'bomb'}:
            return
        self.image_list.filter_line_edit.setText(f'{reaction_name}:true')

    @Slot(str)
    def apply_review_filter(self, filter_text: str):
        """Apply a filter that targets one review badge."""
        normalized = str(filter_text or '').strip()
        if not normalized:
            return
        self.image_list.filter_line_edit.setText(normalized)

    def set_reactions(
        self,
        love: bool | None,
        bomb: bool | None,
        interactive: bool = False,
        *,
        changed_kind: str | None = None,
        love_mixed: bool = False,
        bomb_mixed: bool = False,
    ):
        if not interactive:
            self._set_reaction_controls_value(
                bool(love),
                bool(bomb),
                love_mixed=love_mixed,
                bomb_mixed=bomb_mixed,
            )
            return

        target_context = self._rating_reaction_target_context()
        reaction_updated_at = time.time()

        def _stickers_after_reaction_change(image):
            sticker_ids_to_remove = set()
            if love is False:
                sticker_ids_to_remove.add('reaction_love')
            if bomb is False:
                sticker_ids_to_remove.add('reaction_bomb')
            if not sticker_ids_to_remove:
                return tuple(getattr(image, 'review_stickers', ()) or ())
            return tuple(
                sticker for sticker in (getattr(image, 'review_stickers', ()) or ())
                if sticker.badge_id not in sticker_ids_to_remove
            )

        def _virtual_reaction_updates(image):
            current_love = bool(getattr(image, 'love', False))
            current_bomb = bool(getattr(image, 'bomb', False))
            next_love = current_love if love is None else bool(love)
            next_bomb = current_bomb if bomb is None else bool(bomb)
            next_stickers = _stickers_after_reaction_change(image)
            stickers_changed = next_stickers != tuple(
                getattr(image, 'review_stickers', ()) or ()
            )
            if (current_love, current_bomb) == (next_love, next_bomb) and not stickers_changed:
                return {}
            updates = {
                'love': next_love,
                'bomb': next_bomb,
            }
            if (current_love, current_bomb) != (next_love, next_bomb):
                updates['reaction_updated_at'] = reaction_updated_at
            if stickers_changed:
                updates['review_stickers'] = next_stickers
                updates['stickers_dirty'] = True
            return updates

        if self._apply_virtual_metadata_selection(
            target_context,
            action_name='Change reactions',
            updates_for_image=_virtual_reaction_updates,
        ):
            return
        if not self._ensure_materialized_target_selection(
            target_context,
            'Change Reactions',
        ):
            return
        targets = list(target_context.get('images') or [])
        if not targets:
            return
        owner_model = target_context.get('source_model') or self.image_list_model
        owner_proxy_model = target_context.get('proxy_model') or self.proxy_image_list_model
        owner_list_view = target_context.get('list_view')

        changed_images = []
        reaction_changed_images = []
        sticker_changed_images = []
        for image in targets:
            current_love = bool(getattr(image, 'love', False))
            current_bomb = bool(getattr(image, 'bomb', False))
            next_love = current_love if love is None else bool(love)
            next_bomb = current_bomb if bomb is None else bool(bomb)
            next_stickers = _stickers_after_reaction_change(image)
            stickers_changed = next_stickers != tuple(
                getattr(image, 'review_stickers', ()) or ()
            )
            if current_love != next_love or current_bomb != next_bomb:
                reaction_changed_images.append(image)
            if stickers_changed:
                sticker_changed_images.append(image)
            if current_love != next_love or current_bomb != next_bomb or stickers_changed:
                changed_images.append(image)

        if not changed_images:
            self._sync_rating_controls_from_context()
            return

        if len(changed_images) == 1:
            owner_model.add_image_to_undo_stack(
                changed_images[0],
                action_name='Change reactions',
                should_ask_for_confirmation=False,
            )
        else:
            owner_model.add_images_to_undo_stack(
                changed_images,
                action_name='Change reactions',
                should_ask_for_confirmation=False,
            )

        reaction_updated_at = time.time()
        for image in changed_images:
            current_love = bool(getattr(image, 'love', False))
            current_bomb = bool(getattr(image, 'bomb', False))
            if love is not None:
                image.love = bool(love)
            if bomb is not None:
                image.bomb = bool(bomb)
            if current_love != bool(image.love) or current_bomb != bool(image.bomb):
                image.reaction_updated_at = reaction_updated_at
            next_stickers = _stickers_after_reaction_change(image)
            if next_stickers != tuple(getattr(image, 'review_stickers', ()) or ()):
                image.review_stickers = next_stickers
                image.stickers_dirty = True
            QTimer.singleShot(
                0,
                lambda img=image, model=owner_model: model.persist_reaction_state(img),
            )

        self._emit_image_rows_changed(
            changed_images,
            source_model=owner_model,
            proxy_model=owner_proxy_model,
            list_view=owner_list_view,
        )
        if sticker_changed_images:
            self._refresh_review_sticker_overlays(
                sticker_changed_images,
                source_model=owner_model,
            )
        if not reaction_changed_images:
            self._force_immediate_review_badge_repaint()
            self._sync_rating_controls_from_context()
            return
        feedback_kind = str(changed_kind or '').strip().lower()
        if feedback_kind == 'love':
            feedback_enabled = bool(love)
        else:
            feedback_kind = 'bomb'
            feedback_enabled = bool(bomb)
        feedback_target_global = self._image_to_global_rank(changed_images[0]) if changed_images else None
        self._show_reaction_feedback(
            feedback_kind,
            enabled=feedback_enabled,
            target_global=feedback_target_global,
        )
        active_filter = getattr(owner_proxy_model, 'filter', None)
        if self._filter_uses_reactions(active_filter):
            if owner_proxy_model is self.proxy_image_list_model:
                self._arm_masonry_refresh_anchor()
            owner_proxy_model.set_filter(active_filter)
        self._refresh_reaction_sort_if_active(
            reaction_changed_images,
            source_model=owner_model,
            sync_reactions=True,
        )
        self._force_immediate_review_badge_repaint()
        self._sync_rating_controls_from_context()

    def set_review_rank(self, rank: int, interactive: bool = False):
        """Set or clear the numeric review rank for the current review target."""
        normalized_rank, _ = normalize_review_state(rank, 0)
        if not interactive:
            return

        target_context = self._review_target_context()
        if self._apply_virtual_review_selection(
            target_context,
            action_name='Change review rank',
            transform=lambda _rank, flags: (
                int(normalized_rank),
                int(flags) & ~int(ReviewFlag.REJECT)
                if normalized_rank > 0
                else int(flags),
            ),
        ):
            return
        if not self._ensure_materialized_target_selection(
            target_context,
            'Change Review Rank',
        ):
            return
        targets = list(target_context.get('images') or [])
        if not targets:
            return

        changed_states: list[tuple[Image, int, int]] = []
        for image in targets:
            current_rank, current_flags = normalize_review_state(
                getattr(image, 'review_rank', 0),
                getattr(image, 'review_flags', 0),
            )
            next_rank = int(normalized_rank)
            next_flags = int(current_flags)
            if next_rank > 0:
                next_flags &= ~int(ReviewFlag.REJECT)
            next_rank, next_flags = normalize_review_state(next_rank, next_flags)
            if current_rank != next_rank or current_flags != next_flags:
                changed_states.append((image, int(next_rank), int(next_flags)))
        self._commit_review_state_changes(
            changed_states,
            action_name='Change review rank',
            source_model=target_context.get('source_model'),
            proxy_model=target_context.get('proxy_model'),
            list_view=target_context.get('list_view'),
        )

    def set_review_flag_state(
        self,
        flag: ReviewFlag,
        enabled: bool,
        interactive: bool = False,
    ):
        """Toggle one structured review flag on the current review target."""
        if not interactive:
            return

        target_context = self._review_target_context()
        flag_value = int(flag)

        def _virtual_flag_transform(rank, flags):
            next_flags = (
                int(flags) | flag_value
                if enabled
                else int(flags) & ~flag_value
            )
            next_rank = 0 if flag == ReviewFlag.REJECT and enabled else int(rank)
            return next_rank, next_flags

        if self._apply_virtual_review_selection(
            target_context,
            action_name='Change review mark',
            transform=_virtual_flag_transform,
        ):
            return
        if not self._ensure_materialized_target_selection(
            target_context,
            'Change Review Mark',
        ):
            return
        targets = list(target_context.get('images') or [])
        if not targets:
            return

        changed_states: list[tuple[Image, int, int]] = []
        for image in targets:
            current_rank, current_flags = normalize_review_state(
                getattr(image, 'review_rank', 0),
                getattr(image, 'review_flags', 0),
            )
            next_flags = int(current_flags)
            if enabled:
                next_flags |= flag_value
            else:
                next_flags &= ~flag_value
            next_rank = int(current_rank)
            if flag == ReviewFlag.REJECT and enabled:
                next_rank = 0
            next_rank, next_flags = normalize_review_state(next_rank, next_flags)
            if current_rank != next_rank or current_flags != next_flags:
                changed_states.append((image, int(next_rank), int(next_flags)))
        self._commit_review_state_changes(
            changed_states,
            action_name='Change review mark',
            source_model=target_context.get('source_model'),
            proxy_model=target_context.get('proxy_model'),
            list_view=target_context.get('list_view'),
        )

    def _arm_masonry_refresh_anchor(self):
        """Keep selected masonry item stable across filter-triggered relayout."""
        view = self.image_list.list_view if hasattr(self, "image_list") else None
        if view is None or not bool(getattr(view, "use_masonry", False)):
            return

        source_model = self.image_list_model
        if source_model is None:
            return

        target_global = getattr(view, "_selected_global_index", None)
        if not (isinstance(target_global, int) and target_global >= 0):
            try:
                cur = self.image_list_selection_model.currentIndex()
            except Exception:
                cur = QModelIndex()
            mapped = self._proxy_index_to_global_rank(cur) if cur.isValid() else -1
            if isinstance(mapped, int) and mapped >= 0:
                target_global = int(mapped)
        if not (isinstance(target_global, int) and target_global >= 0):
            return

        try:
            page_size = int(getattr(source_model, "PAGE_SIZE", 1000) or 1000)
        except Exception:
            page_size = 1000
        target_page = max(0, int(target_global) // max(1, page_size))

        import time as _t
        view._selected_global_index = int(target_global)
        view._restore_target_global_index = int(target_global)
        view._restore_target_page = int(target_page)
        view._restore_anchor_until = _t.time() + 4.0
        view._recenter_after_layout = True

        if hasattr(source_model, "ensure_pages_for_range"):
            try:
                source_model.ensure_pages_for_range(int(target_global), int(target_global) + 1)
            except Exception:
                pass

    def _refresh_reaction_sort_if_active(
        self,
        changed_images: list[Image] | None = None,
        *,
        source_model=None,
        sync_rating: bool = False,
        sync_reactions: bool = False,
    ):
        """Replay reaction sorting after edits when that sort mode is active."""
        if source_model is not None and source_model is not self.image_list_model:
            return
        image_list = getattr(self, "image_list", None)
        if image_list is None:
            return
        sort_combo = getattr(image_list, "sort_combo_box", None)
        if sort_combo is None:
            return
        current_sort = str(sort_combo.currentText() or "")
        if current_sort != 'Love / Rate / Bomb':
            return
        model = getattr(self, "image_list_model", None)
        if bool(getattr(model, "_paginated_mode", False)) and changed_images:
            for image in changed_images:
                try:
                    if sync_rating and hasattr(model, "_save_rating_to_db"):
                        model._save_rating_to_db(image)
                    if sync_reactions and hasattr(model, "save_reactions_to_db"):
                        model.save_reactions_to_db(image)
                except Exception:
                    pass
            try:
                view = getattr(image_list, "list_view", None)
                current_image = None
                current_selected_global = None
                if view is not None:
                    current_index = view.currentIndex()
                    current_selected_global = getattr(view, "_selected_global_index", None)
                    if current_index.isValid():
                        source_index = self.proxy_image_list_model.mapToSource(current_index)
                        if source_index.isValid():
                            current_image = model.data(source_index, Qt.ItemDataRole.UserRole)
                if current_image is not None and any(
                    getattr(current_image, "path", None) == getattr(image, "path", None)
                    for image in changed_images
                ):
                    if not isinstance(current_selected_global, int) or current_selected_global < 0:
                        if view is not None and hasattr(model, "get_global_index_for_row"):
                            try:
                                source_index = self.proxy_image_list_model.mapToSource(view.currentIndex())
                                if source_index.isValid():
                                    candidate = model.get_global_index_for_row(source_index.row())
                                    if isinstance(candidate, int) and candidate >= 0:
                                        current_selected_global = int(candidate)
                            except Exception:
                                pass
                    if isinstance(current_selected_global, int) and current_selected_global >= 0:
                        total_count = int(getattr(model, "_total_count", 0) or 0)
                        next_global = current_selected_global + 1
                        if total_count > 0:
                            next_global = min(next_global, total_count - 1)
                        setattr(image_list, "_reaction_sort_selection_global_override", int(next_global))
            except Exception:
                pass
        def _replay_reaction_sort():
            current_text = str(sort_combo.currentText() or "")
            if current_text != 'Love / Rate / Bomb':
                return
            self._arm_masonry_refresh_anchor()
            image_list._on_sort_changed(current_text, preserve_selection=True)
        QTimer.singleShot(0, _replay_reaction_sort)

    def _filter_uses_star_rating(self, filter_node) -> bool:
        """Return True if a filter tree contains a `stars` predicate."""
        return self._filter_uses_predicates(filter_node, 'stars')

    def _filter_uses_reactions(self, filter_node) -> bool:
        """Return True if a filter tree contains `love` or `bomb` predicates."""
        return self._filter_uses_predicates(filter_node, 'love', 'bomb')

    def _filter_uses_review(self, filter_node) -> bool:
        """Return True if a filter tree contains review predicates."""
        return self._filter_uses_predicates(filter_node, 'review', 'review_rank')

    def _filter_uses_predicates(self, filter_node, *predicates: str) -> bool:
        """Return True if a filter tree contains any named predicate."""
        if filter_node is None:
            return False
        predicate_names = {
            str(name).strip().lower()
            for name in predicates
            if str(name).strip()
        }
        if not predicate_names:
            return False
        stack = [filter_node]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                if node and str(node[0]).lower() in predicate_names:
                    return True
                for part in node:
                    if isinstance(part, list):
                        stack.append(part)
                    elif isinstance(part, str):
                        lowered = part.lower()
                        if any(f'{predicate}:' in lowered for predicate in predicate_names):
                            return True
            elif isinstance(node, str):
                lowered = node.lower()
                if any(f'{predicate}:' in lowered for predicate in predicate_names):
                    return True
        return False


    @Slot()
    def update_image_tags(self):
        if getattr(self.image_tags_editor, 'is_loading_tags', False):
            return
        image_index = self.image_tags_editor.image_index
        image: Image | None = None
        if image_index is not None and image_index.isValid():
            image = self.image_list_model.data(
                image_index,
                Qt.ItemDataRole.UserRole,
            )
        if image is None:
            image = getattr(self.image_tags_editor, 'image_reference', None)
        if image is None:
            return
        old_tags = image.tags
        entries = self.image_tags_editor.caption_entries()
        new_tags = included_caption_tags(entries)
        if old_tags == new_tags:
            if self.image_tags_editor.should_persist_caption_workspace():
                self._persist_caption_workspace(image, entries)
            return
        old_tags_count = len(old_tags)
        new_tags_count = len(new_tags)
        if new_tags_count > old_tags_count:
            self.image_list_model.add_to_undo_stack(
                action_name='Add Tag', should_ask_for_confirmation=False)
        elif new_tags_count == old_tags_count:
            if set(new_tags) == set(old_tags):
                self.image_list_model.add_to_undo_stack(
                    action_name='Reorder Tags',
                    should_ask_for_confirmation=False)
            else:
                self.image_list_model.add_to_undo_stack(
                    action_name='Rename Tag',
                    should_ask_for_confirmation=False)
        elif old_tags_count - new_tags_count == 1:
            self.image_list_model.add_to_undo_stack(
                action_name='Delete Tag', should_ask_for_confirmation=False)
        else:
            self.image_list_model.add_to_undo_stack(
                action_name='Delete Tags', should_ask_for_confirmation=False)
        image_reference = (
            image
            if image_index is None or not image_index.isValid()
            else image_index
        )
        persist_workspace = self.image_tags_editor.should_persist_caption_workspace()
        if persist_workspace:
            # Save classification state before changing the .txt projection.
            # The subsequent model refresh can then reload a complete
            # workspace instead of observing a transient partial state.
            if not self._persist_caption_workspace(
                image,
                entries,
                refresh_view=False,
            ):
                return
        self.image_list_model.update_image_tags(image_reference, new_tags)

    @Slot(object, list)
    def update_caption_workspace(self, image: Image, entries: list[dict]):
        """Apply opt-in caption classifications and final-caption projection."""
        if image is None:
            return
        included_tags = included_caption_tags(entries)
        if not self._persist_caption_workspace(
            image,
            entries,
            refresh_view=False,
        ):
            return
        self.image_list_model.update_image_tags(image, included_tags)

    @Slot()
    def exclude_all_tags_except_first(self):
        """Exclude all caption entries after the first on selected images."""
        batch_getter = getattr(self.image_list.list_view, 'get_selected_image_batch', None)
        selected_batch = batch_getter() if callable(batch_getter) else []
        if not selected_batch:
            self.statusBar().showMessage(
                'Select one or more images first.',
                3000,
            )
            return
        changed_count = self.image_list_model.exclude_tags_after_first(
            selected_batch,
        )
        self.statusBar().showMessage(
            f'Excluded tags after the first caption on {changed_count} image'
            f'{"s" if changed_count != 1 else ""}.',
            4000,
        )

    @Slot()
    def include_all_caption_entries(self):
        """Clear caption exclusions on all selected images."""
        batch_getter = getattr(self.image_list.list_view, 'get_selected_image_batch', None)
        selected_batch = batch_getter() if callable(batch_getter) else []
        if not selected_batch:
            self.statusBar().showMessage(
                'Select one or more images first.',
                3000,
            )
            return
        changed_count = self.image_list_model.include_all_caption_entries(
            selected_batch,
        )
        self.statusBar().showMessage(
            f'Included all caption entries on {changed_count} image'
            f'{"s" if changed_count != 1 else ""}.',
            4000,
        )

    def _persist_caption_workspace(
        self,
        image: Image,
        entries: list[dict],
        *,
        refresh_view: bool = True,
    ) -> bool:
        try:
            needs_review_count, excluded_count = save_caption_workspace(
                image.path,
                entries,
            )
        except OSError as exc:
            QMessageBox.warning(
                self,
                'Caption Status Error',
                f'Could not save caption classifications for {image.path.name}: {exc}',
            )
            return False
        image.caption_needs_review_count = needs_review_count
        image.caption_excluded_count = excluded_count
        if image is getattr(self.image_tags_editor, 'image_reference', None):
            self.image_tags_editor.mark_caption_workspace_persisted(
                needs_review_count > 0 or excluded_count > 0
            )
        self.image_list_model.update_caption_attention_counts(
            image,
            needs_review_count,
            excluded_count,
            refresh_view=refresh_view,
        )
        return True


    @Slot(str, str)
    def set_image_list_filter_text(self, selected_tag: str,
                                   composition_mode: str = 'replace'):
        """
        Construct and set the image list filter text from the selected tag in
        the all tags list.
        """
        escaped_selected_tag = (selected_tag.replace('\\', '\\\\')
                                .replace('"', r'\"').replace("'", r"\'"))
        tag_filter = f'tag:"{escaped_selected_tag}"'
        filter_edit = self.image_list.filter_line_edit
        search_term, current_filter = filter_edit.tag_search_parts()
        if composition_mode != 'replace' and current_filter:
            operator = 'OR' if composition_mode == 'or' else 'AND'
            tag_filter = f'({current_filter}) {operator} {tag_filter}'
        filter_edit.setText(filter_edit.with_tag_search(search_term, tag_filter))

    @Slot(str)
    def add_tag_to_selected_images(self, tag: str):
        selected_images = self.image_list.list_view.get_selected_image_batch()
        self.image_list_model.add_tags([tag], selected_images)
        self.image_tags_editor.select_last_tag()


    def restore(self):
        # Restore the window geometry and state.
        import time
        geometry_bytes = (
            self._session_settings_value('geometry', None, value_type=bytes)
            if self._session_settings_contains('geometry')
            else None
        )
        window_state_bytes = (
            self._session_settings_value('window_state', None, value_type=bytes)
            if self._session_settings_contains('window_state')
            else None
        )
        was_fullscreen = self._session_settings_value(
            'main_window_is_fullscreen',
            False,
            value_type=bool,
        )
        was_maximized = self._session_settings_value(
            'main_window_is_maximized',
            False,
            value_type=bool,
        )

        if geometry_bytes:
            self.restoreGeometry(geometry_bytes)
        else:
            normal_rect = self._session_settings_value('main_window_normal_geometry', None)
            if normal_rect is not None and hasattr(normal_rect, 'isValid') and normal_rect.isValid():
                self.setGeometry(normal_rect)
            else:
                self.showMaximized()

        restore_secondary_flag = self._session_settings_value(
            'secondary_browser_restore_on_startup',
            False,
            value_type=bool,
        )
        legacy_visible_flag = self._session_settings_value(
            'secondary_browser_visible',
            False,
            value_type=bool,
        )
        saved_secondary_dir = self._session_settings_value(
            'secondary_browser_directory_path',
            '',
            value_type=str,
        )
        saved_secondary_exists = bool(saved_secondary_dir and Path(saved_secondary_dir).exists())
        restore_secondary = bool(
            (not self._startup_has_explicit_target)
            and (restore_secondary_flag or legacy_visible_flag)
        )
        diagnostic_print(
            "[RESTORE][Browser2] startup "
            f"restore_flag={restore_secondary_flag} legacy_visible={legacy_visible_flag} "
            f"explicit_target={self._startup_has_explicit_target} "
            f"folder='{saved_secondary_dir}' folder_exists={saved_secondary_exists} "
            f"restore={restore_secondary} has_window_state={window_state_bytes is not None}",
            detail="verbose",
        )
        if restore_secondary:
            self._secondary_browser_restore_in_progress = True
            try:
                self._ensure_secondary_browser()
            finally:
                self._secondary_browser_restore_in_progress = False

        if window_state_bytes:
            restored = self.restoreState(window_state_bytes)
            if restored:
                self._folders_need_initial_layout = (
                    self.folder_tree_panel.isHidden()
                    and not self._session_settings_value('folders_layout_initialized', False, value_type=bool)
                )
            diagnostic_print(f"[RESTORE][Browser2] restoreState result={restored}", detail="verbose")

        if restore_secondary and self._secondary_browser is not None:
            self._secondary_browser.dock.show()
            if not window_state_bytes:
                self._place_secondary_browser(self._saved_secondary_browser_placement())
            self._session_settings_set_value('secondary_browser_visible', True)
            self._session_settings_set_value('secondary_browser_restore_on_startup', True)
            diagnostic_print(
                "[RESTORE][Browser2] dock show "
                f"hidden={self._secondary_browser.dock.isHidden()} "
                f"visible={self._secondary_browser.dock.isVisible()} "
                f"floating={self._secondary_browser.dock.isFloating()}",
                detail="verbose",
            )
            if saved_secondary_dir and Path(saved_secondary_dir).exists():
                restore_browser = self._secondary_browser
                restore_generation = restore_browser.directory_load_generation
                def _restore_secondary_directory():
                    if (self._main_window_closing
                            or self._secondary_browser is not restore_browser
                            or restore_browser.directory_load_generation != restore_generation):
                        return
                    try:
                        diagnostic_print(f"[RESTORE][Browser2] loading folder '{saved_secondary_dir}'", detail="verbose")
                        self._secondary_browser.load_directory(
                            Path(saved_secondary_dir),
                            load_options=self._startup_load_options,
                        )
                    except Exception as e:
                        diagnostic_print(
                            f"[RESTORE][Browser2] failed loading folder '{saved_secondary_dir}': {e}",
                            detail="verbose",
                        )
                secondary_load_delay_ms = self._startup_delay_ms(
                    'TAGGUI_SECONDARY_RESTORE_DELAY_MS',
                    5000 if self._startup_load_options is not None else 2500,
                )
                QTimer.singleShot(secondary_load_delay_ms, self, _restore_secondary_directory)
            else:
                diagnostic_print("[RESTORE][Browser2] no valid saved folder to load", detail="verbose")

        def _apply_saved_window_mode():
            if self._main_window_closing:
                return
            try:
                if was_fullscreen:
                    self.showFullScreen()
                elif was_maximized:
                    self.showMaximized()
                else:
                    self.showNormal()
                    if geometry_bytes:
                        self.restoreGeometry(geometry_bytes)
            except Exception as e:
                print(f"[RESTORE] Failed to reapply saved window mode: {e}")

        QTimer.singleShot(0, self, _apply_saved_window_mode)
        # Keep the restored dock widths authoritative during startup. Without
        # this, the masonry auto-snap can immediately overwrite the user's
        # saved splitter position after the first relayout.
        self._preserve_restored_dock_layout_until = time.time() + 8.0
        # Get the last index of the last selected image.
        image_index = (
            self._session_settings_value('image_index', 0, value_type=int)
            if self._session_settings_contains('image_index')
            else 0
        )
        if self._startup_load_options is not None and not self._startup_select_path:
            # A sorted limited launch starts at the head of that scope rather
            # than jumping back to an older folder-session selection.
            image_index = 0

        if self._startup_directory is not None and self._startup_directory.is_dir():
            directory_path = self._startup_directory
        elif self._session_settings_contains('directory_path'):
            directory_path = Path(
                self._session_settings_value('directory_path', '', value_type=str)
            )
        else:
            directory_path = None

        if directory_path is not None and directory_path.is_dir():
            select_path = self._startup_select_path
            if not select_path and self._startup_load_options is None:
                select_path = self._get_folder_last_selected_path(directory_path)
            if (
                not select_path
                and self._startup_load_options is None
                and self._session_settings_contains('last_selected_path')
            ):
                select_path = self._session_settings_value('last_selected_path', '', value_type=str)

            restore_load_session = self._load_session_id

            def _restore_directory():
                if (self._main_window_closing
                        or self._load_session_id != restore_load_session):
                    return
                try:
                    self.load_directory(
                        directory_path,
                        select_index=image_index,
                        select_path=select_path,
                        load_options=self._startup_load_options,
                    )
                except Exception as e:
                    print(f"[RESTORE] Failed to restore directory '{directory_path}': {e}")

            primary_restore_delay_ms = self._startup_delay_ms(
                'TAGGUI_PRIMARY_RESTORE_DELAY_MS',
                150 if self._startup_load_options is not None else 350,
            )
            QTimer.singleShot(primary_restore_delay_ms, self, _restore_directory)

    def reset_toolbar_layout(self):
        """Restore toolbar groups to their default docked layout."""
        toolbar_manager = getattr(self, 'toolbar_manager', None)
        if toolbar_manager is None:
            return
        toolbar_manager.reset_toolbars_layout()
        self._sync_main_viewer_overlay_hosts()
        action = getattr(getattr(self, 'menu_manager', None), 'toggle_toolbar_action', None)
        if action is not None:
            action.setChecked(toolbar_manager.any_toolbar_visible())

    def reset_window_layout(self):
        """Restore the default dock, viewer, and toolbar layout."""
        self.cancel_compare_drag()
        self.close_all_floating_viewers()
        self._folder_panel_collapsed_from_handle = False

        for dock in (
            getattr(self, 'image_list', None),
            getattr(self, 'folder_tree_panel', None),
            getattr(self, 'image_tags_editor', None),
            getattr(self, 'all_tags_editor', None),
            getattr(self, 'auto_captioner', None),
            getattr(self, 'auto_markings', None),
            getattr(self, 'ideogram_caption_editor', None),
            getattr(self, 'pipeline_editor', None),
            getattr(self, 'quick_sort_panel', None),
            getattr(self, 'quick_tag_panel', None),
        ):
            if dock is None:
                continue
            try:
                if dock.isFloating():
                    dock.setFloating(False)
            except Exception:
                pass

        if self._default_window_state is not None:
            self.restoreState(self._default_window_state)
            self._folders_need_initial_layout = True
            self._preserve_restored_dock_layout_until = time.time() + 4.0

        self.set_main_viewer_visible(True, save=True)
        self.reset_toolbar_layout()

        if hasattr(self, 'menu_manager') and self.menu_manager is not None:
            self.menu_manager.toggle_image_list_action.setChecked(self.image_list.isVisible())
            self.menu_manager.toggle_folder_tree_action.setChecked(
                self.folder_tree_panel.isVisible()
            )
            self.menu_manager.toggle_image_tags_editor_action.setChecked(self.image_tags_editor.isVisible())
            self.menu_manager.toggle_all_tags_editor_action.setChecked(self.all_tags_editor.isVisible())
            self.menu_manager.toggle_auto_captioner_action.setChecked(self.auto_captioner.isVisible())
            self.menu_manager.toggle_auto_markings_action.setChecked(self.auto_markings.isVisible())
            self.menu_manager.toggle_ideogram_caption_editor_action.setChecked(
                self.ideogram_caption_editor.isVisible()
            )
            self.menu_manager.toggle_pipeline_editor_action.setChecked(
                self.pipeline_editor.isVisible()
            )
            self.menu_manager.toggle_quick_sort_panel_action.setChecked(
                self.quick_sort_panel.isVisible()
            )
            self.menu_manager.toggle_quick_tag_panel_action.setChecked(
                self.quick_tag_panel.isVisible()
            )
            self.menu_manager.toggle_main_viewer_action.setChecked(bool(self._main_viewer_visible))
            workspace_group = getattr(self.menu_manager, 'workspace_action_group', None)
            if workspace_group is not None:
                workspace_group.setExclusive(False)
                for action in getattr(self.menu_manager, 'workspace_actions', {}).values():
                    action.setChecked(False)
                workspace_group.setExclusive(True)

    def set_folders_visible(self, visible: bool):
        folder, images = self.folder_tree_panel, self.image_list
        folder.setVisible(visible)
        if not visible or not self._folders_need_initial_layout:
            return
        self._folders_need_initial_layout = False
        if (folder.isFloating() or images.isFloating()
                or self.dockWidgetArea(folder) != Qt.DockWidgetArea.LeftDockWidgetArea
                or self.dockWidgetArea(images) != Qt.DockWidgetArea.LeftDockWidgetArea
                or self.tabifiedDockWidgets(folder) or self.tabifiedDockWidgets(images)):
            return
        if not self._folder_panel_is_left_of_images():
            self.splitDockWidget(folder, images, Qt.Orientation.Horizontal)
        self.resizeDocks([folder, images], [folder.initial_width(), max(160, images.width())],
                         Qt.Orientation.Horizontal)

    def _folder_panel_is_left_of_images(self) -> bool:
        folder = getattr(self, 'folder_tree_panel', None)
        images = getattr(self, 'image_list', None)
        if folder is None or images is None:
            return False
        try:
            if (
                not folder.isVisible()
                or folder.isFloating()
                or images.isFloating()
                or self.dockWidgetArea(folder) != self.dockWidgetArea(images)
            ):
                return False
            folder_rect = folder.geometry()
            image_rect = images.geometry()
            vertical_overlap = min(folder_rect.bottom(), image_rect.bottom()) - max(
                folder_rect.top(), image_rect.top()
            )
            return vertical_overlap > 20 and folder_rect.right() <= image_rect.left() + 16
        except RuntimeError:
            return False

    def _sync_left_folder_companion_handle(self):
        # visibilityChanged can queue this just before native dock teardown.
        if self._main_window_closing:
            return
        images = getattr(self, 'image_list', None)
        folder = getattr(self, 'folder_tree_panel', None)
        if images is None or folder is None:
            return
        adjacent = self._folder_panel_is_left_of_images()
        if folder.isVisible():
            self._folder_panel_collapsed_from_handle = False
        collapsed = bool(self._folder_panel_collapsed_from_handle and not folder.isVisible())
        images.set_left_companion_handle(adjacent or collapsed, collapsed=collapsed)

    def _toggle_left_folder_companion(self):
        folder = getattr(self, 'folder_tree_panel', None)
        images = getattr(self, 'image_list', None)
        if folder is None or images is None:
            return
        if self._folder_panel_is_left_of_images():
            self._folder_panel_last_width = max(80, int(folder.width() or 240))
            self._folder_panel_collapsed_from_handle = True
            folder.hide()
            QTimer.singleShot(0, self, self._sync_left_folder_companion_handle)
            return
        if not self._folder_panel_collapsed_from_handle:
            return
        folder.show()
        if folder.isFloating():
            folder.setFloating(False)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, folder)
        self.splitDockWidget(folder, images, Qt.Orientation.Horizontal)
        self.resizeDocks(
            [folder, images],
            [max(80, int(self._folder_panel_last_width)), max(120, int(images.width() or 320))],
            Qt.Orientation.Horizontal,
        )
        self._folder_panel_collapsed_from_handle = False
        folder.raise_()
        QTimer.singleShot(0, self, self._sync_left_folder_companion_handle)

    def _start_left_folder_companion_resize(self):
        folder = getattr(self, 'folder_tree_panel', None)
        images = getattr(self, 'image_list', None)
        if folder is None or images is None:
            return
        if self._folder_panel_collapsed_from_handle and not folder.isVisible():
            self._folder_panel_resize_start_width = 0
            folder.show()
            if folder.isFloating():
                folder.setFloating(False)
            self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, folder)
            self.splitDockWidget(folder, images, Qt.Orientation.Horizontal)
            self._folder_panel_collapsed_from_handle = False
        else:
            self._folder_panel_resize_start_width = max(0, int(folder.width() or 0))
        self._folder_panel_resize_total_width = max(
            121,
            self._folder_panel_resize_start_width + int(images.width() or 320),
        )

    def _resize_left_folder_companion(self, delta: int):
        folder = getattr(self, 'folder_tree_panel', None)
        images = getattr(self, 'image_list', None)
        if folder is None or images is None or not folder.isVisible():
            return
        target = max(1, self._folder_panel_resize_start_width + int(delta))
        image_target = max(120, self._folder_panel_resize_total_width - target)
        self.resizeDocks(
            [folder, images],
            [target, image_target],
            Qt.Orientation.Horizontal,
        )

    def _finish_left_folder_companion_resize(self):
        folder = getattr(self, 'folder_tree_panel', None)
        if folder is not None and folder.isVisible():
            self._folder_panel_last_width = max(1, int(folder.width() or 1))
        self._folder_panel_resize_start_width = 0
        self._folder_panel_resize_total_width = 0
        QTimer.singleShot(0, self._sync_left_folder_companion_handle)

    def _add_to_recent_directories(self, dir_path: str):
        """Add directory to recent list and move it to the top."""
        recent_dirs = settings.value(
            'recent_directories',
            defaultValue=DEFAULT_SETTINGS['recent_directories'],
            type=list
        )
        # Handle None or non-list values
        if not isinstance(recent_dirs, list):
            recent_dirs = []

        # Remove if already exists (move to top)
        if dir_path in recent_dirs:
            recent_dirs.remove(dir_path)

        # Add to beginning
        recent_dirs.insert(0, dir_path)

        # Save and update menu
        settings.setValue('recent_directories', recent_dirs)
        self.menu_manager._update_recent_folders_menu()

    def _update_cache_status(self, progress: int, total: int):
        """Update status bar with cache warming progress."""
        # Create persistent label if needed (right-aligned in status bar)
        if not hasattr(self, '_cache_status_label'):
            from PySide6.QtWidgets import QLabel
            self._cache_status_label = QLabel()
            self.statusBar().addPermanentWidget(self._cache_status_label)

        if total == 0:
            # No warming active, show real cache stats
            cached, total_images = self.image_list_model.get_cache_stats()
            if total_images > 0:
                percent = int((cached / total_images) * 100)
                self._cache_status_label.setText(f"💾 Cache: {cached:,} / {total_images:,} ({percent}%)")
            else:
                self._cache_status_label.setText("")
        else:
            # Warming active, show progress
            percent = int((progress / total) * 100) if total > 0 else 0
            self._cache_status_label.setText(f"🔥 Building cache: {progress:,} / {total:,} ({percent}%)")

    def _set_image_list_thumbnail_size(self, target_size: int, *, persist: bool = False):
        """Apply list thumbnail size programmatically, matching Ctrl+wheel behavior."""
        list_view = getattr(getattr(self, 'image_list', None), 'list_view', None)
        if list_view is None:
            return
        size, display_size = list_view._resolve_requested_thumbnail_size(
            target_size,
            zoom_direction=0,
        )
        if hasattr(list_view, "_target_thumbnail_size"):
            list_view._target_thumbnail_size = int(size)
        if int(getattr(list_view, 'current_thumbnail_size', display_size)) == display_size:
            if hasattr(self.image_list, 'update_thumbnail_size_controls'):
                self.image_list.update_thumbnail_size_controls()
            return
        list_view.current_thumbnail_size = int(display_size)
        list_view.setIconSize(QSize(display_size, display_size * 3))
        list_view._update_view_mode()
        if bool(getattr(list_view, 'use_masonry', False)) and hasattr(list_view, '_resize_timer'):
            # Explicit button/dialog size changes should relayout immediately,
            # not wait for the masonry grace period or a later scroll event.
            list_view._last_masonry_done_time = 0
            list_view._zoom_resize_wait_for_ctrl_release = False
            list_view._zoom_resize_snap_defer_until = 0.0
            list_view._last_ctrl_wheel_zoom_direction = 0
            list_view._last_masonry_signal = "thumbnail_size_button"
            list_view._suppress_masonry_snap_cycles = 2
            if hasattr(list_view, '_on_resize_finished'):
                list_view._on_resize_finished()
            list_view.viewport().update()
            list_view._resize_timer.stop()
            list_view._resize_timer.start(90)
        else:
            list_view.viewport().update()
        if persist:
            settings.setValue('image_list_thumbnail_size', display_size)
        if hasattr(self.image_list, 'update_thumbnail_size_controls'):
            self.image_list.update_thumbnail_size_controls()

    def _step_image_list_thumbnail_size(self, zoom_direction: int, *, persist: bool = False):
        """Apply one thumbnail zoom step using the same logic as Ctrl+wheel."""
        list_view = getattr(getattr(self, 'image_list', None), 'list_view', None)
        if list_view is None:
            return
        target_size, _display_size = list_view._step_thumbnail_size_request(zoom_direction)
        self._set_image_list_thumbnail_size(target_size, persist=persist)

    def _compute_full_masonry_initial_size(self) -> int:
        """Pick a medium-density masonry size that also minimizes right-side slack."""
        list_view = self.image_list.list_view
        min_size = int(getattr(list_view, 'min_thumbnail_size', 64) or 64)
        max_size = int(getattr(list_view, 'max_thumbnail_size', 512) or 512)
        threshold = int(getattr(list_view, 'column_switch_threshold', 150) or 150)
        viewport_w = int(list_view.viewport().width() or self.width() or 1200)
        spacing = 2

        # Keep masonry mode and avoid over-dense look.
        max_allowed = max(min_size, min(max_size, threshold - 12))
        desired_size = max(min_size, min(max_allowed, 122))
        min_cols = 4
        max_cols = 12

        best_size = desired_size
        best_score = float("inf")
        for cols in range(min_cols, max_cols + 1):
            usable = viewport_w - ((cols - 1) * spacing)
            if usable <= 0:
                continue
            size = usable // cols
            if size < min_size or size > max_allowed:
                continue

            used_w = (cols * size) + ((cols - 1) * spacing)
            slack = max(0, viewport_w - used_w)
            # Prefer medium thumbnail size, low right slack, and avoid too many columns.
            score = (
                abs(size - desired_size) * 1.6
                + (slack * 0.8)
                + (max(0, cols - 8) ** 2) * 3.0
            )
            if score < best_score:
                best_score = score
                best_size = size

        return max(min_size, min(max_allowed, int(best_size)))

    def get_workspace_presets(self) -> list[dict[str, str]]:
        """Return available workspace presets."""
        return [
            {"id": "media_viewer", "label": "Media Viewer"},
            {"id": "tagging", "label": "Tagging"},
            {"id": "marking", "label": "Image Marking"},
            {"id": "ideogram_tagging", "label": "Ideogram Tagging"},
            {"id": "video_prep", "label": "Video Prep"},
            {"id": "auto_captioning", "label": "Auto Captioning"},
            {"id": "folder_management", "label": "Folder Management"},
            {"id": "full_masonry", "label": "Full Masonry"},
        ]

    def _apply_saved_workspace_preset(self):
        """Restore active workspace label without resetting user's custom layout."""
        saved = str(
            self._session_settings_value('workspace_preset', 'media_viewer', value_type=str)
            or 'media_viewer'
        ).strip()
        presets = {p["id"] for p in self.get_workspace_presets()}
        if saved not in presets:
            saved = 'media_viewer'

        # Do not auto-apply dock layout on startup; restoreState already keeps
        # the user's customized dock positions/sizes. Workspace defaults should
        # only be applied when user explicitly clicks a workspace action.
        self._workspace_apply_pending_id = None
        self._workspace_apply_retry_count = 0
        if hasattr(self, 'menu_manager') and self.menu_manager is not None:
            self.menu_manager.set_active_workspace(saved)

    def _schedule_workspace_apply(self, delay_ms: int = 250):
        """Schedule a deferred workspace apply to avoid startup dock races."""
        if self._workspace_apply_timer_active:
            return
        self._workspace_apply_timer_active = True

        def _run():
            self._workspace_apply_timer_active = False
            pending = self._workspace_apply_pending_id
            if not pending:
                return
            source_model = getattr(self, 'image_list_model', None)
            loading_pages = bool(getattr(source_model, '_loading_pages', set())) if source_model is not None else False
            # Startup can still be restoring selection/layout; defer until stable.
            startup_unstable = (
                not self.isVisible()
                or getattr(self, '_restore_in_progress', False)
                or loading_pages
            )
            if startup_unstable and self._workspace_apply_retry_count < 20:
                self._workspace_apply_retry_count += 1
                self._schedule_workspace_apply(450)
                return
            self._workspace_apply_pending_id = None
            self._workspace_apply_retry_count = 0
            self.apply_workspace_preset(pending, save_to_settings=False)

        QTimer.singleShot(max(0, int(delay_ms)), _run)

    def apply_workspace_preset(self, workspace_id: str, *, save_to_settings: bool = True):
        """Apply a named workspace by showing/hiding and arranging dock widgets."""
        if self._workspace_applying:
            return
        presets = {p["id"] for p in self.get_workspace_presets()}
        if workspace_id not in presets:
            workspace_id = 'media_viewer'
        loading_pages = bool(getattr(self.image_list_model, '_loading_pages', set()))
        if not save_to_settings and (
            not self.isVisible()
            or getattr(self, '_restore_in_progress', False)
            or loading_pages
        ):
            self._workspace_apply_pending_id = workspace_id
            self._schedule_workspace_apply(450)
            return

        previous_workspace_id = self._current_workspace_id()
        previous_image_list_width = 0
        try:
            if not self.image_list.isFloating() and self.image_list.isVisible():
                previous_image_list_width = int(self.image_list.width() or 0)
        except Exception:
            previous_image_list_width = 0
        if previous_workspace_id != "full_masonry" and previous_image_list_width >= 120:
            self._last_non_masonry_image_list_width = previous_image_list_width

        self._workspace_applying = True

        try:
            self._workspace_active_id = workspace_id
            left_dock = self.image_list
            folder_dock = self.folder_tree_panel
            secondary_dock = getattr(getattr(self, '_secondary_browser', None), 'dock', None)
            secondary_was_visible = False
            secondary_placement = self._saved_secondary_browser_placement()
            if secondary_dock is not None:
                try:
                    secondary_was_visible = bool(secondary_dock.isVisible() and not secondary_dock.isFloating())
                except Exception:
                    secondary_was_visible = False
                if secondary_was_visible:
                    secondary_placement = self._infer_secondary_browser_placement()
                    self._remember_secondary_browser_placement(secondary_placement)
            right_dock_map = {
                "image_tags_editor": self.image_tags_editor,
                "all_tags_editor": self.all_tags_editor,
                "auto_captioner": self.auto_captioner,
                "auto_markings": self.auto_markings,
                "ideogram_caption_editor": self.ideogram_caption_editor,
                "pipeline_editor": self.pipeline_editor,
                "quick_sort_panel": self.quick_sort_panel,
                "quick_tag_panel": self.quick_tag_panel,
            }
            right_docks = [
                right_dock_map["image_tags_editor"],
                right_dock_map["all_tags_editor"],
                right_dock_map["auto_captioner"],
                right_dock_map["auto_markings"],
                right_dock_map["ideogram_caption_editor"],
                right_dock_map["pipeline_editor"],
                right_dock_map["quick_sort_panel"],
                right_dock_map["quick_tag_panel"],
            ]

            visibility = {
            "media_viewer": {
                "toolbar": False,
                "image_list": True,
                "folders": False,
                "image_tags_editor": False,
                "all_tags_editor": False,
                "auto_captioner": False,
                "auto_markings": False,
                "ideogram_caption_editor": False,
                "pipeline_editor": False,
                "quick_sort_panel": False,
                "quick_tag_panel": False,
            },
            "tagging": {
                "toolbar": True,
                "image_list": True,
                "folders": False,
                "image_tags_editor": True,
                "all_tags_editor": True,
                "auto_captioner": False,
                "auto_markings": False,
                "ideogram_caption_editor": False,
                "pipeline_editor": False,
                "quick_sort_panel": False,
                "quick_tag_panel": False,
            },
            "marking": {
                "toolbar": True,
                "image_list": True,
                "folders": False,
                "image_tags_editor": False,
                "all_tags_editor": False,
                "auto_captioner": False,
                "auto_markings": True,
                "ideogram_caption_editor": False,
                "pipeline_editor": True,
                "quick_sort_panel": False,
                "quick_tag_panel": False,
            },
            "ideogram_tagging": {
                "toolbar": True,
                "image_list": True,
                "folders": False,
                "image_tags_editor": True,
                "all_tags_editor": True,
                "auto_captioner": False,
                "auto_markings": False,
                "ideogram_caption_editor": True,
                "pipeline_editor": False,
                "quick_sort_panel": False,
                "quick_tag_panel": False,
            },
            "video_prep": {
                "toolbar": True,
                "image_list": True,
                "folders": False,
                "image_tags_editor": False,
                "all_tags_editor": False,
                "auto_captioner": True,
                "auto_markings": False,
                "ideogram_caption_editor": False,
                "pipeline_editor": False,
                "quick_sort_panel": False,
                "quick_tag_panel": False,
            },
            "auto_captioning": {
                "toolbar": True,
                "image_list": True,
                "folders": False,
                "image_tags_editor": True,
                "all_tags_editor": False,
                "auto_captioner": True,
                "auto_markings": False,
                "ideogram_caption_editor": False,
                "pipeline_editor": False,
                "quick_sort_panel": False,
                "quick_tag_panel": False,
            },
            "folder_management": {
                "toolbar": False,
                "image_list": True,
                "folders": True,
                "image_tags_editor": False,
                "all_tags_editor": False,
                "auto_captioner": False,
                "auto_markings": False,
                "ideogram_caption_editor": False,
                "pipeline_editor": False,
                "quick_sort_panel": False,
                "quick_tag_panel": False,
            },
            "full_masonry": {
                "toolbar": False,
                "image_list": True,
                "folders": False,
                "image_tags_editor": False,
                "all_tags_editor": False,
                "auto_captioner": False,
                "auto_markings": False,
                "ideogram_caption_editor": False,
                "pipeline_editor": False,
                "quick_sort_panel": False,
                "quick_tag_panel": False,
            },
            }[workspace_id]

            # Keep docking areas deterministic before visibility changes.
            self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, left_dock)
            self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, folder_dock)
            self.splitDockWidget(folder_dock, left_dock, Qt.Orientation.Horizontal)
            self._folders_need_initial_layout = not visibility["folders"]
            for dock in right_docks:
                self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)

            toolbar_manager = getattr(self, 'toolbar_manager', None)
            if toolbar_manager is not None:
                toolbar_manager.set_toolbars_visible(visibility["toolbar"])

            self.image_list.setVisible(visibility["image_list"])
            self.folder_tree_panel.setVisible(visibility["folders"])
            self.image_tags_editor.setVisible(visibility["image_tags_editor"])
            self.all_tags_editor.setVisible(visibility["all_tags_editor"])
            self.auto_captioner.setVisible(visibility["auto_captioner"])
            self.auto_markings.setVisible(visibility["auto_markings"])
            self.ideogram_caption_editor.setVisible(
                visibility["ideogram_caption_editor"]
            )
            self.pipeline_editor.setVisible(visibility["pipeline_editor"])
            self.quick_sort_panel.setVisible(visibility["quick_sort_panel"])
            self.quick_tag_panel.setVisible(visibility.get("quick_tag_panel", False))

            visible_right_docks = [
                dock
                for key, dock in right_dock_map.items()
                if bool(visibility.get(key, False))
            ]
            for dock in visible_right_docks:
                try:
                    if dock.isFloating():
                        dock.setFloating(False)
                except Exception:
                    continue
            if workspace_id == "tagging":
                try:
                    self.splitDockWidget(
                        self.image_tags_editor,
                        self.all_tags_editor,
                        Qt.Orientation.Vertical,
                    )
                except Exception:
                    pass
            elif workspace_id == "auto_captioning":
                try:
                    self.splitDockWidget(
                        self.image_tags_editor,
                        self.auto_captioner,
                        Qt.Orientation.Vertical,
                    )
                except Exception:
                    pass
            elif workspace_id == "ideogram_tagging":
                try:
                    self.splitDockWidget(
                        self.image_tags_editor,
                        self.ideogram_caption_editor,
                        Qt.Orientation.Vertical,
                    )
                except Exception:
                    pass
                try:
                    self.tabifyDockWidget(
                        self.ideogram_caption_editor,
                        self.all_tags_editor,
                    )
                except Exception:
                    pass
            else:
                # Keep right-side tools grouped as tabs, but only tabify widgets
                # that are visible in this workspace to avoid unstable hidden-dock
                # tabification paths in Qt on Windows.
                for prev_dock, next_dock in zip(visible_right_docks, visible_right_docks[1:]):
                    try:
                        self.tabifyDockWidget(prev_dock, next_dock)
                    except Exception:
                        continue

            # Workspace-level main viewer behavior:
            # - Media Viewer always restores anchored viewer.
            # - Full Masonry intentionally hides it for list-only focus.
            if workspace_id == "full_masonry":
                self.set_main_viewer_visible(False, save=True)
            else:
                # All standard workspaces are built around the anchored main viewer.
                self.set_main_viewer_visible(True, save=True)

            # Set focus/active tab for the primary tool of each workspace.
            if workspace_id == "media_viewer":
                self.image_list.raise_()
            elif workspace_id == "tagging":
                self.image_tags_editor.raise_()
                self.resizeDocks(
                    [self.image_tags_editor, self.all_tags_editor],
                    [max(280, int(self.height() * 0.58)), max(180, int(self.height() * 0.42))],
                    Qt.Orientation.Vertical,
                )
            elif workspace_id == "marking":
                self.auto_markings.raise_()
            elif workspace_id == "ideogram_tagging":
                self.ideogram_caption_editor.raise_()
                self.resizeDocks(
                    [self.image_tags_editor, self.ideogram_caption_editor],
                    [max(190, int(self.height() * 0.40)), max(240, int(self.height() * 0.60))],
                    Qt.Orientation.Vertical,
                )
            elif workspace_id == "video_prep":
                self.auto_captioner.raise_()
            elif workspace_id == "auto_captioning":
                self.auto_captioner.raise_()
                self.resizeDocks(
                    [self.image_tags_editor, self.auto_captioner],
                    [max(240, int(self.height() * 0.52)), max(220, int(self.height() * 0.48))],
                    Qt.Orientation.Vertical,
                )
            elif workspace_id == "full_masonry":
                self.image_list.raise_()
                fitted_size = self._compute_full_masonry_initial_size()
                self._set_image_list_thumbnail_size(fitted_size, persist=False)
            elif workspace_id == "folder_management":
                self.folder_tree_panel.raise_()
                self.resizeDocks(
                    [self.folder_tree_panel, self.image_list],
                    [max(folder_dock.initial_width(), int(self.width() * 0.18)), max(320, int(self.width() * 0.28))],
                    Qt.Orientation.Horizontal,
                )

            if secondary_was_visible and secondary_dock is not None:
                self._place_secondary_browser(secondary_placement)
                secondary_dock.show()
                if secondary_placement != 'tabbed':
                    secondary_dock.raise_()

            if self.directory_path is not None:
                self._set_central_content_page()

            if workspace_id != "full_masonry":
                preserved_width = previous_image_list_width
                if previous_workspace_id == "full_masonry":
                    preserved_width = int(
                        getattr(self, '_last_non_masonry_image_list_width', 0) or 0
                    )
                if preserved_width >= 120:
                    self.resizeDocks(
                        [self.image_list],
                        [preserved_width],
                        Qt.Orientation.Horizontal,
                    )

            if save_to_settings:
                self._session_settings_set_value('workspace_preset', workspace_id)

            if hasattr(self, 'menu_manager') and self.menu_manager is not None:
                self.menu_manager.set_active_workspace(workspace_id)
                action = getattr(self.menu_manager, 'toggle_toolbar_action', None)
                if action is not None:
                    action.setChecked(bool(visibility["toolbar"]))
                main_viewer_action = getattr(self.menu_manager, 'toggle_main_viewer_action', None)
                if main_viewer_action is not None:
                    main_viewer_action.setChecked(bool(self._main_viewer_visible))
        finally:
            self._workspace_applying = False
