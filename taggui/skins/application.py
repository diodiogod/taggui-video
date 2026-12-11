"""Live application skins for the window chrome and dock panels."""

from collections.abc import Callable
from dataclasses import dataclass
import re

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QDockWidget, QTabBar, QWidget
from shiboken6 import isValid

from .compact_application import compact_stylesheet


@dataclass(frozen=True)
class ApplicationSkin:
    name: str
    stylesheet: Callable[[str, float, QPalette], str] | None = None


APPLICATION_SKINS = {
    'original': ApplicationSkin('Original'),
    'compact': ApplicationSkin('Compact', compact_stylesheet),
}
_SETTINGS_KEY = 'application_skin'
_APP_PROPERTY = 'tagguiApplicationSkin'
_PALETTE_PROPERTY = 'tagguiApplicationSkinPalette'
_ZOOM_DECLARATION = re.compile(
    r'(\b(?:font-size|(?:min-|max-)?height|padding(?:-[a-z]+)?|spacing)\s*:\s*)([^;{}]+)'
)
_LENGTH = re.compile(r'(\d+(?:\.\d+)?)(px|pt)')
_NATIVE_ZOOM_SELECTORS = {
    'browser-header': 'QLabel, QComboBox',
    'browser-filter': 'QLineEdit',
    'browser-tabs': 'QTabBar',
    'caption-title': 'QPushButton',
    'tag-input': 'QLineEdit',
}
_NATIVE_DOCK_CONTROLS = (
    'QLabel', 'QPushButton', 'QToolButton', 'QCheckBox', 'QRadioButton',
    'QLineEdit', 'QComboBox', 'QAbstractSpinBox', 'QGroupBox', 'QTabBar',
    'QTreeView', 'QTableView', 'QHeaderView',
)
_NATIVE_DOCK_ZOOM = ', '.join((
    'QDockWidget',
    *(f'QWidget[skinRole="{role}"] {control}'
      for role in ('dock-body', 'dock-header', 'browser-footer')
      for control in _NATIVE_DOCK_CONTROLS),
))


def panel_for_widget(widget):
    """Resolve the dock within the widget's own window."""
    while widget is not None:
        if isinstance(widget, QDockWidget):
            return widget
        if widget.isWindow():
            return None
        widget = widget.parentWidget()
    return None


def panel_zoom_scale(widget):
    return getattr(panel_for_widget(widget), '_panel_zoom_scale', 1.0)


def _zoom_stylesheet(stylesheet, scale):
    if scale == 1.0:
        return stylesheet

    def scale_declaration(match):
        values = _LENGTH.sub(scale_length, match[2])
        return match[1] + values

    def scale_length(match):
        value = float(match[1]) * scale
        return f'{round(value)}px' if match[2] == 'px' else f'{value:g}pt'

    return _ZOOM_DECLARATION.sub(scale_declaration, stylesheet)


def active_application_skin():
    app = QApplication.instance()
    skin_id = app.property(_APP_PROPERTY) if app is not None else None
    return skin_id if skin_id in APPLICATION_SKINS else 'original'


def set_skin_stylesheet(widget, original, surface='panel', *, scale=1.0):
    """Keep a panel's current original style alongside its skin layer."""
    widget._application_skin_style = (original, surface, scale)
    _apply_stylesheet(widget, APPLICATION_SKINS[active_application_skin()])


