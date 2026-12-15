import sys
from contextlib import contextmanager
from dataclasses import dataclass
from weakref import WeakKeyDictionary

from PySide6.QtCore import (
    QAbstractNativeEventFilter, QCoreApplication, QEasingCurve, QEvent, QLineF,
    QObject, QPoint, QPointF, QPropertyAnimation, QRect, QRectF, QSize, QSizeF,
    Signal, Slot, Qt, QTimer, QVariantAnimation,
)
from PySide6.QtGui import (
    QColor, QCursor, QLinearGradient, QMouseEvent, QMoveEvent, QPainter,
    QPainterPath, QPen, QRadialGradient,
)
from PySide6.QtWidgets import QApplication, QDockWidget, QRubberBand, QStyle, QWidget
from shiboken6 import isValid

if sys.platform == 'win32':
    from ctypes.wintypes import MSG

    import win32api
    import win32con


DOCK_DWELL_MS = 325
DOCK_SWITCH_MS = 250
DOCK_EDGE_ZONE = 14
DOCK_TAB_ZONE = 48
_GUIDE_REACH = 80
_DOCK_ACCENT = QColor('#58b7f7')

_MOUSE = Qt.MouseButton.LeftButton
_NO_AREAS = Qt.DockWidgetArea.NoDockWidgetArea
_NO_MODIFIERS = Qt.KeyboardModifier.NoModifier
_SIDES = (
    Qt.DockWidgetArea.LeftDockWidgetArea,
    Qt.DockWidgetArea.RightDockWidgetArea,
    Qt.DockWidgetArea.TopDockWidgetArea,
    Qt.DockWidgetArea.BottomDockWidgetArea,
)


@dataclass(frozen=True)
class _DockTarget:
    zone: QRect
    side: Qt.DockWidgetArea | None = None

    def distance_squared(self, point):
        dx = max(self.zone.left() - point.x(), point.x() - self.zone.right(), 0)
        dy = max(self.zone.top() - point.y(), point.y() - self.zone.bottom(), 0)
        return dx * dx + dy * dy


def _edge_targets(rect, allowed):
    width = min(DOCK_EDGE_ZONE, rect.width())
    height = min(DOCK_EDGE_ZONE, rect.height())
    zones = (
        QRect(rect.left(), rect.top(), width, rect.height()),
        QRect(rect.right() - width + 1, rect.top(), width, rect.height()),
        QRect(rect.left(), rect.top(), rect.width(), height),
        QRect(rect.left(), rect.bottom() - height + 1, rect.width(), height),
    )
    return [_DockTarget(zone, side) for side, zone in zip(_SIDES, zones)
            if allowed & side and zone.isValid()]


@dataclass
class _DockDrag:
    dock: QDockWidget
    press: QPoint
    position: QPoint
    areas: Qt.DockWidgetArea
    native_offset: QPoint | None
    hovering: bool = False
    preview_shown: bool = False
    ending: bool = False


class _DockOverlay(QWidget):
    def __init__(self, window):
        super().__init__(window, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.WindowTransparentForInput
                         | Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)


