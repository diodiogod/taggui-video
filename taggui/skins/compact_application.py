"""The built-in Compact application skin."""

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette
from PySide6.QtWidgets import QAbstractButton, QProxyStyle, QStyle


FONT = '"Segoe UI", "Inter", "Arial", sans-serif'
MONO = '"Consolas", "Liberation Mono", monospace'
PANEL = 'palette(window)'
SURFACE = 'palette(alternate-base)'
FIELD = 'palette(base)'
BUTTON = 'palette(button)'
HOVER = 'palette(light)'
BORDER = '#505050'
DIVIDER = '#484848'
TEXT = 'palette(text)'
MUTED = 'palette(placeholder-text)'
DISABLED = MUTED
SELECTION_TEXT = '#f4f4f4'
FOCUS = '#78a8e5'
SELECTION = '#345371'
BLUE = '#315c88'
TEAL = '#26685f'
RADIUS = 4
ICONS = (Path(__file__).resolve().parents[1] / 'assets' / 'compact').as_posix()


class CompactDockButtons(QObject):
    """Give Qt and custom title bars the same button geometry and feedback."""

    def apply(self, dock, compact):
        for action in ('float', 'close'):
            native = dock.property('skinNativeDockTitle')
            if native:
                button = dock.findChild(QAbstractButton, f'qt_dockwidget_{action}button')
            else:
                button = dock.header_actions[action]
            if button is None:
                continue
            if compact:
                if native:
                    button._original_limits = (button.minimumSize(), button.maximumSize())
                    button.setFixedSize(22, 22)
                button.installEventFilter(self)
            else:
                button.removeEventFilter(self)
            if not compact and hasattr(button, '_original_limits'):
                minimum, maximum = button._original_limits
                button.setMinimumSize(minimum)
                button.setMaximumSize(maximum)
                del button._original_limits
            button.update()

    def eventFilter(self, button, event):
        if event.type() != QEvent.Type.Paint:
            return False
        with QPainter(button) as painter:
            if button.isDown() or button.underMouse() or button.hasFocus():
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(QColor(FOCUS) if button.hasFocus() else Qt.PenStyle.NoPen)
                if button.isDown() or button.underMouse():
                    painter.setBrush(QColor(128, 128, 128, 100 if button.isDown() else 60))
                painter.drawRoundedRect(button.rect().toRectF().adjusted(.5, .5, -.5, -.5), 4, 4)
            button.icon().paint(painter, button.rect().adjusted(5, 5, -5, -5))
        return True


class CompactWindowStyle(QProxyStyle):
    """Draw the divider inside Qt's existing draggable separator."""

    separator_pressed = False

    def drawPrimitive(self, element, option, painter, widget=None):
        if element != QStyle.PrimitiveElement.PE_IndicatorDockWidgetResizeHandle:
            return super().drawPrimitive(element, option, painter, widget)
        rect = option.rect
        hovered = not self.separator_pressed and option.state & QStyle.StateFlag.State_MouseOver
        if rect.width() > rect.height():
            line = QRect(rect.left(), rect.center().y(), rect.width(), 1)
        elif hovered:
            line = QRect(rect.center().x(), rect.top(), 1, rect.height())
        else:
            return
        painter.fillRect(line, QColor(FOCUS if hovered else DIVIDER))


def apply_compact_header(dock, compact, floating):
    """Keep the same interactive controls when switching skins or detaching a dock."""
    if not compact and not hasattr(dock, '_original_header_layout'):
        return
    header = dock._title_widget.layout()
    body = dock.widget().layout()
    image_tags = dock.objectName() == 'image_tags_editor'
    if not hasattr(dock, '_original_header_layout'):
        dock._original_header_layout = (header.contentsMargins(), header.spacing(),
                                        body.contentsMargins(), body.spacing())
    margins, spacing, body_margins, body_spacing = dock._original_header_layout
    if compact:
        if image_tags and floating:
            header.setContentsMargins(0, 0, 0, 0)
        else:
            header.setContentsMargins(6, 2, 4, 2)
        header.setSpacing(2)
        body.setContentsMargins(8, 5 if floating else 3, 8, 6)
        body.setSpacing(5)
    else:
        header.setContentsMargins(margins)
        header.setSpacing(spacing)
        body.setContentsMargins(body_margins)
        body.setSpacing(body_spacing)
        del dock._original_header_layout
    dock._title_widget.controls.setSpacing(header.spacing())
    for action, button in dock.header_actions.items():
        if not hasattr(button, '_original_header_style'):
            button._original_header_style = (button.text(), button.icon(), button.iconSize(),
                                             button.maximumSize(), button.styleSheet())
        text, icon, size, maximum, style = button._original_header_style
        if compact:
            name = 'dock' if action == 'float' and floating else action
            button.setText('')
            button.setIcon(QIcon(f'{ICONS}/{name}.svg'))
            button.setIconSize(QSize(12, 12) if action in ('float', 'close') else QSize(14, 14))
            button.setMaximumSize(22, 22)
            button.setStyleSheet(_HEADER_ACTION)
        else:
            button.setStyleSheet(style)
            button.setMaximumSize(maximum)
            button.setIconSize(size)
            button.setIcon(icon)
            button.setText(text)
            del button._original_header_style
    if image_tags:
        dock.header_actions['close'].setVisible(not (compact and floating))


