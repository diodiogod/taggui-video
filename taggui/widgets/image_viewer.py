import re
import threading
import weakref
import time
from PySide6.QtCore import (QEvent, QModelIndex, QPersistentModelIndex, QPoint, QPointF,
                            QRect, QRectF, QSize, Qt, Signal, Slot, QTimer)
from PySide6.QtGui import QColor, QCursor, QFont, QImage, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QShortcut, QTransform
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import (QGraphicsItem, QGraphicsPixmapItem, QGraphicsRectItem,
                               QGraphicsScene, QGraphicsSimpleTextItem, QGraphicsView,
                               QVBoxLayout, QWidget, QStyleOptionGraphicsItem)
from PIL import Image as pilimage
from models.image_list_model import prepare_image_extension_repair
from utils.pillow_plugins import ensure_pillow_plugins_registered
from utils.settings import (
    settings,
    DEFAULT_SETTINGS,
    load_video_controls_visibility_mode,
    normalize_video_controls_visibility_mode,
    VIDEO_CONTROLS_VISIBILITY_ALWAYS,
    VIDEO_CONTROLS_VISIBILITY_AUTO,
    VIDEO_CONTROLS_VISIBILITY_OFF,
)
from models.proxy_image_list_model import ProxyImageListModel
from utils.image import (
    Image,
    ImageMarking,
    Marking,
    transform_markings_for_crop,
)
from utils.ideogram_caption import (
    IdeogramCaptionError,
    bbox_to_pixel_rect,
    discover_ideogram_caption,
    ideogram_caption_path,
)
from utils.rect import RectPosition
from utils.latest_task import LatestTask
from utils.image_decode import decode_image, prepare_compare_images
from widgets.compare_divider_utils import (
    COMPARE_DIVIDER_COLOR,
    COMPARE_DIVIDER_THICKNESS_PX,
    centered_divider_geometry,
)
from widgets.reaction_feedback_overlay import ReactionFeedbackOverlay
from widgets.marking import (MarkingItem, MarkingLabel, ResizeHintHUD,
                              marking_colors, calculate_grid)
from widgets.review_sticker_controls import ReviewStickerControls
from widgets.marking_view import ImageGraphicsView
from widgets.ideogram_label_item import IdeogramLabelItem
from widgets.ideogram_region_item import IdeogramRegionItem

try:
    from shiboken6 import isValid as _shiboken_is_valid
except Exception:
    _shiboken_is_valid = None

ensure_pillow_plugins_registered()

COMPARE_FIT_MODE_PRESERVE = 'preserve'
COMPARE_FIT_MODE_FILL = 'fill'
COMPARE_FIT_MODE_STRETCH = 'stretch'
COMPARE_FIT_MODE_OPTIONS = (
    (COMPARE_FIT_MODE_PRESERVE, 'Preserve Aspect Ratio'),
    (COMPARE_FIT_MODE_FILL, 'Fill (Crop)'),
    (COMPARE_FIT_MODE_STRETCH, 'Stretch (Distorts)'),
)
ZOOM_FOLLOW_MODE_DEFAULT = 'default'
ZOOM_FOLLOW_MODE_FIT_LOCK = 'fit_lock'
ZOOM_FOLLOW_MODE_SCALE_LOCK = 'scale_lock'
ZOOM_FOLLOW_MODE_OPTIONS = (
    ZOOM_FOLLOW_MODE_DEFAULT,
    ZOOM_FOLLOW_MODE_FIT_LOCK,
    ZOOM_FOLLOW_MODE_SCALE_LOCK,
)


def pil_to_qimage(pil_image):
    """Convert PIL image to QImage properly"""
    pil_image = pil_image.convert("RGBA")
    data = pil_image.tobytes("raw", "RGBA")
    qimage = QImage(data, pil_image.width, pil_image.height, QImage.Format_RGBA8888)
    return qimage


STATIC_IMAGE_MIP_DIVISORS = (1, 2, 4, 8, 16, 32)
STATIC_IMAGE_MIP_OVERSAMPLE = 1.35