class _DockGuides(_DockOverlay):
    def __init__(self, window):
        super().__init__(window)
        self._target = None
        self._pointer = QPoint()
        self._strength = 0.0
        self._trail_origin = None
        self._trail_fade = QVariantAnimation(self)
        self._trail_fade.setStartValue(1.0)
        self._trail_fade.setEndValue(0.0)
        self._trail_fade.setDuration(140)
        self._trail_fade.valueChanged.connect(lambda _: self.update())

    def show_target(self, workspace, target, pointer, strength):
        if (target, pointer, strength) != (self._target, self._pointer, self._strength):
            self._trail_fade.stop()
            self._trail_origin = None
            if self.isVisible() and target == self._target and target.side is not None:
                self._trail_origin = (self._pointer, self._strength)
                self._trail_fade.start()
            self._target = target
            self._pointer = pointer
            self._strength = strength
            self.update()
        if self.geometry() != workspace:
            self.setGeometry(workspace)
        if self.isHidden():
            self.show()
            self.raise_()

    def hideEvent(self, event):
        self._trail_fade.stop()
        self._trail_origin = None
        super().hideEvent(event)

    def paintEvent(self, event):
        if self._target is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        zone = self._target.zone.translated(-self.pos())
        if self._target.side is None:
            self._paint_tabs(painter, zone)
        else:
            self._paint_edge(painter, zone, self._pointer - self.pos())

    def _color(self, alpha):
        color = QColor(_DOCK_ACCENT)
        color.setAlpha(round(alpha * self._strength))
        return color

    def _paint_edge(self, painter, zone, pointer):
        side = self._target.side
        if side in (Qt.DockWidgetArea.LeftDockWidgetArea, Qt.DockWidgetArea.RightDockWidgetArea):
            x = zone.left() + 1 if side == Qt.DockWidgetArea.LeftDockWidgetArea else zone.right() - 1
            start, end = QPointF(x, zone.top()), QPointF(x, zone.bottom())
            center = QPointF(x, min(max(pointer.y(), zone.top()), zone.bottom()))
            spread = QPointF(0, 66)
        else:
            y = zone.top() + 1 if side == Qt.DockWidgetArea.TopDockWidgetArea else zone.bottom() - 1
            start, end = QPointF(zone.left(), y), QPointF(zone.right(), y)
            center = QPointF(min(max(pointer.x(), zone.left()), zone.right()), y)
            spread = QPointF(66, 0)
        edge = QLineF(start, end)
        for width, alpha in ((9, 55), (4, 112), (2, 248)):
            gradient = QLinearGradient(center - spread, center + spread)
            gradient.setColorAt(0.0, self._color(0))
            gradient.setColorAt(0.28, self._color(alpha * 0.35))
            gradient.setColorAt(0.5, self._color(alpha))
            gradient.setColorAt(0.72, self._color(alpha * 0.35))
            gradient.setColorAt(1.0, self._color(0))
            painter.setPen(QPen(gradient, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
            painter.drawLine(edge)
        self._paint_edge_lights(painter, edge, zone, pointer)

    @staticmethod
    def _light_positions(edge, zone, pointer, strength):
        start = 3
        end = edge.length() - start
        offset = pointer.x() - edge.x1() if edge.dx() else pointer.y() - edge.y1()
        if zone.contains(pointer):
            return (min(max(offset, start), end),)

        gap = 4
        anchor = min(max(offset, start + gap), end - gap)
        progress = strength ** 2 * (3 - 2 * strength)
        spread = 0.6 * (1 - progress)
        first = anchor - gap
        second = anchor + gap
        return (
            first + (start - first) * spread,
            second + (end - second) * spread,
        )

    def _paint_edge_lights(self, painter, edge, zone, pointer):
        length = edge.length()
        if length < 14:
            return
        positions = self._light_positions(edge, zone, pointer, self._strength)
        opacity = self._strength ** 0.5
        if self._trail_origin is not None and self._trail_fade.currentValue() > 0:
            old_pointer, old_strength = self._trail_origin
            previous = self._light_positions(edge, zone, old_pointer - self.pos(), old_strength)
            if len(previous) == len(positions):
                trail_color = QColor(_DOCK_ACCENT)
                trail_color.setAlphaF(0.8 * opacity * self._trail_fade.currentValue())
                for old, position in zip(previous, positions):
                    self._paint_light_trail(painter, edge, position, old, trail_color)

        painter.setPen(Qt.PenStyle.NoPen)
        halo_color = QColor(_DOCK_ACCENT)
        halo_color.setAlphaF(0.7 * opacity)
        core_color = halo_color.lighter(140)
        core_color.setAlphaF(0.96 * opacity)
        radius = 2.5 if len(positions) == 1 else 2
        for position in positions:
            point = edge.pointAt(position / length)
            halo = QRadialGradient(point, 5)
            halo.setColorAt(0, halo_color)
            halo.setColorAt(1, self._color(0))
            painter.setBrush(halo)
            painter.drawEllipse(point, 5, 5)
            painter.setBrush(core_color)
            painter.drawEllipse(point, radius, radius)

    def _paint_light_trail(self, painter, edge, position, previous, color):
        travel = position - previous
        if abs(travel) < 0.25:
            return
        length = edge.length()
        # Cap the streak so fast movement doesn't light up the whole divider.
        tail_offset = min(max(2.5 * travel, -24), 24)
        tail_position = min(max(position - tail_offset, 3), length - 3)
        tail = edge.pointAt(tail_position / length)
        head = edge.pointAt(position / length)
        gradient = QLinearGradient(tail, head)
        gradient.setColorAt(0.0, self._color(0))
        for width, opacity in ((7, 0.34), (3, 1.0)):
            head_color = QColor(color)
            head_color.setAlphaF(color.alphaF() * opacity)
            gradient.setColorAt(1.0, head_color)
            painter.setPen(QPen(gradient, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.FlatCap))
            painter.drawLine(QLineF(tail, head))

    def _paint_tabs(self, painter, zone):
        painter.translate(zone.center())
        painter.scale(min(1.0, zone.width() / 40), min(1.0, zone.height() / 36))
        back = QPainterPath(QPointF(-10, -5))
        back.lineTo(-10, -12)
        back.quadTo(-10, -14, -8, -14)
        back.lineTo(17, -14)
        back.quadTo(19, -14, 19, -12)
        back.lineTo(19, 3)
        back.quadTo(19, 5, 17, 5)
        back.lineTo(12, 5)
        back.moveTo(-10, -8)
        back.lineTo(19, -8)
        painter.setPen(QPen(self._color(145), 1))
        painter.drawPath(back)

        painter.setBrush(self._color(16))
        painter.setPen(QPen(self._color(230), 1.5))
        painter.drawRoundedRect(QRectF(-17, -5, 29, 19), 2, 2)
        painter.drawLine(QLineF(-17, 1, 12, 1))
        painter.drawLine(QLineF(-6, -5, -6, 1))


class _DockPreview(_DockOverlay):
    def __init__(self, window):
        super().__init__(window)
        self._pulse = QVariantAnimation(self, duration=200)
        self._pulse.setStartValue(105)
        self._pulse.setEndValue(55)
        self._pulse.valueChanged.connect(lambda _: self.update())

    def show_rect(self, rect, *, switching):
        if switching and rect != self.geometry():
            self._pulse.stop()
            self._pulse.start()
        self.setGeometry(rect)
        self.show()
        self.raise_()

    def paintEvent(self, event):
        painter = QPainter(self)
        color = QColor(_DOCK_ACCENT)
        painter.setPen(QPen(color, 3))
        color.setAlpha(self._pulse.currentValue() if self._pulse.state() == QVariantAnimation.Running else 55)
        painter.setBrush(color)
        painter.drawRect(self.rect().adjusted(2, 2, -3, -3))


class _WindowsDockInput(QAbstractNativeEventFilter):
    def __init__(self, controller):
        super().__init__()
        self.controller = controller

    @staticmethod
    def button_held():
        key = win32con.VK_LBUTTON
        if win32api.GetSystemMetrics(win32con.SM_SWAPBUTTON):
            key = win32con.VK_RBUTTON
        return bool(win32api.GetAsyncKeyState(key) & 0x8000)

    def nativeEventFilter(self, event_type, message):
        if event_type != b'windows_generic_MSG':
            return False, 0
        msg = MSG.from_address(int(message))
        if msg.message == win32con.WM_NCLBUTTONDOWN:
            dock = QWidget.find(msg.hWnd)
            if self.controller.owns(dock) and dock.isFloating():
                self.controller._stop_floating_resize(dock)
                if msg.wParam == win32con.HTCAPTION:
                    self.controller.native_press(dock)
        elif msg.message in (win32con.WM_MOVING, win32con.WM_EXITSIZEMOVE):
            drag = self.controller.drag
            if (drag is not None and drag.native_offset is not None
                    and isValid(drag.dock) and msg.hWnd == drag.dock.effectiveWinId()):
                if msg.message == win32con.WM_MOVING:
                    self.controller.pointer_moved(QCursor.pos())
                else:
                    self.controller.native_release(cancel=self.button_held())
        return False, 0


class DockDragController(QObject):
    """Gate Qt's own dock insertion preview on a deliberate pointer dwell."""

    floating_drag_finished = Signal(QDockWidget)

    def __init__(self, window, settings):
        super().__init__(window)
        self.window = window
        self._settings = settings
        self.drag: _DockDrag | None = None
        self._settled_floating = WeakKeyDictionary()
        self._docked_sizes = WeakKeyDictionary()
        self._floating_resizes = WeakKeyDictionary()
        self._restoring_layout = False
        self._pending_size_writes = {}
        self._save_sizes = QTimer(self, singleShot=True, interval=250)
        self._save_sizes.timeout.connect(self.flush_floating_sizes)
        self._guides = None
        self._preview = None
        self._replaying = False
        self._guide_update = QTimer(self, singleShot=True, interval=16)
        self._guide_update.timeout.connect(self._show_guides)
        self._dwell = QTimer(self, singleShot=True)
        # Qt animates the insertion after release. Allow the final debounced
        # thumbnail layout to run before automatic column snapping resumes.
        self._drop_settling = QTimer(self, singleShot=True, interval=500)
        self._dwell.setTimerType(Qt.TimerType.PreciseTimer)
        self._dwell.timeout.connect(self._show_preview)
        self._native_poll = QTimer(self, interval=16)
        self._native_poll.timeout.connect(self._poll_native_pointer)
        self._app = QApplication.instance()
        self._windows = None
        platform = self._app.platformName()
        if sys.platform == 'win32' and platform == 'windows':
            self._windows = _WindowsDockInput(self)
            self._app.installNativeEventFilter(self._windows)
            self.destroyed.connect(
                lambda _obj=None, app=self._app, native=self._windows:
                    app.removeNativeEventFilter(native)
            )
        # Wayland hands Qt dock drags to the compositor. Cocoa has a separate
        # native move loop. Leave those paths with their platform defaults.
        self._guide_drag_enabled = platform != 'cocoa' and not platform.startswith('wayland')
        self._app.installEventFilter(self)
        for dock in window.findChildren(QDockWidget, options=Qt.FindChildOption.FindDirectChildrenOnly):
            self._watch_floating_size(dock)

    def owns(self, dock):
        return isinstance(dock, QDockWidget) and dock.parentWidget() is self.window

    @contextmanager
    def restoring_layout(self):
        was_restoring = self._restoring_layout
        self._restoring_layout = True
        for dock in tuple(self._floating_resizes):
            self._stop_floating_resize(dock)
        try:
            yield
        finally:
            self._restoring_layout = was_restoring

    def _watch_floating_size(self, dock):
        if dock not in self._settled_floating:
            self._settled_floating[dock] = dock.isFloating()
            dock.topLevelChanged.connect(self._floating_changed)

    @Slot(bool)
    def _floating_changed(self, floating):
        dock = self.sender()
        if not self.owns(dock):
            return
        if not floating:
            self._stop_floating_resize(dock)
        restore_size = floating and dock.isVisible() and not self._restoring_layout
        self._settled_floating[dock] = floating and not restore_size
        if restore_size and (self.drag is None or self.drag.dock is not dock):
            # Qt still has window flags and layout work to finish during the signal.
            QTimer.singleShot(0, self, lambda: self._settle_floating_size(dock))

    @staticmethod
    def _floating_size_key(dock):
        name = dock.objectName()
        return f'floating_panel_sizes/{name}' if name else None

    @staticmethod
    def _available_floating_size(dock):
        screen = dock.screen()
        if screen is None:
            return QSize()
        return screen.availableGeometry().size() - (dock.frameSize() - dock.size())

    def _remember_floating_size(self, dock):
        if (self._restoring_layout or not dock.isVisible() or not dock.isFloating()
                or dock.isMaximized() or dock.isMinimized() or dock.isFullScreen()
                or dock in self._floating_resizes
                or (self.drag is not None and self.drag.dock is dock)):
            return
        key = self._floating_size_key(dock)
        available = self._available_floating_size(dock)
        if key and not available.isEmpty() and not dock.size().isEmpty():
            self._pending_size_writes[key] = QSizeF(
                dock.width() / available.width(),
                dock.height() / available.height(),
            )
            self._save_sizes.start()

    def flush_floating_sizes(self):
        self._save_sizes.stop()
        pending, self._pending_size_writes = self._pending_size_writes, {}
        for key, size in pending.items():
            self._settings.setValue(key, size)

    def _settle_floating_size(self, dock, *, dragged=False):
        if (not isValid(dock) or not self.owns(dock) or not dock.isFloating()
                or self._settled_floating.get(dock) is not False or self._restoring_layout
                or (self.drag is not None and self.drag.dock is dock)):
            return
        key = self._floating_size_key(dock)
        proportion = self._pending_size_writes.get(key)
        if proportion is None and key:
            proportion = self._settings.value(key)
        available = self._available_floating_size(dock)
        if not isinstance(proportion, QSizeF) or not proportion.isValid() or proportion.isEmpty():
            self._remember_floating_size(dock)
        elif not available.isEmpty():
            size = QSize(
                round(available.width() * min(proportion.width(), 1.0)),
                round(available.height() * min(proportion.height(), 1.0)),
            )
            start = dock.size() if dragged else self._docked_sizes.get(dock, dock.size())
            self._resize_floating(dock, start.boundedTo(available), size)
        self._settled_floating[dock] = True

    def _resize_floating(self, dock, start, size):
        duration = dock.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration, None, dock)
        if not self.window.isAnimated() or duration <= 0 or start == size:
            dock.resize(size)
            return
        animation = QPropertyAnimation(dock, b'size', dock)
        animation.setDuration(duration)
        animation.setEasingCurve(QEasingCurve.Type.InOutQuad)
        animation.setStartValue(start)
        animation.setEndValue(size)
        animation.finished.connect(self._floating_resize_finished)
        self._floating_resizes[dock] = animation
        animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

    def _stop_floating_resize(self, dock):
        animation = self._floating_resizes.pop(dock, None)
        if animation is not None and isValid(animation):
            animation.stop()

    @Slot()
    def _floating_resize_finished(self):
        animation = self.sender()
        dock = animation.targetObject()
        if self._floating_resizes.get(dock) is animation:
            self._floating_resizes.pop(dock)

    def _begin(self, dock, position, native_offset=None):
        if not dock.features() & QDockWidget.DockWidgetFeature.DockWidgetMovable:
            return False
        if self.drag is not None:
            self.cancel()
        self.drag = _DockDrag(dock, position, position, dock.allowedAreas(), native_offset)
        dock.setAllowedAreas(_NO_AREAS)
        return True

    def _send(self, dock, event):
        self._replaying = True
        try:
            QCoreApplication.sendEvent(dock, event)
        finally:
            self._replaying = False

    def native_press(self, dock):
        # Windows can move the frame before Qt delivers its queued caption
        # press. Start Qt's dock drag while the actual press is still in it.
        pos = QCursor.pos()
        offset = dock.mapFromGlobal(pos)
        if self._begin(dock, pos, offset):
            self._send(dock, QMouseEvent(
                QEvent.Type.NonClientAreaMouseButtonPress, QPointF(offset),
                QPointF(pos), _MOUSE, _MOUSE, _NO_MODIFIERS,
            ))
            self._native_poll.start()

    def _poll_native_pointer(self):
        if self._windows.button_held():
            self.pointer_moved(QCursor.pos())
        else:
            self.native_release()

    def native_release(self, *, cancel=False):
        if self.drag is None or self.drag.ending:
            return
        drag = self._end_input(QCursor.pos(), cancel=cancel)
        self._native_poll.stop()
        # Let the OS finish the move and Qt finish processing its native
        # message before Qt changes the dock's window flags on insertion.
        QTimer.singleShot(0, self, lambda: self._finish_native(drag))

    def _finish_native(self, drag):
        if self.drag is not drag:
            return
        if isValid(drag.dock):
            self._send(drag.dock, QMouseEvent(
                QEvent.Type.NonClientAreaMouseMove, QPointF(drag.native_offset),
                QPointF(drag.position), Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton, _NO_MODIFIERS,
            ))
        self._finish()

    def _client_title(self, dock, pos):
        title = dock.titleBarWidget()
        if title is not None:
            return title.geometry().contains(pos)
        if dock.isFloating() and not dock.windowFlags() & Qt.WindowType.FramelessWindowHint:
            return False
        content = dock.widget()
        if content is None or not dock.rect().contains(pos):
            return False
        border = 0
        if dock.isFloating():
            border = dock.style().pixelMetric(QStyle.PixelMetric.PM_DockWidgetFrameWidth, None, dock)
        if dock.features() & QDockWidget.DockWidgetFeature.DockWidgetVerticalTitleBar:
            return QRect(border, border, content.geometry().left() - border,
                         dock.height() - 2 * border).contains(pos)
        return QRect(border, border, dock.width() - 2 * border,
                     content.geometry().top() - border).contains(pos)

    def eventFilter(self, obj, event):
        if self._replaying:
            return False
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.NonClientAreaMouseButtonPress,
                    QEvent.Type.Wheel) and self._drop_settling.isActive():
            self._drop_settling.stop()
        if kind in (QEvent.Type.Polish, QEvent.Type.Show, QEvent.Type.Resize) and self.owns(obj):
            self._watch_floating_size(obj)
            if not obj.isFloating():
                self._docked_sizes[obj] = obj.size()
            elif kind == QEvent.Type.Resize and self._settled_floating[obj]:
                self._remember_floating_size(obj)
        elif kind in (QEvent.Type.Hide, QEvent.Type.WindowStateChange,
                      QEvent.Type.MouseButtonPress, QEvent.Type.NonClientAreaMouseButtonPress):
            if self.owns(obj):
                self._stop_floating_resize(obj)
        if not self._guide_drag_enabled:
            return False
        drag = self.drag
        if drag is not None and not drag.ending:
            if (kind == QEvent.Type.Show and drag.hovering
                    and isinstance(obj, QRubberBand) and obj.parentWidget() is self.window
                    and obj.objectName() == 'qt_rubberband'):
                # Qt only shows its insertion indicator after the surrounding
                # docks finish animating into the proposed layout.
                self._sync_preview(obj)
            elif (kind in (QEvent.Type.Resize, QEvent.Type.Move) and not drag.hovering
                  and self._guides is not None and self._guides.isVisible()
                  and (obj is self.window or (obj is not drag.dock and self.owns(obj)))):
                self._queue_guides()
        if drag is not None and kind == QEvent.Type.ApplicationDeactivate:
            self.cancel()
        elif drag is not None and kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.cancel()
        elif kind == QEvent.Type.MouseButtonPress and self.owns(obj):
            if event.button() == _MOUSE and self._client_title(obj, event.position().toPoint()):
                self._begin(obj, event.globalPosition().toPoint())
        elif drag is not None and obj is drag.dock:
            if kind == QEvent.Type.Move and drag.hovering and obj.isFloating():
                # Windows already moved the frame. Only replay a move to Qt's
                # dock layout once the user has paused over the next target.
                return True
            if kind == QEvent.Type.NonClientAreaMouseButtonPress and drag.native_offset is not None:
                return True  # The synchronous Windows caption press was already delivered.
            if kind == QEvent.Type.MouseMove and drag.native_offset is None:
                if event.buttons() & _MOUSE:
                    pos = event.globalPosition().toPoint()
                    delta = pos - drag.position
                    self.pointer_moved(pos)
                    if drag.hovering:
                        # Follow the pointer without asking Qt to pick a new slot.
                        obj.move(obj.pos() + delta)
                        return True
            elif kind == QEvent.Type.MouseButtonRelease and drag.native_offset is None:
                if event.button() == _MOUSE:
                    self._end_input(event.globalPosition().toPoint())
                    QTimer.singleShot(0, self, lambda: self._finish() if self.drag is drag else None)
            elif kind == QEvent.Type.NonClientAreaMouseMove and drag.native_offset is not None:
                if not event.buttons() & _MOUSE:
                    self.native_release()
                return True  # Only the move loop's end may finish the native drag.
        return False

    def preserving_dock_layout(self):
        return self.drag is not None or self._drop_settling.isActive()

    def _inside_preview(self, pos):
        return (self.drag.hovering and self._preview is not None
                and self._preview.isVisible() and self._preview.geometry().contains(pos))

    def pointer_moved(self, pos):
        drag = self.drag
        if drag is None or drag.ending or drag.position == pos:
            return
        drag.position = pos
        # The narrow guide triggers docking. Once expanded, the entire
        # insertion rectangle accepts the drop without another dwell.
        if self._inside_preview(pos):
            self._dwell.start(DOCK_SWITCH_MS)
            return
        self._clear_preview()
        if ((pos - drag.press).manhattanLength() >= QApplication.startDragDistance()
                or drag.native_offset is not None):
            self._queue_guides()
            self._dwell.start(DOCK_DWELL_MS)

    def _queue_guides(self):
        if not self._guide_update.isActive():
            self._guide_update.start()

    def _dock_targets(self, drag):
        window = self.window
        if not window.isVisible() or window.isMinimized() or self._app.activeModalWidget():
            return QRect(), []
        central = window.centralWidget()
        workspace = central.geometry() if central is not None and central.isVisible() else QRect()
        origin = window.mapToGlobal(QPoint())
        targets = []
        occupied = _NO_AREAS
        for dock in window.findChildren(QDockWidget, options=Qt.FindChildOption.FindDirectChildrenOnly):
            if dock is drag.dock or dock.isFloating() or not dock.isVisible():
                continue
            rect = dock.geometry().intersected(window.rect())
            if not rect.isValid():
                continue
            area = window.dockWidgetArea(dock)
            occupied |= area
            workspace = workspace.united(rect)
            if not drag.areas & area:
                continue
            rect.translate(origin)
            targets.extend(_edge_targets(rect, Qt.DockWidgetArea.AllDockWidgetAreas))
            tab_zone = QRect(QPoint(), rect.size().boundedTo(QSize(DOCK_TAB_ZONE, DOCK_TAB_ZONE)))
            tab_zone.moveCenter(rect.center())
            targets.append(_DockTarget(tab_zone))
        workspace.translate(origin)
        return workspace, targets + _edge_targets(workspace, drag.areas & ~occupied)

    def _show_guides(self):
        drag = self.drag
        if drag is None or drag.ending or drag.hovering or not isValid(drag.dock) or not drag.dock.isFloating():
            return
        workspace, targets = self._dock_targets(drag)
        target = min(targets, key=lambda slot: slot.distance_squared(drag.position), default=None)
        distance = target.distance_squared(drag.position) ** .5 if target is not None else _GUIDE_REACH
        if distance >= _GUIDE_REACH:
            if self._guides is not None:
                self._guides.hide()
            return
        if self._guides is None:
            self._guides = _DockGuides(self.window)
        strength = 1 - distance / _GUIDE_REACH
        self._guides.show_target(workspace, target, drag.position, strength)

    def _update_qt_hover(self, drag):
        dock = drag.dock
        if drag.native_offset is not None:
            # QDockWidget's native drag maps the move position plus the press
            # offset back to the global pointer before hit-testing the layout.
            pos = drag.position - drag.native_offset
            event = QMoveEvent(pos, pos)
        else:
            event = QMouseEvent(
                QEvent.Type.MouseMove, QPointF(dock.mapFromGlobal(drag.position)),
                QPointF(drag.position), Qt.MouseButton.NoButton, _MOUSE, _NO_MODIFIERS,
            )
        self._send(dock, event)

    def _show_preview(self):
        drag = self.drag
        if drag is None or not isValid(drag.dock) or not drag.dock.isFloating():
            return
        pressed = (self._windows.button_held() if self._windows is not None
                   else bool(self._app.mouseButtons() & _MOUSE))
        if not pressed:
            return
        pos = QCursor.pos()
        if drag.position != pos:
            self.pointer_moved(pos)
            return
        if not drag.hovering:
            _workspace, targets = self._dock_targets(drag)
            if not any(target.zone.contains(pos) for target in targets):
                return
            drag.dock.setAllowedAreas(drag.areas)
            drag.hovering = True
        self._update_qt_hover(drag)
        indicator = self.window.findChild(QRubberBand, 'qt_rubberband')
        if indicator is not None and indicator.isVisible():
            self._sync_preview(indicator)
        elif self._preview is not None:
            # Qt hides its indicator while animating to the new placement.
            self._preview.hide()

    def _sync_preview(self, indicator):
        # Keep the exact Qt insertion rectangle visible over the dragged panel.
        if self._preview is None:
            self._preview = _DockPreview(self.window)
        if self._guides is not None:
            self._guides.hide()
        rect = QRect(indicator.mapToGlobal(QPoint()), indicator.size())
        self._preview.show_rect(rect, switching=self.drag.preview_shown)
        self.drag.preview_shown = True

    def _clear_preview(self):
        drag = self.drag
        if self._preview is not None:
            self._preview.hide()
        if drag.hovering and isValid(drag.dock):
            drag.hovering = False
            drag.preview_shown = False
            drag.dock.setAllowedAreas(_NO_AREAS)
            self._update_qt_hover(drag)

    def _end_input(self, pos, *, cancel=False):
        drag = self.drag
        drag.ending = True
        self._dwell.stop()
        self._guide_update.stop()
        if self._guides is not None:
            self._guides.hide()
        # A release can arrive before the last move. Also keep a stationary
        # drop on the trigger when Qt places the preview just beside it.
        if (cancel or self._preview is None or not self._preview.isVisible()
                or (drag.position != pos and not self._inside_preview(pos))):
            self._clear_preview()
        elif drag.hovering:
            self._drop_settling.start()
        drag.position = pos
        return drag

    def _finish(self):
        drag, self.drag = self.drag, None
        self._dwell.stop()
        self._native_poll.stop()
        self._guide_update.stop()
        if self._guides is not None:
            self._guides.hide()
        if self._preview is not None:
            self._preview.hide()
        if drag is not None and isValid(drag.dock):
            drag.dock.setAllowedAreas(drag.areas)
            if drag.hovering:
                # The insertion animation may still be running on release.
                self._settled_floating[drag.dock] = False
            else:
                if drag.dock.isFloating():
                    self.floating_drag_finished.emit(drag.dock)
                self._settle_floating_size(drag.dock, dragged=drag.position != drag.press)

    def cancel(self):
        drag = self.drag
        if drag is None:
            return
        self._clear_preview()
        if isValid(drag.dock) and drag.dock.isFloating():
            drag.dock.setFloating(True)  # End Qt's internal drag before restoring its allowed areas.
        self._finish()