_HEADER_ACTION = """
    QPushButton {
        background: transparent; border: 1px solid transparent; border-radius: 4px;
        padding: 0; min-width: 20px; min-height: 20px; max-width: 20px; max-height: 20px;
    }
    QPushButton:hover { background: rgba(128,128,128,60); }
    QPushButton:pressed { background: rgba(128,128,128,100); }
    QPushButton:focus { border-color: #78a8e5; }
"""

_PALETTE_ROLES = {
    'window': QPalette.ColorRole.Window,
    'base': QPalette.ColorRole.Base,
    'alternate-base': QPalette.ColorRole.AlternateBase,
    'button': QPalette.ColorRole.Button,
    'light': QPalette.ColorRole.Light,
    'text': QPalette.ColorRole.Text,
    'placeholder-text': QPalette.ColorRole.PlaceholderText,
}

def _rule(selectors, declarations, scope=''):
    names = ', '.join(scope + selector.strip() for selector in selectors.split(','))
    return f'{names} {{ {declarations} }}'


def _text(size):
    return f'font-family: {FONT}; font-size: {size}px;'


def _frame(background, border=BORDER):
    return f'background-color: {background}; border: 1px solid {border}; border-radius: {RADIUS}px;'


_ITEM_VIEW = (f'{_frame(FIELD)} color: {TEXT}; alternate-background-color: {SURFACE};'
              f' selection-background-color: {SELECTION}; selection-color: {SELECTION_TEXT};')


def _controls(scale, scope=''):
    body = max(10, round(13 * scale))
    height = max(13, round(16 * scale))
    pad = max(2, round(3 * scale))
    inputs = 'QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox'
    buttons = 'QPushButton, QToolButton'
    editors = 'QTextEdit, QPlainTextEdit'
    font_widgets = f'QLabel, QCheckBox, QRadioButton, QGroupBox, QTabBar, {inputs}, {buttons}, {editors}'
    rules = (
        (font_widgets, f'{_text(body)} color: {TEXT}; font-weight: normal;'),
        (inputs, f'{_frame(FIELD)} min-height: {height}px; padding: {pad}px 6px;'
                 f' selection-background-color: {SELECTION}; selection-color: {SELECTION_TEXT};'
                 f' placeholder-text-color: {MUTED};'),
        ('QComboBox, QSpinBox, QDoubleSpinBox', 'padding-right: 20px;'),
        ('QComboBox QLineEdit, QAbstractSpinBox QLineEdit',
         'background: transparent; border: 0; padding: 0; min-height: 0;'),
        ('QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus,'
         ' QTextEdit:focus, QPlainTextEdit:focus', f'border-color: {FOCUS};'),
        (editors, f'{_frame(FIELD)} padding: 4px 6px;'
                  f' selection-background-color: {SELECTION}; selection-color: {SELECTION_TEXT};'),
        (buttons, f'{_frame(BUTTON)} padding: {pad}px 7px;'),
        ('QPushButton:hover, QToolButton:hover', f'background: {HOVER}; border-color: #686868;'),
        ('QPushButton:checked, QToolButton:checked, QPushButton:pressed, QToolButton:pressed',
         f'background: {SELECTION}; color: {SELECTION_TEXT}; border-color: #6283a5;'),
        ('QPushButton:focus, QToolButton:focus', f'border-color: {FOCUS};'),
        ('QLabel:disabled, QCheckBox:disabled, QPushButton:disabled, QToolButton:disabled,'
         ' QLineEdit:disabled, QComboBox:disabled, QAbstractSpinBox:disabled', f'color: {DISABLED};'),
        ('QPushButton:disabled, QToolButton:disabled', f'background: {SURFACE}; border-color: {BORDER};'),
        ('QListView, QTreeView, QTableView', _ITEM_VIEW),
        ('QTreeView, QTableView', _text(body)),
        ('QTreeView::item, QTableView::item', 'padding: 2px 4px;'),
        ('QTableCornerButton::section', f'background: {PANEL}; border: 0;'),
        ('QHeaderView::section',
         f'{_text(max(9, body - 1))} color: {MUTED}; font-weight: 600; background: {PANEL};'
         f' border: 0; border-bottom: 1px solid {BORDER}; padding: 3px 6px;'),
        ('QTabBar::tab',
         f'{_text(body)} color: {MUTED}; background: transparent; border: 0;'
         ' border-bottom: 2px solid transparent; padding: 3px 8px; min-height: 16px; margin: 0;'),
        ('QTabBar::tab:selected', f'color: {TEXT}; border-bottom-color: {FOCUS};'),
        ('QTabBar::tab:hover:!selected', f'color: {TEXT}; background: {BUTTON};'),
    )
    return '\n'.join(_rule(*rule, scope) for rule in rules)


