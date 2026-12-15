"""Live application skins for the window chrome and dock panels."""

from collections.abc import Callable
from dataclasses import dataclass
import re

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication, QDockWidget, QTabBar, QWidget
from shiboken6 import isValid

from .compact_application import CompactDockButtons, CompactWindowStyle, apply_compact_header, compact_stylesheet


@dataclass(frozen=True)
class ApplicationSkin:
    name: str
    stylesheet: Callable[[str, float, QPalette], str] | None = None


APPLICATION_SKINS = {
    'original': ApplicationSkin('Original'),
    'compact': ApplicationSkin('Compact', compact_stylesheet),
}
DEFAULT_APPLICATION_SKIN = 'compact'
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
    return skin_id if skin_id in APPLICATION_SKINS else DEFAULT_APPLICATION_SKIN


def set_panel_layout(layout, margins, spacing, *, scale=1.0, compact_margins=(8, 4, 8, 6)):
    """Remember the panel's own spacing, including changes made by its zoom controls."""
    widget = layout.parentWidget()
    widget._panel_layout_metrics = (margins, spacing, scale, compact_margins)
    _apply_panel_layout(widget, active_application_skin())


def _apply_panel_layout(widget, skin_id):
    margins, spacing, scale, compact_margins = widget._panel_layout_metrics
    if skin_id == 'compact':
        margins = tuple(round(value * scale) for value in compact_margins)
        compact_spacing = max(4, round(6 * scale))
        spacing = compact_spacing if spacing < 0 else min(spacing, compact_spacing)
    widget.layout().setContentsMargins(*margins)
    widget.layout().setSpacing(spacing)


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
    # Keep the scrollbar hit area independent of panel and text zoom. Local
    # scrollbar rules take precedence over styles inherited from a dock.
    if skin.stylesheet is not None and (dock or 'QScrollBar' in original or surface == 'filter-popup'):
        stylesheet += '\n' + skin.stylesheet('scrollbars', 1.0, palette)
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
        self._compact_style = None
        self._dock_buttons = CompactDockButtons(self)
        self.changed.connect(self._refresh_headers)
        settings.change.connect(self._setting_changed)
        for dock in window.findChildren(QDockWidget, options=Qt.FindChildOption.FindDirectChildrenOnly):
            self.prepare_dock(dock)
        window.installEventFilter(self)
        self._apply(settings.value(_SETTINGS_KEY, DEFAULT_APPLICATION_SKIN, type=str))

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
        if hasattr(dock, 'header_actions'):
            dock.topLevelChanged.connect(self._header_state_changed)
        if self.current_id is not None:
            _apply_stylesheet(dock, APPLICATION_SKINS[self.current_id])

    @staticmethod
    def _prepare_dock_tabs(tabs):
        # Qt owns and reuses the dock bars. Their Python wrappers can be recreated.
        original = tabs.property('originalDockTabStyle')
        if original is None:
            original = tabs.styleSheet()
            tabs.setProperty('originalDockTabStyle', original)
            tabs.setProperty('originalDockTabBase', tabs.drawBase())
        tabs.setDrawBase(active_application_skin() != 'compact' and tabs.property('originalDockTabBase'))
        set_skin_stylesheet(tabs, original, 'dock-tabs')

    @Slot(bool)
    def _header_state_changed(self, floating):
        apply_compact_header(self.sender(), self.current_id == 'compact', floating)

    @Slot(str)
    def _refresh_headers(self, skin_id):
        for dock in self.window.findChildren(QDockWidget):
            if hasattr(dock, 'header_actions'):
                apply_compact_header(dock, skin_id == 'compact', dock.isFloating())
            if dock.property('skinNativeDockTitle') or hasattr(dock, 'header_actions'):
                self._dock_buttons.apply(dock, skin_id == 'compact')

    def eventFilter(self, obj, event):
        if obj is self.window:
            if self.current_id == 'compact':
                kind = event.type()
                if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
                    if event.button() == Qt.MouseButton.LeftButton:
                        self._compact_style.separator_pressed = kind == QEvent.Type.MouseButtonPress
                        obj.update()
                elif kind in (QEvent.Type.UngrabMouse, QEvent.Type.WindowDeactivate, QEvent.Type.Hide):
                    self._compact_style.separator_pressed = False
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
            skin_id = DEFAULT_APPLICATION_SKIN
        if skin_id == self.current_id:
            return
        self.current_id = skin_id
        if skin_id == 'compact':
            if self._compact_style is None:
                # QProxyStyle takes ownership of its base. Give it a private copy.
                self._compact_style = CompactWindowStyle(self.window.style().name())
                self._compact_style.setParent(self)
            self._compact_style.separator_pressed = False
            self.window.setStyle(self._compact_style)
        elif self._compact_style is not None:
            self.window.setStyle(None)
        QApplication.instance().setProperty(_APP_PROPERTY, skin_id)
        self._refresh_styles()
        self.changed.emit(skin_id)

    def _refresh_styles(self):
        QApplication.instance().setProperty(_PALETTE_PROPERTY, self.window.palette())
        self.refresh_subtree(self.window)

    def refresh_subtree(self, root):
        skin = APPLICATION_SKINS[self.current_id]
        for widget in (root, *root.findChildren(QWidget)):
            if not isValid(widget):
                continue
            if hasattr(widget, '_panel_layout_metrics'):
                _apply_panel_layout(widget, self.current_id)
            if isinstance(widget, QTabBar) and widget.parentWidget() is self.window:
                self._prepare_dock_tabs(widget)
            elif hasattr(widget, '_application_skin_style'):
                _apply_stylesheet(widget, skin)