class _VideoSeekZoneOverlay(QWidget):
    """Transparent overlay that paints a glowing double-chevron seek icon."""

    def __init__(self, direction: str, parent=None):
        super().__init__(parent)
        self._direction = "backward" if str(direction).lower().startswith("back") else "forward"
        self._active = False
        self._feedback_seconds = 0
        self._pulse_strength = 0.0
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.hide()

    def set_active(self, active: bool):
        active = bool(active)
        if self._active == active:
            return
        self._active = active
        self.update()

    def set_feedback(self, seconds: int, pulse_strength: float = 1.0):
        self._feedback_seconds = max(0, int(seconds))
        self._pulse_strength = max(0.0, float(pulse_strength))
        self.update()

    def clear_feedback(self):
        if self._feedback_seconds == 0 and self._pulse_strength == 0.0:
            return
        self._feedback_seconds = 0
        self._pulse_strength = 0.0
        self.update()

    def paintEvent(self, event):
        if not self.isVisible():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = self.rect()
        cx = float(rect.center().x())
        feedback_visible = self._feedback_seconds > 0
        cy = float(rect.center().y() - (8 if feedback_visible else 0))
        pulse = max(self._pulse_strength, 0.0)
        icon_w = max(24.0, min(46.0, rect.width() * (0.42 + (0.05 * pulse))))
        icon_h = max(18.0, min(34.0, rect.height() * (0.42 + (0.05 * pulse))))
        gap = max(5.0, icon_w * 0.16)
        text_alpha = 0 if self._feedback_seconds <= 0 else int(round(235 * min(1.0, 0.45 + (0.55 * pulse))))

        shadow_pen = QPen(QColor(0, 0, 0, 150 if self._active else 110), (6.5 if self._active else 5.0) + (1.3 * pulse))
        shadow_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        shadow_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        glow_pen = QPen(QColor(255, 255, 255, 170 if self._active else 110), (6.0 if self._active else 4.6) + (1.2 * pulse))
        glow_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        glow_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        base_pen = QPen(QColor(255, 255, 255, 250 if self._active else 225), (2.4 if self._active else 2.0) + (0.4 * pulse))
        base_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        base_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)

        if self._direction == "backward":
            tip_x = cx - (gap * 0.5)
            points = (
                (
                    QPointF(tip_x + (icon_w * 0.5), cy - (icon_h * 0.5)),
                    QPointF(tip_x, cy),
                    QPointF(tip_x + (icon_w * 0.5), cy + (icon_h * 0.5)),
                ),
                (
                    QPointF(tip_x + icon_w + gap, cy - (icon_h * 0.5)),
                    QPointF(tip_x + (icon_w * 0.5) + gap, cy),
                    QPointF(tip_x + icon_w + gap, cy + (icon_h * 0.5)),
                ),
            )
        else:
            tip_x = cx + (gap * 0.5)
            points = (
                (
                    QPointF(tip_x - (icon_w * 0.5), cy - (icon_h * 0.5)),
                    QPointF(tip_x, cy),
                    QPointF(tip_x - (icon_w * 0.5), cy + (icon_h * 0.5)),
                ),
                (
                    QPointF(tip_x - icon_w - gap, cy - (icon_h * 0.5)),
                    QPointF(tip_x - (icon_w * 0.5) - gap, cy),
                    QPointF(tip_x - icon_w - gap, cy + (icon_h * 0.5)),
                ),
            )

        for pen in (shadow_pen, glow_pen, base_pen):
            painter.setPen(pen)
            for a, b, c in points:
                if pen is shadow_pen:
                    offset = QPointF(1.0, 2.0)
                    painter.drawLine(a + offset, b + offset)
                    painter.drawLine(b + offset, c + offset)
                else:
                    painter.drawLine(a, b)
                    painter.drawLine(b, c)

        if text_alpha > 0:
            text = f"{self._feedback_seconds}s"
            font = QFont(painter.font())
            font.setPixelSize(max(15, min(22, rect.height() // 3)))
            font.setBold(True)
            painter.setFont(font)
            text_rect = QRect(
                int(rect.left()),
                int(rect.bottom() - max(24, rect.height() // 3) - 2),
                int(rect.width()),
                int(max(24, rect.height() // 3)),
            )
            glow_color = QColor(255, 255, 255, max(0, text_alpha - 75))
            shadow_color = QColor(0, 0, 0, max(0, text_alpha - 20))
            painter.setPen(QPen(shadow_color, 3.2))
            painter.drawText(text_rect.translated(0, 1), Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, text)
            painter.setPen(QPen(glow_color, 2.0))
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, text)
            painter.setPen(QColor(255, 255, 255, text_alpha))
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, text)


class _VideoScrubZoneOverlay(QWidget):
    """Transparent overlay for bottom scrub/hold-speed zone."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._active = False
        self._progress = None
        self._speed_hold = False
        self._speed_value = None
        self._scrub_seconds = None
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.hide()

    def set_state(self, *, active: bool, progress=None, speed_hold: bool = False, scrub_seconds=None, speed_value=None):
        self._active = bool(active)
        self._progress = progress
        self._speed_hold = bool(speed_hold)
        self._speed_value = None if speed_value is None else max(0.0, float(speed_value))
        self._scrub_seconds = None if scrub_seconds is None else max(0.0, float(scrub_seconds))
        self.update()

    def paintEvent(self, event):
        if not self.isVisible():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect()
        bar_y = rect.height() - 14.0
        bar_rect = QRectF(12.0, bar_y, max(24.0, rect.width() - 24.0), 4.0)
        speed_hold_active = bool(self._speed_hold)
        groove_glow = QColor(102, 255, 170, 165 if self._active else 105) if speed_hold_active else QColor(255, 255, 255, 135 if self._active else 80)
        groove_base = QColor(198, 255, 220, 242 if self._active else 190) if speed_hold_active else QColor(255, 255, 255, 230 if self._active else 165)
        marker_glow = QColor(102, 255, 170, 150 if self._active else 110) if speed_hold_active else QColor(255, 255, 255, 120 if self._active else 85)
        marker_base = QColor(235, 255, 242, 250) if speed_hold_active else QColor(255, 255, 255, 245)

        shadow_pen = QPen(QColor(0, 0, 0, 110), 6.0)
        shadow_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        glow_pen = QPen(groove_glow, 3.6)
        glow_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        base_pen = QPen(groove_base, 1.6)
        base_pen.setCapStyle(Qt.PenCapStyle.RoundCap)

        for pen in (shadow_pen, glow_pen, base_pen):
            painter.setPen(pen)
            painter.drawLine(bar_rect.topLeft(), bar_rect.topRight())

        progress = self._progress
        if isinstance(progress, (int, float)):
            progress = max(0.0, min(1.0, float(progress)))
            marker_x = bar_rect.left() + (bar_rect.width() * progress)
            top_y = bar_rect.top() - 8.0
            bottom_y = bar_rect.bottom() + 2.0
            marker_shadow_pen = QPen(QColor(0, 0, 0, 130), 5.0)
            marker_shadow_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            marker_glow_pen = QPen(marker_glow, 3.2)
            marker_glow_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            marker_pen = QPen(marker_base, 1.8)
            marker_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            for pen in (marker_shadow_pen, marker_glow_pen, marker_pen):
                painter.setPen(pen)
                painter.drawLine(QPointF(marker_x, top_y), QPointF(marker_x, bottom_y))

        if self._speed_hold:
            label_rect = QRect(0, 0, rect.width(), max(24, rect.height() - 18))
            font = QFont(painter.font())
            font.setPixelSize(18)
            font.setBold(True)
            painter.setFont(font)
            speed_text = f"{float(self._speed_value or 2.0):.2f}x"
            painter.setPen(QPen(QColor(0, 0, 0, 145), 3.0))
            painter.drawText(label_rect.translated(0, 1), Qt.AlignmentFlag.AlignCenter, speed_text)
            painter.setPen(QColor(186, 255, 214, 245))
            painter.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, speed_text)
        elif self._scrub_seconds is not None:
            label_rect = QRect(0, 0, rect.width(), max(24, rect.height() - 18))
            font = QFont(painter.font())
            font.setPixelSize(16)
            font.setBold(True)
            painter.setFont(font)
            label = f"{self._scrub_seconds:.1f}s"
            painter.setPen(QPen(QColor(0, 0, 0, 140), 3.0))
            painter.drawText(label_rect.translated(0, 1), Qt.AlignmentFlag.AlignCenter, label)
            painter.setPen(QColor(255, 255, 255, 232))
            painter.drawText(label_rect, Qt.AlignmentFlag.AlignCenter, label)


class _VideoPlaybackFeedbackOverlay(QWidget):
    """Compact transient play/pause feedback shown near the scrub zone."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._kind = "play"
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.hide()

    def show_feedback(self, kind: str):
        normalized = str(kind or "").strip().lower()
        self._kind = "pause" if normalized == "pause" else "play"
        self.update()
        self.show()
        self.raise_()

    def paintEvent(self, event):
        if not self.isVisible():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(6, 6, -6, -6)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(12, 16, 22, 138))
        painter.drawRoundedRect(rect, 16, 16)

        center = rect.center()
        icon_rect = QRectF(
            center.x() - 14.0,
            center.y() - 14.0,
            28.0,
            28.0,
        )

        if self._kind == "pause":
            left_bar = QRectF(icon_rect.left() + 3.0, icon_rect.top() + 2.0, 7.0, icon_rect.height() - 4.0)
            right_bar = QRectF(icon_rect.right() - 10.0, icon_rect.top() + 2.0, 7.0, icon_rect.height() - 4.0)
            for bar_rect in (left_bar, right_bar):
                painter.setBrush(QColor(0, 0, 0, 138))
                painter.drawRoundedRect(bar_rect.translated(1.0, 2.0), 3.0, 3.0)
                painter.setBrush(QColor(255, 255, 255, 172))
                painter.drawRoundedRect(bar_rect.adjusted(-0.8, -0.8, 0.8, 0.8), 3.2, 3.2)
                painter.setBrush(QColor(255, 255, 255, 245))
                painter.drawRoundedRect(bar_rect, 2.8, 2.8)
        else:
            path = QPainterPath()
            path.moveTo(icon_rect.left() + 4.0, icon_rect.top() + 2.0)
            path.lineTo(icon_rect.right() - 3.0, center.y())
            path.lineTo(icon_rect.left() + 4.0, icon_rect.bottom() - 2.0)
            path.closeSubpath()
            shadow_transform = QTransform()
            shadow_transform.translate(1.0, 2.0)
            painter.setBrush(QColor(0, 0, 0, 138))
            painter.drawPath(shadow_transform.map(path))
            glow_transform = QTransform()
            glow_transform.translate(-0.2, -0.2)
            painter.setBrush(QColor(255, 255, 255, 172))
            painter.drawPath(glow_transform.map(path))
            painter.setBrush(QColor(255, 255, 255, 245))
            painter.drawPath(path)


class _IdeogramColorPickerPreviewOverlay(QWidget):
    """Small loupe-style overlay showing the hovered image pixel color."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._color = QColor('#000000')
        self._hex_text = '#000000'
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFixedSize(126, 58)
        self.hide()

    def update_preview(self, view_pos: QPoint, color: QColor | None):
        if color is None or not color.isValid():
            self.hide()
            return
        self._color = QColor(color)
        self._hex_text = self._color.name().upper()
        parent = self.parentWidget()
        x = int(view_pos.x()) + 18
        y = int(view_pos.y()) + 18
        if parent is not None:
            x = min(max(6, x), max(6, parent.width() - self.width() - 6))
            y = min(max(6, y), max(6, parent.height() - self.height() - 6))
        self.move(x, y)
        self.show()
        self.raise_()
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setPen(QPen(QColor(255, 255, 255, 170), 1.0))
        painter.setBrush(QColor(10, 12, 16, 225))
        painter.drawRoundedRect(rect, 8, 8)

        swatch_rect = QRect(10, 10, 38, 38)
        painter.setPen(QPen(QColor(255, 255, 255, 210), 2.0))
        painter.setBrush(self._color)
        painter.drawRoundedRect(swatch_rect, 6, 6)

        font = QFont()
        font.setPointSize(10)
        font.setWeight(QFont.Weight.Bold)
        painter.setFont(font)
        painter.setPen(QColor(245, 248, 252))
        painter.drawText(QRect(56, 10, 62, 18), Qt.AlignmentFlag.AlignLeft, self._hex_text)

        channel_text = f'{self._color.red()} {self._color.green()} {self._color.blue()}'
        small_font = QFont()
        small_font.setPointSize(8)
        painter.setFont(small_font)
        painter.setPen(QColor(184, 192, 204))
        painter.drawText(QRect(56, 31, 62, 16), Qt.AlignmentFlag.AlignLeft, channel_text)


class ImageViewer(QWidget):
    """Main widget coordinating image/video display, marking, and zoom functionality."""

    zoom = Signal(float, name='zoomChanged')
    zoom_follow_mode_changed = Signal(str, name='zoomFollowModeChanged')
    marking = Signal(ImageMarking, name='markingToAdd')
    accept_crop_addition = Signal(bool, name='allowAdditionOfCrop')
    crop_changed = Signal(object, name='cropChanged')  # Grid type
    rating_changed = Signal(float, name='ratingChanged')
    reaction_flags_changed = Signal(bool, bool, name='reactionFlagsChanged')
    directory_reload_requested = Signal(name='directoryReloadRequested')
    activated = Signal(name='viewerActivated')
    interaction_clicked = Signal(name='viewerInteractionClicked')
    video_components_ready = Signal(object, name='videoComponentsReady')
    ideogram_element_selected = Signal(int)
    ideogram_geometry_changed = Signal(int, object)
    ideogram_element_type_change_requested = Signal(int, str)
    ideogram_elements_delete_requested = Signal(list)
    ideogram_elements_copy_requested = Signal(list)
    ideogram_elements_paste_requested = Signal()
    ideogram_elements_duplicate_requested = Signal(list)
    ideogram_palette_color_selected = Signal(int, str)

    def __init__(self, proxy_image_list_model: ProxyImageListModel, *, is_spawned_viewer: bool = False):
        super().__init__()
        self.is_spawned_viewer = bool(is_spawned_viewer)
        self.inhibit_reload_image = False
        self.proxy_image_list_model = proxy_image_list_model
        MarkingItem.pen_half_width = round(self.devicePixelRatio())
        MarkingItem.zoom_factor = 1.0
        self.is_zoom_to_fit = True
        self.show_marking_state = True
        self.show_label_state = True
        self.show_marking_latent_state = True
        self.show_ideogram_caption_state = settings.value(
            'show_ideogram_caption_overlays',
            defaultValue=DEFAULT_SETTINGS['show_ideogram_caption_overlays'],
            type=bool,
        )
        self.ideogram_editing_enabled = True
        self.marking_to_add = ImageMarking.NONE
        self.scene = QGraphicsScene()
        self._scene_padding_px = 0
        self._last_selected_ideogram_index: int | None = None
        self._ideogram_color_pick_index: int | None = None

        self.view = ImageGraphicsView(self.scene, self)
        self.sticker_controls = ReviewStickerControls(
            self,
            interactive=not is_spawned_viewer,
        )
        self.view.setOptimizationFlags(QGraphicsView.DontSavePainterState)
        self._ideogram_edit_shortcuts = []
        for key_sequence in (
            QKeySequence(QKeySequence.StandardKey.Delete),
            QKeySequence(Qt.Key.Key_Backspace),
        ):
            shortcut = QShortcut(key_sequence, self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(self.delete_selected_regions)
            self._ideogram_edit_shortcuts.append(shortcut)
        for key_sequence, handler in (
            (QKeySequence(QKeySequence.StandardKey.Copy), self.copy_selected_ideogram_regions),
            (QKeySequence(QKeySequence.StandardKey.Paste), self.paste_ideogram_regions),
            (QKeySequence('Ctrl+D'), self.duplicate_selected_ideogram_regions),
        ):
            shortcut = QShortcut(key_sequence, self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(handler)
            self._ideogram_edit_shortcuts.append(shortcut)
        self._compare_saved_viewport_update_mode = self.view.viewportUpdateMode()
        self._compare_forced_full_viewport_update = False
        self.crop_marking: ImageMarking | None = None
        self.ideogram_element_selected.connect(
            self._remember_selected_ideogram_element
        )
        settings.change.connect(self.setting_change)

        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view)
        self.setLayout(layout)

        self.proxy_image_index: QPersistentModelIndex = QPersistentModelIndex()
        # Stable Python-side media reference for toolbar/state synchronization.
        # Qt persistent indexes can be transiently unsafe during model resets or
        # modal focus changes even when isValid() still returns true.
        self.current_media = None
        # Keep the last displayed media usable by actions when a filter reset
        # removes it from the list.
        self._last_displayed_media = None
        self._loaded_media_model_owner = None
        self._loaded_video_mtime = None
        self._viewer_model_resetting = False
        self._extension_repair_cancelled = None
        self._extension_repair_task = LatestTask(self, name='viewer-extension-check')
        self._extension_repair_task.completed.connect(self._on_extension_repair_prepared)
        self._extension_repair_owner = None
        self._image_decode_task = LatestTask(self, name='viewer-decode')
        self._image_decode_task.completed.connect(self._on_image_decoded)
        self._image_decode_owner = None
        self._pending_compare_request = None
        self._compare_prepare_task = LatestTask(self, name='compare-decode')
        self._compare_prepare_task.completed.connect(self._on_compare_prepared)
        self._compare_prepare_owner = None
        self._compare_requested_indices = None
        self._compare_decoded_cache = {}
        self.marking_items: list[MarkingItem] = []
        self._recalculating_markings = False
        self.ideogram_overlay_items: list[QGraphicsItem] = []

        self.view.wheelEvent = self.wheelEvent

        # Video widgets are created only if a video is loaded. Signal wiring is
        # attached through video_components_ready for both main and spawned
        # viewers.
        self.video_player = None
        self.video_controls = None
        self._video_components_connected = False
        self._video_loop_persistence_scope = None
        self.current_video_item = None
        self.current_image_item = None
        self._compare_mode_active = False
        self._compare_controls_suppressed = False
        self._compare_base_index = QPersistentModelIndex()
        self._compare_overlay_indices: list[QPersistentModelIndex] = []
        self._compare_split_ratio_x = 0.5
        self._compare_split_ratio_y = 0.5
        self._compare_reveal_progress = 1.0
        self._compare_layers: list[dict] = []
        self._compare_divider_item = None
        self._compare_last_viewer_pos = None
        compare_fit_mode = str(
            settings.value(
                'compare_fit_mode',
                defaultValue=DEFAULT_SETTINGS.get('compare_fit_mode', COMPARE_FIT_MODE_PRESERVE),
                type=str,
            )
            or COMPARE_FIT_MODE_PRESERVE
        ).strip().lower()
        if compare_fit_mode not in {COMPARE_FIT_MODE_PRESERVE, COMPARE_FIT_MODE_FILL, COMPARE_FIT_MODE_STRETCH}:
            compare_fit_mode = COMPARE_FIT_MODE_PRESERVE
        self._compare_fit_mode = compare_fit_mode
        self._compare_divider_thickness_px = COMPARE_DIVIDER_THICKNESS_PX
        self._compare_divider_color = COMPARE_DIVIDER_COLOR
        self._compare_divider_overlay = QWidget(self)
        self._compare_divider_overlay.setObjectName("imageViewerCompareDivider")
        self._compare_divider_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._compare_divider_overlay.setStyleSheet(
            f"background-color: {self._compare_divider_color};"
        )
        self._compare_divider_overlay.hide()
        self._compare_divider_overlay.raise_()
        self._compare_divider_overlay_h = QWidget(self)
        self._compare_divider_overlay_h.setObjectName("imageViewerCompareDividerHorizontal")
        self._compare_divider_overlay_h.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._compare_divider_overlay_h.setStyleSheet(
            f"background-color: {self._compare_divider_color};"
        )
        self._compare_divider_overlay_h.hide()
        self._compare_divider_overlay_h.raise_()
        self._compare_reveal_timer = QTimer(self)
        self._compare_reveal_timer.setInterval(16)
        self._compare_reveal_timer.timeout.connect(self._tick_compare_reveal)
        self._compare_cursor_sync_timer = QTimer(self)
        self._compare_cursor_sync_timer.setInterval(16)
        self._compare_cursor_sync_timer.timeout.connect(self._poll_compare_cursor_sync)
        self._video_seek_back_overlay = None
        self._video_seek_forward_overlay = None
        self._video_scrub_overlay = None
        self._video_playback_feedback_overlay = None
        initial_controls_mode = normalize_video_controls_visibility_mode(
            load_video_controls_visibility_mode()
        )
        if self.is_spawned_viewer and initial_controls_mode == VIDEO_CONTROLS_VISIBILITY_ALWAYS:
            initial_controls_mode = VIDEO_CONTROLS_VISIBILITY_AUTO
        self.video_controls_visibility_mode = initial_controls_mode
        self.video_controls_auto_hide = (
            self.video_controls_visibility_mode == VIDEO_CONTROLS_VISIBILITY_AUTO
        )
        self.video_controls_never_show = (
            self.video_controls_visibility_mode == VIDEO_CONTROLS_VISIBILITY_OFF
        )
        self._video_seek_skip_levels = (1, 2, 5, 10)
        self._video_seek_last_direction = None
        self._video_seek_last_trigger_at = 0.0
        self._video_seek_burst_click_count = 0
        self._video_seek_pending_seconds = 0.0
        self._video_seek_feedback_token = 0
        self._video_scrub_feedback_token = 0
        self._video_seek_commit_delay_ms = 320
        self._video_seek_hold_initial_delay_ms = 220
        self._video_seek_hold_repeat_interval_ms = 160
        self._video_temp_speed_hold_trigger_ms = 220
        self._video_zone_press_kind = None
        self._video_zone_press_start_viewport_pos = QPoint()
        self._video_zone_last_viewport_pos = QPoint()
        self._video_scrub_active = False
        self._video_temp_speed_hold_active = False
        self._video_temp_speed_hold_original_speed = 1.0
        self._video_temp_speed_hold_current_speed = 2.0
        self._contextual_video_seek_ui_suppressed = False
        self._controls_visible = False
        self._controls_hover_inside = False
        self._main_controls_overlay = None
        self._main_controls_overlay_attached = False
        self._reaction_controls_overlay = None
        self._reaction_controls_overlay_attached = False
        self._reaction_feedback_overlay = ReactionFeedbackOverlay(self.view.viewport())
        self._ideogram_color_picker_preview = _IdeogramColorPickerPreviewOverlay(
            self.view.viewport()
        )
        self._top_controls_active_overlay = None
        self._main_controls_overlay_zone_height = 54
        self._is_video_loaded = False
        self._floating_double_click_return_scale = None
        self._floating_last_auto_double_click_zoom_scale = None
        self._pending_controls_stabilize = True
        self._zoom_follow_mode = ZOOM_FOLLOW_MODE_DEFAULT
        self._zoom_follow_locked_detail_ratio = None
        self._zoom_follow_anchor_ratio = QPointF(0.5, 0.5)
        self._zoom_follow_pan_ratio = QPointF(0.5, 0.5)
        self._suspend_zoom_follow_locked_scale_sync = False
        self._fast_pan_visual_mode = False
        self._static_source_qimage = None
        self._static_source_size = QSize()
        self._static_mipmap_pixmaps: dict[int, QPixmap] = {}
        self._static_current_mip_divisor = 1
        self._static_image_quality_pending = False

        # Timer for auto-hiding controls
        self._controls_hide_timer = QTimer(self)
        self._controls_hide_timer.setSingleShot(True)
        self._controls_hide_timer.timeout.connect(self._hide_controls)
        self._video_seek_commit_timer = QTimer(self)
        self._video_seek_commit_timer.setSingleShot(True)
        self._video_seek_commit_timer.timeout.connect(self._commit_pending_video_seek)
        self._video_seek_hold_timer = QTimer(self)
        self._video_seek_hold_timer.setSingleShot(True)
        self._video_seek_hold_timer.timeout.connect(self._on_video_seek_hold_timeout)
        self._video_temp_speed_hold_timer = QTimer(self)
        self._video_temp_speed_hold_timer.setSingleShot(True)
        self._video_temp_speed_hold_timer.timeout.connect(self._activate_video_temp_speed_hold)
        self._video_playback_feedback_timer = QTimer(self)
        self._video_playback_feedback_timer.setSingleShot(True)
        self._video_playback_feedback_timer.timeout.connect(
            lambda: (
                self._video_playback_feedback_overlay.hide()
                if self._video_playback_feedback_overlay is not None else None
            )
        )
        self._main_controls_overlay_poll_timer = QTimer(self)
        self._main_controls_overlay_poll_timer.setInterval(50)
        self._main_controls_overlay_poll_timer.timeout.connect(self._poll_top_controls_overlay_hover)

        # Guard against stale index access during proxy/source model resets.
        self.proxy_image_list_model.modelAboutToBeReset.connect(self._on_proxy_model_about_to_reset)
        self.proxy_image_list_model.modelReset.connect(self._on_proxy_model_reset)

        # Enable mouse tracking for auto-hide
        self.setMouseTracking(True)
        self.view.setMouseTracking(True)
        self.view.viewport().setMouseTracking(True)
        self.view.installEventFilter(self)
        self.view.viewport().installEventFilter(self)
    def set_video_loop_persistence_scope(self, scope: str):
        """Store/apply the loop persistence scope for lazily-created controls."""
        self._video_loop_persistence_scope = str(scope)
        if self.video_controls is not None:
            self.video_controls.set_loop_persistence_scope(self._video_loop_persistence_scope)

    def _restore_video_controls_geometry(self):
        if self.video_controls is None:
            return
        self._position_video_controls()

        saved_x_percent = settings.value('video_controls_x_percent', type=float)
        saved_y_percent = settings.value('video_controls_y_percent', type=float)
        saved_width_percent = settings.value('video_controls_width_percent', type=float)
        if saved_x_percent is None or saved_y_percent is None or self.width() <= 0 or self.height() <= 0:
            return

        controls_height = self.video_controls.sizeHint().height()
        if saved_width_percent is not None:
            controls_width = int(saved_width_percent * self.width())
            min_w = self.video_controls.minimum_runtime_width()
            controls_width = max(min_w, min(controls_width, self.width()))
        else:
            controls_width = self.video_controls.sizeHint().width()
        x_pos = int(saved_x_percent * self.width())
        y_pos = int(saved_y_percent * self.height())
        x_pos = max(0, min(x_pos, self.width() - controls_width))
        y_pos = max(0, min(y_pos, self.height() - controls_height))
        self.video_controls.setGeometry(x_pos, y_pos, controls_width, controls_height)

    def _ensure_video_components(self):
        """Import and create video-only widgets on the first video request."""
        if self.video_player is not None and self.video_controls is not None:
            return

        if self.video_player is None:
            from widgets.video_player import VideoPlayerWidget

            self.video_player = VideoPlayerWidget()
            QTimer.singleShot(0, self, lambda: (
                self.video_player.prewarm_gl_widget(self.view)
                if self.video_player is not None else None
            ))

        if self.video_controls is None:
            from widgets.video_controls import VideoControlsWidget

            self.video_controls = VideoControlsWidget(self)
            self.video_controls._is_spawned_owner = self.is_spawned_viewer
            self.video_controls.setVisible(False)
            if self._video_loop_persistence_scope:
                self.video_controls.set_loop_persistence_scope(self._video_loop_persistence_scope)
            self.video_controls.installEventFilter(self)
            self._restore_video_controls_geometry()

        viewport = self.view.viewport()
        if self._video_seek_back_overlay is None:
            self._video_seek_back_overlay = _VideoSeekZoneOverlay("backward", viewport)
        if self._video_seek_forward_overlay is None:
            self._video_seek_forward_overlay = _VideoSeekZoneOverlay("forward", viewport)
        if self._video_scrub_overlay is None:
            self._video_scrub_overlay = _VideoScrubZoneOverlay(viewport)
        if self._video_playback_feedback_overlay is None:
            self._video_playback_feedback_overlay = _VideoPlaybackFeedbackOverlay(viewport)

        self._refresh_video_surface_event_filters()
        self.video_components_ready.emit(self)
        # Native video surfaces can be raised after this setup (especially
        # when the viewer is moved into the dedicated fullscreen host). Raise
        # every viewport overlay again so HUD buttons remain clickable.
        QTimer.singleShot(0, self, self.raise_viewport_overlays)

    def _iter_video_surface_widgets(self):
        """Yield live native video surface widgets used by backend renderers."""
        player = getattr(self, "video_player", None)
        if player is None:
            return
        for attr in ("vlc_widget", "mpv_widget"):
            widget = getattr(player, attr, None)
            if isinstance(widget, QWidget):
                yield widget

    def _refresh_video_surface_event_filters(self):
        """Attach viewer event filter to backend video surface widgets."""
        for widget in self._iter_video_surface_widgets():
            try:
                widget.installEventFilter(self)
                widget.setMouseTracking(True)
            except RuntimeError:
                continue

    def raise_viewport_overlays(self):
        """Keep viewport-local HUD overlays above native video cover widgets."""
        player = getattr(self, 'video_player', None)
        if player is not None:
            self.view.foreground_overlay.sync_surfaces(
                getattr(player, name, None) for name in (
                    'mpv_widget', 'vlc_widget', '_opencv_cover_label', '_vlc_cover_label',
                )
            )
        for overlay in (
            getattr(self, "_video_seek_back_overlay", None),
            getattr(self, "_video_seek_forward_overlay", None),
            getattr(self, "_video_scrub_overlay", None),
            getattr(self, "_video_playback_feedback_overlay", None),
            getattr(self, "_reaction_feedback_overlay", None),
            getattr(self, "_quick_sort_hud", None),
            getattr(self, "_quick_tag_hud", None),
        ):
            if overlay is None:
                continue
            try:
                overlay.raise_()
            except RuntimeError:
                continue

    def set_scene_padding(self, padding_px: int):
        """Set scene padding around media for this viewer."""
        self._scene_padding_px = max(0, int(padding_px))

        current_item = None
        if self.current_video_item is not None:
            current_item = self.current_video_item
        elif self.current_image_item is not None:
            current_item = self.current_image_item
        if current_item is not None:
            self._set_scene_rect_for_item(current_item)

    def _set_scene_rect_for_item(self, item):
        """Fit scene rect to one media item with optional padding."""
        if item is None:
            return
        padding = int(getattr(self, '_scene_padding_px', 0))
        rect = item.sceneBoundingRect().adjusted(-padding, -padding, padding, padding)
        self.scene.setSceneRect(rect)

    def _clear_static_image_render_cache(self):
        self._static_source_qimage = None
        self._static_source_size = QSize()
        self._static_mipmap_pixmaps = {}
        self._static_current_mip_divisor = 1
        self._static_image_quality_pending = False

    def dominant_ideogram_colors_for_rect(
        self,
        rect: QRectF,
        *,
        maximum: int = 5,
    ) -> list[str]:
        """Return dominant colors from an image-space rect as #RRGGBB values."""
        qimage = getattr(self, "_static_source_qimage", None)
        if qimage is None or qimage.isNull():
            if self.current_image_item is None:
                return []
            try:
                pixmap = self.current_image_item.pixmap()
            except Exception:
                return []
            if pixmap is None or pixmap.isNull():
                return []
            qimage = pixmap.toImage()
        if qimage is None or qimage.isNull():
            return []

        bounds = QRectF(0, 0, qimage.width(), qimage.height())
        sample_rect = QRectF(rect).normalized().intersected(bounds).toAlignedRect()
        if sample_rect.width() <= 0 or sample_rect.height() <= 0:
            return []

        center_rect = self._center_sample_rect(sample_rect)
        center_colors = self._dominant_colors_from_image(qimage.copy(center_rect), maximum=1)
        full_colors = self._dominant_colors_from_image(qimage.copy(sample_rect), maximum=maximum)

        colors = []
        for color in [*center_colors, *full_colors]:
            if color not in colors:
                colors.append(color)
            if len(colors) >= maximum:
                break
        return colors

    @staticmethod
    def _center_sample_rect(rect) -> QRect:
        width = max(1, int(rect.width() * 0.5))
        height = max(1, int(rect.height() * 0.5))
        x = int(rect.x() + (rect.width() - width) / 2)
        y = int(rect.y() + (rect.height() - height) / 2)
        return QRect(x, y, width, height)

    @staticmethod
    def _dominant_colors_from_image(sample, *, maximum: int) -> list[str]:
        if sample.isNull():
            return []
        if sample.width() > 64 or sample.height() > 64:
            sample = sample.scaled(
                64,
                64,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
        if sample.isNull():
            return []
        bins: dict[tuple[int, int, int], list[int]] = {}
        for y in range(sample.height()):
            for x in range(sample.width()):
                color = sample.pixelColor(x, y)
                if color.alpha() < 16:
                    continue
                r, g, b = color.red(), color.green(), color.blue()
                key = (r >> 4, g >> 4, b >> 4)
                bucket = bins.setdefault(key, [0, 0, 0, 0])
                bucket[0] += 1
                bucket[1] += r
                bucket[2] += g
                bucket[3] += b

        ranked = sorted(bins.values(), key=lambda bucket: bucket[0], reverse=True)
        colors = []
        for count, total_r, total_g, total_b in ranked:
            if count <= 0:
                continue
            color = (
                f"#{round(total_r / count):02X}"
                f"{round(total_g / count):02X}"
                f"{round(total_b / count):02X}"
            )
            if color not in colors:
                colors.append(color)
            if len(colors) >= maximum:
                break
        return colors

    def _effective_static_source_size(self) -> QSize:
        size = getattr(self, "_static_source_size", QSize())
        if isinstance(size, QSize) and size.width() > 0 and size.height() > 0:
            return size
        if self.current_image_item is not None:
            try:
                pixmap = self.current_image_item.pixmap()
                if pixmap is not None and not pixmap.isNull():
                    return pixmap.size()
            except Exception:
                pass
        return QSize()

    def _target_static_mip_divisor(self, scale: float | None = None) -> int:
        if bool(getattr(self, "_compare_mode_active", False)):
            return 1

        source_size = self._effective_static_source_size()
        if source_size.width() <= 0 or source_size.height() <= 0:
            return 1

        zoom_scale = float(scale if scale is not None else MarkingItem.zoom_factor or 1.0)
        if zoom_scale >= 0.999:
            return 1

        max_divisor = 1
        max_dimension = max(int(source_size.width()), int(source_size.height()))
        for divisor in STATIC_IMAGE_MIP_DIVISORS:
            if divisor <= 1:
                continue
            if (max_dimension / float(divisor)) < 256.0:
                break
            max_divisor = divisor

        desired_divisor = 1.0 / max(1e-6, zoom_scale * STATIC_IMAGE_MIP_OVERSAMPLE)
        selected = 1
        for divisor in STATIC_IMAGE_MIP_DIVISORS:
            if divisor > max_divisor:
                break
            if float(divisor) <= desired_divisor:
                selected = divisor
        return max(1, int(selected))

    def _get_static_mipmap_pixmap(self, divisor: int) -> QPixmap:
        divisor = max(1, int(divisor))
        cached = self._static_mipmap_pixmaps.get(divisor)
        if cached is not None and not cached.isNull():
            return cached

        if divisor <= 1:
            fallback = self._static_mipmap_pixmaps.get(1, QPixmap())
            return fallback if fallback is not None else QPixmap()

        source = getattr(self, "_static_source_qimage", None)
        if source is None or source.isNull():
            fallback = self._static_mipmap_pixmaps.get(1, QPixmap())
            return fallback if fallback is not None else QPixmap()

        # QPixmap already performed the alpha premultiplication needed by Qt's
        # smooth scaler. Reuse those full-size display pixels instead of doing
        # that full-image conversion again at every uncached zoom level. Keep
        # the original QImage for precise color sampling and other source uses.
        if source.format() in (QImage.Format_ARGB32, QImage.Format_RGBA8888):
            full = self._static_mipmap_pixmaps.get(1)
            if full is not None and not full.isNull():
                display_source = full.toImage()
                if (display_source.size() == source.size() and display_source.format() in (
                        QImage.Format_RGB32, QImage.Format_ARGB32_Premultiplied,
                        QImage.Format_RGBA8888_Premultiplied)):
                    source = display_source

        target_width = max(1, int(round(float(source.width()) / float(divisor))))
        target_height = max(1, int(round(float(source.height()) / float(divisor))))
        scaled = source.scaled(
            target_width,
            target_height,
            Qt.AspectRatioMode.IgnoreAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        pixmap = QPixmap.fromImage(scaled)
        self._static_mipmap_pixmaps[divisor] = pixmap
        return pixmap

    def _apply_static_image_quality_for_scale(self, scale: float | None = None, *, force_full: bool = False):
        if self._is_video_loaded or self.current_image_item is None:
            return
        if _shiboken_is_valid is not None and not _shiboken_is_valid(self.current_image_item):
            self.current_image_item = None
            return
        if bool(getattr(self, "_fast_pan_visual_mode", False)):
            self._static_image_quality_pending = True
            return

        source_size = self._effective_static_source_size()
        if source_size.width() <= 0 or source_size.height() <= 0:
            return

        divisor = 1 if force_full else self._target_static_mip_divisor(scale)
        pixmap = self._get_static_mipmap_pixmap(divisor)
        if pixmap.isNull():
            return
        self._static_image_quality_pending = False

        # Crossing 100% can change filtering without changing mip level.
        mode = self._still_transform_mode()
        self.current_image_item.setTransformationMode(mode)
        for layer in self._compare_layers:
            overlay = layer.get("overlay_item")
            if overlay is not None:
                overlay.setTransformationMode(mode)

        current_scale = 1.0
        try:
            current_scale = float(self.current_image_item.scale())
        except Exception:
            current_scale = 1.0
        try:
            current_pixmap = self.current_image_item.pixmap()
        except Exception:
            current_pixmap = QPixmap()
        if (
            int(getattr(self, "_static_current_mip_divisor", 1)) == divisor
            and abs(current_scale - float(divisor)) <= 1e-6
            and current_pixmap is not None
            and not current_pixmap.isNull()
            and current_pixmap.size() == pixmap.size()
        ):
            return

        try:
            self.current_image_item.setPixmap(pixmap)
            self.current_image_item.setScale(float(divisor))
            self.current_image_item.setCacheMode(self._static_image_cache_mode(pixmap))
        except RuntimeError:
            self.current_image_item = None
            return
        self._static_current_mip_divisor = divisor
        MarkingItem.image_size = QRect(QPoint(0, 0), source_size)
        self._set_scene_rect_for_item(self.current_image_item)
        if bool(getattr(self, "_compare_mode_active", False)):
            self._refresh_compare_overlay_pixmap(reset_reveal=False)
        try:
            self.current_image_item.update()
            self.view.viewport().update()
        except Exception:
            pass

    def is_compare_mode_active(self) -> bool:
        return bool(self._compare_mode_active or self._pending_compare_request is not None)

    def get_compare_base_index(self) -> QModelIndex:
        if self._compare_mode_active and self._compare_base_index.isValid():
            return self._normalize_proxy_index(self._compare_base_index)
        return self._normalize_proxy_index(self.proxy_image_index)

    def _is_static_image_index(self, proxy_index: QModelIndex) -> bool:
        if not proxy_index.isValid():
            return False
        try:
            image = proxy_index.data(Qt.ItemDataRole.UserRole)
            return bool(image is not None and not bool(getattr(image, "is_video", False)))
        except Exception:
            return False

    def _load_static_pixmap_for_proxy_index(self, proxy_index: QModelIndex) -> QPixmap:
        proxy_index = self._normalize_any_proxy_index(proxy_index)
        if not proxy_index.isValid():
            return QPixmap()
        image = proxy_index.data(Qt.ItemDataRole.UserRole)
        if image is None or bool(getattr(image, "is_video", False)):
            return QPixmap()

        from PySide6.QtGui import QImageReader
        reader = QImageReader(str(image.path))
        reader.setAutoTransform(True)
        qimage = reader.read()
        if qimage.isNull():
            with pilimage.open(image.path) as pil_image:
                pil_image.load()
                qimage = pil_to_qimage(pil_image)
        return QPixmap.fromImage(qimage)

    def _clear_compare_scene_items(self):
        for layer in list(getattr(self, "_compare_layers", []) or []):
            clip_item = layer.get("clip_item")
            if clip_item is None:
                continue
            try:
                self.scene.removeItem(clip_item)
            except Exception:
                pass
        self._compare_layers = []
        self._compare_overlay_indices = []

    def _set_compare_viewport_update_mode(self, enabled: bool):
        view = getattr(self, "view", None)
        if view is None:
            return
        try:
            if bool(enabled):
                if not bool(getattr(self, "_compare_forced_full_viewport_update", False)):
                    self._compare_saved_viewport_update_mode = view.viewportUpdateMode()
                    view.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
                    self._compare_forced_full_viewport_update = True
            else:
                if bool(getattr(self, "_compare_forced_full_viewport_update", False)):
                    restore_mode = getattr(
                        self,
                        "_compare_saved_viewport_update_mode",
                        QGraphicsView.ViewportUpdateMode.MinimalViewportUpdate,
                    )
                    view.setViewportUpdateMode(restore_mode)
                    self._compare_forced_full_viewport_update = False
        except Exception:
            pass

    def _static_image_cache_mode(self, pixmap, *, fast_pan: bool = False):
        # Qt's OpenGL paint engine downsizes an entire pixmap when either side
        # exceeds its texture limit, even if only a small region is visible.
        # A device-coordinate cache renders that visible region at screen
        # resolution before it reaches OpenGL. Keep the zoom-out mipmaps and
        # the raster-viewport behavior unchanged.
        # Conservative bound from the affected viewer. Use the active mip's
        # dimensions, so fitting even an enormous original can draw directly.
        if fast_pan or (isinstance(self.view.viewport(), QOpenGLWidget)
                        and max(pixmap.width(), pixmap.height()) > 8192):
            return QGraphicsItem.DeviceCoordinateCache
        return QGraphicsItem.NoCache

    def _still_transform_mode(self):
        if self._fast_pan_visual_mode or self.view.transform().m11() >= 1.0:
            return Qt.TransformationMode.FastTransformation
        return Qt.TransformationMode.SmoothTransformation

    def _set_fast_pan_visual_mode(self, enabled: bool):
        """Temporarily trade filtering quality for smoother still-image panning."""
        enabled = bool(enabled) and not bool(getattr(self, "_is_video_loaded", False))
        if enabled == bool(getattr(self, "_fast_pan_visual_mode", False)):
            return

        self._fast_pan_visual_mode = enabled
        smooth = not enabled
        transform_mode = self._still_transform_mode()

        try:
            self.view.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, smooth)
        except Exception:
            pass

        items = []
        if self.current_image_item is not None:
            items.append(self.current_image_item)
        for layer in list(getattr(self, "_compare_layers", []) or []):
            overlay_item = layer.get("overlay_item")
            if overlay_item is not None:
                items.append(overlay_item)

        for item in items:
            try:
                item.setTransformationMode(transform_mode)
            except Exception:
                pass
            try:
                item.setCacheMode(self._static_image_cache_mode(item.pixmap(), fast_pan=enabled))
            except Exception:
                pass
            try:
                item.update()
            except Exception:
                pass

        if not enabled and self._static_image_quality_pending:
            # A zoom during panning defers mip changes until the drag ends.
            # Use this viewer's transform; the marking zoom factor is shared.
            try:
                scale = abs(float(self.view.transform().m11()))
                self._apply_static_image_quality_for_scale(scale if scale > 0 else None)
            except (AttributeError, RuntimeError, TypeError, ValueError):
                pass

        try:
            self.view.viewport().update()
        except Exception:
            pass

    def refresh_after_host_window_transition(self):
        """Recover viewer rendering after host-window native flag/visibility changes."""
        try:
            self.scene.invalidate()
        except Exception:
            pass

        if bool(getattr(self, "_is_video_loaded", False)):
            try:
                self.video_player.sync_external_surface_geometry()
            except Exception:
                pass
        else:
            try:
                self._set_fast_pan_visual_mode(False)
            except Exception:
                pass
            try:
                self._apply_static_image_quality_for_scale(MarkingItem.zoom_factor, force_full=False)
            except Exception:
                pass
            try:
                if self.current_image_item is not None:
                    self.current_image_item.update()
            except Exception:
                pass

        try:
            self.view.resetCachedContent()
        except Exception:
            pass
        try:
            self.view.viewport().update()
        except Exception:
            pass

    def get_compare_fit_mode(self) -> str:
        mode = str(getattr(self, "_compare_fit_mode", COMPARE_FIT_MODE_PRESERVE) or COMPARE_FIT_MODE_PRESERVE).strip().lower()
        if mode not in {COMPARE_FIT_MODE_PRESERVE, COMPARE_FIT_MODE_FILL, COMPARE_FIT_MODE_STRETCH}:
            return COMPARE_FIT_MODE_PRESERVE
        return mode

    def get_compare_fit_mode_options(self):
        return tuple(COMPARE_FIT_MODE_OPTIONS)

    def set_compare_fit_mode(self, mode: str, *, persist: bool = True) -> bool:
        mode = str(mode or COMPARE_FIT_MODE_PRESERVE).strip().lower()
        if mode not in {COMPARE_FIT_MODE_PRESERVE, COMPARE_FIT_MODE_FILL, COMPARE_FIT_MODE_STRETCH}:
            return False
        changed = mode != self.get_compare_fit_mode()
        self._compare_fit_mode = mode
        if persist:
            settings.setValue('compare_fit_mode', mode)
        if self._compare_mode_active:
            self._refresh_compare_overlay_pixmap(reset_reveal=False)
        return changed

    def _compare_overlay_count(self) -> int:
        return min(len(self._compare_overlay_indices), len(self._compare_layers))

    def _compare_effective_split_ratios(self) -> tuple[float, float]:
        split_x = max(0.0, min(1.0, float(self._compare_split_ratio_x)))
        split_y = max(0.0, min(1.0, float(self._compare_split_ratio_y)))
        if self._compare_overlay_count() <= 1:
            progress = max(0.0, min(1.0, float(self._compare_reveal_progress)))
            split_x *= progress
        return split_x, split_y

    def _build_compare_layer(
        self,
        *,
        base_size: QSize,
        incoming_proxy: QModelIndex,
        layer_ordinal: int,
        prepared_pixmap=None,
        overlay_offset=None,
    ) -> dict | None:
        if prepared_pixmap is None or prepared_pixmap.isNull():
            return None

        clip_item = QGraphicsRectItem()
        clip_item.setPen(Qt.PenStyle.NoPen)
        clip_item.setBrush(Qt.BrushStyle.NoBrush)
        clip_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        clip_item.setFlag(
            QGraphicsItem.GraphicsItemFlag.ItemClipsChildrenToShape,
            True,
        )
        clip_item.setZValue(2.0 + (2.0 * float(layer_ordinal)))
        self.scene.addItem(clip_item)

        overlay_item = QGraphicsPixmapItem(prepared_pixmap)
        overlay_item.setTransformationMode(self._still_transform_mode())
        overlay_item.setCacheMode(self._static_image_cache_mode(
            prepared_pixmap, fast_pan=bool(self._fast_pan_visual_mode)))
        overlay_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        overlay_item.setZValue(1.0)
        overlay_item.setParentItem(clip_item)
        return {
            "clip_item": clip_item,
            "overlay_item": overlay_item,
            "offset": overlay_offset,
        }

    def _prepare_compare_overlay_pixmap(self, base_size: QSize, incoming_pixmap: QPixmap):
        if base_size.width() <= 0 or base_size.height() <= 0 or incoming_pixmap.isNull():
            return incoming_pixmap, QPointF(0.0, 0.0)

        mode = self.get_compare_fit_mode()
        if mode == COMPARE_FIT_MODE_STRETCH:
            scaled = incoming_pixmap.scaled(
                base_size,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            return scaled, QPointF(0.0, 0.0)

        if mode == COMPARE_FIT_MODE_PRESERVE:
            scaled = incoming_pixmap.scaled(
                base_size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            offset_x = (float(base_size.width()) - float(scaled.width())) * 0.5
            offset_y = (float(base_size.height()) - float(scaled.height())) * 0.5

            # Compose onto an opaque matte so the background image does not
            # bleed through preserve-mode bars while scrubbing compare split.
            matte_color = self.view.palette().color(self.view.viewport().backgroundRole())
            matte_color.setAlpha(255)
            composed = QPixmap(base_size)
            composed.fill(matte_color)
            painter = QPainter(composed)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawPixmap(int(round(offset_x)), int(round(offset_y)), scaled)
            painter.end()
            return composed, QPointF(0.0, 0.0)

        aspect_mode = (
            Qt.AspectRatioMode.KeepAspectRatioByExpanding
            if mode == COMPARE_FIT_MODE_FILL
            else Qt.AspectRatioMode.KeepAspectRatio
        )
        scaled = incoming_pixmap.scaled(
            base_size,
            aspect_mode,
            Qt.TransformationMode.SmoothTransformation,
        )
        offset_x = (float(base_size.width()) - float(scaled.width())) * 0.5
        offset_y = (float(base_size.height()) - float(scaled.height())) * 0.5
        return scaled, QPointF(offset_x, offset_y)

    def _refresh_compare_overlay_pixmap(self, *, reset_reveal: bool) -> bool:
        indices = (self._compare_requested_indices if self._compare_requested_indices is not None
                   else self._compare_overlay_indices)
        return self._request_compare_layers(indices, reset_reveal=reset_reveal)

    def _request_compare_layers(self, indices, *, reset_reveal):
        if not self._compare_mode_active:
            return False
        base_item = self.current_image_item
        if base_item is None:
            return False
        base_pixmap = base_item.pixmap()
        if base_pixmap.isNull():
            return False

        if not indices:
            return False
        owners = []
        for index in indices:
            incoming_proxy = self._normalize_any_proxy_index(index)
            if not incoming_proxy.isValid():
                return False
            image = incoming_proxy.data(Qt.ItemDataRole.UserRole)
            if image is None or image.is_video:
                return False
            owners.append((QPersistentModelIndex(incoming_proxy), image, image.path))
        matte = self.view.palette().color(self.view.viewport().backgroundRole())
        matte.setAlpha(255)
        request = {'paths': tuple(owner[2] for owner in owners),
                   'size': base_pixmap.size().toTuple(), 'mode': self.get_compare_fit_mode(),
                   'matte': matte.rgba(), 'cache': dict(self._compare_decoded_cache)}
        self._compare_prepare_owner = (self.current_media, base_item, tuple(owners), reset_reveal)
        self._compare_requested_indices = [owner[0] for owner in owners]
        self._compare_prepare_task.submit(prepare_compare_images, request)
        return True

    def _on_compare_prepared(self, token, result, error):
        owner = self._compare_prepare_owner
        if owner is None:
            return
        base_media, base_item, incoming, reset_reveal = owner
        self._compare_prepare_owner = None
        self._compare_requested_indices = None
        if (self._viewer_model_resetting or not self._compare_mode_active
                or self.current_media is not base_media or self.current_image_item is not base_item):
            return
        for index, image, path in incoming:
            normalized = self._normalize_any_proxy_index(index)
            if (not normalized.isValid() or normalized.data(Qt.ItemDataRole.UserRole) is not image
                    or image.path != path):
                return
        if error is not None or result is None:
            if error is not None:
                print(f'[COMPARE] Image preparation failed: {error}')
            if not self._compare_layers:
                self.exit_compare_mode()
            return
        pixels, cache = result
        self._clear_compare_scene_items()
        self._compare_overlay_indices = [item[0] for item in incoming]
        self._compare_decoded_cache = cache
        self._compare_layers = [self._build_compare_layer(
            base_size=base_item.pixmap().size(), incoming_proxy=self._normalize_any_proxy_index(incoming[i][0]),
            layer_ordinal=i, prepared_pixmap=QPixmap.fromImage(image), overlay_offset=QPointF(*offset))
            for i, (image, offset) in enumerate(pixels)]
        overlay_count = self._compare_overlay_count()
        if reset_reveal:
            if overlay_count <= 1:
                self._compare_reveal_progress = 0.0
                self._compare_reveal_timer.start()
            else:
                self._compare_reveal_progress = 1.0
                self._compare_reveal_timer.stop()
        self._update_compare_overlay_geometry()

    def _tick_compare_reveal(self):
        if not self._compare_mode_active:
            self._compare_reveal_timer.stop()
            return
        self._compare_reveal_progress = min(1.0, float(self._compare_reveal_progress) + 0.08)
        self._update_compare_overlay_geometry()
        if self._compare_reveal_progress >= 1.0:
            self._compare_reveal_timer.stop()

    def _update_compare_overlay_geometry(self):
        if not self._compare_mode_active:
            return
        base_item = self.current_image_item
        if base_item is None:
            return
        overlay_count = self._compare_overlay_count()
        if overlay_count <= 0:
            return

        base_rect = base_item.boundingRect()
        if base_rect.width() <= 0 or base_rect.height() <= 0:
            return
        base_pos = base_item.pos()
        base_width = float(base_rect.width())
        base_height = float(base_rect.height())
        split_ratio_x, split_ratio_y = self._compare_effective_split_ratios()
        split_x = max(0.0, min(base_width, base_width * split_ratio_x))
        split_y = max(0.0, min(base_height, base_height * split_ratio_y))

        for layer_idx in range(overlay_count):
            layer = self._compare_layers[layer_idx]
            clip_item = layer.get("clip_item")
            overlay_item = layer.get("overlay_item")
            if clip_item is None or overlay_item is None:
                continue
            clip_item.setPos(base_pos)
            overlay_item.setPos(layer.get("offset", QPointF(0.0, 0.0)))

            if overlay_count == 1:
                rect = QRectF(0.0, 0.0, split_x, base_height)
            elif overlay_count == 2:
                if layer_idx == 0:
                    rect = QRectF(0.0, 0.0, split_x, split_y)
                else:
                    rect = QRectF(0.0, split_y, base_width, max(0.0, base_height - split_y))
            else:
                if layer_idx == 0:
                    rect = QRectF(0.0, 0.0, split_x, split_y)
                elif layer_idx == 1:
                    rect = QRectF(0.0, split_y, split_x, max(0.0, base_height - split_y))
                else:
                    rect = QRectF(
                        split_x,
                        split_y,
                        max(0.0, base_width - split_x),
                        max(0.0, base_height - split_y),
                    )
            clip_item.setRect(rect)

        self._update_compare_divider_overlay(self._compare_last_viewer_pos)

    def _update_compare_divider_overlay(self, viewer_pos: QPoint | None = None):
        overlay_v = getattr(self, "_compare_divider_overlay", None)
        overlay_h = getattr(self, "_compare_divider_overlay_h", None)
        if overlay_v is None:
            return
        if not self._compare_mode_active:
            overlay_v.hide()
            if overlay_h is not None:
                overlay_h.hide()
            return

        overlay_count = self._compare_overlay_count()
        if overlay_count <= 0:
            overlay_v.hide()
            if overlay_h is not None:
                overlay_h.hide()
            return

        line_x = None
        line_y = None
        if viewer_pos is not None:
            try:
                line_x = int(viewer_pos.x())
                line_y = int(viewer_pos.y())
            except Exception:
                line_x = None
                line_y = None
        if line_x is None or (overlay_count >= 2 and line_y is None):
            base_item = self.current_image_item
            if base_item is not None:
                try:
                    base_rect = base_item.boundingRect()
                    base_pos = base_item.pos()
                    split_ratio_x, split_ratio_y = self._compare_effective_split_ratios()
                    split_scene_x = float(base_pos.x()) + (float(base_rect.width()) * split_ratio_x)
                    split_scene_y = float(base_pos.y()) + (float(base_rect.height()) * split_ratio_y)
                    split_view_pos = self.view.mapFromScene(split_scene_x, split_scene_y)
                    split_viewer_pos = self.mapFrom(self.view.viewport(), split_view_pos)
                    if line_x is None:
                        line_x = int(split_viewer_pos.x())
                    if line_y is None:
                        line_y = int(split_viewer_pos.y())
                except Exception:
                    line_x = None
                    line_y = None

        split_ratio_x, split_ratio_y = self._compare_effective_split_ratios()
        if line_x is None:
            line_x = int(self.width() * split_ratio_x)

        line_x = max(0, min(max(0, self.width() - 1), int(line_x)))
        if (
            self.width() <= 3
            or line_x <= 0
            or line_x >= (self.width() - 1)
            or split_ratio_x <= 1e-4
            or split_ratio_x >= (1.0 - 1e-4)
        ):
            overlay_v.hide()
        else:
            divider_width = max(1, int(getattr(self, "_compare_divider_thickness_px", 2)))
            vertical_top = 0
            vertical_height = max(1, self.height())
            # In 3-image mode (A/B top + C bottom), the vertical divider
            # only applies to the top region, ending at the horizontal split.
            if overlay_count == 2:
                if line_y is None:
                    line_y = int(self.height() * split_ratio_y)
                line_y = max(0, min(max(0, self.height() - 1), int(line_y)))
                vertical_height = max(1, line_y)
            x, _, w, h = centered_divider_geometry(
                line_pos=line_x,
                thickness=divider_width,
                span=vertical_height,
                vertical=True,
            )
            overlay_v.setGeometry(x, vertical_top, w, h)
            overlay_v.show()
            overlay_v.raise_()

        if overlay_h is None or overlay_count < 2:
            if overlay_h is not None:
                overlay_h.hide()
            return

        if line_y is None:
            line_y = int(self.height() * split_ratio_y)
        line_y = max(0, min(max(0, self.height() - 1), int(line_y)))
        if (
            self.height() <= 3
            or line_y <= 0
            or line_y >= (self.height() - 1)
            or split_ratio_y <= 1e-4
            or split_ratio_y >= (1.0 - 1e-4)
        ):
            overlay_h.hide()
            return
        divider_height = max(1, int(getattr(self, "_compare_divider_thickness_px", 2)))
        overlay_h.setGeometry(*centered_divider_geometry(
            line_pos=line_y,
            thickness=divider_height,
            span=max(1, self.width()),
            vertical=False,
        ))
        overlay_h.show()
        overlay_h.raise_()

    def _set_compare_split_ratio(self, split: float):
        self._set_compare_split_ratios(split, None)

    def _set_compare_split_ratios(self, split_x: float, split_y: float | None):
        split_x = max(0.0, min(1.0, float(split_x)))
        next_split_y = None if split_y is None else max(0.0, min(1.0, float(split_y)))
        # Once user starts moving the mouse, stop reveal interpolation so
        # divider tracking stays locked to pointer position.
        reveal_completed_by_input = False
        if float(self._compare_reveal_progress) < 1.0:
            self._compare_reveal_progress = 1.0
            self._compare_reveal_timer.stop()
            reveal_completed_by_input = True

        changed_x = abs(split_x - float(self._compare_split_ratio_x)) >= 1e-4
        changed_y = (
            next_split_y is not None
            and abs(next_split_y - float(self._compare_split_ratio_y)) >= 1e-4
        )
        if not changed_x and not changed_y and not reveal_completed_by_input:
            return
        self._compare_split_ratio_x = split_x
        if next_split_y is not None:
            self._compare_split_ratio_y = next_split_y
        self._update_compare_overlay_geometry()

    def set_compare_split_from_viewer_pos(self, viewer_pos: QPoint):
        if not self._compare_mode_active or viewer_pos is None:
            return
        base_item = self.current_image_item
        if base_item is None:
            return
        global_pos = None
        try:
            cursor_global = QCursor.pos()
            cursor_viewer = self.mapFromGlobal(cursor_global)
            if self.rect().contains(cursor_viewer):
                global_pos = cursor_global
        except Exception:
            global_pos = None
        if global_pos is None:
            try:
                global_pos = self.mapToGlobal(viewer_pos)
            except Exception:
                global_pos = None
        if global_pos is None:
            return
        try:
            self._compare_last_viewer_pos = self.mapFromGlobal(global_pos)
            self._update_compare_divider_overlay(self._compare_last_viewer_pos)
        except Exception:
            pass

        try:
            viewport_pos = self.view.viewport().mapFromGlobal(global_pos)
            scene_pos = self.view.mapToScene(viewport_pos)
            base_scene_rect = base_item.sceneBoundingRect()
            width = float(base_scene_rect.width())
            height = float(base_scene_rect.height())
            if width <= 0.0 or height <= 0.0:
                return
            split_x = (float(scene_pos.x()) - float(base_scene_rect.left())) / width
            split_y = (float(scene_pos.y()) - float(base_scene_rect.top())) / height
            self._set_compare_split_ratios(split_x, split_y)
            return
        except Exception:
            pass

        viewport_rect = self.view.viewport().rect()
        width = max(1, int(viewport_rect.width()))
        height = max(1, int(viewport_rect.height()))
        self._set_compare_split_ratios(
            float(viewer_pos.x()) / float(width),
            float(viewer_pos.y()) / float(height),
        )

    def set_compare_split_from_view_x(self, x_pos: int):
        self.set_compare_split_from_viewer_pos(QPoint(int(x_pos), int(self.height() * 0.5)))

    def _set_compare_cursor_sync_enabled(self, enabled: bool):
        timer = getattr(self, "_compare_cursor_sync_timer", None)
        if timer is None:
            return
        if not bool(enabled):
            timer.stop()
            return
        if not self._compare_mode_active:
            timer.stop()
            return
        if not timer.isActive():
            timer.start()
        self._sync_compare_split_to_global_cursor()

    def _poll_compare_cursor_sync(self):
        if not self._compare_mode_active:
            self._set_compare_cursor_sync_enabled(False)
            return
        self._sync_compare_split_to_global_cursor()

    def _sync_compare_split_to_global_cursor(self):
        if not self._compare_mode_active:
            return
        try:
            cursor_viewer_pos = self.mapFromGlobal(QCursor.pos())
        except Exception:
            return
        self.set_compare_split_from_viewer_pos(cursor_viewer_pos)

    def exit_compare_mode(self, *, reset_split: bool = False) -> bool:
        had_compare = bool(self._compare_mode_active or self._compare_overlay_count() > 0
                           or self._pending_compare_request is not None)
        self._pending_compare_request = None
        self._compare_prepare_task.cancel()
        self._compare_prepare_owner = None
        self._compare_requested_indices = None
        self._compare_decoded_cache.clear()
        self._compare_reveal_timer.stop()
        self._set_compare_cursor_sync_enabled(False)
        self._set_compare_viewport_update_mode(False)
        self._clear_compare_scene_items()
        self._compare_mode_active = False
        self._compare_controls_suppressed = False
        self._compare_base_index = QPersistentModelIndex()
        self._compare_last_viewer_pos = None
        if self._compare_divider_overlay is not None:
            self._compare_divider_overlay.hide()
        if self._compare_divider_overlay_h is not None:
            self._compare_divider_overlay_h.hide()
        self._compare_reveal_progress = 1.0
        if reset_split:
            self._compare_split_ratio_x = 0.5
            self._compare_split_ratio_y = 0.5
        self._apply_static_image_quality_for_scale(MarkingItem.zoom_factor)
        if self.video_controls_never_show:
            self._hide_controls_immediately()
        elif self.video_controls_auto_hide:
            self._show_controls_temporarily()
        else:
            self._show_controls_permanent()
        if had_compare and self.sticker_controls:
            self.sticker_controls.refresh(self.current_media)
        return had_compare

    def enter_compare_mode(
        self,
        base_index,
        incoming_index,
        *,
        keep_split_ratio: bool = True,
    ) -> bool:
        base_proxy = self._normalize_proxy_index(base_index)
        incoming_proxy = self._normalize_any_proxy_index(incoming_index)
        if not base_proxy.isValid() or not incoming_proxy.isValid():
            return False
        if not self._is_static_image_index(base_proxy) or not self._is_static_image_index(incoming_proxy):
            return False

        current_proxy = self._normalize_proxy_index(self.proxy_image_index)
        if (
            not current_proxy.isValid()
            or current_proxy.row() != base_proxy.row()
            or current_proxy.column() != base_proxy.column()
        ):
            self.load_image(base_proxy, True)

        current_proxy = self._normalize_proxy_index(self.proxy_image_index)
        if (
            not current_proxy.isValid()
            or current_proxy.row() != base_proxy.row()
            or current_proxy.column() != base_proxy.column()
        ):
            return False
        if self._image_decode_owner is not None:
            # The comparison owns a continuation of this base-image request.
            # Selection changes, Escape and model resets discard it.
            self._pending_compare_request = (
                QPersistentModelIndex(base_proxy),QPersistentModelIndex(incoming_proxy),keep_split_ratio)
            return True
        if self._is_video_loaded or self.current_image_item is None:
            return False

        self._apply_static_image_quality_for_scale(1.0, force_full=True)
        base_pixmap = self.current_image_item.pixmap()
        if base_pixmap.isNull():
            return False

        self._compare_reveal_timer.stop()
        self._clear_compare_scene_items()
        self._compare_mode_active = True
        if self.sticker_controls:
            self.sticker_controls.refresh(None)
        self._compare_base_index = QPersistentModelIndex(base_proxy)
        self._compare_last_viewer_pos = None
        if not keep_split_ratio:
            self._compare_split_ratio_x = 0.5
            self._compare_split_ratio_y = 0.5
        self._compare_reveal_progress = 0.0
        self._compare_divider_item = None

        if not self._request_compare_layers([incoming_proxy], reset_reveal=True):
            self._compare_mode_active = False
            self._compare_base_index = QPersistentModelIndex()
            self._compare_overlay_indices = []
            return False

        self._set_compare_viewport_update_mode(True)
        self._update_compare_overlay_geometry()
        self._set_compare_cursor_sync_enabled(True)
        self._set_compare_controls_suppressed(True)
        return True

    def _set_compare_controls_suppressed(self, suppressed: bool):
        suppressed = bool(suppressed)
        if bool(self._compare_controls_suppressed) == suppressed:
            return
        self._compare_controls_suppressed = suppressed
        if suppressed:
            self._hide_controls_immediately()
            return
        if self.video_controls_never_show:
            self._hide_controls_immediately()
        elif self.video_controls_auto_hide:
            self._show_controls_temporarily()
        else:
            self._show_controls_permanent()

    def add_compare_layer(self, incoming_index) -> bool:
        incoming_proxy = self._normalize_any_proxy_index(incoming_index)
        if not incoming_proxy.isValid() or not self._is_static_image_index(incoming_proxy):
            return False
        if not self._compare_mode_active:
            base_proxy = self._normalize_proxy_index(self.proxy_image_index)
            return self.enter_compare_mode(base_proxy, incoming_proxy, keep_split_ratio=True)
        if self._is_video_loaded or self.current_image_item is None:
            return False
        indices = list(self._compare_requested_indices if self._compare_requested_indices is not None
                       else self._compare_overlay_indices)
        if len(indices) >= 3:
            return self.replace_compare_right(incoming_proxy)

        base_pixmap = self.current_image_item.pixmap()
        if base_pixmap.isNull():
            return False
        indices.append(QPersistentModelIndex(incoming_proxy))
        if not self._request_compare_layers(indices, reset_reveal=False):
            return False
        if len(indices) == 2:
            self._compare_split_ratio_y = 0.5
        self._compare_reveal_timer.stop()
        self._compare_reveal_progress = 1.0
        self._update_compare_overlay_geometry()
        return True

    def replace_compare_right(self, incoming_index) -> bool:
        incoming_proxy = self._normalize_any_proxy_index(incoming_index)
        if not incoming_proxy.isValid() or not self._is_static_image_index(incoming_proxy):
            return False
        if not self._compare_mode_active:
            base_proxy = self._normalize_proxy_index(self.proxy_image_index)
            return self.enter_compare_mode(base_proxy, incoming_proxy, keep_split_ratio=True)
        indices = list(self._compare_requested_indices if self._compare_requested_indices is not None
                       else self._compare_overlay_indices)
        if not indices:
            indices = [QPersistentModelIndex(incoming_proxy)]
        else:
            indices[0] = QPersistentModelIndex(incoming_proxy)
        return self._request_compare_layers(indices, reset_reveal=len(indices) <= 1)

    def get_compare_image_count(self) -> int:
        if not self._compare_mode_active:
            return 0
        return 1 + (len(self._compare_requested_indices) if self._compare_requested_indices is not None
                    else self._compare_overlay_count())

    def get_content_aspect_ratio(self) -> float | None:
        """Return current loaded media ratio from actual rendered pixmap."""
        try:
            if self.current_video_item is not None:
                pixmap = self.current_video_item.pixmap()
                if pixmap and not pixmap.isNull() and pixmap.height() > 0:
                    return float(pixmap.width()) / float(pixmap.height())
            if self.current_image_item is not None:
                pixmap = self.current_image_item.pixmap()
                if pixmap and not pixmap.isNull() and pixmap.height() > 0:
                    return float(pixmap.width()) / float(pixmap.height())
        except Exception:
            pass
        return None

    def is_content_pannable(self) -> bool:
        """Return True when media is larger than viewport at current zoom."""
        try:
            # Ignore tiny fit overscan so adaptive floating-window drag mode
            # does not switch just because of seam-compensation scaling.
            if bool(getattr(self, 'is_zoom_to_fit', False)):
                return False

            scene_rect = self.scene.sceneRect()
            viewport_rect = self.view.viewport().rect()
            if scene_rect.width() <= 0 or scene_rect.height() <= 0:
                return False
            if viewport_rect.width() <= 0 or viewport_rect.height() <= 0:
                return False

            transform = self.view.transform()
            scale_x = abs(float(transform.m11()))
            scale_y = abs(float(transform.m22()))
            if scale_x <= 0 or scale_y <= 0:
                return False

            scaled_w = scene_rect.width() * scale_x
            scaled_h = scene_rect.height() * scale_y
            return (scaled_w > (viewport_rect.width() + 1.0)
                    or scaled_h > (viewport_rect.height() + 1.0))
        except Exception:
            return False

    def _scene_pos_hits_current_media(self, scene_pos) -> bool:
        """Return True only when the scene point lands on the current media item."""
        if scene_pos is None or not hasattr(scene_pos, "x") or not hasattr(scene_pos, "y"):
            return True
        item = self.current_video_item or self.current_image_item
        if item is None:
            return True
        try:
            return bool(item.sceneBoundingRect().contains(scene_pos))
        except Exception:
            return True

    def clear_saved_double_click_detail_zoom(self):
        """Forget the session-local remembered detail zoom used by double-click."""
        self._floating_double_click_return_scale = None
        self._floating_last_auto_double_click_zoom_scale = None

    def get_zoom_follow_mode(self) -> str:
        mode = str(getattr(self, "_zoom_follow_mode", ZOOM_FOLLOW_MODE_DEFAULT) or ZOOM_FOLLOW_MODE_DEFAULT).strip().lower()
        if mode not in ZOOM_FOLLOW_MODE_OPTIONS:
            mode = ZOOM_FOLLOW_MODE_DEFAULT
        return mode

    def set_zoom_follow_mode(self, mode: str) -> bool:
        normalized_mode = str(mode or ZOOM_FOLLOW_MODE_DEFAULT).strip().lower()
        if normalized_mode not in ZOOM_FOLLOW_MODE_OPTIONS:
            normalized_mode = ZOOM_FOLLOW_MODE_DEFAULT
        previous_mode = self.get_zoom_follow_mode()
        changed = normalized_mode != previous_mode
        if normalized_mode in (ZOOM_FOLLOW_MODE_FIT_LOCK, ZOOM_FOLLOW_MODE_SCALE_LOCK):
            self._capture_zoom_follow_state_from_current_view()
        self._zoom_follow_mode = normalized_mode
        if normalized_mode == ZOOM_FOLLOW_MODE_SCALE_LOCK:
            try:
                current_scale = abs(float(self.view.transform().m11()))
            except Exception:
                current_scale = abs(float(MarkingItem.zoom_factor or 1.0))
            scene_rect = self.scene.sceneRect()
            viewport_rect = self.view.viewport().rect()
            fit_scale = self._compute_fit_scale(scene_rect, viewport_rect)
            if current_scale > 0 and isinstance(fit_scale, (int, float)) and float(fit_scale) > 0:
                self._zoom_follow_locked_detail_ratio = max(
                    1e-6,
                    min(1e6, float(current_scale) / float(fit_scale)),
                )
            else:
                self._zoom_follow_locked_detail_ratio = 1.0
        else:
            self._zoom_follow_locked_detail_ratio = None
        if changed:
            self.zoom_follow_mode_changed.emit(normalized_mode)
        return changed

    def cycle_zoom_follow_mode(self) -> str:
        mode_order = list(ZOOM_FOLLOW_MODE_OPTIONS)
        current_mode = self.get_zoom_follow_mode()
        try:
            index = mode_order.index(current_mode)
        except ValueError:
            index = 0
        next_mode = mode_order[(index + 1) % len(mode_order)]
        self.set_zoom_follow_mode(next_mode)
        return next_mode

    @staticmethod
    def _clamp_ratio_component(value: float) -> float:
        return max(0.0, min(1.0, float(value)))

    def _axis_center_to_pan_ratio(
        self,
        center_value: float,
        scene_min: float,
        scene_size: float,
        viewport_size: float,
        scale: float,
    ) -> float:
        if scene_size <= 0 or viewport_size <= 0 or scale <= 0:
            return 0.5
        visible_size = float(viewport_size) / float(scale)
        if visible_size >= (float(scene_size) - 1e-6):
            ratio = (float(center_value) - float(scene_min)) / float(scene_size)
            return self._clamp_ratio_component(ratio)
        min_center = float(scene_min) + visible_size * 0.5
        max_center = float(scene_min) + float(scene_size) - visible_size * 0.5
        span = max_center - min_center
        if span <= 1e-9:
            return 0.5
        return self._clamp_ratio_component((float(center_value) - min_center) / span)

    def _axis_pan_ratio_to_center(
        self,
        pan_ratio: float,
        anchor_ratio: float,
        scene_min: float,
        scene_size: float,
        viewport_size: float,
        scale: float,
    ) -> float:
        if scene_size <= 0 or viewport_size <= 0 or scale <= 0:
            return float(scene_min)
        visible_size = float(viewport_size) / float(scale)
        if visible_size >= (float(scene_size) - 1e-6):
            return float(scene_min) + float(scene_size) * self._clamp_ratio_component(anchor_ratio)
        min_center = float(scene_min) + visible_size * 0.5
        max_center = float(scene_min) + float(scene_size) - visible_size * 0.5
        return min_center + (max_center - min_center) * self._clamp_ratio_component(pan_ratio)

    def _scene_point_to_anchor_ratio(self, scene_point, scene_rect: QRectF) -> QPointF:
        if scene_rect.width() <= 0 or scene_rect.height() <= 0:
            return QPointF(0.5, 0.5)
        if scene_point is None or not hasattr(scene_point, "x") or not hasattr(scene_point, "y"):
            return QPointF(0.5, 0.5)
        ratio_x = (float(scene_point.x()) - float(scene_rect.left())) / float(scene_rect.width())
        ratio_y = (float(scene_point.y()) - float(scene_rect.top())) / float(scene_rect.height())
        return QPointF(
            self._clamp_ratio_component(ratio_x),
            self._clamp_ratio_component(ratio_y),
        )

    def _set_zoom_follow_anchor_from_scene_pos(self, scene_pos):
        scene_rect = self.scene.sceneRect()
        if scene_rect.width() <= 0 or scene_rect.height() <= 0:
            return
        if scene_pos is None or not hasattr(scene_pos, "x") or not hasattr(scene_pos, "y"):
            scene_pos = scene_rect.center()
        clamped = self._clamp_scene_point_to_rect(scene_pos, scene_rect)
        ratio = self._scene_point_to_anchor_ratio(clamped, scene_rect)
        self._zoom_follow_anchor_ratio = ratio
        self._zoom_follow_pan_ratio = QPointF(
            self._clamp_ratio_component(float(ratio.x())),
            self._clamp_ratio_component(float(ratio.y())),
        )

    def _capture_zoom_follow_state_from_current_view(self):
        scene_rect = self.scene.sceneRect()
        viewport_rect = self.view.viewport().rect()
        if scene_rect.width() <= 0 or scene_rect.height() <= 0:
            return
        if viewport_rect.width() <= 0 or viewport_rect.height() <= 0:
            return
        scene_center = self.view.mapToScene(viewport_rect.center())
        clamped_center = self._clamp_scene_point_to_rect(scene_center, scene_rect)
        self._zoom_follow_anchor_ratio = self._scene_point_to_anchor_ratio(clamped_center, scene_rect)
        try:
            scale = abs(float(self.view.transform().m11()))
        except Exception:
            scale = abs(float(MarkingItem.zoom_factor or 0))
        if scale <= 0:
            scale = 1.0
        self._zoom_follow_pan_ratio = QPointF(
            self._axis_center_to_pan_ratio(
                float(clamped_center.x()),
                float(scene_rect.left()),
                float(scene_rect.width()),
                float(viewport_rect.width()),
                float(scale),
            ),
            self._axis_center_to_pan_ratio(
                float(clamped_center.y()),
                float(scene_rect.top()),
                float(scene_rect.height()),
                float(viewport_rect.height()),
                float(scale),
            ),
        )

    def _zoom_follow_focus_for_scale(self, scale: float, scene_rect: QRectF, viewport_rect: QRect):
        anchor_ratio = getattr(self, "_zoom_follow_anchor_ratio", QPointF(0.5, 0.5))
        pan_ratio = getattr(self, "_zoom_follow_pan_ratio", QPointF(0.5, 0.5))
        try:
            pan_x = float(pan_ratio.x())
            pan_y = float(pan_ratio.y())
        except Exception:
            pan_x, pan_y = 0.5, 0.5
        try:
            anchor_x = float(anchor_ratio.x())
            anchor_y = float(anchor_ratio.y())
        except Exception:
            anchor_x, anchor_y = 0.5, 0.5
        focus_x = self._axis_pan_ratio_to_center(
            pan_x,
            anchor_x,
            float(scene_rect.left()),
            float(scene_rect.width()),
            float(viewport_rect.width()),
            float(scale),
        )
        focus_y = self._axis_pan_ratio_to_center(
            pan_y,
            anchor_y,
            float(scene_rect.top()),
            float(scene_rect.height()),
            float(viewport_rect.height()),
            float(scale),
        )
        return self._clamp_scene_point_to_rect(QPointF(focus_x, focus_y), scene_rect)

    @staticmethod
    def _compute_fit_scale(scene_rect: QRectF, viewport_rect: QRect, overscan: float = 1.0008):
        if scene_rect.width() <= 0 or scene_rect.height() <= 0:
            return None
        if viewport_rect.width() <= 0 or viewport_rect.height() <= 0:
            return None
        fit_scale = min(
            viewport_rect.width() / scene_rect.width(),
            viewport_rect.height() / scene_rect.height(),
        ) * float(overscan)
        if fit_scale <= 0:
            return None
        return float(fit_scale)

    @staticmethod
    def _compute_fill_scale(scene_rect: QRectF, viewport_rect: QRect, overscan: float = 1.0004):
        if scene_rect.width() <= 0 or scene_rect.height() <= 0:
            return None
        if viewport_rect.width() <= 0 or viewport_rect.height() <= 0:
            return None
        fit_w = viewport_rect.width() / scene_rect.width()
        fit_h = viewport_rect.height() / scene_rect.height()
        fill_scale = max(fit_w, fit_h) * float(overscan)
        if fill_scale <= 0:
            return None
        return float(fill_scale)

    @staticmethod
    def _clamp_viewport_point_to_rect(point, rect: QRect) -> QPoint:
        if point is None or not hasattr(point, "x") or not hasattr(point, "y"):
            return rect.center()
        max_x = max(0, rect.width() - 1)
        max_y = max(0, rect.height() - 1)
        return QPoint(
            max(0, min(int(round(point.x())), max_x)),
            max(0, min(int(round(point.y())), max_y)),
        )

    @staticmethod
    def _clamp_scene_point_to_rect(point, rect: QRectF) -> QPointF:
        if point is None or not hasattr(point, "x") or not hasattr(point, "y"):
            return rect.center()
        return QPointF(
            max(rect.left(), min(float(point.x()), rect.right())),
            max(rect.top(), min(float(point.y()), rect.bottom())),
        )

    def _apply_uniform_zoom_scale(
        self,
        scale: float,
        zoom_to_fit_state: bool,
        focus_scene_pos=None,
        anchor_view_pos=None,
    ):
        """Apply a uniform scale, centering or anchoring the given scene point."""
        if scale <= 0:
            return
        scene_rect = self.scene.sceneRect()
        if scene_rect.width() <= 0 or scene_rect.height() <= 0:
            return
        viewport_rect = self.view.viewport().rect()
        if viewport_rect.width() <= 0 or viewport_rect.height() <= 0:
            return

        focus_point = scene_rect.center()
        try:
            if focus_scene_pos is not None and hasattr(focus_scene_pos, "x") and hasattr(focus_scene_pos, "y"):
                focus_point = self._clamp_scene_point_to_rect(focus_scene_pos, scene_rect)
        except Exception:
            focus_point = scene_rect.center()

        self.view.resetTransform()
        self.view.scale(scale, scale)

        # Cursor-anchored zoom (wheel-like): keep clicked detail under same
        # viewport position after scale change.
        anchored = False
        try:
            if (
                focus_scene_pos is not None
                and anchor_view_pos is not None
                and hasattr(focus_scene_pos, "x")
                and hasattr(focus_scene_pos, "y")
                and hasattr(anchor_view_pos, "x")
                and hasattr(anchor_view_pos, "y")
            ):
                anchor_point = self._clamp_viewport_point_to_rect(anchor_view_pos, viewport_rect)
                center_before = self.view.mapToScene(viewport_rect.center())
                new_scene_at_anchor = self.view.mapToScene(anchor_point)
                delta = new_scene_at_anchor - focus_point
                target_center = center_before - delta
                self.view.centerOn(target_center)
                anchored = True
        except Exception:
            anchored = False

        if not anchored:
            self.view.centerOn(focus_point)

        MarkingItem.zoom_factor = scale
        self.is_zoom_to_fit = bool(zoom_to_fit_state)
        self.zoom_emit()

    def apply_floating_double_click_zoom(self, scene_anchor_pos=None, view_anchor_pos=None) -> bool:
        """Adaptive double-click zoom behavior for spawned floating viewers."""
        try:
            if self._handle_video_seek_zone_double_click(view_anchor_pos):
                return True
            follow_mode = self.get_zoom_follow_mode()
            if (not self.is_spawned_viewer
                    and follow_mode == ZOOM_FOLLOW_MODE_SCALE_LOCK):
                self.set_zoom_follow_mode(ZOOM_FOLLOW_MODE_DEFAULT)
                follow_mode = ZOOM_FOLLOW_MODE_DEFAULT
            scene_rect = self.scene.sceneRect()
            viewport_rect = self.view.viewport().rect()
            if scene_rect.width() <= 0 or scene_rect.height() <= 0:
                return False
            if viewport_rect.width() <= 0 or viewport_rect.height() <= 0:
                return False

            fit_w = viewport_rect.width() / scene_rect.width()
            fit_h = viewport_rect.height() / scene_rect.height()
            if fit_w <= 0 or fit_h <= 0:
                return False

            current_scale = abs(float(self.view.transform().m11()))
            if current_scale <= 0:
                current_scale = abs(float(MarkingItem.zoom_factor or 0))
            if current_scale <= 0:
                current_scale = min(fit_w, fit_h)

            scaled_w = scene_rect.width() * current_scale
            scaled_h = scene_rect.height() * current_scale

            # Positive values mean visible empty bands ("black borders") on that axis.
            gap_x = viewport_rect.width() - scaled_w
            gap_y = viewport_rect.height() - scaled_h
            # Treat only meaningful gaps as bars; ignore tiny rounding/overscan seams.
            bar_threshold_x = max(4.0, viewport_rect.width() * 0.015)
            bar_threshold_y = max(4.0, viewport_rect.height() * 0.015)
            has_side_bars = gap_x > bar_threshold_x and gap_y <= bar_threshold_y
            has_top_bottom_bars = gap_y > bar_threshold_y and gap_x <= bar_threshold_x
            click_inside_media = True
            try:
                if (
                    scene_anchor_pos is not None
                    and hasattr(scene_anchor_pos, "x")
                    and hasattr(scene_anchor_pos, "y")
                ):
                    click_inside_media = self._scene_pos_hits_current_media(scene_anchor_pos)
            except Exception:
                click_inside_media = True
            if not click_inside_media:
                # Double-clicking empty viewer background means "drop any saved
                # detail zoom memory" before applying the normal fit/fill action.
                self.clear_saved_double_click_detail_zoom()

            zoom_anchor_view_pos = view_anchor_pos
            if click_inside_media and settings.value(
                'viewer_double_click_zoom_center_on_click',
                defaultValue=DEFAULT_SETTINGS['viewer_double_click_zoom_center_on_click'],
                type=bool,
            ):
                zoom_anchor_view_pos = None

            # Priority toggle: if we previously stored a zoom scale for this
            # floating viewer, restore it first when current view is unpannable.
            # This keeps double-click acting as a zoom in/out toggle, even when
            # fit mode currently has bars due window aspect ratio.
            stored_scale = self._floating_double_click_return_scale
            if (
                click_inside_media
                and
                not self.is_content_pannable()
                and isinstance(stored_scale, (int, float))
                and float(stored_scale) > (current_scale + 1e-6)
            ):
                target_scale = min(16.0, float(stored_scale))
                self._apply_uniform_zoom_scale(
                    target_scale,
                    zoom_to_fit_state=False,
                    focus_scene_pos=scene_anchor_pos,
                    anchor_view_pos=zoom_anchor_view_pos,
                )
                self._floating_last_auto_double_click_zoom_scale = target_scale
                return True

            fill_overscan = 1.0004
            if has_side_bars:
                target_scale = fit_w * fill_overscan
                self._apply_uniform_zoom_scale(
                    target_scale,
                    zoom_to_fit_state=False,
                    focus_scene_pos=scene_anchor_pos,
                    anchor_view_pos=zoom_anchor_view_pos,
                )
                self._floating_last_auto_double_click_zoom_scale = target_scale
                if not self.is_spawned_viewer:
                    self._set_zoom_follow_anchor_from_scene_pos(scene_anchor_pos)
                if (not self.is_spawned_viewer
                        and follow_mode == ZOOM_FOLLOW_MODE_DEFAULT):
                    self.set_zoom_follow_mode(ZOOM_FOLLOW_MODE_FIT_LOCK)
                return True
            if has_top_bottom_bars:
                target_scale = fit_h * fill_overscan
                self._apply_uniform_zoom_scale(
                    target_scale,
                    zoom_to_fit_state=False,
                    focus_scene_pos=scene_anchor_pos,
                    anchor_view_pos=zoom_anchor_view_pos,
                )
                self._floating_last_auto_double_click_zoom_scale = target_scale
                if not self.is_spawned_viewer:
                    self._set_zoom_follow_anchor_from_scene_pos(scene_anchor_pos)
                if (not self.is_spawned_viewer
                        and follow_mode == ZOOM_FOLLOW_MODE_DEFAULT):
                    self.set_zoom_follow_mode(ZOOM_FOLLOW_MODE_FIT_LOCK)
                return True

            # If no visible bars and content is pannable (zoomed/cropped), restore fit.
            if self.is_content_pannable():
                if click_inside_media:
                    # Save return scale only if user intentionally changed zoom
                    # away from the last auto double-click zoom-in scale.
                    auto_scale = self._floating_last_auto_double_click_zoom_scale
                    should_store_return_scale = True
                    if isinstance(auto_scale, (int, float)):
                        auto_scale = float(auto_scale)
                        scale_delta = abs(current_scale - auto_scale)
                        tolerance = max(1e-4, auto_scale * 1e-3)
                        should_store_return_scale = scale_delta > tolerance
                    if should_store_return_scale:
                        self._floating_double_click_return_scale = current_scale
                self.zoom_fit()
                if (not self.is_spawned_viewer
                        and follow_mode == ZOOM_FOLLOW_MODE_FIT_LOCK):
                    self.set_zoom_follow_mode(ZOOM_FOLLOW_MODE_DEFAULT)
                return True

            # If still unpannable/no-op, do a local configurable detail zoom at click anchor.
            if not self.is_content_pannable():
                zoom_percent = settings.value(
                    'floating_double_click_detail_zoom_percent',
                    defaultValue=DEFAULT_SETTINGS.get(
                        'floating_double_click_detail_zoom_percent', 400
                    ),
                    type=int,
                )
                zoom_percent = max(110, min(1600, int(zoom_percent)))
                zoom_step = zoom_percent / 100.0
                max_zoom = 16.0
                target_scale = min(max_zoom, current_scale * zoom_step)
                if target_scale > (current_scale + 1e-6):
                    self._apply_uniform_zoom_scale(
                        target_scale,
                        zoom_to_fit_state=False,
                        focus_scene_pos=scene_anchor_pos,
                        anchor_view_pos=zoom_anchor_view_pos,
                    )
                    self._floating_last_auto_double_click_zoom_scale = target_scale
                    return True
            return False
        except Exception:
            return False

    @Slot()
    def _on_proxy_model_about_to_reset(self):
        self._cancel_image_decode()
        if self.current_media is not None:
            self._last_displayed_media = self.current_media
        retained_media = self._retained_wall_video_media()
        self._viewer_model_resetting = True
        self.proxy_image_index = QPersistentModelIndex()
        self.current_media = retained_media
        # Do not leave interactive rectangles attached to an index whose model
        # is being destroyed. They can still receive mouse events during the
        # reset window even though their source model is already unavailable.
        self._clear_marking_items_from_scene()
        self._clear_hud_crop_if_alive()

    @Slot()
    def _on_proxy_model_reset(self):
        self._viewer_model_resetting = False
        self.proxy_image_index = QPersistentModelIndex()
        retained_media = self._retained_wall_video_media()
        self.current_media = retained_media
        if retained_media is not None:
            # The browser may replace resident Image objects or filter this
            # playing clip out. Rebind only resident metadata; never populate
            # a cold page just to keep a wall badge alive.
            source = self.proxy_image_list_model.sourceModel()
            row = source.get_loaded_row_for_path(retained_media.path)
            if row >= 0:
                source_index = source.index(row, 0)
                image = source_index.data(Qt.ItemDataRole.UserRole)
                if image is not None and image.path == retained_media.path:
                    self.current_media = self._last_displayed_media = image
                    self.proxy_image_index = QPersistentModelIndex(
                        self.proxy_image_list_model.mapFromSource(source_index))
        host = self.parentWidget()
        refresh = getattr(host, 'refresh_review_slots_overlay', None)
        if callable(refresh):
            refresh()

    def _retained_wall_video_media(self):
        """Keep metadata owned by a playing wall clip across browser resets."""
        if not getattr(self, '_selection_masonry_wall_viewer', False):
            return None
        player = getattr(self, 'video_player', None)
        image = self.current_media or self._last_displayed_media
        owner = self._loaded_media_model_owner
        if not self._is_video_loaded or player is None or image is None or owner is None:
            return None
        proxy, source, directory, path = owner
        try:
            if (proxy is self.proxy_image_list_model
                    and source is proxy.sourceModel()
                    and directory == source._directory_path
                    and path == image.path == player.video_path):
                return image
        except RuntimeError:
            pass
        return None

    def _normalize_proxy_index(self, index_like) -> QModelIndex:
        """Build a fresh, bounds-checked proxy index from QModelIndex/Persistent index."""
        try:
            if index_like is None:
                return QModelIndex()
            if isinstance(index_like, QPersistentModelIndex):
                if not index_like.isValid():
                    return QModelIndex()
                model = index_like.model()
                row = index_like.row()
                col = index_like.column()
            else:
                if not hasattr(index_like, 'isValid') or not index_like.isValid():
                    return QModelIndex()
                model = index_like.model()
                row = index_like.row()
                col = index_like.column()

            if model is None or model is not self.proxy_image_list_model:
                return QModelIndex()
            if row < 0 or row >= model.rowCount() or col < 0:
                return QModelIndex()
            return model.index(row, col)
        except Exception:
            return QModelIndex()

    def _normalize_any_proxy_index(self, index_like) -> QModelIndex:
        """Build a fresh proxy index without requiring this viewer's own model."""
        try:
            if index_like is None:
                return QModelIndex()
            if not hasattr(index_like, 'isValid') or not index_like.isValid():
                return QModelIndex()
            model = index_like.model()
            row = index_like.row()
            col = index_like.column()
            if model is None or not hasattr(model, "rowCount") or not hasattr(model, "index"):
                return QModelIndex()
            if row < 0 or row >= model.rowCount() or col < 0:
                return QModelIndex()
            return model.index(row, col)
        except Exception:
            return QModelIndex()

    def _safe_get_image(self, proxy_index: QModelIndex):
        """Resolve current Image via source model mapping with reset/bounds guards."""
        if self._viewer_model_resetting or not proxy_index.isValid():
            return None
        try:
            source_model = self.proxy_image_list_model.sourceModel()
            source_index = self.proxy_image_list_model.mapToSource(proxy_index)
            if not source_model or not source_index.isValid():
                return None
            row = source_index.row()
            if row < 0 or row >= source_model.rowCount():
                return None
            return source_model.data(source_index, Qt.ItemDataRole.UserRole)
        except Exception:
            return None

    def get_live_image_context(self):
        """Return a fresh ``(proxy_index, source_model, image)`` tuple.

        A persistent index can temporarily lose its model while the filtered
        image list is resetting. The old scene may still be visible during
        that short window, so editing actions must resolve a fresh selection
        index before touching metadata or the source model.
        """
        if (getattr(self, '_viewer_model_resetting', False)
                or getattr(self, '_image_decode_owner', None) is not None):
            return QModelIndex(), None, None

        proxy_index = self._normalize_proxy_index(
            getattr(self, 'proxy_image_index', QModelIndex())
        )
        if not proxy_index.isValid():
            host = self.window()
            selection_model = getattr(
                host,
                'image_list_selection_model',
                None,
            )
            if selection_model is not None:
                try:
                    proxy_index = self._normalize_proxy_index(
                        selection_model.currentIndex()
                    )
                except (RuntimeError, AttributeError):
                    proxy_index = QModelIndex()
        if not proxy_index.isValid():
            return QModelIndex(), None, None

        try:
            proxy_model = proxy_index.model()
            source_model = (
                proxy_model.sourceModel()
                if proxy_model is not None else None
            )
            image = proxy_index.data(Qt.ItemDataRole.UserRole)
        except (RuntimeError, AttributeError):
            return QModelIndex(), None, None
        if source_model is None or image is None:
            return QModelIndex(), None, None

        self.proxy_image_index = QPersistentModelIndex(proxy_index)
        return proxy_index, source_model, image

    def _is_live_scene_item(self, item) -> bool:
        try:
            return item.scene() is self.scene
        except RuntimeError:
            return False

    def closeEvent(self, event):
        """Stop all timers before the widget is destroyed to prevent use-after-free crashes."""
        if self._extension_repair_cancelled is not None:
            self._extension_repair_cancelled.set()
        self._extension_repair_task.close()
        self._image_decode_task.close()
        self._compare_prepare_task.close()
        try:
            self._controls_hide_timer.stop()
        except Exception:
            pass
        try:
            self._compare_reveal_timer.stop()
        except Exception:
            pass
        try:
            self._compare_cursor_sync_timer.stop()
        except Exception:
            pass
        try:
            self._set_compare_viewport_update_mode(False)
        except Exception:
            pass
        try:
            if hasattr(self, 'video_player') and self.video_player:
                self.video_player.cleanup(force_gc=False)
        except Exception:
            pass
        super().closeEvent(event)

    def _position_video_controls(self, force_bottom=False):
        """Position video controls overlay at saved position."""
        if not self.video_controls:
            return
        try:
            # Guard against destroyed C++ object when window is closing
            _ = self.video_controls.isVisible()
        except RuntimeError:
            return

        controls_height = self.video_controls.sizeHint().height()
        target_geometry = None

        # Check if we have saved percentage positions and width
        saved_x_percent = settings.value('video_controls_x_percent', type=float)
        saved_y_percent = settings.value('video_controls_y_percent', type=float)
        saved_width_percent = settings.value('video_controls_width_percent', type=float)

        if force_bottom or saved_x_percent is None or saved_y_percent is None:
            # Position at bottom center with default width
            controls_width = self.video_controls.sizeHint().width()
            x_pos = (self.width() - controls_width) // 2
            y_pos = self.height() - controls_height
            target_geometry = (x_pos, y_pos, controls_width, controls_height)
        else:
            # Use saved percentages to calculate position and width
            if self.width() > 0 and self.height() > 0:
                # Calculate width
                if saved_width_percent is not None:
                    controls_width = int(saved_width_percent * self.width())
                    min_w = self.video_controls.minimum_runtime_width()
                    controls_width = max(min_w, min(controls_width, self.width()))
                else:
                    controls_width = self.video_controls.sizeHint().width()

                x_pos = int(saved_x_percent * self.width())
                y_pos = int(saved_y_percent * self.height())
                # Clamp to valid range
                x_pos = max(0, min(x_pos, self.width() - controls_width))
                y_pos = max(0, min(y_pos, self.height() - controls_height))
                target_geometry = (x_pos, y_pos, controls_width, controls_height)

        if target_geometry is not None:
            current = self.video_controls.geometry()
            changed = (
                current.x() != target_geometry[0]
                or current.y() != target_geometry[1]
                or current.width() != target_geometry[2]
                or current.height() != target_geometry[3]
            )
            if changed:
                self.video_controls.setGeometry(*target_geometry)
                self._pending_controls_stabilize = True

        # Raise to ensure it's on top
        self.video_controls.raise_()

    def _position_video_seek_overlays(self):
        if (
            self._video_seek_back_overlay is None
            or self._video_seek_forward_overlay is None
            or self._video_scrub_overlay is None
            or self._video_playback_feedback_overlay is None
        ):
            return
        viewport = self.view.viewport()
        overlay_w = max(72, min(116, int(viewport.width() * 0.16)))
        overlay_h = 62
        margin_x = max(12, int(viewport.width() * 0.025))
        margin_bottom = max(12, int(viewport.height() * 0.04))
        y = max(0, viewport.height() - overlay_h - margin_bottom)
        self._video_seek_back_overlay.setGeometry(margin_x, y, overlay_w, overlay_h)
        self._video_seek_forward_overlay.setGeometry(
            max(0, viewport.width() - margin_x - overlay_w),
            y,
            overlay_w,
            overlay_h,
        )
        self._video_seek_back_overlay.raise_()
        self._video_seek_forward_overlay.raise_()
        scrub_w = max(140, min(300, int(viewport.width() * 0.34)))
        scrub_h = 40
        scrub_x = max(0, (viewport.width() - scrub_w) // 2)
        scrub_y = max(0, viewport.height() - scrub_h - max(14, int(viewport.height() * 0.03)))
        self._video_scrub_overlay.setGeometry(scrub_x, scrub_y, scrub_w, scrub_h)
        self._video_scrub_overlay.raise_()
        feedback_size = max(48, min(68, int(min(viewport.width(), viewport.height()) * 0.12)))
        feedback_x = max(0, scrub_x + ((scrub_w - feedback_size) // 2))
        feedback_y = max(0, scrub_y - feedback_size - 8)
        self._video_playback_feedback_overlay.setGeometry(
            feedback_x,
            feedback_y,
            feedback_size,
            feedback_size,
        )
        if self._video_playback_feedback_overlay.isVisible():
            self._video_playback_feedback_overlay.raise_()

    def _set_video_seek_overlay_active(self, direction: str | None):
        if self._video_seek_back_overlay is None or self._video_seek_forward_overlay is None:
            return
        mapping = {
            "backward": self._video_seek_back_overlay,
            "forward": self._video_seek_forward_overlay,
        }
        for name, overlay in mapping.items():
            overlay.set_active(name == direction)

    def _hide_video_seek_overlays(self):
        if (
            self._video_seek_back_overlay is None
            or self._video_seek_forward_overlay is None
            or self._video_scrub_overlay is None
        ):
            return
        self._video_seek_back_overlay.hide()
        self._video_seek_forward_overlay.hide()
        self._video_scrub_overlay.hide()
        self._set_video_seek_overlay_active(None)
        self._video_seek_back_overlay.clear_feedback()
        self._video_seek_forward_overlay.clear_feedback()
        self._video_scrub_overlay.set_state(active=False, progress=None, speed_hold=False, scrub_seconds=None, speed_value=None)

    def _normalize_viewport_point(self, point: QPoint | None) -> QPoint | None:
        if point is None:
            return None
        viewport = self.view.viewport()
        try:
            direct = QPoint(int(point.x()), int(point.y()))
        except Exception:
            return None
        viewport_rect = viewport.rect()
        if viewport_rect.contains(direct):
            return direct
        try:
            mapped = self.mapTo(viewport, direct)
        except Exception:
            mapped = None
        if mapped is not None and viewport_rect.contains(mapped):
            return mapped
        return mapped

    def _video_scrub_zone_rect(self) -> QRect:
        if self._video_scrub_overlay is None:
            return QRect()
        return QRect(self._video_scrub_overlay.geometry())

    def _video_temp_speed_progress_from_speed(self, speed: float) -> float:
        speed = max(0.25, min(6.0, float(speed)))
        if speed <= 2.0:
            return max(0.0, min(0.5, 0.5 * ((speed - 0.25) / 1.75)))
        return max(0.5, min(1.0, 0.5 + (0.5 * ((speed - 2.0) / 4.0))))

    def _should_show_contextual_video_seek_ui(self) -> bool:
        if bool(getattr(self, "_contextual_video_seek_ui_suppressed", False)):
            return False
        try:
            controls_visible = bool(self._controls_visible and self.video_controls.isVisible())
        except Exception:
            controls_visible = bool(self._controls_visible)
        return not controls_visible

    def _video_scrub_progress_from_point(self, viewer_pos: QPoint | None):
        viewport_pos = self._normalize_viewport_point(viewer_pos)
        if viewport_pos is None:
            return None
        rect = self._video_scrub_zone_rect()
        if rect.width() <= 1:
            return None
        return max(0.0, min(1.0, float(viewport_pos.x() - rect.left()) / float(rect.width())))

    def _video_current_progress(self) -> float | None:
        if not self._is_video_loaded:
            return None
        total_frames = int(self.video_player.get_total_frames() or 0)
        if total_frames <= 1:
            return None
        current_frame = int(self.video_player.get_current_frame_number() or 0)
        return max(0.0, min(1.0, float(current_frame) / float(total_frames - 1)))

    def _video_seconds_from_progress(self, progress: float | None) -> float | None:
        if progress is None or not self._is_video_loaded:
            return None
        fps = float(self.video_player.get_fps() or 0.0)
        total_frames = int(self.video_player.get_total_frames() or 0)
        if fps <= 0.0 or total_frames <= 0:
            return None
        return max(0.0, min(float(total_frames - 1) / fps, float(progress) * float(total_frames - 1) / fps))

    def _video_seek_zone_at(self, viewer_pos: QPoint | None, *, ignore_visibility: bool = False) -> str | None:
        if (
            not self._is_video_loaded
            or viewer_pos is None
            or (not ignore_visibility and not self._should_show_contextual_video_seek_ui())
        ):
            return None
        point = self._normalize_viewport_point(viewer_pos)
        if point is None:
            return None
        back_rect = self._video_seek_back_overlay.geometry().adjusted(-10, -8, 10, 8)
        forward_rect = self._video_seek_forward_overlay.geometry().adjusted(-10, -8, 10, 8)
        if back_rect.contains(point):
            return "backward"
        if forward_rect.contains(point):
            return "forward"
        return None

    def _show_video_scrub_feedback(self, progress: float | None, *, scrub_seconds: float | None = None, duration_ms: int = 320):
        if not self._is_video_loaded or progress is None:
            return
        self._video_scrub_overlay.set_state(
            active=True,
            progress=progress,
            speed_hold=self._video_temp_speed_hold_active,
            scrub_seconds=scrub_seconds,
        )
        self._video_scrub_overlay.show()
        self._video_scrub_overlay.raise_()
        self._video_scrub_feedback_token += 1
        token = int(self._video_scrub_feedback_token)

        def _clear_scrub_feedback():
            if token != int(self._video_scrub_feedback_token):
                return
            if self._video_zone_press_kind == "scrub" or self._video_scrub_active:
                return
            try:
                cursor_viewer_pos = self.view.viewport().mapFromGlobal(QCursor.pos())
            except Exception:
                cursor_viewer_pos = None
            self._update_video_seek_overlays(cursor_viewer_pos)

        QTimer.singleShot(max(80, int(duration_ms)), _clear_scrub_feedback)

    def _video_surface_zone_at(self, viewer_pos: QPoint | None, *, ignore_visibility: bool = False) -> str | None:
        if not self._is_video_loaded:
            return None
        if not ignore_visibility and not self._should_show_contextual_video_seek_ui():
            return None
        seek_zone = self._video_seek_zone_at(viewer_pos, ignore_visibility=ignore_visibility)
        if seek_zone:
            return seek_zone
        point = self._normalize_viewport_point(viewer_pos)
        if point is None:
            return None
        if self._video_scrub_zone_rect().contains(point):
            return "scrub"
        return None

    def _update_video_seek_overlays(self, viewer_pos: QPoint | None = None):
        if not self._is_video_loaded or self._compare_mode_active:
            self._hide_video_seek_overlays()
            return
        if not self._should_show_contextual_video_seek_ui():
            self._hide_video_seek_overlays()
            return
        self._position_video_seek_overlays()
        viewport = self.view.viewport()
        viewport_rect = viewport.rect()
        viewport_pos = self._normalize_viewport_point(viewer_pos)
        if viewport_pos is None:
            try:
                viewport_pos = viewport.mapFromGlobal(QCursor.pos())
            except Exception:
                viewport_pos = None
        if viewport_pos is None or not viewport_rect.contains(viewport_pos):
            self._hide_video_seek_overlays()
            return

        active_direction = self._video_seek_zone_at(viewport_pos)
        if active_direction == "backward":
            self._set_video_seek_overlay_active("backward")
            self._video_seek_back_overlay.show()
            self._video_seek_forward_overlay.hide()
            self._video_seek_forward_overlay.clear_feedback()
            self._video_scrub_overlay.hide()
        elif active_direction == "forward":
            self._set_video_seek_overlay_active("forward")
            self._video_seek_forward_overlay.show()
            self._video_seek_back_overlay.hide()
            self._video_seek_back_overlay.clear_feedback()
            self._video_scrub_overlay.hide()
        elif self._video_scrub_active or self._video_surface_zone_at(viewport_pos) == "scrub":
            if self._video_temp_speed_hold_active:
                progress = self._video_temp_speed_progress_from_speed(self._video_temp_speed_hold_current_speed)
            else:
                progress = (
                    self._video_scrub_progress_from_point(viewport_pos)
                    if (self._video_scrub_active or self._video_surface_zone_at(viewport_pos) == "scrub")
                    else None
                )
            if progress is None:
                progress = self._video_current_progress()
            self._video_seek_back_overlay.hide()
            self._video_seek_forward_overlay.hide()
            self._video_scrub_overlay.set_state(
                active=True,
                progress=progress,
                speed_hold=self._video_temp_speed_hold_active,
                scrub_seconds=self._video_seconds_from_progress(progress) if self._video_scrub_active else None,
                speed_value=self._video_temp_speed_hold_current_speed if self._video_temp_speed_hold_active else None,
            )
            self._video_scrub_overlay.show()
        else:
            self._hide_video_seek_overlays()

    def _set_video_controls_skip_feedback(self, direction: str, seconds: int):
        setter = getattr(self.video_controls, "set_skip_button_feedback", None)
        if callable(setter):
            try:
                setter(direction, seconds)
            except Exception:
                pass

    def _clear_video_controls_skip_feedback(self, direction: str | None = None):
        clearer = getattr(self.video_controls, "clear_skip_button_feedback", None)
        if callable(clearer):
            try:
                clearer(direction)
            except Exception:
                pass

    def _skip_video_seconds(self, seconds: float, *, show_scrub_feedback: bool = False):
        if not self._is_video_loaded:
            return False
        fps = float(self.video_player.get_fps() or 0.0)
        total_frames = int(self.video_player.get_total_frames() or 0)
        current_frame = int(self.video_player.get_current_frame_number() or 0)
        if fps <= 0.0 or total_frames <= 0:
            return False
        frame_offset = max(1, int(round(abs(float(seconds)) * fps)))
        if float(seconds) < 0.0:
            new_frame = max(0, current_frame - frame_offset)
            active_direction = "backward"
        else:
            new_frame = min(max(0, total_frames - 1), current_frame + frame_offset)
            active_direction = "forward"
        if new_frame == current_frame:
            return False
        self.video_player.seek_to_frame(new_frame)
        self._set_video_seek_overlay_active(active_direction)
        target_progress = None
        target_seconds = None
        if total_frames > 1 and fps > 0.0:
            target_progress = max(0.0, min(1.0, float(new_frame) / float(total_frames - 1)))
            target_seconds = max(0.0, float(new_frame) / fps)

        seconds_feedback = int(round(abs(float(seconds))))
        use_controls_feedback = not self._should_show_contextual_video_seek_ui()
        if use_controls_feedback:
            self._set_video_controls_skip_feedback(active_direction, seconds_feedback)
            self._hide_video_seek_overlays()
        else:
            active_overlay = (
                self._video_seek_back_overlay
                if active_direction == "backward"
                else self._video_seek_forward_overlay
            )
            inactive_overlay = (
                self._video_seek_forward_overlay
                if active_direction == "backward"
                else self._video_seek_back_overlay
            )
            active_overlay.set_feedback(seconds_feedback, pulse_strength=1.0)
            active_overlay.show()
            active_overlay.raise_()
            inactive_overlay.hide()
            inactive_overlay.clear_feedback()
            self._clear_video_controls_skip_feedback()
        if show_scrub_feedback:
            self._show_video_scrub_feedback(target_progress, scrub_seconds=target_seconds, duration_ms=360)

        self._video_seek_feedback_token += 1
        token = int(self._video_seek_feedback_token)

        def _clear_seek_feedback():
            if token != int(self._video_seek_feedback_token):
                return
            self._video_seek_back_overlay.clear_feedback()
            self._video_seek_forward_overlay.clear_feedback()
            self._clear_video_controls_skip_feedback()
            self._set_video_seek_overlay_active(None)
            try:
                cursor_viewer_pos = self.view.viewport().mapFromGlobal(QCursor.pos())
            except Exception:
                cursor_viewer_pos = None
            self._update_video_seek_overlays(cursor_viewer_pos)

        QTimer.singleShot(360, _clear_seek_feedback)
        return True

    def _next_video_seek_skip_seconds(self, direction: str) -> float:
        direction = "backward" if str(direction).lower().startswith("back") else "forward"
        now = time.time()
        accel_window_s = 0.9
        if (
            self._video_seek_last_direction == direction
            and (now - float(self._video_seek_last_trigger_at)) <= accel_window_s
        ):
            self._video_seek_burst_click_count = max(1, int(self._video_seek_burst_click_count) + 1)
        else:
            self._video_seek_burst_click_count = 1
        self._video_seek_last_direction = direction
        self._video_seek_last_trigger_at = now
        click_count = int(self._video_seek_burst_click_count)
        if click_count <= len(self._video_seek_skip_levels):
            seconds = float(self._video_seek_skip_levels[click_count - 1])
        else:
            seconds = float((click_count - (len(self._video_seek_skip_levels) - 1)) * 10)
        return -seconds if direction == "backward" else seconds

    def _commit_pending_video_seek(self):
        pending_seconds = float(getattr(self, "_video_seek_pending_seconds", 0.0) or 0.0)
        self._video_seek_pending_seconds = 0.0
        self._video_seek_burst_click_count = 0
        if abs(pending_seconds) <= 1e-6:
            return
        self._skip_video_seconds(pending_seconds)

    def _accumulate_video_seek_direction(self, direction: str) -> bool:
        direction = "backward" if str(direction).lower().startswith("back") else "forward"
        skip_seconds = self._next_video_seek_skip_seconds(direction)
        self._video_seek_pending_seconds = float(skip_seconds)
        seconds_feedback = int(round(abs(self._video_seek_pending_seconds)))
        if self._should_show_contextual_video_seek_ui():
            if direction == "backward":
                active_overlay = self._video_seek_back_overlay
                inactive_overlay = self._video_seek_forward_overlay
            else:
                active_overlay = self._video_seek_forward_overlay
                inactive_overlay = self._video_seek_back_overlay
            self._set_video_seek_overlay_active(direction)
            active_overlay.set_feedback(seconds_feedback, pulse_strength=1.0)
            active_overlay.show()
            active_overlay.raise_()
            inactive_overlay.hide()
            inactive_overlay.clear_feedback()
            self._clear_video_controls_skip_feedback()
        else:
            self._set_video_controls_skip_feedback(direction, seconds_feedback)
            self._hide_video_seek_overlays()
        self._video_seek_feedback_token += 1
        self._video_seek_commit_timer.stop()
        self._video_seek_commit_timer.start(self._video_seek_commit_delay_ms)
        return True

    def _on_video_seek_hold_timeout(self):
        if self._video_zone_press_kind not in {"backward", "forward"}:
            return
        self._accumulate_video_seek_direction(self._video_zone_press_kind)
        self._video_seek_hold_timer.start(self._video_seek_hold_repeat_interval_ms)

    def _activate_video_temp_speed_hold(self):
        if self._video_zone_press_kind != "scrub" or self._video_scrub_active or self._video_temp_speed_hold_active:
            return
        try:
            self._video_temp_speed_hold_original_speed = float(self.video_controls.get_speed_value())
        except Exception:
            self._video_temp_speed_hold_original_speed = 1.0
        self._video_temp_speed_hold_active = True
        self._video_temp_speed_hold_current_speed = 2.0
        try:
            self.video_controls.set_speed_value(self._video_temp_speed_hold_current_speed, emit_signal=True)
            visual_setter = getattr(self.video_controls, "set_temp_speed_visual_state", None)
            if callable(visual_setter):
                visual_setter(True, self._video_temp_speed_hold_current_speed)
        except Exception:
            self._video_temp_speed_hold_active = False
            return
        progress = self._video_temp_speed_progress_from_speed(self._video_temp_speed_hold_current_speed)
        self._video_scrub_overlay.set_state(
            active=True,
            progress=progress,
            speed_hold=True,
            scrub_seconds=None,
            speed_value=self._video_temp_speed_hold_current_speed,
        )
        self._video_scrub_overlay.show()
        self._video_scrub_overlay.raise_()

    def _update_video_temp_speed_hold_speed(self, viewport_pos: QPoint | None) -> bool:
        if not self._video_temp_speed_hold_active or viewport_pos is None:
            return False
        scrub_rect = self._video_scrub_zone_rect()
        range_px = max(56.0, float(scrub_rect.width()) * 0.5)
        delta_x = float(viewport_pos.x() - self._video_zone_press_start_viewport_pos.x())
        if delta_x <= 0.0:
            target_speed = 2.0 + ((delta_x / range_px) * 1.75)
        else:
            target_speed = 2.0 + ((delta_x / range_px) * 4.0)
        target_speed = max(0.25, min(6.0, float(target_speed)))
        self._video_temp_speed_hold_current_speed = target_speed
        try:
            self.video_controls.set_speed_value(target_speed, emit_signal=True)
            visual_setter = getattr(self.video_controls, "set_temp_speed_visual_state", None)
            if callable(visual_setter):
                visual_setter(True, target_speed)
        except Exception:
            return False
        self._video_scrub_overlay.set_state(
            active=True,
            progress=self._video_temp_speed_progress_from_speed(target_speed),
            speed_hold=True,
            scrub_seconds=None,
            speed_value=target_speed,
        )
        self._video_scrub_overlay.show()
        self._video_scrub_overlay.raise_()
        return True

    def _restore_video_temp_speed_hold(self):
        if not self._video_temp_speed_hold_active:
            return
        self._video_temp_speed_hold_active = False
        try:
            self.video_controls.set_speed_value(self._video_temp_speed_hold_original_speed, emit_signal=True)
            visual_setter = getattr(self.video_controls, "set_temp_speed_visual_state", None)
            if callable(visual_setter):
                visual_setter(False, self._video_temp_speed_hold_original_speed)
        except Exception:
            pass
        self._video_temp_speed_hold_current_speed = 2.0

    def _seek_video_to_scrub_progress(self, progress: float) -> bool:
        if not self._is_video_loaded:
            return False
        total_frames = int(self.video_player.get_total_frames() or 0)
        if total_frames <= 0:
            return False
        progress = max(0.0, min(1.0, float(progress)))
        target_frame = int(round(progress * max(0, total_frames - 1)))
        self.video_player.seek_to_frame(target_frame)
        self._video_scrub_overlay.set_state(
            active=True,
            progress=progress,
            speed_hold=False,
            scrub_seconds=self._video_seconds_from_progress(progress),
        )
        self._video_scrub_overlay.show()
        self._video_scrub_overlay.raise_()
        return True

    def _show_video_playback_feedback(self, kind: str, duration_ms: int = 1000):
        overlay = getattr(self, "_video_playback_feedback_overlay", None)
        if overlay is None:
            return
        self._position_video_seek_overlays()
        overlay.show_feedback(kind)
        self._video_playback_feedback_timer.stop()
        self._video_playback_feedback_timer.start(max(200, int(duration_ms)))

    def _resolve_video_playback_toggle_host(self):
        """Find the owning window that exposes the shared play/pause toggle."""
        candidates = []
        try:
            candidates.append(self.window())
        except Exception:
            pass
        parent = self.parentWidget()
        while parent is not None:
            candidates.append(parent)
            try:
                parent = parent.parentWidget()
            except Exception:
                break
        for candidate in candidates:
            toggle_handler = getattr(candidate, "toggle_viewer_play_pause", None)
            if callable(toggle_handler):
                return candidate
        return None

    def _toggle_video_play_pause_from_scrub_zone(self) -> bool:
        """Toggle playback from the contextual scrub zone without surfacing controls."""
        if not self._is_video_loaded:
            return False
        host = self._resolve_video_playback_toggle_host()
        toggle_handler = getattr(host, "toggle_viewer_play_pause", None) if host is not None else None
        if not callable(toggle_handler):
            return False
        try:
            if not toggle_handler(self):
                return False
        except Exception:
            return False
        is_playing = bool(getattr(self.video_player, "is_playing", False))
        self._show_video_playback_feedback("play" if is_playing else "pause", duration_ms=1000)
        return True

    def _handle_video_seek_zone_double_click(self, view_anchor_pos=None, *, ignore_visibility: bool = False) -> bool:
        zone = self._video_surface_zone_at(view_anchor_pos, ignore_visibility=ignore_visibility)
        if zone == "scrub":
            self._toggle_video_play_pause_from_scrub_zone()
            return True
        if zone in {"backward", "forward"}:
            return self.handle_video_seek_zone_click_accumulate(
                view_anchor_pos,
                ignore_visibility=ignore_visibility,
            )
        return False

    def handle_video_seek_zone_click_accumulate(self, view_anchor_pos=None, *, ignore_visibility: bool = False) -> bool:
        """Start or extend the seek burst with a single click in the seek zone."""
        direction = self._video_seek_zone_at(view_anchor_pos, ignore_visibility=ignore_visibility)
        if not direction:
            return False
        return self._accumulate_video_seek_direction(direction)

    def handle_video_surface_zone_press(self, view_anchor_pos=None, *, ignore_visibility: bool = False) -> bool:
        zone = self._video_surface_zone_at(view_anchor_pos, ignore_visibility=ignore_visibility)
        if zone is None:
            return False
        self._video_zone_press_kind = zone
        viewport_pos = self._normalize_viewport_point(view_anchor_pos)
        self._video_zone_press_start_viewport_pos = viewport_pos or QPoint()
        self._video_zone_last_viewport_pos = viewport_pos or QPoint()
        if zone in {"backward", "forward"}:
            handled = self.handle_video_seek_zone_click_accumulate(view_anchor_pos)
            self._video_seek_hold_timer.stop()
            self._video_seek_hold_timer.start(self._video_seek_hold_initial_delay_ms)
            return handled
        self._video_scrub_active = False
        self._video_temp_speed_hold_timer.stop()
        self._video_temp_speed_hold_timer.start(self._video_temp_speed_hold_trigger_ms)
        self._video_scrub_overlay.set_state(
            active=True,
            progress=self._video_scrub_progress_from_point(view_anchor_pos),
            speed_hold=False,
            scrub_seconds=None,
            speed_value=None,
        )
        self._video_scrub_overlay.show()
        self._video_scrub_overlay.raise_()
        return True

    def handle_video_surface_zone_move(self, view_anchor_pos=None, *, ignore_visibility: bool = False) -> bool:
        if self._video_zone_press_kind is None:
            return False
        viewport_pos = self._normalize_viewport_point(view_anchor_pos)
        if viewport_pos is not None:
            self._video_zone_last_viewport_pos = viewport_pos
        if self._video_zone_press_kind in {"backward", "forward"}:
            current_zone = self._video_seek_zone_at(view_anchor_pos, ignore_visibility=ignore_visibility)
            if current_zone != self._video_zone_press_kind:
                self._video_seek_hold_timer.stop()
            elif not self._video_seek_hold_timer.isActive():
                self._video_seek_hold_timer.start(self._video_seek_hold_repeat_interval_ms)
            return True
        if viewport_pos is None:
            return True
        if self._video_temp_speed_hold_active:
            return self._update_video_temp_speed_hold_speed(viewport_pos)
        if not self._video_scrub_active:
            moved = abs(int(viewport_pos.x()) - int(self._video_zone_press_start_viewport_pos.x())) >= 8
            if moved:
                self._video_temp_speed_hold_timer.stop()
                self._restore_video_temp_speed_hold()
                self._video_scrub_active = True
        if self._video_scrub_active:
            progress = self._video_scrub_progress_from_point(viewport_pos)
            if progress is not None:
                self._seek_video_to_scrub_progress(progress)
        else:
            self._video_scrub_overlay.set_state(
                active=True,
                progress=self._video_scrub_progress_from_point(viewport_pos),
                speed_hold=self._video_temp_speed_hold_active,
                scrub_seconds=None,
                speed_value=self._video_temp_speed_hold_current_speed if self._video_temp_speed_hold_active else None,
            )
            self._video_scrub_overlay.show()
        return True

    def handle_video_surface_zone_release(self, view_anchor_pos=None, *, ignore_visibility: bool = False) -> bool:
        if self._video_zone_press_kind is None:
            return False
        zone_kind = self._video_zone_press_kind
        viewport_pos = self._normalize_viewport_point(view_anchor_pos)
        should_seek_on_release = (
            zone_kind == "scrub"
            and (not self._video_scrub_active)
            and (not self._video_temp_speed_hold_active)
        )
        self._video_seek_hold_timer.stop()
        self._video_temp_speed_hold_timer.stop()
        if should_seek_on_release and viewport_pos is not None:
            progress = self._video_scrub_progress_from_point(viewport_pos)
            if progress is not None:
                self._seek_video_to_scrub_progress(progress)
        self._restore_video_temp_speed_hold()
        self._video_zone_press_kind = None
        self._video_scrub_active = False
        self._video_zone_last_viewport_pos = QPoint()
        try:
            cursor_viewer_pos = self.view.viewport().mapFromGlobal(QCursor.pos())
        except Exception:
            cursor_viewer_pos = view_anchor_pos
        self._update_video_seek_overlays(cursor_viewer_pos)
        return True

    def set_contextual_video_seek_ui_suppressed(self, suppressed: bool):
        self._contextual_video_seek_ui_suppressed = bool(suppressed)
        if self._contextual_video_seek_ui_suppressed:
            self._hide_video_seek_overlays()

    def handle_video_controls_skip_button_step(self, direction: str) -> bool:
        if not self._is_video_loaded:
            return False
        normalized = "backward" if str(direction).lower().startswith("back") else "forward"
        return self._accumulate_video_seek_direction(normalized)

    def handle_video_controls_skip_button_release(self, direction: str) -> bool:
        normalized = "backward" if str(direction).lower().startswith("back") else "forward"
        if self._video_zone_press_kind != normalized:
            return False
        self._video_seek_hold_timer.stop()
        self._video_zone_press_kind = None
        return True

    def handle_video_controls_skip_button_direct(self, direction: str) -> bool:
        if not self._is_video_loaded:
            return False
        direction = "backward" if str(direction).lower().startswith("back") else "forward"
        if self._video_seek_commit_timer.isActive() or self._video_seek_hold_timer.isActive():
            return True
        return self._skip_video_seconds(-1.0 if direction == "backward" else 1.0)

    def resizeEvent(self, event):
        """Reposition controls when viewer is resized."""
        super().resizeEvent(event)
        # Store visibility state
        was_visible = bool(self.video_controls is not None and self.video_controls.isVisible())
        self._position_video_controls()
        self._position_video_seek_overlays()
        self._position_main_controls_overlay()
        self._position_reaction_controls_overlay()
        self._position_reaction_feedback_overlay()
        quick_sort_hud = getattr(self, "_quick_sort_hud", None)
        if quick_sort_hud is not None:
            quick_sort_hud.reposition()
        quick_tag_hud = getattr(self, "_quick_tag_hud", None)
        if quick_tag_hud is not None:
            quick_tag_hud.reposition()
        # Restore visibility after resize (force controls to update)
        if was_visible and self.video_controls is not None:
            self.video_controls.setVisible(True)
            self.video_controls.raise_()
        self.raise_viewport_overlays()
        overlay = getattr(self, "_reaction_feedback_overlay", None)
        if overlay is not None and overlay.isVisible():
            overlay.raise_()
        try:
            self.video_player.sync_external_surface_geometry()
        except Exception:
            pass
        if self._compare_mode_active:
            self._update_compare_overlay_geometry()

    def mouseMoveEvent(self, event):
        """Show controls when hovering over their position."""
        if self._compare_mode_active:
            self.set_compare_split_from_viewer_pos(event.pos())
        if self._is_video_loaded:
            self._process_controls_hover(event.pos())
            self._update_video_seek_overlays(self.view.viewport().mapFrom(self, event.pos()))
        self._process_top_controls_overlay_hover(event.pos())
        super().mouseMoveEvent(event)

    def set_main_controls_overlay(self, overlay):
        """Register the main-viewer controls overlay widget."""
        self._main_controls_overlay = overlay
        if overlay is None:
            return
        overlay.hide()
        self._position_main_controls_overlay()

    def set_reaction_controls_overlay(self, overlay):
        """Register the main-viewer reaction controls overlay widget."""
        self._reaction_controls_overlay = overlay
        if overlay is None:
            return
        overlay.hide()
        self._position_reaction_controls_overlay()

    def _position_reaction_feedback_overlay(self):
        overlay = getattr(self, "_reaction_feedback_overlay", None)
        if overlay is None:
            return False
        return overlay.reposition()

    def show_reaction_feedback(self, kind: str, *, enabled: bool | None = None, stars: float | None = None):
        overlay = getattr(self, "_reaction_feedback_overlay", None)
        if overlay is None:
            return
        overlay.show_feedback(kind, enabled=enabled, stars=stars)

    def set_main_controls_overlay_attached(self, attached: bool):
        """Enable or disable the hover overlay host."""
        self._main_controls_overlay_attached = bool(attached)
        overlay = self._main_controls_overlay
        if overlay is not None:
            if not self._main_controls_overlay_attached:
                overlay.hide()
            else:
                self._position_main_controls_overlay()
        self._update_top_controls_overlay_polling()

    def set_reaction_controls_overlay_attached(self, attached: bool):
        """Enable or disable the hover reaction controls host."""
        self._reaction_controls_overlay_attached = bool(attached)
        overlay = self._reaction_controls_overlay
        if overlay is not None:
            if not self._reaction_controls_overlay_attached:
                overlay.hide()
            else:
                self._position_reaction_controls_overlay()
        self._update_top_controls_overlay_polling()

    def _update_top_controls_overlay_polling(self):
        has_attached_overlay = (
            (self._main_controls_overlay_attached and self._main_controls_overlay is not None)
            or (self._reaction_controls_overlay_attached and self._reaction_controls_overlay is not None)
        )
        if not has_attached_overlay:
            self._top_controls_active_overlay = None
            self._main_controls_overlay_poll_timer.stop()
            return
        self._main_controls_overlay_poll_timer.start()

    def _top_controls_overlap_mode(self) -> bool:
        """Return True when attached top overlays would collide if both were shown."""
        if not (
            self._main_controls_overlay_attached
            and self._reaction_controls_overlay_attached
            and self._main_controls_overlay is not None
            and self._reaction_controls_overlay is not None
        ):
            return False
        main_rect = self._overlay_target_rect(self._main_controls_overlay, alignment='center')
        reaction_rect = self._overlay_target_rect(self._reaction_controls_overlay, alignment='right')
        if not main_rect.isValid() or not reaction_rect.isValid():
            return False
        return main_rect.adjusted(0, 0, 12, 0).intersects(reaction_rect)

    def _overlay_target_rect(self, overlay, *, alignment: str):
        if overlay is None:
            return QRect()
        hint = overlay.sizeHint()
        target_w = min(max(hint.width(), 220), max(120, self.width() - 16))
        target_h = hint.height()
        if alignment == 'right':
            x_pos = max(8, self.width() - target_w - 8)
        else:
            x_pos = max(8, (self.width() - target_w) // 2)
        return QRect(x_pos, 8, target_w, target_h)

    def _position_top_overlay(self, overlay, *, alignment: str):
        target_rect = self._overlay_target_rect(overlay, alignment=alignment)
        if not target_rect.isValid():
            return False
        if overlay.geometry() == target_rect:
            return False
        overlay.setGeometry(target_rect)
        return True

    def _position_main_controls_overlay(self):
        return self._position_top_overlay(self._main_controls_overlay, alignment='center')

    def _position_reaction_controls_overlay(self):
        return self._position_top_overlay(self._reaction_controls_overlay, alignment='right')

    def _show_top_overlay(self, overlay, *, attached: bool, alignment: str):
        if overlay is None or not attached:
            return
        geometry_changed = self._position_top_overlay(overlay, alignment=alignment)
        if overlay.isVisible():
            if geometry_changed:
                overlay.raise_()
            return
        overlay.show()
        overlay.raise_()

    def _hide_top_overlay(self, overlay):
        if overlay is None or not overlay.isVisible():
            return
        overlay.hide()

    def _show_exclusive_top_overlay(self, active_name: str | None):
        """Show only the requested overlay and hide the other one."""
        self._top_controls_active_overlay = active_name
        if active_name == 'main':
            self._show_top_overlay(
                self._main_controls_overlay,
                attached=self._main_controls_overlay_attached,
                alignment='center',
            )
            self._hide_top_overlay(self._reaction_controls_overlay)
            return
        if active_name == 'reaction':
            self._show_top_overlay(
                self._reaction_controls_overlay,
                attached=self._reaction_controls_overlay_attached,
                alignment='right',
            )
            self._hide_top_overlay(self._main_controls_overlay)
            return
        self._hide_top_overlay(self._main_controls_overlay)
        self._hide_top_overlay(self._reaction_controls_overlay)

    def _select_top_overlay_for_hover(self, viewer_pos):
        """Pick which top overlay owns the current hover in overlap mode."""
        if viewer_pos is None:
            return None
        main_overlay = self._main_controls_overlay
        reaction_overlay = self._reaction_controls_overlay
        if main_overlay is None or reaction_overlay is None:
            return None
        main_rect = self._overlay_target_rect(main_overlay, alignment='center')
        reaction_rect = self._overlay_target_rect(reaction_overlay, alignment='right')
        active = self._top_controls_active_overlay
        if active == 'main' and main_overlay.isVisible() and main_overlay.geometry().contains(viewer_pos):
            return 'main'
        if active == 'reaction' and reaction_overlay.isVisible() and reaction_overlay.geometry().contains(viewer_pos):
            return 'reaction'
        if main_rect.contains(viewer_pos):
            return 'main'
        if reaction_rect.contains(viewer_pos):
            return 'reaction'
        split_x = int(round((main_rect.center().x() + reaction_rect.center().x()) * 0.5))
        hysteresis_px = 16
        if active == 'main' and viewer_pos.x() <= split_x + hysteresis_px:
            return 'main'
        if active == 'reaction' and viewer_pos.x() >= split_x - hysteresis_px:
            return 'reaction'
        return 'reaction' if viewer_pos.x() >= split_x else 'main'

    def _process_top_controls_overlay_hover(self, viewer_pos):
        if viewer_pos is None:
            return
        overlays = []
        if self._main_controls_overlay_attached and self._main_controls_overlay is not None:
            overlays.append((self._main_controls_overlay, 'center'))
        if self._reaction_controls_overlay_attached and self._reaction_controls_overlay is not None:
            overlays.append((self._reaction_controls_overlay, 'right'))
        if not overlays:
            return
        hover_zone_h = self._main_controls_overlay_zone_height
        in_overlay = False
        for overlay, _alignment in overlays:
            hover_zone_h = max(hover_zone_h, overlay.geometry().bottom() + 12)
            if overlay.geometry().contains(viewer_pos):
                in_overlay = True
        in_top_zone = (
            0 <= viewer_pos.x() < self.width()
            and 0 <= viewer_pos.y() <= hover_zone_h
        )
        if self._top_controls_overlap_mode():
            if in_overlay or in_top_zone:
                self._show_exclusive_top_overlay(
                    self._select_top_overlay_for_hover(viewer_pos)
                )
                return
            self._top_controls_active_overlay = None
            self._show_exclusive_top_overlay(None)
            return
        if in_top_zone or in_overlay:
            self._top_controls_active_overlay = None
            self._show_top_overlay(
                self._main_controls_overlay,
                attached=self._main_controls_overlay_attached,
                alignment='center',
            )
            self._show_top_overlay(
                self._reaction_controls_overlay,
                attached=self._reaction_controls_overlay_attached,
                alignment='right',
            )
            return
        self._top_controls_active_overlay = None
        self._hide_top_overlay(self._main_controls_overlay)
        self._hide_top_overlay(self._reaction_controls_overlay)

    def _poll_top_controls_overlay_hover(self):
        """Use global cursor polling for reliable top-zone hover on HiDPI/native surfaces."""
        if (
            (
                not self._main_controls_overlay_attached
                or self._main_controls_overlay is None
            )
            and (
                not self._reaction_controls_overlay_attached
                or self._reaction_controls_overlay is None
            )
            or not self.isVisible()
        ):
            return
        try:
            viewer_pos = self.mapFromGlobal(QCursor.pos())
        except Exception:
            return
        if not self.rect().contains(viewer_pos):
            self._top_controls_active_overlay = None
            self._hide_top_overlay(self._main_controls_overlay)
            self._hide_top_overlay(self._reaction_controls_overlay)
            return
        self._process_top_controls_overlay_hover(viewer_pos)

    def _event_pos_to_viewport(self, watched, event):
        """Map an event local position from watched object to viewport coordinates."""
        if not hasattr(event, 'position'):
            return None
        try:
            local_pos = event.position().toPoint()
        except Exception:
            try:
                local_pos = event.pos()
            except Exception:
                return None
        viewport = self.view.viewport()
        try:
            if watched is viewport:
                return local_pos
            if watched is self:
                return viewport.mapFrom(self, local_pos)
            if watched is self.view:
                return viewport.mapFrom(self.view, local_pos)
            if watched is self.video_controls:
                return viewport.mapFrom(self.video_controls, local_pos)
            if isinstance(watched, QWidget):
                global_pos = watched.mapToGlobal(local_pos)
                return viewport.mapFromGlobal(global_pos)
        except Exception:
            return None
        return None

    def _event_pos_to_viewer(self, watched, event):
        """Map an event local position from watched object to viewer coordinates."""
        if not hasattr(event, 'position'):
            return None
        try:
            local_pos = event.position().toPoint()
        except Exception:
            try:
                local_pos = event.pos()
            except Exception:
                return None
        try:
            if watched is self:
                return local_pos
            if watched is self.view:
                return self.mapFrom(self.view, local_pos)
            if watched is self.view.viewport():
                return self.mapFrom(self.view.viewport(), local_pos)
            if watched is self.video_controls:
                return self.mapFrom(self.video_controls, local_pos)
            if isinstance(watched, QWidget):
                global_pos = watched.mapToGlobal(local_pos)
                return self.mapFromGlobal(global_pos)
        except Exception:
            return None
        return None

    def _resolve_main_window_host(self):
        """Resolve the main window host that owns active-viewer routing."""
        host = self.window()
        if host is not None and hasattr(host, 'set_active_viewer'):
            return host
        parent = host.parentWidget() if (host is not None and hasattr(host, 'parentWidget')) else None
        while parent is not None:
            if hasattr(parent, 'set_active_viewer'):
                return parent
            parent = parent.parentWidget() if hasattr(parent, 'parentWidget') else None
        return None

    def _process_controls_hover(self, viewer_pos):
        """Apply control ownership/show-hide behavior from one hover position."""
        if viewer_pos is None or not self._is_video_loaded or self._compare_controls_suppressed:
            return
        in_controls_zone = self._controls_detection_rect().contains(viewer_pos)

        if in_controls_zone:
            host = self._resolve_main_window_host()

            active_is_self = False
            try:
                if host is not None and hasattr(host, 'get_active_viewer'):
                    active_is_self = host.get_active_viewer() is self
            except Exception:
                active_is_self = False

            # Enforce ownership switch on zone enter OR when this viewer is not active.
            if (not self._controls_hover_inside) or (not active_is_self):
                # Direct switch guarantees immediate exclusive hide/show, even if
                # signal/event ordering differs across top-level floating windows.
                if host is not None:
                    main_viewer = getattr(host, 'image_viewer', None)
                    activate_target = getattr(host, '_activate_floating_action_target', None)
                    if self is not main_viewer and callable(activate_target):
                        activate_target(self)
                    elif hasattr(host, 'set_active_viewer'):
                        host.set_active_viewer(self)
                else:
                    self.activated.emit()
                self._controls_hover_inside = True
            if self.video_controls_auto_hide:
                self._show_controls_temporarily()
            elif not self._controls_visible:
                # Main viewer may be force-hidden by exclusive visibility mode.
                self._show_controls_permanent()
        else:
            self._controls_hover_inside = False

    def _controls_detection_rect(self) -> QRect:
        controls_rect = self.video_controls.geometry()
        return controls_rect.adjusted(-20, -20, 20, 20)

    def is_pointer_in_controls_zone(self, global_pos: QPoint | None = None) -> bool:
        if not self._is_video_loaded:
            return False
        try:
            if global_pos is None:
                global_pos = QCursor.pos()
            viewer_pos = self.mapFromGlobal(global_pos)
            return bool(self._controls_detection_rect().contains(viewer_pos))
        except Exception:
            return False

    def eventFilter(self, watched, event):
        self._refresh_video_surface_event_filters()
        event_type = event.type()
        if event_type == QEvent.Type.KeyPress and self._compare_mode_active:
            try:
                if event.key() == Qt.Key.Key_Escape:
                    self.exit_compare_mode(reset_split=False)
                    event.accept()
                    return True
            except Exception:
                pass
        if event_type == QEvent.Type.Wheel:
            # Forward wheel to zoom handler when it comes from a video surface
            # widget directly, OR from the viewport (video surfaces use
            # WA_TransparentForMouseEvents so events fall through to viewport).
            is_video_surface = any(watched is s for s in self._iter_video_surface_widgets())
            is_viewport = watched is self.view.viewport()
            if is_video_surface or (is_viewport and self._is_video_loaded):
                self.wheelEvent(event)
                return True
        if event_type == QEvent.Type.MouseMove:
            viewer_pos = self._event_pos_to_viewer(watched, event)
            viewport_pos = self._event_pos_to_viewport(watched, event)
            if viewer_pos is not None and self._compare_mode_active:
                self.set_compare_split_from_viewer_pos(viewer_pos)
            if viewer_pos is not None and self._is_video_loaded:
                self._process_controls_hover(viewer_pos)
                self._update_video_seek_overlays(viewport_pos)
        if event_type == QEvent.Type.MouseButtonPress:
            self.interaction_clicked.emit()
            self.activated.emit()
        if event_type in (
            QEvent.Type.FocusIn,
            QEvent.Type.WindowActivate,
        ):
            self.activated.emit()
        if event_type in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
            if self._compare_mode_active:
                self._sync_compare_split_to_global_cursor()
            self._controls_hover_inside = False
            if self._video_zone_press_kind is None:
                self._hide_video_seek_overlays()
        return super().eventFilter(watched, event)

    def leaveEvent(self, event):
        if self._compare_mode_active:
            self._sync_compare_split_to_global_cursor()
        if self._video_zone_press_kind is None:
            self._hide_video_seek_overlays()
        super().leaveEvent(event)

    def _show_controls_temporarily(self):
        """Show controls and start hide timer."""
        if not self._is_video_loaded:
            self._hide_video_seek_overlays()
            self._controls_visible = False
            return
        if self.video_controls is None:
            return
        if self.video_controls_never_show or self._compare_controls_suppressed:
            return
        try:
            _ = self.video_controls.isVisible()
        except RuntimeError:
            return  # widget already destroyed (window closing)
        if not self._controls_visible:
            self.video_controls.setVisible(True)
            self._controls_visible = True
            self._hide_video_seek_overlays()
            self._position_video_controls()
            if self._pending_controls_stabilize:
                self.video_controls._stabilize_after_geometry_change()
                self._pending_controls_stabilize = False

        # Reset hide timer (0.8 seconds)
        self._controls_hide_timer.stop()
        self._controls_hide_timer.start(800)

    def _hide_controls(self):
        """Hide controls after timeout, but only if mouse is not over them and not resizing."""
        if self.video_controls is None:
            return
        if self.video_controls_auto_hide and self._is_video_loaded:
            # Don't hide if actively resizing or dragging
            if hasattr(self.video_controls, '_resizing') and self.video_controls._resizing:
                return
            if hasattr(self.video_controls, '_dragging') and self.video_controls._dragging:
                return

            # Check if mouse is still over controls
            mouse_pos = self.mapFromGlobal(self.cursor().pos())
            controls_rect = self.video_controls.geometry()
            if not controls_rect.contains(mouse_pos):
                self.video_controls.setVisible(False)
                self._controls_visible = False

    def _show_controls_permanent(self):
        """Show controls permanently (not auto-hide)."""
        if not self._is_video_loaded:
            self._hide_video_seek_overlays()
            self._controls_visible = False
            return
        if self.video_controls is None:
            return
        if self.video_controls_never_show or self._compare_controls_suppressed:
            return
        self._controls_hide_timer.stop()
        self.video_controls.setVisible(True)
        self._controls_visible = True
        self._hide_video_seek_overlays()
        self._position_video_controls()
        if self._pending_controls_stabilize:
            self.video_controls._stabilize_after_geometry_change()
            self._pending_controls_stabilize = False

    def _hide_controls_immediately(self):
        self._controls_hide_timer.stop()
        if self.video_controls is None:
            self._controls_visible = False
            self._controls_hover_inside = False
            return
        self.video_controls.setVisible(False)
        self._controls_visible = False
        self._controls_hover_inside = False

    @Slot(str)
    def set_video_controls_visibility_mode(self, mode: str, *, show_auto_temporarily: bool = True):
        """Apply main-viewer video-controls visibility mode."""
        effective_mode = normalize_video_controls_visibility_mode(mode)
        if self.is_spawned_viewer and effective_mode == VIDEO_CONTROLS_VISIBILITY_ALWAYS:
            effective_mode = VIDEO_CONTROLS_VISIBILITY_AUTO
        self.video_controls_visibility_mode = effective_mode
        self.video_controls_auto_hide = effective_mode == VIDEO_CONTROLS_VISIBILITY_AUTO
        self.video_controls_never_show = effective_mode == VIDEO_CONTROLS_VISIBILITY_OFF

        if not self._is_video_loaded:
            return
        if self._compare_controls_suppressed:
            return
        if self.video_controls_never_show:
            self._hide_controls_immediately()
            return
        if effective_mode == VIDEO_CONTROLS_VISIBILITY_ALWAYS:
            self._show_controls_permanent()
            return
        if show_auto_temporarily:
            self._show_controls_temporarily()
        else:
            self._hide_controls_immediately()

    @Slot(bool)
    def set_always_show_controls(self, always_show: bool):
        """Backward-compatible bool setter for legacy callers/settings."""
        self.set_video_controls_visibility_mode(
            VIDEO_CONTROLS_VISIBILITY_ALWAYS if always_show else VIDEO_CONTROLS_VISIBILITY_AUTO
        )

    def _show_error_placeholder(self, message: str):
        """Display an error message on the scene."""
        self.hud_item = None
        self._loading_image_item = None
        self.current_image_item = None
        self.current_video_item = None
        self.scene.clear()
        
        # Create standard background size
        w, h = 800, 600
        bg = QGraphicsRectItem(0, 0, w, h)
        bg.setBrush(Qt.GlobalColor.black)
        self.scene.addItem(bg)
        
        # Add text
        from PySide6.QtWidgets import QGraphicsSimpleTextItem
        from PySide6.QtGui import QFont, QColor
        
        # Truncate overly long messages
        display_msg = str(message)
        if len(display_msg) > 100:
            display_msg = display_msg[:100] + "..."
            
        text = QGraphicsSimpleTextItem(f"⚠️ LOAD FAILED\n\n{display_msg}")
        text.setFont(QFont("Arial", 16, QFont.Weight.Bold))
        text.setBrush(QColor("#ff5555"))
        
        # Center text
        text_rect = text.boundingRect()
        text.setPos((w - text_rect.width()) / 2, (h - text_rect.height()) / 2)
        
        self.scene.addItem(text)
        self.view.fitInView(bg, Qt.AspectRatioMode.KeepAspectRatio)

    @Slot()
    def load_image(self, proxy_image_index: QModelIndex, is_complete = True):
        try:
            self._load_image_impl(proxy_image_index, is_complete)
        except (pilimage.UnidentifiedImageError, OSError, ValueError) as e:
            # Expected error for corrupt/unsupported files - suppress traceback
            print(f"[IMAGE_VIEWER] Load failed (expected): {e}")
            self._show_error_placeholder(f"Read Error: {e}")
        except Exception as e:
            print(f"[IMAGE_VIEWER] ERROR in load_image: {e}")
            self._show_error_placeholder(f"Read Error: {e}")

    def _cancel_image_decode(self):
        if self._extension_repair_cancelled is not None:
            self._extension_repair_cancelled.set()
        self._extension_repair_task.cancel()
        self._extension_repair_owner = None
        self._compare_prepare_task.cancel()
        self._compare_prepare_owner = None
        self._compare_requested_indices = None
        self._compare_decoded_cache.clear()
        task = getattr(self, '_image_decode_task', None)
        if task is not None:
            task.cancel()
        self._image_decode_owner = None
        self._pending_compare_request = None
        if hasattr(self, 'view'):
            self.view.setEnabled(True)

    def quiesce_image_decode(self):
        """Release the active media handle before a controlled folder rename."""
        owner = self._image_decode_owner
        self._cancel_image_decode()
        self._extension_repair_task.drain()
        self._image_decode_task.drain()
        self._compare_prepare_task.drain()
        return owner

    def _on_image_decoded(self, token, decoded, error):
        owner = self._image_decode_owner
        if owner is None:
            return
        image, requested_path, proxy, source, directory = owner
        if (self._viewer_model_resetting or self.current_media is not image
                or image.path != requested_path or self.proxy_image_list_model is not proxy
                or proxy.sourceModel() is not source
                or getattr(source, '_directory_path', None) != directory):
            self._cancel_image_decode()
            if (not self._viewer_model_resetting and self.current_media is image
                    and image.path != requested_path):
                self.load_image(self._normalize_proxy_index(self.proxy_image_index))
            return
        index = self._normalize_proxy_index(self.proxy_image_index)
        if not index.isValid() or self._safe_get_image(index) is not image:
            self._cancel_image_decode()
            return
        self._image_decode_owner = None
        self.view.setEnabled(True)
        if error is not None:
            self._pending_compare_request = None
            self._show_error_placeholder(f'Read Error: {error}')
            return
        if decoded is None:
            return
        try:
            if decoded.signature is not None:
                current = requested_path.stat()
                if (current.st_mtime_ns, current.st_size) != decoded.signature:
                    self.load_image(index)
                    return
            if decoded.resolved_path != requested_path:
                image.path = decoded.resolved_path
                self._invalidate_current_thumbnail_after_path_repair(image, stale_path=requested_path)
                self._persist_repaired_selection_path(image.path)
            self._load_image_impl(index, True, decoded_image=decoded.image)
            pending = self._pending_compare_request
            self._pending_compare_request = None
            if pending is not None:
                base,incoming,keep_split = pending
                self.enter_compare_mode(base,incoming,keep_split_ratio=keep_split)
        except Exception as exception:
            self._pending_compare_request = None
            self._show_error_placeholder(f'Read Error: {exception}')

    def _invalidate_current_thumbnail_after_path_repair(self, image, stale_path=None) -> None:
        """Clear stale thumbnail state and request one fresh thumbnail repaint."""
        try:
            image.thumbnail = None
            image.thumbnail_qimage = None
        except Exception:
            pass
        try:
            from utils.thumbnail_cache import get_thumbnail_cache
            source_model = getattr(self.proxy_image_list_model, 'sourceModel', lambda: None)()
            cache = get_thumbnail_cache()
            if cache.enabled and source_model is not None:
                thumb_width = getattr(source_model, 'thumbnail_generation_width', 512)
                cache_path_target = stale_path if stale_path is not None else image.path
                mtime = cache_path_target.stat().st_mtime
                cache_key = cache._get_cache_key(cache_path_target, mtime, thumb_width)
                cache_path = cache._get_cache_path(cache_key)
                if cache_path.exists():
                    cache_path.unlink()
        except Exception:
            pass

    def _invalidate_thumbnail_cache_for_image(self, image, crops=()):
        """Invalidate full and crop-specific thumbnail variants for an image."""
        try:
            from utils.thumbnail_cache import get_thumbnail_cache

            source_model = getattr(
                self.proxy_image_list_model,
                'sourceModel',
                lambda: None,
            )()
            cache = get_thumbnail_cache()
            if not cache.enabled or source_model is None:
                return
            mtime = image.path.stat().st_mtime
            thumb_width = getattr(source_model, 'thumbnail_generation_width', 512)
            cache.invalidate(image.path, mtime, thumb_width)
            for crop in crops:
                if crop is not None:
                    cache.invalidate(image.path, mtime, thumb_width, crop)
        except Exception:
            pass

    def _live_hud_item(self):
        """Return the crop HUD only while its underlying Qt item is alive."""
        hud_item = getattr(self, 'hud_item', None)
        if hud_item is None:
            return None
        try:
            if _shiboken_is_valid is not None and not _shiboken_is_valid(hud_item):
                self.hud_item = None
                return None
        except RuntimeError:
            self.hud_item = None
            return None
        return hud_item

    def _set_hud_crop_rect_if_alive(self, rect) -> None:
        """Update crop geometry without touching a scene-deleted HUD wrapper."""
        hud_item = self._live_hud_item()
        if hud_item is None:
            return
        try:
            hud_item.set_crop_rect(rect)
        except RuntimeError:
            self.hud_item = None

    def _set_hud_values_if_alive(self, rect, position) -> None:
        """Update live crop feedback without touching a deleted Qt item."""
        hud_item = self._live_hud_item()
        if hud_item is None:
            return
        try:
            hud_item.setValues(rect, position)
        except RuntimeError:
            self.hud_item = None

    def _clear_hud_crop_if_alive(self) -> None:
        """Clear crop HUD state only when the Qt object is still alive."""
        hud_item = self._live_hud_item()
        if hud_item is None:
            return
        try:
            hud_item.clear_crop()
        except RuntimeError:
            self.hud_item = None

    def _persist_repaired_selection_path(self, image_path) -> None:
        """Update restore settings to follow a repaired or converted media path."""
        try:
            repaired_path = image_path if isinstance(image_path, Path) else Path(image_path)
        except Exception:
            return
        host = self.window()
        if host is not None:
            try:
                setattr(host, '_directory_restore_selection_path', str(repaired_path))
            except Exception:
                pass
            saver = getattr(host, '_save_folder_last_selected_path', None)
            if callable(saver):
                try:
                    saver(repaired_path)
                except Exception:
                    pass
        try:
            settings.setValue('last_selected_path', str(repaired_path))
        except Exception:
            pass

    def _schedule_deferred_extension_repair(self, image) -> None:
        """Attempt one real-file extension repair after the current load finishes."""
        image_path = getattr(image, 'path', None)
        if image_path is None:
            return
        proxy_model = getattr(self, 'proxy_image_list_model', None)
        source_model = getattr(proxy_model, 'sourceModel', lambda: None)()
        directory_path = getattr(source_model, '_directory_path', None)

        self._extension_repair_owner = (image, image_path, proxy_model, source_model, directory_path)
        self._extension_repair_task.submit(prepare_image_extension_repair, image_path)

    def _on_extension_repair_prepared(self, token, repair, error):
        owner = self._extension_repair_owner
        self._extension_repair_owner = None
        if repair is None or error is not None or owner is None:
            return
        image, image_path, proxy_model, source_model, directory_path = owner
        if (getattr(self, 'current_media', None) is not image
                or getattr(self, 'proxy_image_list_model', None) is not proxy_model
                or getattr(proxy_model, 'sourceModel', lambda: None)() is not source_model
                or getattr(source_model, '_directory_path', None) != directory_path):
            return
        current_path = getattr(image, 'path', None)
        if current_path is None or current_path != image_path:
            return
        if source_model is None:
            return
        if self._extension_repair_cancelled is not None:
            self._extension_repair_cancelled.set()
        self._extension_repair_cancelled = threading.Event()
        source_index = proxy_model.mapToSource(self._normalize_proxy_index(self.proxy_image_index))
        source_model.submit_extension_repair(
            repair, image, QPersistentModelIndex(source_index), self._extension_repair_cancelled,
            weakref.WeakMethod(self._on_extension_repair_installed),
        )

    def _on_extension_repair_installed(self, source, image, resident, repaired):
        if _shiboken_is_valid is not None and not _shiboken_is_valid(self):
            return
        if (self.proxy_image_list_model.sourceModel() is source
                and self.current_media is not None and self.current_media.path == repaired
                and (self.current_media is image or self.current_media is resident)):
            self._loaded_media_model_owner = (
                self.proxy_image_list_model, source, source._directory_path, repaired
            )
            if not self.is_spawned_viewer:
                self._persist_repaired_selection_path(repaired)

    def _can_reuse_loaded_video(self, image):
        """Reuse pixels only for the same unchanged media and model owner."""
        player = self.video_player
        owner = self._loaded_media_model_owner
        item = self.current_video_item
        if (not image.is_video or not self._is_video_loaded or player is None
                or owner is None or item is None or self._compare_mode_active):
            return False
        if _shiboken_is_valid is not None and not _shiboken_is_valid(item):
            return False
        proxy, source, directory, path = owner
        return (proxy is self.proxy_image_list_model
                and source is proxy.sourceModel()
                and directory == source._directory_path
                and path == image.path == player.video_path
                and self._loaded_video_mtime is not None
                and self._loaded_video_mtime == image.mtime
                and item.scene() is self.scene)

    def _loading_thumbnail_item(self, image):
        # DecorationRole may read disk synchronously. Use only pixels already
        # held by this media object, and only full-frame thumbnails.
        if image.crop is not None or getattr(image, '_thumbnail_crop_key', None) is not None:
            return None
        icon = image.thumbnail
        sizes = icon.availableSizes() if icon else []
        if sizes:
            pixmap = icon.pixmap(max(sizes, key=lambda size: size.width() * size.height()))
        elif image.thumbnail_qimage is not None:
            pixmap = QPixmap.fromImage(image.thumbnail_qimage)
        else:
            return None
        if pixmap.isNull():
            return None
        item = QGraphicsPixmapItem(pixmap)
        dimensions = image.dimensions_qsize()
        if dimensions is not None:
            bounds = item.boundingRect()
            item.setTransform(QTransform.fromScale(dimensions.width() / bounds.width(),
                                                   dimensions.height() / bounds.height()))
        item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
        item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        return item

    def _frame_selected_media(self):
        mode = self.get_zoom_follow_mode()
        if mode == ZOOM_FOLLOW_MODE_FIT_LOCK:
            scene_rect = self.scene.sceneRect()
            viewport_rect = self.view.viewport().rect()
            if scene_rect.width() > 0 and scene_rect.height() > 0 and viewport_rect.width() > 0 and viewport_rect.height() > 0:
                fit_w = viewport_rect.width() / scene_rect.width()
                fit_h = viewport_rect.height() / scene_rect.height()
                target_scale = max(fit_w, fit_h) * 1.0004
                anchor_focus = self._zoom_follow_focus_for_scale(target_scale, scene_rect, viewport_rect)
                self._apply_uniform_zoom_scale(
                    max(1e-9, min(16.0, float(target_scale))),
                    zoom_to_fit_state=False,
                    focus_scene_pos=anchor_focus,
                )
            else:
                self.zoom_fit()
        elif mode == ZOOM_FOLLOW_MODE_SCALE_LOCK:
            locked_detail_ratio = getattr(self, "_zoom_follow_locked_detail_ratio", None)
            scene_rect = self.scene.sceneRect()
            viewport_rect = self.view.viewport().rect()
            fit_scale = self._compute_fit_scale(scene_rect, viewport_rect)
            if (isinstance(fit_scale, (int, float))
                    and float(fit_scale) > 0
                    and scene_rect.width() > 0 and scene_rect.height() > 0
                    and viewport_rect.width() > 0 and viewport_rect.height() > 0):
                ratio = 1.0
                if isinstance(locked_detail_ratio, (int, float)) and float(locked_detail_ratio) > 0:
                    ratio = max(1e-6, min(1e6, float(locked_detail_ratio)))
                requested_scale = float(fit_scale) * ratio
                # Lock mode uses fit as 100% baseline to keep "fully zoomed out"
                # consistent across images with different dimensions/aspects.
                target_scale = max(requested_scale, float(fit_scale))
                anchor_focus = self._zoom_follow_focus_for_scale(target_scale, scene_rect, viewport_rect)
                self._suspend_zoom_follow_locked_scale_sync = True
                try:
                    self._apply_uniform_zoom_scale(
                        max(1e-9, min(16.0, float(target_scale))),
                        zoom_to_fit_state=False,
                        focus_scene_pos=anchor_focus,
                    )
                finally:
                    self._suspend_zoom_follow_locked_scale_sync = False
            else:
                self.zoom_fit()
        else:
            self.zoom_fit()

    def _preview_view_state(self):
        return (self.view.transform().m11(), self.view.horizontalScrollBar().value(),
                self.view.verticalScrollBar().value())

    def _load_image_impl(self, proxy_image_index: QModelIndex, is_complete = True, *, decoded_image=None):
        if self._viewer_model_resetting:
            return
        proxy_index = self._normalize_proxy_index(proxy_image_index)
        if is_complete and decoded_image is None and self.get_zoom_follow_mode() != ZOOM_FOLLOW_MODE_DEFAULT:
            self._capture_zoom_follow_state_from_current_view()
        if self._compare_mode_active:
            self.exit_compare_mode(reset_split=False)

        # Check if we should skip this reload
        if not proxy_index.isValid():
            return

        if (
            decoded_image is None and self.inhibit_reload_image
            and self.proxy_image_index.isValid()
            and proxy_index.row() == self.proxy_image_index.row()
            and proxy_index.column() == self.proxy_image_index.column()
        ):
            return

        image: Image = self._safe_get_image(proxy_index)
        if image is None:
            # Page not loaded yet in pagination mode - wait
            return
        # Metadata refreshes and completed async decodes can reload the same
        # image while reaction feedback is animating. Only clear it when the
        # displayed media owner actually changes.
        source = self.proxy_image_list_model.sourceModel()
        owner = self._loaded_media_model_owner
        same_media = (
            owner is not None
            and owner[0] is self.proxy_image_list_model
            and owner[1] is source
            and owner[2] == source._directory_path
            and owner[3] == image.path
        )
        if not same_media:
            overlay = getattr(self, "_reaction_feedback_overlay", None)
            if overlay is not None:
                overlay.hide_immediately()
        if self._can_reuse_loaded_video(image):
            # A generated clip refresh replaces the browser's Image objects
            # and restores the same selection. Keep its native surface,
            # position, play intent and the next range's controls untouched.
            is_complete = False
            self.video_controls.current_image = image
            self.video_controls.proxy_image_list_model = self.proxy_image_list_model
        if not is_complete and self._image_decode_owner is not None:
            # Metadata is read from the live image when its accepted decode
            # installs. Do not attach new markings to an empty/loading scene.
            return
        if is_complete and decoded_image is None:
            self._cancel_image_decode()
        self.proxy_image_index = QPersistentModelIndex(proxy_index)
        self.current_media = image
        self._last_displayed_media = image
        self._loaded_media_model_owner = (
            self.proxy_image_list_model, source, source._directory_path, image.path)
        if is_complete and not self.is_spawned_viewer:
            try:
                # Crop measurements are a transient resize aid, not a
                # persistent thumbnail overlay. Clear any label left by the
                # previously selected image before loading this one.
                self.crop_changed.emit(None)
            except RuntimeError:
                pass
        if self.is_spawned_viewer or bool(getattr(image, "is_video", False)):
            self._floating_double_click_return_scale = None
        self._floating_last_auto_double_click_zoom_scale = None
        self.rating_changed.emit(image.rating)
        self.reaction_flags_changed.emit(
            bool(getattr(image, 'love', False)),
            bool(getattr(image, 'bomb', False)),
        )

        if is_complete:
            preview_navigation = None
            initial_view = getattr(self, '_loading_thumbnail_initial_view', None)
            if decoded_image is not None and initial_view is not None:
                current_view = self._preview_view_state()
                if current_view != initial_view:
                    bounds = self._loading_image_item.sceneBoundingRect()
                    center = self.view.mapToScene(self.view.viewport().rect().center())
                    preview_navigation = (current_view, bounds, center, self.is_zoom_to_fit)
            self._loading_thumbnail_initial_view = None
            # Keep only non-interactive pixels while a still image decodes.
            # Reuse this placeholder during rapid replacement selections;
            # never retain the previous image's editable scene items.
            retained_frame = None
            preview = None
            if not image.is_video and decoded_image is None:
                preview = self._loading_thumbnail_item(image)
                previous = (self.current_image_item or self.current_video_item
                            or getattr(self, '_loading_image_item', None))
                if (preview is None and previous is not None
                        and (_shiboken_is_valid is None or _shiboken_is_valid(previous))
                        and not previous.pixmap().isNull()):
                    retained_frame = QGraphicsPixmapItem(previous.pixmap())
                    retained_frame.setOffset(previous.offset())
                    retained_frame.setTransform(previous.sceneTransform())
                    retained_frame.setTransformationMode(previous.transformationMode())
                    retained_frame.setCacheMode(previous.cacheMode())
            self._loading_image_item = None
            self._clear_marking_items_from_scene()
            self.ideogram_overlay_items.clear()
            # QGraphicsScene.clear() owns and deletes the HUD's C++ object.
            # Drop its Python wrapper before clearing to prevent stale access
            # during a re-entrant crop/metadata refresh.
            self.hud_item = None
            self.view.clear_scene()
            self.current_image_item = None
            self.current_video_item = None
            if preview is not None:
                self.scene.addItem(preview)
                self._loading_image_item = preview
                self._set_scene_rect_for_item(preview)
            elif retained_frame is not None:
                self.scene.addItem(retained_frame)
                self._loading_image_item = retained_frame
            auto_play_after_layout = False
            was_video_loaded = bool(self._is_video_loaded)

            # Check if this is a video
            if image.is_video:
                self._ensure_video_components()
                self._clear_static_image_render_cache()
                self._set_fast_pan_visual_mode(False)
                try:
                    # Image -> video handoff needs a slightly stricter native-reveal policy
                    # to avoid showing an unready backend frame.
                    self.video_player.hint_next_video_starts_from_still(not was_video_loaded)
                except Exception:
                    pass
                # Create a pixmap item for video frames BEFORE cleanup
                image_item = QGraphicsPixmapItem()
                # Enable high-quality smooth transformation for video frame downscaling
                image_item.setTransformationMode(Qt.TransformationMode.SmoothTransformation)
                image_item.setZValue(0)
                self.scene.addItem(image_item)
                self.current_video_item = image_item
                self.current_image_item = None

                # Now load video and display first frame
                if self.video_player.load_video(
                    image.path,
                    image_item,
                    video_metadata=getattr(image, 'video_metadata', None),
                    preview_qimage=getattr(image, 'thumbnail_qimage', None),
                    video_dimensions=getattr(image, 'dimensions', None),
                ):
                    self._loaded_video_mtime = image.mtime
                    # Update scene rect after video loads
                    if image_item.pixmap() and not image_item.pixmap().isNull():
                        self._set_scene_rect_for_item(image_item)
                        MarkingItem.image_size = image_item.boundingRect().toRect()

                        # Show video controls
                        self._is_video_loaded = True
                        effective_video_metadata = dict(image.video_metadata or {})
                        live_frame_count = int(self.video_player.get_total_frames() or 0)
                        live_fps = float(self.video_player.get_fps() or 0.0)
                        if live_frame_count > 0:
                            effective_video_metadata['frame_count'] = live_frame_count
                        if live_fps > 0:
                            effective_video_metadata['fps'] = live_fps
                        if live_frame_count > 0 and live_fps > 0:
                            effective_video_metadata['duration'] = live_frame_count / live_fps

                        if effective_video_metadata:
                            self.video_controls.set_video_info(
                                effective_video_metadata,
                                image=image,
                                proxy_model=self.proxy_image_list_model
                            )

                        # Only show controls immediately in always-show mode.
                        if self.video_controls_visibility_mode == VIDEO_CONTROLS_VISIBILITY_ALWAYS:
                            self._show_controls_permanent()
                        self._update_video_seek_overlays()

                        # Auto-play is deferred until after zoom/layout settles.
                        auto_play_after_layout = bool(self.video_controls.should_auto_play())
                        try:
                            top = self.window()
                            if (
                                self is getattr(top, 'image_viewer', None)
                                and not bool(getattr(top, '_main_viewer_visible', True))
                            ):
                                auto_play_after_layout = False
                        except Exception:
                            pass
                    else:
                        print(f"Video loaded but no frame available: {image.path}")
                        self._show_error_placeholder("Video loaded (no frame)")
                        return
                    try:
                        top = self.window()
                        if top and hasattr(top, 'refresh_video_controls_performance_profile'):
                            top.refresh_video_controls_performance_profile()
                    except Exception:
                        pass
                else:
                    # Failed to load video, show error
                    print(f"Failed to load video: {image.path}")
                    self._show_error_placeholder("Failed to open video file")
                    return
            else:
                # Hide video controls for static images
                self._is_video_loaded = False
                self._controls_hide_timer.stop()
                if self.video_controls is not None:
                    self.video_controls.setVisible(False)
                self._controls_visible = False
                self._hide_video_seek_overlays()

                # Suspend video playback quickly when switching to still image.
                # This avoids expensive frame-reset work on backend transitions.
                if self.video_player is not None:
                    self.video_player.suspend_for_media_switch()
                try:
                    top = self.window()
                    if top and hasattr(top, 'refresh_video_controls_performance_profile'):
                        top.refresh_video_controls_performance_profile()
                except Exception:
                    pass

                if decoded_image is None:
                    self._clear_static_image_render_cache()
                    source = self.proxy_image_list_model.sourceModel()
                    self._image_decode_owner = (
                        image, image.path, self.proxy_image_list_model, source,
                        getattr(source, '_directory_path', None))
                    self.view.setEnabled(False)
                    self.accept_crop_addition.emit(False)
                    if preview is not None:
                        self._frame_selected_media()
                        self._loading_thumbnail_initial_view = self._preview_view_state()
                    elif retained_frame is None:
                        loading = QGraphicsSimpleTextItem('Loading image…')
                        loading.setBrush(QColor('#aaaaaa'))
                        self.scene.addItem(loading)
                    self._image_decode_task.submit(decode_image, image.path)
                    return
                qimage = decoded_image

                pixmap = QPixmap.fromImage(qimage)
                self._static_source_qimage = qimage
                self._static_source_size = qimage.size()
                self._static_mipmap_pixmaps = {1: pixmap}
                self._static_current_mip_divisor = 1
                self._schedule_deferred_extension_repair(image)

                image_item = QGraphicsPixmapItem(pixmap)
                image_item.setTransformationMode(self._still_transform_mode())
                image_item.setCacheMode(self._static_image_cache_mode(pixmap))
                image_item.setZValue(0)
                self._set_scene_rect_for_item(image_item)
                self.scene.addItem(image_item)
                self.current_image_item = image_item  # Keep reference to prevent garbage collection!
                self.current_video_item = None
                MarkingItem.image_size = QRect(QPoint(0, 0), qimage.size())
                self._fast_pan_visual_mode = True
                self._set_fast_pan_visual_mode(False)

            if preview_navigation is None:
                self._frame_selected_media()
            else:
                (scale, scroll_x, scroll_y), bounds, center, fitted = preview_navigation
                original = self.current_image_item.sceneBoundingRect()
                # Missing or stale metadata can give the preview a different
                # coordinate system. Preserve relative focus and fit-relative zoom.
                viewport = self.view.viewport().rect()
                if original != bounds and not viewport.isEmpty():
                    scale *= (self._compute_fit_scale(original, viewport)
                              / self._compute_fit_scale(bounds, viewport))
                focus = QPointF(center.x() * original.width() / bounds.width(),
                                center.y() * original.height() / bounds.height())
                self._apply_uniform_zoom_scale(scale, fitted, focus_scene_pos=focus)
                if original == bounds:
                    self.view.horizontalScrollBar().setValue(scroll_x)
                    self.view.verticalScrollBar().setValue(scroll_y)
            self.hud_item = ResizeHintHUD(MarkingItem.image_size)
            self.scene.addItem(self.hud_item)
            if auto_play_after_layout:
                player = self.video_player
                if player is not None:
                    QTimer.singleShot(0, player.play)
        else:
            self._clear_marking_items_from_scene()
            self._clear_ideogram_caption_overlays()

        self.marking_to_add = ImageMarking.NONE
        self.marking.emit(ImageMarking.NONE)
        self.accept_crop_addition.emit(image.crop is None)
        if image.crop is not None:
            self.add_rectangle(image.crop, ImageMarking.CROP, interactive=False)
        else:
            # No crop - reset HUD state
            self._clear_hud_crop_if_alive()
            calculate_grid(MarkingItem.image_size)
        image.markings = self._deduplicated_markings(image.markings)
        for marking in image.markings:
            self.add_rectangle(marking.rect, marking.type, interactive=False,
                               name=marking.label, confidence=marking.confidence)
        self._load_ideogram_caption_overlays(image)
        if self.sticker_controls:
            self.sticker_controls.refresh(image)

    def rating_change(self, rating: float):
        if self.proxy_image_index.isValid():
            image: Image = self.proxy_image_index.data(Qt.ItemDataRole.UserRole)
            if image.rating != rating:
                image.rating = rating
                image.reaction_updated_at = time.time()
                source_model = self.proxy_image_list_model.sourceModel()
                QTimer.singleShot(
                    0,
                    source_model,
                    lambda: source_model.write_meta_to_disk(image, refresh_review_time=True),
                )

    def reaction_flags_change(self, love: bool | None = None, bomb: bool | None = None):
        if self.proxy_image_index.isValid():
            image: Image = self.proxy_image_index.data(Qt.ItemDataRole.UserRole)
            if image is None:
                return
            changed = False
            if love is not None and bool(getattr(image, 'love', False)) != bool(love):
                image.love = bool(love)
                changed = True
            if bomb is not None and bool(getattr(image, 'bomb', False)) != bool(bomb):
                image.bomb = bool(bomb)
                changed = True
            if changed:
                source_model = self.proxy_image_list_model.sourceModel()
                image.reaction_updated_at = time.time()
                saver = getattr(source_model, 'save_reactions_to_db', None)
                persister = getattr(source_model, 'persist_reaction_state', None)
                self.reaction_flags_changed.emit(bool(image.love), bool(image.bomb))
                if callable(persister):
                    QTimer.singleShot(0, lambda img=image, persist_fn=persister: persist_fn(img))
                elif callable(saver):
                    QTimer.singleShot(0, lambda img=image, save_fn=saver: save_fn(img))

    @Slot()
    def setting_change(self, key, value):
        if key == 'show_ideogram_caption_overlays':
            self.show_ideogram_caption_state = bool(value)
            if self.proxy_image_index.isValid():
                image: Image = self.proxy_image_index.data(Qt.ItemDataRole.UserRole)
                self._load_ideogram_caption_overlays(image)
            return
        if str(key).startswith('ideogram_overlay_'):
            if self.show_ideogram_caption_state:
                self.refresh_ideogram_caption_overlays()
            return
        if key in ['video_controls_visibility_mode', 'video_always_show_controls']:
            self.set_video_controls_visibility_mode(
                load_video_controls_visibility_mode(),
                show_auto_temporarily=False,
            )
            return
        if key in ['export_resolution', 'export_bucket_res_size',
                   'export_latent_size', 'export_upscaling',
                   'export_bucket_strategy']:
            self.recalculate_markings()

    def set_ideogram_caption_overlays_visible(self, visible: bool):
        """Show or hide structured-caption overlays without affecting markings."""
        settings.setValue('show_ideogram_caption_overlays', bool(visible))

    def refresh_ideogram_caption_overlays(self):
        """Reload structured-caption overlays for the current media item."""
        selected_index = self._last_selected_ideogram_index
        if not self.proxy_image_index.isValid():
            self._clear_ideogram_caption_overlays()
            return
        image: Image = self.proxy_image_index.data(Qt.ItemDataRole.UserRole)
        self._load_ideogram_caption_overlays(image)
        if selected_index is not None:
            self.select_ideogram_element(selected_index)

    def set_ideogram_editing_enabled(self, enabled: bool):
        self.ideogram_editing_enabled = bool(enabled)
        self.refresh_ideogram_caption_overlays()

    def select_ideogram_element(self, element_index: int):
        self._last_selected_ideogram_index = int(element_index)
        target_item = None
        for item in self.ideogram_overlay_items:
            item_index = getattr(item, 'element_index', None)
            if item_index is None:
                item_index = item.data(0) if hasattr(item, 'data') else None
            is_target = item_index == element_index
            if is_target:
                target_item = item
            if hasattr(item, 'set_highlighted'):
                item.set_highlighted(is_target)
            if hasattr(item, 'setSelected'):
                item.setSelected(is_target)
            if item_index is not None and hasattr(item, 'data'):
                base_z = item.data(1)
                if base_z is not None:
                    item.setZValue(float(base_z))
        if target_item is not None:
            try:
                self.view.centerOn(target_item)
            except Exception:
                pass

    def _remember_selected_ideogram_element(self, element_index: int):
        self._last_selected_ideogram_index = int(element_index)

    def clear_ideogram_selection(self):
        self._last_selected_ideogram_index = None
        for item in self.ideogram_overlay_items:
            item_index = getattr(item, 'element_index', None)
            if item_index is None and hasattr(item, 'data'):
                item_index = item.data(0)
            if hasattr(item, 'set_highlighted'):
                item.set_highlighted(False)
            if hasattr(item, 'setSelected'):
                item.setSelected(False)
            if item_index is not None and hasattr(item, 'data'):
                base_z = item.data(1)
                if base_z is not None:
                    item.setZValue(float(base_z))

    def ideogram_canvas_dimensions(self) -> tuple[int, int] | None:
        """Return the scene-space image dimensions used by caption overlays."""
        image_rect = MarkingItem.image_size
        width, height = image_rect.width(), image_rect.height()
        if width > 0 and height > 0:
            return width, height
        if not self.proxy_image_index.isValid():
            return None
        image: Image = self.proxy_image_index.data(Qt.ItemDataRole.UserRole)
        return image.valid_dimensions() if image is not None else None

    def _clear_ideogram_caption_overlays(self):
        self.cancel_ideogram_color_pick()
        restore_view_state = getattr(
            self.view,
            "restore_transient_ideogram_interaction_state",
            None,
        )
        if callable(restore_view_state):
            restore_view_state()
        self._last_selected_ideogram_index = None
        for item in self.ideogram_overlay_items:
            try:
                if item.scene() is self.scene:
                    self.scene.removeItem(item)
            except RuntimeError:
                pass
        self.ideogram_overlay_items.clear()

    @staticmethod
    def _rectf_area(rect: QRectF) -> float:
        rect = QRectF(rect).normalized()
        return max(0.0, float(rect.width())) * max(0.0, float(rect.height()))

    @staticmethod
    def _scene_rects_match_for_overlay_priority(
        first: QRectF,
        second: QRectF,
    ) -> bool:
        first = QRectF(first).normalized()
        second = QRectF(second).normalized()
        first_area = ImageViewer._rectf_area(first)
        second_area = ImageViewer._rectf_area(second)
        if first_area <= 0.0 or second_area <= 0.0:
            return False
        intersection = first.intersected(second)
        overlap_ratio = (
            ImageViewer._rectf_area(intersection) / min(first_area, second_area)
        )
        edge_delta = max(
            abs(first.left() - second.left()),
            abs(first.top() - second.top()),
            abs(first.right() - second.right()),
            abs(first.bottom() - second.bottom()),
        )
        tolerance = max(
            6.0,
            min(first.width(), first.height(), second.width(), second.height()) * 0.04,
        )
        return overlap_ratio >= 0.88 and edge_delta <= tolerance

    def _ideogram_overlay_region_rects(self) -> list[QRectF]:
        rects: list[QRectF] = []
        for item in self.ideogram_overlay_items:
            if isinstance(item, IdeogramRegionItem):
                rects.append(QRectF(item.scene_rect()).normalized())
                continue
            if isinstance(item, QGraphicsRectItem) and hasattr(item, 'rect'):
                rects.append(QRectF(item.mapRectToScene(item.rect())).normalized())
        return rects

    def _apply_marking_ideogram_overlay_priority(self):
        ideogram_rects = []
        if self.show_marking_state and self.show_ideogram_caption_state:
            ideogram_rects = self._ideogram_overlay_region_rects()
        for marking in self.marking_items:
            hidden_by_ideogram = False
            if (
                ideogram_rects
                and marking.rect_type not in {ImageMarking.CROP, ImageMarking.NONE}
            ):
                marking_rect = QRectF(
                    marking.mapRectToScene(marking.rect())
                ).normalized()
                hidden_by_ideogram = any(
                    self._scene_rects_match_for_overlay_priority(
                        marking_rect,
                        ideogram_rect,
                    )
                    for ideogram_rect in ideogram_rects
                )
            marking_visible = self.show_marking_state and not hidden_by_ideogram
            marking.setVisible(marking_visible)
            if marking.label is not None:
                label_visible = (
                    marking_visible
                    and self.show_label_state
                )
                marking.label.setVisible(label_visible)
                label_parent = marking.label.parentItem()
                if label_parent is not None:
                    label_parent.setVisible(label_visible)

    def _relayout_ideogram_labels(self):
        for item in self.ideogram_overlay_items:
            if isinstance(item, IdeogramLabelItem):
                item.relayout()

    def _add_ideogram_badge(
        self,
        text: str,
        *,
        color: QColor,
        tooltip: str = '',
    ):
        badge = QGraphicsSimpleTextItem(text)
        badge.setFont(QFont('DejaVu Sans', 10, QFont.Weight.Bold))
        badge.setBrush(color)
        badge.setPen(QPen(QColor('#101820'), 2))
        badge.setFlag(
            QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations,
            True,
        )
        badge.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
        badge.setZValue(40)
        badge.setPos(8, 8)
        if tooltip:
            badge.setToolTip(tooltip)
        self.scene.addItem(badge)
        self.ideogram_overlay_items.append(badge)

    def _add_ideogram_label_chip(
        self,
        text: str,
        *,
        x: float,
        y: float,
        base_z: float,
        color: QColor,
        parent_item: QGraphicsItem | None = None,
        element_index: int | None = None,
        tooltip: str = '',
    ):
        label_item = IdeogramLabelItem(
            text,
            color,
            element_index=element_index,
        )
        label_item.setZValue(base_z + 2)
        if tooltip:
            label_item.setToolTip(tooltip)
        self.scene.addItem(label_item)
        if parent_item is not None and hasattr(parent_item, 'set_label_item'):
            parent_item.set_label_item(label_item)
        elif parent_item is not None and hasattr(parent_item, 'rect'):
            label_item.set_anchor_rect(
                parent_item.mapRectToScene(parent_item.rect())
            )
        else:
            label_item.setPos(x, y)
        self.ideogram_overlay_items.append(label_item)

    def _load_ideogram_caption_overlays(self, image: Image):
        self._clear_ideogram_caption_overlays()
        try:
            if image is None or not self.show_ideogram_caption_state:
                return

            try:
                caption = discover_ideogram_caption(image.path)
            except IdeogramCaptionError as exc:
                preferred_path = ideogram_caption_path(image.path)
                self._add_ideogram_badge(
                    'IDEOGRAM JSON ERROR',
                    color=QColor('#FF6B6B'),
                    tooltip=f'{preferred_path}\n{exc}',
                )
                return

            if caption is None:
                return
            dimensions = self.ideogram_canvas_dimensions()
            if dimensions is None:
                return
            width, height = dimensions

            object_color = QColor('#34D6C7')
            text_color = QColor('#FFB454')
            overlay_entries = []
            for index, element in enumerate(caption.elements, start=1):
                if element.bbox is None:
                    continue
                x, y, rect_width, rect_height = bbox_to_pixel_rect(
                    element.bbox,
                    width,
                    height,
                )
                saved_color_hex = (
                    str(element.color_palette[0]).upper()
                    if element.color_palette
                    else ''
                )
                auto_palette = self.dominant_ideogram_colors_for_rect(
                    QRectF(x, y, rect_width, rect_height),
                    maximum=5,
                )
                selected_color_hex = saved_color_hex or (
                    auto_palette[0]
                    if auto_palette
                    else '#FFB454' if element.type == 'text' else '#34D6C7'
                )
                color = QColor(selected_color_hex)
                palette_hexes = [selected_color_hex]
                for candidate in auto_palette:
                    candidate = str(candidate).upper()
                    if candidate not in palette_hexes:
                        palette_hexes.append(candidate)
                    if len(palette_hexes) >= 5:
                        break
                palette_colors = [QColor(candidate) for candidate in palette_hexes]

                label_kind = 'TEXT' if element.type == 'text' else 'OBJ'
                label_text = f'{index:02d} {label_kind}'
                inside_text = element.desc or 'region'
                tooltip_parts = [element.desc]
                if element.type == 'text' and element.text:
                    label_text += f' "{element.text}"'
                    inside_text = f'"{element.text}"'
                    if element.desc:
                        inside_text += f' - {element.desc}'
                if element.color_palette:
                    tooltip_parts.append(
                        f'Selected color: {element.color_palette[0]}'
                    )
                tooltip = '\n'.join(part for part in tooltip_parts if part)
                overlay_entries.append(
                    {
                        'index': index,
                        'element_index': index - 1,
                        'area': max(1.0, rect_width * rect_height),
                        'x': x,
                        'y': y,
                        'rect_width': rect_width,
                        'rect_height': rect_height,
                        'color': color,
                        'tooltip': tooltip,
                        'label_text': label_text,
                        'inside_text': inside_text,
                        'element_type': element.type,
                        'palette_colors': palette_colors,
                    }
                )

            # Smaller regions stack above larger overlapping regions so they remain
            # directly selectable without relying on creation order.
            for layer, entry in enumerate(
                sorted(
                    overlay_entries,
                    key=lambda item: (item['area'], item['index']),
                    reverse=True,
                ),
                start=30,
            ):
                base_z = float(layer * 3)
                if self.ideogram_editing_enabled:
                    rect_item = IdeogramRegionItem(
                        QRectF(
                            entry['x'],
                            entry['y'],
                            entry['rect_width'],
                            entry['rect_height'],
                        ),
                        element_index=entry['element_index'],
                        color=entry['color'],
                        on_selected=self.ideogram_element_selected.emit,
                        on_geometry_changed=self.ideogram_geometry_changed.emit,
                        on_type_change=self.ideogram_element_type_change_requested.emit,
                        on_palette_color_selected=self.ideogram_palette_color_selected.emit,
                        palette_colors=entry['palette_colors'],
                        inside_text=entry['inside_text'],
                    )
                else:
                    rect_item = QGraphicsRectItem(
                        QRectF(
                            entry['x'],
                            entry['y'],
                            entry['rect_width'],
                            entry['rect_height'],
                        )
                    )
                    pen = QPen(entry['color'], 2)
                    pen.setStyle(Qt.PenStyle.DashLine)
                    pen.setCosmetic(True)
                    rect_item.setPen(pen)
                    fill = QColor(entry['color'])
                    fill.setAlpha(28)
                    rect_item.setBrush(fill)
                    rect_item.setAcceptedMouseButtons(Qt.MouseButton.NoButton)
                    rect_item.setFlag(
                        QGraphicsItem.GraphicsItemFlag.ItemIsSelectable,
                        False,
                    )
                rect_item.setZValue(base_z)
                rect_item.setData(0, entry['element_index'])
                rect_item.setData(1, base_z)
                rect_item.setToolTip(entry['tooltip'])
                self.scene.addItem(rect_item)
                self.ideogram_overlay_items.append(rect_item)
                self._add_ideogram_label_chip(
                    entry['label_text'],
                    x=rect_item.rect().left() + 3,
                    y=rect_item.rect().top() + 3,
                    base_z=base_z,
                    color=entry['color'],
                    parent_item=rect_item,
                    element_index=entry['element_index'],
                    tooltip=entry['tooltip'],
                )
        finally:
            self._apply_marking_ideogram_overlay_priority()

    def recalculate_markings(self, ignore: MarkingItem | None = None):
        from widgets.marking import grid

        if self._recalculating_markings:
            return
        self._recalculating_markings = True
        try:
            if self.crop_marking:
                calculate_grid(self.crop_marking.rect().toRect())
                crop_resize_active = (
                    MarkingItem.handle_selected != RectPosition.NONE
                    and ignore is self.crop_marking
                    and getattr(ignore, '_drag_press_pos', None) is not None
                )
                if crop_resize_active:
                    # currently editing the crop marking -> update display
                    self.crop_changed.emit(grid)
            else:
                calculate_grid(MarkingItem.image_size)
            for marking in list(self.marking_items):
                if marking != ignore:
                    marking.size_changed()
            self.scene.invalidate()
        finally:
            self._recalculating_markings = False

    def refresh_marking_overlays(self, image: Image | None = None):
        """Add missing marking graphics for the currently displayed image."""
        if not self.proxy_image_index.isValid():
            return
        current_image: Image = self.proxy_image_index.data(
            Qt.ItemDataRole.UserRole
        )
        if current_image is None or (image is not None and current_image is not image):
            return
        current_image.markings = self._deduplicated_markings(
            current_image.markings
        )
        crop_items = [
            item for item in self.scene.items()
            if isinstance(item, MarkingItem)
            and item.rect_type == ImageMarking.CROP
        ]
        if current_image.crop is not None:
            crop_item = next(
                (
                    item for item in crop_items
                    if item is self.crop_marking
                ),
                crop_items[0] if crop_items else None,
            )
            if crop_item is None:
                self.add_rectangle(
                    current_image.crop,
                    ImageMarking.CROP,
                    interactive=False,
                )
            else:
                # A previous refresh can leave more than one crop item in the
                # scene. Keep one authoritative item and synchronize it with
                # the model instead of stacking another crop box.
                self._remove_crop_marking_items(keep=crop_item)
                target_rect = QRectF(current_image.crop)
                if crop_item.rect() != target_rect:
                    crop_item.setRect(target_rect)
                    crop_item.size_changed()
                self._set_hud_crop_rect_if_alive(crop_item.rect())
        else:
            self._remove_crop_marking_items()
        for marking in current_image.markings:
            self.add_rectangle(
                marking.rect,
                marking.type,
                interactive=False,
                name=marking.label,
                confidence=marking.confidence,
            )
        self._apply_marking_ideogram_overlay_priority()
        self.scene.invalidate()
        self.view.viewport().update()

    def rebuild_marking_overlays(self, image: Image | None = None):
        """Rebuild marking graphics after metadata history is restored."""
        if self.proxy_image_index is None or not self.proxy_image_index.isValid():
            return
        current_image: Image = self.proxy_image_index.data(Qt.ItemDataRole.UserRole)
        if current_image is None or (image is not None and current_image is not image):
            return
        self._clear_marking_items_from_scene()
        self._clear_hud_crop_if_alive()
        self.refresh_marking_overlays(current_image)

    def update_marking_overlay_geometry(
        self,
        old_marking: Marking,
        new_marking: Marking,
    ):
        """Move one exact matching marking graphic without reloading media."""
        candidates = [
            item
            for item in self.marking_items
            if item.rect_type == old_marking.type
            and item.rect().toRect().normalized() == old_marking.rect.normalized()
        ]
        if len(candidates) > 1:
            candidates = [
                item for item in candidates
                if str(item.data(0) or '') == str(old_marking.label or '')
            ]
        if len(candidates) != 1:
            return
        item = candidates[0]
        item.setRect(QRectF(new_marking.rect))
        item.size_changed()
        item.adjust_layout()
        self._apply_marking_ideogram_overlay_priority()
        self.scene.invalidate()
        self.view.viewport().update()

    def remove_marking_overlays(self, markings: list[Marking]):
        """Remove exact marking graphics after a linked metadata deletion."""
        for marking in markings:
            candidates = [
                item
                for item in self.marking_items
                if item.rect_type == marking.type
                and item.rect().toRect().normalized() == marking.rect.normalized()
            ]
            if len(candidates) > 1:
                candidates = [
                    item for item in candidates
                    if str(item.data(0) or '') == str(marking.label or '')
                ]
            if len(candidates) != 1:
                continue
            item = candidates[0]
            self.marking_items.remove(item)
            if item.scene() is self.scene:
                self.scene.removeItem(item)
        self._apply_marking_ideogram_overlay_priority()
        self.scene.invalidate()
        self.view.viewport().update()

    def _clear_marking_items_from_scene(self):
        for item in list(self.marking_items):
            try:
                if item.scene() is self.scene:
                    self.scene.removeItem(item)
            except RuntimeError:
                pass
        for item in list(self.scene.items()):
            if isinstance(item, MarkingItem):
                try:
                    self.scene.removeItem(item)
                except RuntimeError:
                    pass
        self.marking_items.clear()
        self.crop_marking = None
        self.view._last_interacted_marking = None

    def _remove_crop_marking_items(self, keep: MarkingItem | None = None):
        """Remove crop overlays, optionally preserving one authoritative item."""
        for item in list(self.scene.items()):
            if not isinstance(item, MarkingItem):
                continue
            if item.rect_type != ImageMarking.CROP or item is keep:
                continue
            if item in self.marking_items:
                self.marking_items.remove(item)
            if getattr(self.view, '_last_interacted_marking', None) is item:
                self.view._last_interacted_marking = None
            try:
                self.scene.removeItem(item)
            except RuntimeError:
                pass
        self.crop_marking = keep

    def _scene_marking_items(self) -> list[MarkingItem]:
        return [
            item for item in self.scene.items()
            if isinstance(item, MarkingItem)
        ]

    def _scene_marking_count(self) -> int:
        return len(self._scene_marking_items())

    def _scene_marking_debug_rects(self) -> list[tuple]:
        rects = []
        for item in self._scene_marking_items():
            rects.append((
                str(item.rect_type.value),
                str(item.data(0) or ''),
                item.rect().toRect().normalized().getRect(),
            ))
        return rects

    @Slot()
    def zoom_in(self, center_pos: QPoint = None):
        try:
            current_scale = abs(float(self.view.transform().m11()))
        except Exception:
            current_scale = 0.0
        if current_scale <= 0:
            current_scale = float(MarkingItem.zoom_factor or 1.0)
        MarkingItem.zoom_factor = min(current_scale * 1.25, 16)
        self.is_zoom_to_fit = False
        self.zoom_emit()

    @Slot()
    def zoom_out(self, center_pos: QPoint = None):
        view = self.view.viewport().size()
        scene = self.scene.sceneRect()
        if scene.width() < 1 or scene.height() < 1:
            return
        limit = min(view.width()/scene.width(), view.height()/scene.height())
        try:
            current_scale = abs(float(self.view.transform().m11()))
        except Exception:
            current_scale = 0.0
        if current_scale <= 0:
            current_scale = float(MarkingItem.zoom_factor or limit)
        MarkingItem.zoom_factor = max(current_scale / 1.25, limit)
        self.is_zoom_to_fit = abs(MarkingItem.zoom_factor - limit) <= max(1e-6, limit * 1e-6)
        self.zoom_emit()

    @Slot()
    def zoom_original(self):
        MarkingItem.zoom_factor = 1.0
        self.is_zoom_to_fit = False
        self.zoom_emit()

    @Slot()
    def zoom_fit(self):
        scene_rect = self.scene.sceneRect()
        viewport_rect = self.view.viewport().rect()
        if scene_rect.width() <= 0 or scene_rect.height() <= 0:
            return
        if viewport_rect.width() <= 0 or viewport_rect.height() <= 0:
            return

        # Manual fit avoids the internal fitInView margin that can leave a
        # persistent 1-2px edge around media.
        scale_x = viewport_rect.width() / scene_rect.width()
        scale_y = viewport_rect.height() / scene_rect.height()
        scale = min(scale_x, scale_y)
        if scale <= 0:
            return

        # Tiny overscan hides occasional 1px sampling seams on edges.
        scale *= 1.0008

        self.view.resetTransform()
        self.view.scale(scale, scale)
        self.view.centerOn(scene_rect.center())
        MarkingItem.zoom_factor = scale
        self.is_zoom_to_fit = True
        self.zoom_emit()

    def zoom_emit(self):
        if self.get_zoom_follow_mode() == ZOOM_FOLLOW_MODE_SCALE_LOCK:
            try:
                if (not bool(getattr(self, "_suspend_zoom_follow_locked_scale_sync", False))
                        and float(MarkingItem.zoom_factor) > 0):
                    scene_rect = self.scene.sceneRect()
                    viewport_rect = self.view.viewport().rect()
                    fit_scale = self._compute_fit_scale(scene_rect, viewport_rect)
                    if isinstance(fit_scale, (int, float)) and float(fit_scale) > 0:
                        self._zoom_follow_locked_detail_ratio = max(
                            1e-6,
                            min(1e6, float(MarkingItem.zoom_factor) / float(fit_scale)),
                        )
            except Exception:
                pass
        ResizeHintHUD.zoom_factor = MarkingItem.zoom_factor
        transform = self.view.transform()
        self.view.setTransform(QTransform(
            MarkingItem.zoom_factor, transform.m12(), transform.m13(),
            transform.m21(), MarkingItem.zoom_factor, transform.m23(),
            transform.m31(), transform.m32(), transform.m33()))
        try:
            self.video_player.sync_external_surface_geometry()
        except Exception:
            pass
        try:
            self.video_player.set_view_transformed(not self.is_zoom_to_fit)
        except Exception:
            pass
        self._apply_static_image_quality_for_scale(MarkingItem.zoom_factor)
        for marking in self.marking_items:
            marking.adjust_layout()
        self._relayout_ideogram_labels()
        if self.get_zoom_follow_mode() != ZOOM_FOLLOW_MODE_DEFAULT:
            self._capture_zoom_follow_state_from_current_view()
        if self.is_zoom_to_fit:
            self.zoom.emit(-1)
        else:
            self.zoom.emit(MarkingItem.zoom_factor)

    @Slot(ImageMarking)
    def add_marking(self, marking: ImageMarking):
        self.marking_to_add = marking
        self.view.set_insertion_mode(marking)

    @Slot()
    def change_marking(self, items: list[MarkingItem] | None = None,
                       new_marking: ImageMarking = ImageMarking.NONE):
        if self.is_spawned_viewer and new_marking == ImageMarking.HINT:
            return
        _proxy_index, source_model, image = self.get_live_image_context()
        if source_model is None or image is None:
            return
        self.marking_items = [
            item for item in self.marking_items
            if self._is_live_scene_item(item)
        ]
        if items is None:
            items = self.scene.selectedItems()
        items = [
            item for item in items
            if isinstance(item, MarkingItem)
            and self._is_live_scene_item(item)
        ]
        if not items:
            return
        source_model.add_image_to_undo_stack(
            image,
            action_name='Change marking',
            should_ask_for_confirmation=False,
        )
        for item in items:
            if new_marking == ImageMarking.NONE:
                # default: toggle between all types
                target_type = {ImageMarking.HINT: ImageMarking.EXCLUDE,
                               ImageMarking.INCLUDE: ImageMarking.HINT,
                               ImageMarking.EXCLUDE: ImageMarking.INCLUDE
                              }[item.rect_type]
            else:
                target_type = new_marking
            if self.is_spawned_viewer and target_type == ImageMarking.HINT:
                target_type = ImageMarking.EXCLUDE
            self._rename_default_marking_label(item, target_type)
            item.set_rect_type(target_type)
            # Changing the marking type can change membership in a marking
            # filter, so request the targeted SQL refresh for this path.
            self.marking_changed(item, refresh_filter=True)

    @staticmethod
    def _rename_default_marking_label(item: MarkingItem, target_type: ImageMarking):
        """Rename generated type labels while preserving meaningful custom names."""
        if item.label is None:
            return
        rendered_label = item.label.toPlainText()
        match = re.match(r'^(.*?)(:\s*\d*\.\d+)?$', rendered_label)
        base_label = (match.group(1) if match else rendered_label).strip()
        suffix = (match.group(2) or '') if match else ''
        default_aliases = {
            'hint', 'include', 'inclusion', 'exclude', 'exclusion',
            'include in mask', 'exclude from mask',
        }
        if base_label.casefold() not in default_aliases:
            return
        replacement = {
            ImageMarking.HINT: 'hint',
            ImageMarking.INCLUDE: 'include',
            ImageMarking.EXCLUDE: 'exclude',
        }[target_type]
        item.label.setPlainText(f'{replacement}{suffix}')
        item.label._sync_background_rect()
        item.setData(0, replacement)

    @Slot(bool)
    def show_marking(self, checked: bool):
        self.show_marking_state = checked
        self._apply_marking_ideogram_overlay_priority()

    @Slot(bool)
    def show_label(self, checked: bool):
        self.show_label_state = checked
        self._apply_marking_ideogram_overlay_priority()

    @Slot(bool)
    def show_marking_latent(self, checked: bool):
        self.show_marking_latent_state = bool(checked)
        MarkingItem.show_marking_latent = checked
        for marking in self.marking_items:
            if marking.rect_type in [ImageMarking.INCLUDE, ImageMarking.EXCLUDE]:
                marking.area.setVisible(bool(checked))

    def wheelEvent(self, event):
        shift_pressed = (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) == Qt.KeyboardModifier.ShiftModifier
        alt_pressed = (event.modifiers() & Qt.KeyboardModifier.AltModifier) == Qt.KeyboardModifier.AltModifier

        # Shift + scroll: horizontal pan; Alt + scroll: vertical pan
        if shift_pressed or alt_pressed:
            scroll_amount = 50  # pixels per scroll step
            if shift_pressed and not alt_pressed:
                # Shift + scroll: horizontal pan
                if event.angleDelta().y() > 0:
                    self.view.horizontalScrollBar().setValue(
                        self.view.horizontalScrollBar().value() - scroll_amount)
                else:
                    self.view.horizontalScrollBar().setValue(
                        self.view.horizontalScrollBar().value() + scroll_amount)
            elif alt_pressed:
                # Alt + scroll: vertical pan
                # Check both x and y deltas in case Alt transforms the scroll
                delta_y = event.angleDelta().y()
                delta_x = event.angleDelta().x()
                delta = delta_y if delta_y != 0 else delta_x

                current = self.view.verticalScrollBar().value()
                if delta > 0:
                    self.view.verticalScrollBar().setValue(current - scroll_amount)
                else:
                    self.view.verticalScrollBar().setValue(current + scroll_amount)
                event.accept()
                return
            event.accept()
            return

        # Standard zoom behavior
        delta_y = event.angleDelta().y()
        if delta_y == 0:
            return

        viewport = self.view.viewport()
        viewport_rect = viewport.rect()
        if viewport_rect.width() <= 0 or viewport_rect.height() <= 0:
            return

        scene_rect = self.scene.sceneRect()
        if scene_rect.width() <= 0 or scene_rect.height() <= 0:
            return

        anchor_view_pos = None
        try:
            anchor_view_pos = viewport.mapFromGlobal(event.globalPosition().toPoint())
        except Exception:
            anchor_view_pos = None

        if anchor_view_pos is None or not viewport_rect.contains(anchor_view_pos):
            try:
                event_pos = event.position().toPoint()
                candidate = event_pos
                if not viewport_rect.contains(candidate):
                    mapped_candidate = viewport.mapFrom(self.view, event_pos)
                    if viewport_rect.contains(mapped_candidate):
                        candidate = mapped_candidate
                anchor_view_pos = candidate
            except Exception:
                anchor_view_pos = None

        if anchor_view_pos is None or not viewport_rect.contains(anchor_view_pos):
            try:
                anchor_view_pos = viewport.mapFromGlobal(QCursor.pos())
            except Exception:
                anchor_view_pos = viewport_rect.center()

        anchor_view_pos = self._clamp_viewport_point_to_rect(anchor_view_pos, viewport_rect)
        if self._is_video_loaded and self._video_seek_zone_at(anchor_view_pos):
            delta = event.angleDelta().y()
            if delta == 0:
                delta = event.angleDelta().x()
            if delta != 0:
                step_count = max(1, int(round(abs(delta) / 120.0)))
                seek_seconds = float(step_count if delta > 0 else -step_count)
                if self._skip_video_seconds(seek_seconds, show_scrub_feedback=True):
                    event.accept()
                    return
        focus_scene_pos = self._clamp_scene_point_to_rect(
            self.view.mapToScene(anchor_view_pos),
            scene_rect,
        )

        try:
            current_scale = abs(float(self.view.transform().m11()))
        except Exception:
            current_scale = 0.0
        if current_scale <= 0:
            current_scale = float(MarkingItem.zoom_factor or 1.0)

        fit_limit = min(
            viewport_rect.width() / scene_rect.width(),
            viewport_rect.height() / scene_rect.height(),
        )
        fit_limit = max(1e-9, float(fit_limit))

        if delta_y > 0:
            target_scale = min(current_scale * 1.25, 16.0)
            zoom_to_fit_state = False
        else:
            target_scale = max(current_scale / 1.25, fit_limit)
            zoom_to_fit_state = abs(target_scale - fit_limit) <= max(1e-6, fit_limit * 1e-6)

        self._apply_uniform_zoom_scale(
            target_scale,
            zoom_to_fit_state=zoom_to_fit_state,
            focus_scene_pos=focus_scene_pos,
            anchor_view_pos=anchor_view_pos,
        )
        event.accept()

    def add_rectangle(self, rect: QRect, rect_type: ImageMarking,
                      interactive: bool, size: QSize = None, name: str = '',
                      confidence: float = 1.0):
        if interactive and rect_type == ImageMarking.HINT and self.is_spawned_viewer:
            self.view.set_insertion_mode(ImageMarking.NONE)
            return
        self.marking_to_add = ImageMarking.NONE
        if (
            not interactive
            and rect_type not in {ImageMarking.CROP, ImageMarking.NONE}
            and self._has_matching_marking_item(rect, rect_type, name, confidence)
        ):
            return
        if rect_type == ImageMarking.CROP:
            # There is only one saved crop per image. Replacing it must also
            # replace any stale duplicate graphics left by an earlier refresh.
            self._remove_crop_marking_items()
        marking_item = MarkingItem(rect, rect_type, interactive, size)
        marking_item.image_view = self.view
        marking_item.setVisible(self.show_marking_state)
        if rect_type == ImageMarking.CROP:
            self.crop_marking = marking_item
            marking_item.size_changed() # call after self.crop_marking was set!
            # Enable HUD text display when crop marking exists
            self._set_hud_crop_rect_if_alive(marking_item.rect())
        elif name == '' and rect_type != ImageMarking.NONE:
            name = {ImageMarking.HINT: 'hint',
                    ImageMarking.INCLUDE: 'include',
                    ImageMarking.EXCLUDE: 'exclude'}[rect_type]
        marking_item.setData(0, name)
        marking_item.setData(1, confidence)
        if rect_type != ImageMarking.CROP and rect_type != ImageMarking.NONE:
            label_background = QGraphicsRectItem(marking_item)
            label_background.setZValue(2)
            label_background.setBrush(marking_item.color)
            label_background.setPen(Qt.NoPen)
            label_background.setVisible(self.show_label_state)
            marking_item.label = MarkingLabel(name, confidence, label_background)
            marking_item.label.setZValue(2)
            marking_item.label.setVisible(self.show_label_state)
            marking_item.label.editingFinished.connect(self.label_changed)
            marking_item.adjust_layout()
        self.scene.addItem(marking_item)
        self.marking_items.append(marking_item)
        if interactive:
            self.scene.clearSelection()
            marking_item.grabMouse()
        else:
            self._apply_marking_ideogram_overlay_priority()
        if rect_type == ImageMarking.CROP:
            self.accept_crop_addition.emit(False)

    def _has_matching_marking_item(
        self,
        rect: QRect,
        rect_type: ImageMarking,
        label: str,
        confidence: float,
    ) -> bool:
        target_rect = QRect(rect).normalized()
        target_label = str(label or '')
        try:
            target_confidence = round(float(confidence), 6)
        except (TypeError, ValueError):
            target_confidence = 1.0
        for item in list(self.scene.items()):
            if not isinstance(item, MarkingItem):
                continue
            if item.rect_type != rect_type:
                continue
            if item.rect().toRect().normalized() != target_rect:
                continue
            item_label = str(item.data(0) or '')
            try:
                item_confidence = round(float(item.data(1)), 6)
            except (TypeError, ValueError):
                item_confidence = 1.0
            if item_label == target_label and item_confidence == target_confidence:
                return True
        return False

    def _live_marking_model_entries(self) -> list[Marking]:
        entries: list[Marking] = []
        live_items = [
            item for item in self.scene.items()
            if isinstance(item, MarkingItem)
        ]
        for marking in live_items:
            if marking.rect_type == ImageMarking.CROP:
                continue
            label = marking.data(0)
            confidence = marking.data(1)
            entries.append(
                Marking(
                    label=str(label or ''),
                    type=marking.rect_type,
                    rect=marking.rect().toRect(),
                    confidence=float(confidence if confidence is not None else 1.0),
                )
            )
        return self._deduplicated_markings(entries)

    @staticmethod
    def _deduplicated_markings(markings: list[Marking]) -> list[Marking]:
        deduplicated: list[Marking] = []
        seen: set[tuple] = set()
        for marking in markings:
            if marking.type in {ImageMarking.CROP, ImageMarking.NONE}:
                continue
            rect = marking.rect.normalized()
            key = (
                str(marking.label or ''),
                marking.type,
                round(float(getattr(marking, 'confidence', 1.0) or 1.0), 6),
                rect.getRect(),
            )
            if key in seen:
                continue
            seen.add(key)
            deduplicated.append(
                Marking(
                    label=str(marking.label or ''),
                    type=marking.type,
                    rect=rect,
                    confidence=float(getattr(marking, 'confidence', 1.0) or 1.0),
                )
            )
        return deduplicated

    @Slot()
    def label_changed(self, *, add_undo: bool = True):
        """Slot to call when a marking label was changed to sync the information
        in the image."""
        _proxy_index, source_model, image = self.get_live_image_context()
        if source_model is None or image is None:
            return
        if add_undo:
            source_model.add_to_undo_stack(
                action_name=f'Change label', should_ask_for_confirmation=False)
        entries: list[Marking] = []
        for marking in list(self.marking_items):
            if (
                not self._is_live_scene_item(marking)
                or marking.rect_type == ImageMarking.CROP
                or marking.label is None
            ):
                continue
            if marking.rect_type != ImageMarking.CROP:
                label = marking.label.toPlainText()
                match = re.match(r'^(.*):\s*(\d*\.\d+)$', label)
                if match:
                    label = match.group(1)
                    confidence = float(match.group(2))
                else:
                    confidence = 1.0
                marking.label.parentItem().parentItem().setData(0, label)
                marking.label.parentItem().parentItem().setData(1, confidence)
                entries.append(Marking(label=label,
                                       type=marking.rect_type,
                                       rect=marking.rect().toRect(),
                                       confidence=confidence))
        image.markings = self._deduplicated_markings(entries)
        source_model.write_meta_to_disk(image)

    @Slot(QGraphicsRectItem)
    def marking_changed(
        self,
        marking: QGraphicsRectItem,
        *,
        refresh_filter: bool = False,
    ):
        """Slot to call when a marking was changed to sync the information
        in the image."""
        from widgets.marking import grid

        if _shiboken_is_valid is not None and not _shiboken_is_valid(self):
            return
        _proxy_index, source_model, image = self.get_live_image_context()
        if source_model is None or image is None:
            return
        if not self._is_live_scene_item(marking):
            return

        if marking.rect_type == ImageMarking.CROP:
            self.inhibit_reload_image = True
            try:
                previous_crop = image.crop
                image.thumbnail = None
                image.thumbnail_qimage = None
                image.crop = marking.rect().toRect() # ensure int!
                self._invalidate_thumbnail_cache_for_image(
                    image,
                    crops=(previous_crop, image.crop),
                )
                image.target_dimension = grid.target
                # Persist first so a later UI-only failure cannot lose the crop.
                source_model.write_meta_to_disk(image, notify=False)
                source_model._notify_image_metadata_changed(
                    image,
                    refresh_filter=False,
                )
                # Update HUD rect for crop display
                self._set_hud_crop_rect_if_alive(marking.rect())
                if not self.proxy_image_list_model.does_image_match_filter(
                        image, self.proxy_image_list_model.filter):
                    # don't call .invalidate() as the displayed list shouldn't
                    # update
                    self.proxy_image_list_model.filter = [['path', str(image.path)],
                                                          'OR',
                                                          self.proxy_image_list_model.filter]
                try:
                    self.crop_changed.emit(None)
                except RuntimeError:
                    pass
            finally:
                self.inhibit_reload_image = False
        else:
            self.inhibit_reload_image = True
            try:
                image.markings = self._live_marking_model_entries()
                # Moving/resizing a marking changes geometry only. It does not
                # change membership in a label/type filter, so do not trigger
                # a viewer reload or paginated model reset for this path.
                source_model.write_meta_to_disk(image, notify=False)
                if refresh_filter:
                    source_model._notify_image_metadata_changed(
                        image,
                        refresh_filter=True,
                    )
            finally:
                self.inhibit_reload_image = False
        self._apply_marking_ideogram_overlay_priority()

    def get_selected_type(self) -> ImageMarking:
        try:
            selected_items = self.scene.selectedItems()
        except RuntimeError:
            # Scene teardown can emit selectionChanged after its native
            # object has gone away; menu callbacks have no selection then.
            return ImageMarking.NONE
        if selected_items:
            selected_item = selected_items[0]
            rect_type = getattr(selected_item, 'rect_type', None)
            if rect_type is not None:
                return rect_type
        return ImageMarking.NONE

    def selected_ideogram_region_indices(self, *, include_fallback: bool = True) -> list[int]:
        selected = sorted({
            int(item.element_index)
            for item in self.scene.selectedItems()
            if isinstance(item, IdeogramRegionItem)
        })
        if selected:
            self._last_selected_ideogram_index = selected[-1]
            return selected
        if not include_fallback:
            return []
        fallback = self._last_selected_ideogram_index
        if fallback is None:
            return []
        for item in self.ideogram_overlay_items:
            if (
                isinstance(item, IdeogramRegionItem)
                and int(item.element_index) == int(fallback)
            ):
                item.setSelected(True)
                return [int(fallback)]
        return []

    def has_selected_ideogram_regions(self) -> bool:
        return bool(self.selected_ideogram_region_indices())

    @Slot()
    def delete_selected_ideogram_regions(self) -> bool:
        indices = self.selected_ideogram_region_indices(include_fallback=False)
        if not indices:
            return False
        self.ideogram_elements_delete_requested.emit(indices)
        return True

    @Slot()
    def delete_selected_regions(self) -> bool:
        focused_item = self.scene.focusItem()
        if (
            isinstance(focused_item, MarkingLabel)
            and bool(
                focused_item.textInteractionFlags()
                & Qt.TextInteractionFlag.TextEditorInteraction
            )
        ):
            return False
        selected_markings = [
            item
            for item in self.scene.selectedItems()
            if isinstance(item, MarkingItem)
        ]
        if not selected_markings:
            last_marking = getattr(self.view, '_last_interacted_marking', None)
            try:
                last_marking_is_live = (
                    isinstance(last_marking, MarkingItem)
                    and last_marking.scene() is self.scene
                )
            except RuntimeError:
                last_marking_is_live = False
            if last_marking_is_live:
                selected_markings = [last_marking]
        if selected_markings:
            self.delete_markings(selected_markings)
            return True
        return self.delete_selected_ideogram_regions()

    @Slot()
    def copy_selected_ideogram_regions(self) -> bool:
        indices = self.selected_ideogram_region_indices()
        if not indices:
            return False
        self.ideogram_elements_copy_requested.emit(indices)
        return True

    @Slot()
    def paste_ideogram_regions(self) -> bool:
        self.ideogram_elements_paste_requested.emit()
        return True

    def start_ideogram_color_pick(self, element_index: int) -> bool:
        if self.current_image_item is None:
            return False
        self._ideogram_color_pick_index = int(element_index)
        self.view.setCursor(Qt.CursorShape.CrossCursor)
        self.view.viewport().setCursor(Qt.CursorShape.CrossCursor)
        self.view.setDragMode(QGraphicsView.DragMode.NoDrag)
        return True

    def cancel_ideogram_color_pick(self):
        if self._ideogram_color_pick_index is None:
            return
        self._ideogram_color_pick_index = None
        if self._ideogram_color_picker_preview is not None:
            self._ideogram_color_picker_preview.hide()
        self.view.unsetCursor()
        self.view.viewport().unsetCursor()
        if not getattr(self.view, "insertion_mode", False):
            self.view.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)

    def handle_ideogram_color_pick_move(self, view_pos) -> bool:
        if self._ideogram_color_pick_index is None:
            return False
        scene_pos = self.view.mapToScene(view_pos)
        color = self._sample_image_color_at_scene(scene_pos)
        if self._ideogram_color_picker_preview is not None:
            self._ideogram_color_picker_preview.update_preview(view_pos, color)
        return True

    def handle_ideogram_color_pick_press(self, view_pos, button) -> bool:
        element_index = self._ideogram_color_pick_index
        if element_index is None:
            return False
        if button == Qt.MouseButton.RightButton:
            self.cancel_ideogram_color_pick()
            return True
        if button != Qt.MouseButton.LeftButton:
            return True

        scene_pos = self.view.mapToScene(view_pos)
        element_index = self._retarget_offscreen_ideogram_color_pick(
            element_index,
            scene_pos,
        )
        color = self._sample_image_color_at_scene(scene_pos)
        self.cancel_ideogram_color_pick()
        if color is None:
            return True
        self.ideogram_palette_color_selected.emit(element_index, color.name().upper())
        return True

    def _ideogram_region_item(self, element_index: int):
        for item in self.ideogram_overlay_items:
            if not isinstance(item, QGraphicsRectItem):
                continue
            if item.parentItem() is not None:
                continue
            try:
                if int(item.data(0)) == int(element_index):
                    return item
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _ideogram_region_scene_rect(item) -> QRectF:
        return item.mapRectToScene(item.rect()).normalized()

    def _retarget_offscreen_ideogram_color_pick(
        self,
        element_index: int,
        scene_pos: QPointF,
    ) -> int:
        target_item = self._ideogram_region_item(element_index)
        visible_scene_rect = self.view.mapToScene(
            self.view.viewport().rect()
        ).boundingRect()
        if (
            target_item is not None
            and self._ideogram_region_scene_rect(target_item).intersects(
                visible_scene_rect
            )
        ):
            return element_index

        candidates = []
        for item in self.ideogram_overlay_items:
            if not isinstance(item, QGraphicsRectItem):
                continue
            if item.parentItem() is not None:
                continue
            rect = self._ideogram_region_scene_rect(item)
            if not rect.contains(scene_pos):
                continue
            try:
                candidate_index = int(item.data(0))
            except (TypeError, ValueError):
                continue
            candidates.append((max(1.0, rect.width() * rect.height()), candidate_index))
        if not candidates:
            return element_index

        _, target_index = min(candidates, key=lambda candidate: candidate[0])
        self.select_ideogram_element(target_index)
        return target_index

    def _sample_image_color_at_scene(self, scene_pos: QPointF) -> QColor | None:
        if self.current_image_item is None:
            return None
        source_qimage = getattr(self, "_static_source_qimage", None)
        if isinstance(source_qimage, QImage) and not source_qimage.isNull():
            x = int(round(scene_pos.x()))
            y = int(round(scene_pos.y()))
            if 0 <= x < source_qimage.width() and 0 <= y < source_qimage.height():
                return source_qimage.pixelColor(x, y)

        local_pos = self.current_image_item.mapFromScene(scene_pos)
        pixmap = self.current_image_item.pixmap()
        if pixmap.isNull():
            return None
        image = pixmap.toImage()
        x = int(round(local_pos.x()))
        y = int(round(local_pos.y()))
        if 0 <= x < image.width() and 0 <= y < image.height():
            return image.pixelColor(x, y)
        return None

    @Slot()
    def duplicate_selected_ideogram_regions(self) -> bool:
        indices = self.selected_ideogram_region_indices()
        if not indices:
            return False
        self.ideogram_elements_duplicate_requested.emit(indices)
        return True

    @Slot()
    def delete_markings(self, items: list[MarkingItem] | None = None):
        """Slot to delete the list of items or when items = None all currently
        selected marking items."""
        if items is None:
            items = self.scene.selectedItems()
        items = [
            item for item in items
            if isinstance(item, MarkingItem)
        ]
        if not items:
            return
        _proxy_index, source_model, image = self.get_live_image_context()
        if source_model is None or image is None:
            return
        items = [
            item for item in items
            if self._is_live_scene_item(item)
        ]
        if not items:
            return
        # A crop is independent metadata, not a searchable marking. A stale
        # multi-selection can contain both when the filtered model is being
        # remapped; deleting a watermark must never clear its crop as a side
        # effect. Crop deletion still works when the crop is the sole target.
        if any(item.rect_type != ImageMarking.CROP for item in items):
            items = [
                item for item in items
                if item.rect_type != ImageMarking.CROP
            ]
        if not items:
            return
        preserved_crop = (
            QRect(image.crop) if image.crop is not None else None
        )
        preserved_target_dimension = (
            QSize(image.target_dimension)
            if image.target_dimension is not None else None
        )
        crop_was_targeted = any(
            item.rect_type == ImageMarking.CROP
            for item in items
        )
        source_model.add_image_to_undo_stack(
            image,
            action_name='Delete marking',
            should_ask_for_confirmation=False,
        )
        proxy_model = self.proxy_image_list_model
        filter_is_active = bool(
            getattr(proxy_model, 'filter', None)
        ) or bool(getattr(source_model, '_filter_sql', ''))
        was_in_filtered_images = None
        if filter_is_active:
            try:
                was_in_filtered_images = bool(
                    proxy_model.is_image_in_filtered_images(image)
                )
            except (AttributeError, RuntimeError, TypeError):
                was_in_filtered_images = None
        deleted_searchable_marking = False
        previous_inhibit = self.inhibit_reload_image
        self.inhibit_reload_image = True
        try:
            for item in items:
                if item.rect_type == ImageMarking.CROP:
                    if item in self.marking_items:
                        self.marking_items.remove(item)
                    if self.crop_marking is item:
                        self.crop_marking = None
                    previous_crop = image.crop
                    image.thumbnail = None
                    image.thumbnail_qimage = None
                    image.crop = None
                    self._invalidate_thumbnail_cache_for_image(
                        image,
                        crops=(previous_crop,),
                    )
                    image.target_dimension = None
                    # Reset HUD when crop is deleted
                    self._clear_hud_crop_if_alive()
                    self.accept_crop_addition.emit(True)
                    calculate_grid(MarkingItem.image_size)
                else:
                    deleted_searchable_marking = True
                    if item in self.marking_items:
                        self.marking_items.remove(item)
                if getattr(self.view, '_last_interacted_marking', None) is item:
                    self.view._last_interacted_marking = None
                self.scene.removeItem(item)

            # Persist the final scene state once. Multiple per-item writes used
            # to emit repeated dataChanged/reset cycles while the scene still
            # contained the items being deleted.
            if deleted_searchable_marking:
                image.markings = self._live_marking_model_entries()
            if not crop_was_targeted:
                # Deleting a searchable marking must be metadata-independent
                # from the saved crop, even when the filtered view is about to
                # remove this image from the visible proxy model.
                image.crop = preserved_crop
                image.target_dimension = preserved_target_dimension
            filter_membership_changed = False
            if (
                deleted_searchable_marking
                and was_in_filtered_images is not None
            ):
                try:
                    is_in_filtered_images = bool(
                        proxy_model.is_image_in_filtered_images(image)
                    )
                    filter_membership_changed = (
                        was_in_filtered_images != is_in_filtered_images
                    )
                except (AttributeError, RuntimeError, TypeError):
                    filter_membership_changed = False
            source_model.write_meta_to_disk(image, notify=False)
            source_model._notify_image_metadata_changed(
                image,
                # A model reset is needed only when this edit changes whether
                # the image belongs to the active filter. If another marking
                # still matches, keep the current scene so its other markings
                # and crop overlay do not disappear.
                refresh_filter=filter_membership_changed,
            )
        finally:
            self.inhibit_reload_image = previous_inhibit

    @Slot()
    def apply_all_crops_to_folder(self):
        """Destructively apply every saved crop in the loaded folder."""
        from pathlib import Path
        from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog
        from utils.crop_applier import apply_crop

        source_model = self.proxy_image_list_model.sourceModel()
        if source_model is None:
            QMessageBox.warning(self, 'No Folder', 'No folder is currently loaded.')
            return

        image_source = None
        if getattr(source_model, '_paginated_mode', False):
            image_source = source_model.create_paginated_domain_batch(filtered=False)
        if image_source is None:
            image_source = list(getattr(source_model, 'images', []))

        total_images = len(image_source)
        scan_progress = QProgressDialog(
            'Finding saved crops in the loaded folder…',
            'Cancel',
            0,
            total_images,
            self,
        )
        scan_progress.setWindowTitle('Apply Folder Crops')
        scan_progress.setMinimumDuration(250)
        crop_targets: list[tuple[Image, QRect]] = []
        current_proxy_index, _current_source_model, current_image = (
            self.get_live_image_context()
        )
        current_path = Path(current_image.path) if current_image is not None else None
        current_image_was_applied = False
        for position, image_reference in enumerate(image_source, start=1):
            if scan_progress.wasCanceled():
                scan_progress.close()
                return
            image = source_model.resolve_image_reference(image_reference)
            if image is not None and image.crop is not None:
                crop_targets.append((image, QRect(image.crop)))
            scan_progress.setValue(position)
            if position % 25 == 0:
                QApplication.processEvents()
        scan_progress.setValue(total_images)
        scan_progress.close()

        if not crop_targets:
            QMessageBox.information(
                self,
                'No Saved Crops',
                'No files in the loaded folder have saved crop boxes.',
            )
            return

        target_count = len(crop_targets)
        reply = QMessageBox.question(
            self,
            'Apply All Folder Crops - Destructive Operation',
            f'This will permanently crop {target_count} file(s) in the loaded folder.\n\n'
            'Each original file and its TagGUI sidecar will be backed up before '
            'it is changed. Successfully applied crop boxes will be cleared.\n\n'
            '⚠️ This modifies your working directory, not an export.\n'
            '💡 Use File → Export for a non-destructive workflow.\n\n'
            'Continue?',
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        progress = QProgressDialog(
            'Applying saved crops…',
            'Cancel',
            0,
            target_count,
            self,
        )
        progress.setWindowTitle('Apply Folder Crops')
        progress.setMinimumDuration(0)
        succeeded = 0
        failures: list[str] = []
        canceled = False

        for position, (image, crop_rect) in enumerate(crop_targets, start=1):
            QApplication.processEvents()
            if progress.wasCanceled():
                canceled = True
                break
            progress.setLabelText(f'Cropping {image.path.name}…')
            success, message = apply_crop(Path(image.path), crop_rect)
            if success:
                succeeded += 1
                previous_crop = image.crop
                transformed_markings = transform_markings_for_crop(
                    image.markings,
                    crop_rect,
                )
                markings_changed = transformed_markings != image.markings
                image.markings = transformed_markings
                image.crop = None
                image.target_dimension = None
                image.thumbnail = None
                image.thumbnail_qimage = None
                self._invalidate_thumbnail_cache_for_image(
                    image,
                    crops=(previous_crop,),
                )
                source_model.write_meta_to_disk(image, notify=False)
                source_model.refresh_image_after_file_change(
                    image,
                    dimensions=(crop_rect.width(), crop_rect.height()),
                    refresh_filter=markings_changed,
                )
                if current_path is not None and Path(image.path) == current_path:
                    current_image_was_applied = True
            else:
                failures.append(message)
            progress.setValue(position)

        progress.close()
        current_image_was_applied = bool(succeeded and current_image_was_applied)
        current_index = (
            QPersistentModelIndex(current_proxy_index)
            if current_image_was_applied
            and current_proxy_index.isValid()
            else None
        )
        if current_image_was_applied:
            # Remove graphics owned by the replaced image before repainting
            # the current viewer. Other images are updated in-place above.
            self._clear_marking_items_from_scene()
            self._clear_hud_crop_if_alive()
            self.accept_crop_addition.emit(True)

        summary = f'Applied {succeeded} of {target_count} saved crop(s).'
        if canceled:
            summary += '\nThe operation was canceled; files already cropped were kept.'
        if failures:
            visible_failures = '\n'.join(f'• {failure}' for failure in failures[:10])
            summary += f'\n\n{len(failures)} failure(s):\n{visible_failures}'
            if len(failures) > 10:
                summary += f'\n• …and {len(failures) - 10} more.'

        if failures:
            QMessageBox.warning(self, 'Folder Crop Completed with Errors', summary)
        else:
            QMessageBox.information(
                self,
                'Folder Crop Canceled' if canceled else 'Folder Crop Complete',
                summary,
            )
        if current_index is not None:
            QTimer.singleShot(0, lambda index=current_index: self.load_image(index))

    @Slot()
    def apply_crop_to_file(self):
        """Apply the crop directly to the file (destructive operation with backup)."""
        from PySide6.QtWidgets import QMessageBox
        from pathlib import Path
        from utils.crop_applier import apply_crop

        # Check if we have a crop defined
        if not self.crop_marking:
            QMessageBox.warning(self, "No Crop", "No crop marking defined for this image/video.")
            return

        # Get current image
        current_index, source_model, image = self.get_live_image_context()
        if source_model is None or image is None:
            QMessageBox.warning(self, "No Image", "The current image is no longer available.")
            self._clear_marking_items_from_scene()
            return
        try:
            crop_item = self.crop_marking
            if crop_item is None or crop_item.scene() is not self.scene:
                crop_item = next(
                    (
                        item for item in self.scene.items()
                        if isinstance(item, MarkingItem)
                        and item.rect_type == ImageMarking.CROP
                    ),
                    None,
                )
            if crop_item is None:
                raise RuntimeError('crop marking is no longer available')
            self.crop_marking = crop_item
            crop_rect = crop_item.rect().toRect()
        except RuntimeError:
            self._clear_marking_items_from_scene()
            QMessageBox.warning(self, "No Crop", "The crop marking is no longer available.")
            return

        # Warning dialog
        file_type = "video" if image.is_video else "image"
        reply = QMessageBox.question(
            self, "Apply Crop - Destructive Operation",
            f"This will PERMANENTLY crop the {file_type} file to {crop_rect.width()}x{crop_rect.height()}.\n\n"
            f"The original will be saved as:\n{image.path.name}.backup\n\n"
            f"⚠️  This modifies your working directory, not an export.\n"
            f"💡 Tip: Use File → Export for non-destructive workflows.\n\n"
            f"Continue?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )

        if reply != QMessageBox.Yes:
            return

        # Save undo snapshot before editing (for both images and videos)
        undo_saved = False
        try:
            parent = self.parent()
            while parent:
                if hasattr(parent, 'video_editing_controller'):
                    parent.video_editing_controller._save_undo_snapshot(
                        Path(image.path),
                        f"Crop to {crop_rect.width()}x{crop_rect.height()}"
                    )
                    undo_saved = True
                    break
                parent = parent.parent()
        except Exception as e:
            print(f"Warning: Failed to save undo snapshot for crop: {e}")

        # Apply the crop
        success, message = apply_crop(Path(image.path), crop_rect)

        if success:
            QMessageBox.information(self, "Success", message)
            # Clear the crop marking from metadata (since it's now applied)
            previous_crop = image.crop
            transformed_markings = transform_markings_for_crop(
                image.markings,
                crop_rect,
            )
            markings_changed = transformed_markings != image.markings
            image.markings = transformed_markings
            image.crop = None
            image.target_dimension = None
            image.thumbnail = None
            image.thumbnail_qimage = None
            self._invalidate_thumbnail_cache_for_image(
                image,
                crops=(previous_crop,),
            )
            source_model.write_meta_to_disk(image, notify=False)
            source_model.refresh_image_after_file_change(
                image,
                dimensions=(crop_rect.width(), crop_rect.height()),
                refresh_filter=markings_changed,
            )
            # Replace only the current viewer image; the list model receives a
            # targeted dataChanged notification instead of a folder reload.
            self._clear_marking_items_from_scene()
            self._clear_hud_crop_if_alive()
            self.accept_crop_addition.emit(True)
            QTimer.singleShot(0, lambda index=current_index: self.load_image(index))
        else:
            QMessageBox.critical(self, "Error", message)