_PRIMARY_BUTTONS = {
    'autoCaptionerPrimaryButton': BLUE,
    'autoMarkingsPrimaryButton': BLUE,
    'ideogramCaptionPrimaryButton': TEAL,
    'pipelineRunButton': TEAL,
    'quickSortRunButton': BLUE,
}


def _primary(button, accent, scale, *, keep_height=False):
    selector = f'QPushButton#{button}'
    height = '' if keep_height else (
        f'min-height: {max(13, round(16 * scale))}px; max-height: {max(15, round(19 * scale))}px;'
    )
    result = [
        _rule(selector, f'{_text(max(10, round(13 * scale)))} {_frame(accent)} color: #ffffff;'
              f' font-weight: 600; {height} padding: {max(2, round(3 * scale))}px 9px;'),
        _rule(selector + ':hover', f'background: {accent}; border-color: {FOCUS};'),
        _rule(selector + ':focus', f'border-color: {FOCUS};'),
        _rule(selector + ':disabled', f'color: {DISABLED}; {_frame(SURFACE)}'),
    ]
    return '\n'.join(result)


_SURFACES = {
    'all-tags': ('QWidget#allTagsRoot',),
    'captioner': ('QWidget#autoCaptionerRootPage',),
    'markings': ('QWidget#autoMarkingsRoot',),
    'ideogram': ('QWidget#ideogramCaptionRoot',),
    'pipelines': ('QWidget#pipelineEditorRoot',),
    'quick-sort': ('QWidget#quickSortRoot', 'QWidget#quickSortContent'),
    'quick-tags': ('QWidget#quickTagRoot',),
}