def _apply_stylesheet(widget, skin):
    original, surface, skin_scale = widget._application_skin_style
    stylesheet = original
    dock = isinstance(widget, QDockWidget) and widget.property('skinNativeDockTitle') is not None
    scale = panel_zoom_scale(widget)
    chrome = ''
    override = ''
    app = QApplication.instance()
    if skin.stylesheet is not None:
        palette = app.property(_PALETTE_PROPERTY)
        if not isinstance(palette, QPalette):
            palette = app.palette()
        chrome = skin.stylesheet('dock-chrome', 1.0, palette) if dock else ''
        override = skin.stylesheet(surface, skin_scale, palette) if surface else ''
    elif scale != 1.0:
        selector = _NATIVE_DOCK_ZOOM if dock and not original else _NATIVE_ZOOM_SELECTORS.get(surface)
        if selector:
            # After unpolishing Compact, some controls resolve their font from the app.
            font = app.font()
            size = f'{font.pointSizeF():g}pt' if font.pointSizeF() > 0 else f'{font.pixelSize()}px'
            override = f'{selector} {{ font-size: {size}; }}'
    if chrome or override:
        # Qt also accepts bare declarations as a widget stylesheet.
        stylesheet = f'* {{ {original} }}' if original and '{' not in original else original
        stylesheet = '\n'.join(filter(None, (stylesheet, chrome, override)))
    stylesheet = _zoom_stylesheet(stylesheet, scale)
    if widget.styleSheet() != stylesheet:
        widget.setStyleSheet(stylesheet)
    if dock and widget.widget() is not None:
        body = widget.widget()
        styled = bool(chrome) or body._original_skin_background
        body.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, styled)
        body.update()


class ApplicationSkinController(QObject):
    changed = Signal(str)

    def __init__(self, window, settings):
        super().__init__(window)
        self.window = window
        self.settings = settings
        self.current_id = None
        settings.change.connect(self._setting_changed)
        for dock in window.findChildren(QDockWidget, options=Qt.FindChildOption.FindDirectChildrenOnly):
            self.prepare_dock(dock)
        for tabs in window.findChildren(QTabBar, options=Qt.FindChildOption.FindDirectChildrenOnly):
            self._prepare_dock_tabs(tabs)
        window.installEventFilter(self)
        self._apply(settings.value(_SETTINGS_KEY, 'original', type=str))

    def prepare_dock(self, dock):
        """Apply chrome on the dock itself so Qt leaves the menu and toolbars alone."""
        dock.setProperty('skinNativeDockTitle', dock.titleBarWidget() is None)
        body = dock.widget()
        if body is not None:
            if body.property('skinRole') is None:
                body.setProperty('skinRole', 'dock-body')
            body._original_skin_background = body.testAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        if not hasattr(dock, '_application_skin_style'):
            dock._application_skin_style = (dock.styleSheet(), None, 1.0)
        if self.current_id is not None:
            _apply_stylesheet(dock, APPLICATION_SKINS[self.current_id])

    @staticmethod
    def _prepare_dock_tabs(tabs):
        if not hasattr(tabs, '_application_skin_style'):
            set_skin_stylesheet(tabs, tabs.styleSheet(), 'dock-tabs')

    def eventFilter(self, obj, event):
        if obj is self.window:
            if event.type() == QEvent.Type.ChildPolished:
                child = event.child()
                if isinstance(child, QTabBar):
                    self._prepare_dock_tabs(child)
            elif event.type() == QEvent.Type.PaletteChange and self.current_id not in (None, 'original'):
                QTimer.singleShot(0, self, self._refresh_styles)
        return False

    @Slot(str)
    def select(self, skin_id):
        if skin_id in APPLICATION_SKINS and skin_id != self.current_id:
            self.settings.setValue(_SETTINGS_KEY, skin_id)

    @Slot(str, object)
    def _setting_changed(self, key, value):
        if key == _SETTINGS_KEY:
            self._apply(value)

    def _apply(self, skin_id):
        if not isinstance(skin_id, str) or skin_id not in APPLICATION_SKINS:
            skin_id = 'original'
        if skin_id == self.current_id:
            return
        self.current_id = skin_id
        QApplication.instance().setProperty(_APP_PROPERTY, skin_id)
        self._refresh_styles()
        self.changed.emit(skin_id)

    def _refresh_styles(self):
        QApplication.instance().setProperty(_PALETTE_PROPERTY, self.window.palette())
        self.refresh_subtree(self.window)

    def refresh_subtree(self, root):
        skin = APPLICATION_SKINS[self.current_id]
        for widget in (root, *root.findChildren(QWidget)):
            if isValid(widget) and hasattr(widget, '_application_skin_style'):
                _apply_stylesheet(widget, skin)
