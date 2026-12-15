from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QComboBox, QDoubleSpinBox, QLineEdit,
                               QPlainTextEdit, QSlider, QSpinBox)

from skins.application import active_application_skin
from utils.big_widgets import BigCheckBox
from utils.focused_scroll_mixin import FocusedScrollMixin
from utils.settings import DEFAULT_SETTINGS, settings
from utils.spell_highlighter import SpellHighlighter


class SettingsBigCheckBox(BigCheckBox):
    def __init__(self, key: str, default: bool | None = None, text: str | None = None):
        super().__init__(text)
        if not settings.contains(key):
            settings.setValue(key, default or DEFAULT_SETTINGS.get(key))
        self.setChecked(settings.value(key, type=bool))
        self.stateChanged.connect(
            lambda state: settings.setValue(
                key, state == Qt.CheckState.Checked.value))


class SettingsComboBox(QComboBox):
    def __init__(self, key: str | None = None, default: str | None = None):
        super().__init__()
        self.key = key
        if key is None:
            return
        if not settings.contains(key):
            settings.setValue(key, default or DEFAULT_SETTINGS.get(key))
        self.currentTextChanged.connect(
            lambda text: settings.setValue(self.key, text))

    def addItems(self, texts: list[str]):
        setting = (
            settings.value(self.key, type=str)
            if self.key is not None
            else None
        )
        signals_were_blocked = self.blockSignals(True)
        try:
            super().addItems(texts)
            if setting:
                self.setCurrentText(setting)
        finally:
            self.blockSignals(signals_were_blocked)


class FocusedScrollSettingsComboBox(FocusedScrollMixin, SettingsComboBox):
    pass


class ModelSelectorComboBox(FocusedScrollSettingsComboBox):
    def minimumSizeHint(self):
        size = super().minimumSizeHint()
        if active_application_skin() == 'compact':
            # Reserve room for adjacent actions even when model names are long.
            size.setWidth(min(size.width(), 90))
        return size


class SettingsSlider(QSlider):
    def __init__(self, key: str, minimum: int, maximum: int, default: int | None = None,
                 orientation: Qt.Orientation = Qt.Orientation.Horizontal):
        super().__init__(orientation)
        self.key = key
        self.setRange(minimum, maximum)
        if not settings.contains(key):
            settings.setValue(key, default or DEFAULT_SETTINGS.get(key))
        self.setValue(settings.value(key, type=int))
        self.valueChanged.connect(lambda value: settings.setValue(key, value))


class FocusedScrollSettingsDoubleSpinBox(FocusedScrollMixin, QDoubleSpinBox):
    def __init__(self, key: str | None, default: float, minimum: float,
                 maximum: float):
        super().__init__()
        self.key = key
        self.default = default
        # The range must be set here so that the setting value is not clamped
        # by the default range.
        self.setRange(minimum, maximum)
        self.set_settings_key(key, default=default)
        self.valueChanged.connect(self._persist_value)

    def set_settings_key(
            self,
            key: str | None,
            *,
            default: float | None = None):
        self.key = key
        if default is not None:
            self.default = default
        value = (
            settings.value(key, self.default, type=float)
            if key is not None else self.default
        )
        signals_were_blocked = self.blockSignals(True)
        try:
            self.setValue(value)
        finally:
            self.blockSignals(signals_were_blocked)

    def _persist_value(self, value: float):
        if self.key is not None:
            settings.setValue(self.key, value)


class SettingsSpinBox(QSpinBox):
    def __init__(self, key: str, minimum: int, maximum: int, default: int | None = None):
        super().__init__()
        self.setRange(minimum, maximum)
        if not settings.contains(key):
            settings.setValue(key, default or DEFAULT_SETTINGS.get(key))
        self.setValue(settings.value(key, type=int))
        self.valueChanged.connect(lambda value: settings.setValue(key, value))


class FocusedScrollSettingsSpinBox(FocusedScrollMixin, SettingsSpinBox):
    pass


class SettingsLineEdit(QLineEdit):
    def __init__(self, key: str, default: str | None = None):
        super().__init__()
        if not settings.contains(key):
            settings.setValue(key, default or DEFAULT_SETTINGS.get(key, ''))
        self.setText(settings.value(key, type=str))
        self.textChanged.connect(lambda text: settings.setValue(key, text))

        # Note: QLineEdit doesn't support QSyntaxHighlighter (only works with QTextDocument)
        # Spell checking is only available for multi-line text edits


class SettingsPlainTextEdit(QPlainTextEdit):
    def __init__(self, key: str, default: str | None = None):
        super().__init__()
        if not settings.contains(key):
            settings.setValue(key, default or DEFAULT_SETTINGS.get(key, ''))
        self.setPlainText(settings.value(key, type=str))
        self.textChanged.connect(lambda: settings.setValue(key,
                                                           self.toPlainText()))

        # Add spell checking if enabled
        spell_check_enabled = settings.value('spell_check_enabled', defaultValue=True, type=bool)
        self.spell_highlighter = SpellHighlighter(self.document())
        self._spell_check_user_enabled = spell_check_enabled
        # Prompt editors are populated before the window is shown. Delay the
        # dictionary and first full-document pass until the user enters one.
        self.spell_highlighter.set_enabled(False)
        self._spell_check_activation_timer = QTimer(self)
        self._spell_check_activation_timer.setSingleShot(True)
        self._spell_check_activation_timer.setInterval(450)
        self._spell_check_activation_timer.timeout.connect(
            self._activate_spell_check
        )

        # Load custom dictionary
        custom_dict_list = settings.value('spell_check_custom_dictionary', [], type=list)
        if custom_dict_list:
            custom_dict = set(custom_dict_list)
            self.spell_highlighter.load_custom_dictionary(custom_dict)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if self._spell_check_user_enabled and not self.spell_highlighter.enabled:
            self._spell_check_activation_timer.start()

    def _activate_spell_check(self):
        if (
            self.hasFocus()
            and self._spell_check_user_enabled
            and not self.spell_highlighter.enabled
        ):
            self.spell_highlighter.set_enabled(True)