_ROLE_RULES = {
    'all-tags': (
        ('QWidget#allTagsListContainer', f'background: {PANEL}; border: 0;'),
        ('QLabel[skinRole="count"]', f'{_text(12)} color: {MUTED};'),
        ('QLineEdit#allTagsSearchInput, QComboBox#allTagsControlButton',
         f'{_text(13)} {_frame(FIELD)} color: {TEXT}; font-weight: normal;'
         ' padding: 3px 6px; min-height: 16px;'),
        ('QComboBox#allTagsControlButton', f'background: {BUTTON}; padding-right: 20px;'),
        ('QLineEdit#allTagsSearchInput:focus, QComboBox#allTagsControlButton:focus',
         f'border-color: {FOCUS};'),
    ),
    'captioner': (
        ('QLabel#autoCaptionerConsoleLabel', f'color: {MUTED}; font-weight: 600;'),
        ('QLabel[autoCaptionerFieldLabel="true"]', f'color: {TEXT}; font-weight: 500;'),
        ('QLabel#autoCaptionerStatus', f'color: {MUTED};'),
    ),
    'markings': (
        ('QTableWidget#autoMarkingsClassTable', _ITEM_VIEW),
        ('QLabel#autoMarkingsSectionTitle', f'color: {TEXT}; font-weight: 600; letter-spacing: 0;'),
        ('QLabel#autoMarkingsSectionSubtitle, QLabel#autoMarkingsStatus', f'color: {MUTED};'),
        ('QFrame#autoMarkingsAdvancedPanel, QFrame#autoMarkingsRunPanel', _frame(SURFACE)),
        ('QToolButton#autoMarkingsAdvancedToggle', 'padding: 2px 3px;'),
        ('QTableWidget#autoMarkingsClassTable::item', 'padding: 2px 4px;'),
    ),
    'ideogram': (
        ('QPushButton#ideogramCaptionSecondaryButton, QToolButton#ideogramCaptionMoreButton',
         f'{_frame(BUTTON)} color: {TEXT};'),
        ('QPushButton#ideogramCaptionSecondaryButton:checked',
         f'{_frame(SELECTION, FOCUS)} color: {SELECTION_TEXT};'),
        ('QWidget#ideogramCaptionElementPanel', f'{_frame(SURFACE)} padding: 4px;'),
        ('QLabel#ideogramCaptionFile, QLabel#ideogramCaptionSectionLabel',
         f'color: {TEXT}; font-weight: 600;'),
        ('QLabel#ideogramCaptionSummary, QLabel#ideogramCaptionFieldLabel, QLabel#ideogramCaptionStatus',
         f'color: {MUTED};'),
    ),
    'pipelines': (
        ('QFrame#pipelineHero', 'background: transparent; border: 0;'),
        ('QFrame#pipelineRunPanel', _frame(SURFACE)),
        ('QListWidget#pipelineStepList', _frame(FIELD)),
        ('QLabel#pipelineHeroTitle', f'color: {TEXT}; font-weight: 600; letter-spacing: 0;'),
        ('QLabel#pipelineHeroSubtitle, QLabel#pipelineStatus, QFrame#pipelineRunPanel QLabel',
         f'color: {MUTED};'),
    ),
    'pipeline-step': (
        ('QFrame#pipelineStepCard',
         f'background: {SURFACE}; border-radius: {RADIUS}px; border-top-color: {BORDER};'
         f' border-right-color: {BORDER}; border-bottom-color: {BORDER};'),
        ('QFrame#pipelineStepCard[runState="active"]', f'background: {SELECTION};'),
        ('QWidget#pipelineStepConfig', _frame(PANEL)),
        ('QLabel#pipelineStepTitle', f'color: {TEXT}; font-weight: 600;'),
        ('QLabel#pipelineStepEyebrow', 'letter-spacing: 0; font-weight: 600;'),
        ('QLabel#pipelineStepSummary', f'color: {MUTED};'),
        ('QToolButton', 'background: transparent; border: 1px solid transparent; padding: 1px 4px;'),
        ('QToolButton:hover', f'background: {HOVER}; border-color: {BORDER};'),
        ('QToolButton:checked', f'background: {SELECTION}; color: {SELECTION_TEXT}; border-color: #6283a5;'),
    ),
    'quick-sort': (
        ('QLabel#quickSortSectionTitle', f'color: {TEXT}; font-weight: 600;'),
        ('QScrollArea#quickSortScroll, QWidget#qt_scrollarea_viewport', f'background: {PANEL};'),
        ('QFrame#quickSortSection', _frame(SURFACE)),
        ('QListWidget#quickSortMappingList', _frame(FIELD)),
        ('QListWidget#quickSortMappingList QWidget#qt_scrollarea_viewport', f'background: {FIELD};'),
        ('QFrame#quickSortMappingCard', f'background: {FIELD}; border: none; border-radius: 0;'),
        ('QFrame#quickSortMappingCard:hover', f'background: {SURFACE};'),
        ('QFrame#quickSortMappingCard QLineEdit',
         'background: transparent; border: 1px solid transparent; padding: 2px 4px;'),
        ('QFrame#quickSortMappingCard QLineEdit:hover', f'border-color: {BORDER};'),
        ('QFrame#quickSortMappingCard QLineEdit:focus', f'background: {FIELD}; border-color: {FOCUS};'),
        ('QPushButton#quickSortKeyButton', f'background: {BUTTON}; padding: 2px; font-weight: 600;'),
        ('QPushButton#quickSortKeyButton:hover', f'border-color: {FOCUS};'),
        ('QPushButton#quickSortRemoveButton', f'background: transparent; border: none; color: {MUTED};'),
        ('QPushButton#quickSortRemoveButton:hover', 'background: #623c3c; color: #ffbaba;'),
        ('QFrame#quickSortRunPanel', f'background: {PANEL}; border: none; border-top: 1px solid {BORDER}; border-radius: 0;'),
        ('QLabel#quickSortValidationChip', 'padding: 1px 4px; border-radius: 3px;'),
        ('QLabel#quickSortColumnLabel, QLabel#quickSortRunSummary, QLabel#quickSortMutedLabel',
         f'color: {MUTED};'),
    ),
    'quick-tags': (
        ('QLabel#quickTagSectionTitle', f'color: {TEXT}; font-weight: 600;'),
        ('QDockWidget#quick_tag_panel', f'{_text(13)} font-weight: 600;'),
        ('QTableWidget', f'{_frame(FIELD)} gridline-color: {BORDER};'),
        ('QTableWidget::item:selected', f'background: {SELECTION}; color: {SELECTION_TEXT};'),
        ('QLabel#quickTagMutedLabel, QLabel#quickSortRunSummary', f'color: {MUTED};'),
    ),
}

