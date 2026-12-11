"""The built-in Compact application skin."""

from functools import lru_cache

from PySide6.QtGui import QColor, QPalette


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
        ('QHeaderView::section',
         f'{_text(max(9, body - 1))} color: {MUTED}; background: {PANEL};'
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
        ('QLabel[autoCaptionerFieldLabel="true"]', f'color: {TEXT}; font-weight: 500;'),
        ('QLabel#autoCaptionerStatus', f'color: {MUTED};'),
    ),
    'markings': (
        ('QLabel#autoMarkingsSectionTitle', f'color: {TEXT}; font-weight: 600; letter-spacing: 0;'),
        ('QLabel#autoMarkingsSectionSubtitle, QLabel#autoMarkingsStatus', f'color: {MUTED};'),
        ('QFrame#autoMarkingsAdvancedPanel, QFrame#autoMarkingsRunPanel', _frame(SURFACE)),
        ('QToolButton#autoMarkingsAdvancedToggle', 'padding: 2px 3px;'),
        ('QTableWidget#autoMarkingsClassTable::item', 'padding: 2px 4px;'),
    ),
    'ideogram': (
        ('QWidget#ideogramCaptionElementPanel', f'{_frame(SURFACE)} padding: 4px;'),
        ('QLabel#ideogramCaptionFile, QLabel#ideogramCaptionSectionLabel',
         f'color: {TEXT}; font-weight: 600;'),
        ('QLabel#ideogramCaptionSummary, QLabel#ideogramCaptionFieldLabel, QLabel#ideogramCaptionStatus',
         f'color: {MUTED};'),
    ),
    'pipelines': (
        ('QFrame#pipelineHero, QFrame#pipelineRunPanel, QWidget#pipelineStepList', _frame(SURFACE)),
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
        ('QFrame#quickSortSection, QFrame#quickSortMappingCard, QFrame#quickSortRunPanel', _frame(SURFACE)),
        ('QLabel#quickSortColumnLabel, QLabel#quickSortRunSummary, QLabel#quickSortMutedLabel',
         f'color: {MUTED};'),
    ),
    'quick-tags': (
        ('QDockWidget#quick_tag_panel', f'{_text(13)} font-weight: 600;'),
        ('QTableWidget', f'{_frame(FIELD)} gridline-color: {BORDER};'),
        ('QTableWidget::item:selected', f'background: {SELECTION}; color: {SELECTION_TEXT};'),
        ('QLabel#quickTagMutedLabel, QLabel#quickSortRunSummary', f'color: {MUTED};'),
        ('QPushButton#quickTagDockTitle', f'{_text(13)} color: {TEXT}; font-weight: 600;'),
        ('QPushButton#quickTagDockButton',
         f'background: transparent; border: 0; padding: 0; icon-size: 10px; color: {MUTED};'),
        ('QPushButton#quickTagDockButton:hover', f'background: {HOVER};'),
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
    caption = max(9, round(11 * scale))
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
        name_format = QColor.NameFormat.HexRgb if color.alpha() == 255 else QColor.NameFormat.HexArgb
        rules = rules.replace(f'palette({name})', color.name(name_format))
    return rules


@lru_cache(maxsize=128)
def _compact_rules(surface, scale):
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
            }}
            {native}::title {{
                background: {PANEL}; padding: 4px 8px; text-align: left;
            }}
            QDockWidget#ideogram_caption_editor::title {{
                border-top: 1px solid {DIVIDER};
            }}
            {native}::close-button, {native}::float-button {{
                width: 16px; height: 16px; border: 0; border-radius: 3px; padding: 1px;
            }}
            {header} QPushButton[skinRole="dock-action"] {{
                background: transparent; border: 0; border-radius: 3px; padding: 1px; icon-size: 10px;
            }}
            {native}::close-button:hover, {native}::float-button:hover,
            {header} QPushButton[skinRole="dock-action"]:hover {{
                background: {HOVER};
            }}
            {header} QCheckBox, {header} QPushButton[skinRole="dock-aux"] {{ {_text(13)} color: {TEXT}; }}
            {body} QLabel[skinRole="count"],
            {browser_footer} QLabel[skinRole="count"] {{ {_text(12)} color: {MUTED}; }}
        """
    if surface == 'dock-tabs':
        return f"""
            QTabBar {{ background: {PANEL}; }}
            QTabBar::tab {{
                {_text(13)} background: {PANEL}; color: {MUTED};
                border: 0; border-bottom: 2px solid transparent; padding: 4px 8px;
            }}
            QTabBar::tab:selected {{ color: {TEXT}; border-bottom-color: {FOCUS}; }}
            QTabBar::tab:hover:!selected {{ background: {BUTTON}; }}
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
        return _rule('QPushButton', f'{_text(13)} color: {TEXT}; padding: 1px 2px;'
                     ' font-weight: 600; min-height: 18px;')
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
        return _rule('QLineEdit', f'{_text(13)} padding: 3px 6px; min-height: 16px;')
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
            QScrollBar:vertical {{ background: {FIELD}; border: 0; width: 8px; margin: 2px 0; }}
            QScrollBar::handle:vertical {{ background: #5c5c5c; border: 0; min-height: 18px; border-radius: 3px; }}
            QScrollBar::handle:vertical:hover {{ background: #747474; }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0; width: 0; border: 0; background: transparent;
            }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
        """
    if surface == 'captioner-container':
        return _rule('QWidget', f'background-color: {PANEL};')
    return _panel(surface, scale)