_PANEL_BUTTONS = {
    'captioner': ('autoCaptionerSecondaryButton',),
    'markings': ('autoMarkingsLogButton',),
    'ideogram': ('ideogramCaptionSecondaryButton', 'ideogramCaptionDangerButton', 'ideogramCaptionMoreButton'),
    'pipelines': ('pipelineAddStep',),
    'quick-sort': ('quickSortAddButton', 'quickSortScopeAction'),
}

_PANEL_PRIMARY = {
    'captioner': 'autoCaptionerPrimaryButton',
    'markings': 'autoMarkingsPrimaryButton',
    'ideogram': 'ideogramCaptionPrimaryButton',
    'pipelines': 'pipelineRunButton',
    'quick-sort': 'quickSortRunButton',
    'quick-tags': 'quickSortRunButton',
}

_MONOSPACE = {
    'captioner': 'QPlainTextEdit#autoCaptionerConsole',
    'markings': 'QPlainTextEdit#autoMarkingsConsole',
    'ideogram': 'QPlainTextEdit#ideogramCaptionJson',
    'pipelines': 'QPlainTextEdit',
}


def _panel(surface, scale):
    classic_captioner = surface == 'captioner-classic'
    if classic_captioner:
        surface = 'captioner'
    body = max(10, round(13 * scale))
    caption = max(10, round(12 * scale))
    rules = [_controls(scale)]
    for widget in _SURFACES.get(surface, ()):
        rules.append(_rule(widget, f'background: {PANEL}; {_text(body)} color: {TEXT};'))
    for selector, declarations in _ROLE_RULES.get(surface, ()):
        rules.append(_rule(selector, declarations))
        if selector.startswith('QLabel') and 'font-size:' not in declarations:
            rules.append(_rule(selector, _text(caption if f'color: {MUTED}' in declarations else body)))
    for button in _PANEL_BUTTONS.get(surface, ()):
        rules.append(_rule(f'QPushButton#{button}, QToolButton#{button}',
                           f'{_text(body)} padding: 3px 7px; min-height: {max(13, round(16 * scale))}px;'
                           f' border-radius: {RADIUS}px;'))
        if button != 'ideogramCaptionDangerButton':
            rules.append(_rule(f'QPushButton#{button}:hover:!checked, QToolButton#{button}:hover:!checked',
                               f'background: {HOVER}; border-color: {BORDER}; color: {TEXT};'))
    primary = _PANEL_PRIMARY.get(surface)
    if primary:
        rules.append(_primary(primary, _PRIMARY_BUTTONS[primary], scale, keep_height=classic_captioner))
    mono = _MONOSPACE.get(surface)
    if mono:
        rules.append(_rule(mono, f'font-family: {MONO}; font-size: {max(9, body - 1)}px;'
                           f' {_frame(FIELD)} padding: 4px 6px;'))
    return '\n'.join(rules)


def compact_stylesheet(surface, scale, palette):
    rules = _compact_rules(surface, scale)
    # Dock widgets can resolve palette() against a different, local palette.
    for name, role in _PALETTE_ROLES.items():
        color = palette.color(QPalette.ColorGroup.Active, role)
        if role == QPalette.ColorRole.PlaceholderText:
            # Some platform palettes supply translucent black even on dark surfaces.
            text = palette.color(QPalette.ColorRole.Text)
            base = palette.color(QPalette.ColorRole.Window)
            color = QColor(*(round(0.65 * a + 0.35 * b)
                             for a, b in zip(text.getRgb()[:3], base.getRgb()[:3])))
        name_format = QColor.NameFormat.HexRgb if color.alpha() == 255 else QColor.NameFormat.HexArgb
        rules = rules.replace(f'palette({name})', color.name(name_format))
    return rules


@lru_cache(maxsize=128)
def _compact_rules(surface, scale):
    if surface == 'scrollbars':
        return f"""
            QWidget QScrollBar:vertical, QWidget QScrollBar:horizontal {{
                background: transparent; border: 0; margin: 0; padding: 0;
            }}
            QWidget QScrollBar:vertical {{ width: 12px; }}
            QWidget QScrollBar:horizontal {{ height: 12px; }}
            QWidget QScrollBar::handle:vertical, QWidget QScrollBar::handle:horizontal {{
                background: #626262; border: 0; border-radius: 3px;
            }}
            QWidget QScrollBar::handle:vertical {{ margin: 0 3px; min-height: 24px; }}
            QWidget QScrollBar::handle:horizontal {{ margin: 3px 0; min-width: 24px; }}
            QWidget QScrollBar::handle:vertical:hover, QWidget QScrollBar::handle:horizontal:hover {{
                background: #858585;
            }}
            QWidget QScrollBar::handle:vertical:pressed, QWidget QScrollBar::handle:horizontal:pressed {{
                background: #a0a0a0;
            }}
            QWidget QScrollBar::add-line, QWidget QScrollBar::sub-line {{
                background: transparent; border: 0; width: 0; height: 0;
            }}
            QWidget QScrollBar::add-page, QWidget QScrollBar::sub-page,
            QAbstractScrollArea::corner {{ background: transparent; border: 0; }}

            /* Leave room for both the gallery's page jump and precision dragging.
               The handle margins inset the paint only, keeping the full hit area. */
            QListView[skinRole="browser-gallery"] QScrollBar {{ background: {PANEL}; }}
            QListView[skinRole="browser-gallery"] QScrollBar:vertical {{ width: 16px; }}
            QListView[skinRole="browser-gallery"] QScrollBar::handle:vertical {{
                min-height: 36px; border-radius: 5px;
            }}
            QListView[skinRole="browser-gallery"] QScrollBar::add-page:vertical:hover,
            QListView[skinRole="browser-gallery"] QScrollBar::sub-page:vertical:hover {{
                background: rgba(255, 255, 255, 18);
            }}
        """
    if surface == 'dock-chrome':
        native = 'QDockWidget[skinNativeDockTitle="true"]'
        body = 'QWidget[skinRole="dock-body"]'
        browser = 'QWidget[skinRole="browser-body"]'
        browser_footer = 'QWidget[skinRole="browser-footer"]'
        header = 'QWidget[skinRole="dock-header"]'
        return _controls(1, body + ' ') + '\n' + _controls(1, browser_footer + ' ') + f"""
            {body}, {browser}, {header} {{ background: {PANEL}; }}
            QListView[skinRole="browser-gallery"] {{ {_ITEM_VIEW} }}
            {native} {{
                {_text(13)} font-weight: 600; color: {TEXT}; background: {PANEL};
                titlebar-normal-icon: url("{ICONS}/float.svg");
                titlebar-close-icon: url("{ICONS}/close.svg");
            }}
            {native}::title {{
                background: {PANEL}; padding: 4px 4px; text-align: left;
            }}
            {native}::close-button, {native}::float-button {{
                subcontrol-origin: margin; subcontrol-position: top right; top: 2px;
                position: absolute; width: 22px; height: 22px;
                border: 0; border-radius: 4px; padding: 0;
            }}
            {native}::close-button {{ right: 4px; }}
            {native}::float-button {{ right: 28px; }}
            {header} QCheckBox {{ {_text(12)} color: {TEXT}; spacing: 5px; padding-right: 5px; }}
            {header} QPushButton[skinRole="dock-aux"] {{ {_text(12)} color: {MUTED}; }}
            {body} QLabel[skinRole="count"],
            {browser_footer} QLabel[skinRole="count"] {{ {_text(12)} color: {MUTED}; }}
        """
    if surface == 'dock-tabs':
        return f"""
            QTabBar {{
                {_text(12)} font-weight: 500;
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                    stop:0 rgba(0,0,0,68), stop:0.08 rgba(0,0,0,30), stop:0.24 transparent);
            }}
            QTabBar::tab {{
                background: transparent; color: {MUTED};
                border: 0; border-bottom: 2px solid transparent; padding: 2px 6px;
                border-bottom-left-radius: 4px; border-bottom-right-radius: 4px;
            }}
            QTabBar::tab:next-selected {{
                background: qlineargradient(x1:1,y1:0,x2:0,y2:0,
                    stop:0 rgba(0,0,0,78), stop:0.03 rgba(0,0,0,35), stop:0.09 transparent);
            }}
            QTabBar::tab:previous-selected {{
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 rgba(0,0,0,78), stop:0.03 rgba(0,0,0,35), stop:0.09 transparent);
            }}
            QTabBar::tab:selected {{
                background: {PANEL}; color: {TEXT};
                border-bottom-color: {FOCUS};
            }}
            QTabBar::tab:hover:!selected {{
                color: {TEXT};
            }}
        """
    if surface == 'tag-list':
        size = max(11, min(36, round(13 * scale)))
        return _rule('QListView', f'{_text(size)} {_frame(FIELD)} color: {TEXT};'
                     f' selection-background-color: {SELECTION}; selection-color: {SELECTION_TEXT};') + _rule(
            'QPlainTextEdit', _text(size)
        )
    if surface == 'caption-text':
        size = max(11, min(36, round(13 * scale)))
        return _rule('QPlainTextEdit', f'{_text(size)} {_frame(FIELD)} color: {TEXT};'
                     f' padding: 4px 6px; selection-background-color: {SELECTION}; selection-color: {SELECTION_TEXT};')
    if surface == 'caption-title':
        return _rule('QPushButton', f'{_text(13)} color: {TEXT}; padding: 0 2px;'
                     ' font-weight: 600; min-height: 20px;') + _rule(
            'QPushButton:checked', f'border-bottom-color: {FOCUS};')
    if surface == 'tag-input':
        return '\n'.join((
            _rule('QLineEdit', f'{_text(13)} {_frame(FIELD)} color: {TEXT}; padding: 3px 6px; min-height: 16px;'),
            _rule('QLineEdit:focus', f'border-color: {FOCUS};'),
            _rule('QLineEdit:disabled', f'color: {DISABLED};'),
        ))
    if surface == 'browser-header':
        return _rule('QLabel, QComboBox', _text(13)) + _rule(
            'QComboBox', 'min-width: 56px; min-height: 16px; padding: 3px 4px;'
        )
    if surface == 'browser-filter':
        return _rule('QLineEdit', f'{_text(13)} padding: 3px 6px; min-height: 16px;'
                     f' placeholder-text-color: {MUTED};')
    if surface == 'browser-tabs':
        return '\n'.join((
            _rule('QTabBar', f'{_text(13)} min-width: 142px;'),
            _rule('QTabBar::tab', 'min-height: 16px; padding: 3px 7px;'),
        ))
    if surface == 'filter-popup':
        return f"""
            QFrame#filterSuggestionPopup {{
                background: {PANEL}; border: 1px solid {BORDER}; border-radius: 6px; padding: 0;
            }}
            QLabel {{ {_text(12)} color: {TEXT}; font-weight: 600; }}
            QListWidget {{ {_text(13)} color: {TEXT}; padding: 0; }}
            QListWidget::item {{ padding: 2px 6px; margin: 0; border-radius: 3px; }}
            QPushButton {{
                {_text(12)} color: {TEXT}; background: transparent; border: 1px solid transparent;
                border-radius: 3px; padding: 2px 5px;
            }}
            QPushButton:hover {{ background: {HOVER}; }}
            QPushButton:focus {{ border-color: {FOCUS}; }}
            QSplitter#filterSuggestionSplitter {{ border: 0; padding: 0; }}
            QSplitter#filterSuggestionSplitter::handle:vertical {{
                background: transparent; margin: 2px 0; border-bottom: 1px solid {DIVIDER};
            }}
        """
    if surface == 'captioner-container':
        return _rule('QWidget', f'background-color: {PANEL};')
    return _panel(surface, scale)
