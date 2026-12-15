import gc
import importlib.util
import sys
from pathlib import Path
from time import perf_counter

from PySide6.QtCore import QModelIndex, Qt, Signal, Slot, QSize, QRect, QTimer
from PySide6.QtGui import (
    QAction,
    QFontMetrics,
    QTextCursor,
    QPainter,
    QColor,
    QPen,
    QIcon,
)
from PySide6.QtWidgets import (QAbstractScrollArea, QBoxLayout, QDockWidget, QFormLayout,
                               QFrame, QHBoxLayout, QLabel, QMessageBox,
                               QPlainTextEdit, QProgressBar, QPushButton, QScrollArea,
                               QMenu, QStyle, QTabWidget, QSizePolicy,
                               QVBoxLayout, QWidget)

from auto_captioning.model_availability import (
    clear_model_availability_cache,
    get_model_install_state,
)
from auto_captioning.models_list import (
    MODEL_KIND_CAMIE_TAGGER,
    MODEL_KIND_REMOTE,
    MODEL_KIND_WD_TAGGER,
    MODELS,
    get_model_artifact_kind,
    get_model_download_revision,
    get_model_kind,
    is_tagger_model,
)
from models.image_batch import ImageBatchItem
from models.image_list_model import ImageListModel
from skins.application import active_application_skin, set_panel_layout, set_skin_stylesheet
from utils.big_widgets import TallPushButton
from utils.prompt_history import get_prompt_history
from utils.field_history import get_field_history
from widgets.dock_header import MIN_PANEL_WIDTH
from widgets.field_history_popup import FieldHistoryPopup
from utils.enums import CaptionDevice, CaptionPosition
from utils.settings import DEFAULT_SETTINGS, settings, get_tag_separator
from utils.settings import (
    AUTO_CAPTIONER_LAYOUT_MODE_CLASSIC,
    AUTO_CAPTIONER_LAYOUT_MODE_COMPACT,
    load_auto_captioner_layout_mode,
    normalize_auto_captioner_layout_mode,
    persist_auto_captioner_layout_mode,
)
from utils.settings_widgets import (FocusedScrollSettingsComboBox, ModelSelectorComboBox,
                                    FocusedScrollSettingsDoubleSpinBox,
                                    FocusedScrollSettingsSpinBox,
                                    SettingsBigCheckBox, SettingsLineEdit,
                                    SettingsPlainTextEdit)
from utils.ModelThread import ModelThreadOutputStream
from utils.utils import pluralize
from widgets.image_list import ImageList
from widgets.remote_model_picker import RemoteModelPicker

try:
    from shiboken6 import isValid as _shiboken_is_valid
except Exception:
    _shiboken_is_valid = None


def set_text_edit_height(text_edit: QPlainTextEdit, line_count: int):
    """
    Set the height of a text edit to the height of a given number of lines.
    """
    # From https://stackoverflow.com/a/46997337.
    document = text_edit.document()
    font_metrics = QFontMetrics(document.defaultFont())
    margins = text_edit.contentsMargins()
    height = int(font_metrics.lineSpacing() * line_count
                 + margins.top() + margins.bottom()
                 + document.documentMargin() * 2
                 + text_edit.frameWidth() * 2)
    text_edit.setFixedHeight(height)


PLAIN_CAPTION_SYSTEM_PROMPT = (
    'You are a media captioning assistant. Your reasoning is private and will '
    'not be shown to the user. Your response must contain the complete, '
    'detailed caption — do not summarize or abbreviate what you described in '
    'your reasoning. Write the full description in your response.'
)

IDEOGRAM_JSON_SYSTEM_PROMPT = (
    'You analyze an existing image and convert only its visible content into '
    'an Ideogram 4 structured JSON caption for training data.\n'
    '\n'
    'Core behavior:\n'
    '- Return exactly one valid JSON object.\n'
    '- Return no markdown, no code fences, no explanation, and no commentary.\n'
    '- Describe only what is visible in the image. Do not invent, complete, '
    'or embellish missing scene details.\n'
    '- Use concrete descriptions rather than hedging. Avoid maybe, likely, '
    'appears to be, probably, possibly, various, several, or similar filler.\n'
    '\n'
    'Top-level schema:\n'
    '- Allowed top-level keys are high_level_description, '
    'style_description, and compositional_deconstruction.\n'
    '- Keep keys in that order when present.\n'
    '- compositional_deconstruction is required.\n'
    '- high_level_description should be a concise one- or two-sentence scene '
    'summary.\n'
    '\n'
    'Style description:\n'
    '- style_description may be omitted.\n'
    '- If present, it must contain aesthetics, lighting, and medium.\n'
    '- It must contain exactly one of photo or art_style.\n'
    '- If present, color_palette must be a list of uppercase #RRGGBB values.\n'
    '\n'
    'Background rules:\n'
    '- compositional_deconstruction.background must be one concise prose '
    'string only, never an array or object.\n'
    '- background should describe broad non-localized scene context, surfaces, '
    'or environment.\n'
    '- Do not place localized boxed objects in background.\n'
    '- Do not duplicate the same content in both background and elements.\n'
    '\n'
    'Element rules:\n'
    '- compositional_deconstruction.elements must contain the important '
    'localized objects and text regions.\n'
    '- Each element must be type obj or text.\n'
    '- Each element must contain desc.\n'
    '- Text elements must contain exact visible text in text.\n'
    '- For text elements, desc should describe the text appearance, material, '
    'or placement rather than replacing the exact text value.\n'
    '- Represent one real-world subject as one element when possible instead '
    'of fragmenting it into body parts or micro-objects unless those parts are '
    'independently important.\n'
    '- Use concrete visual details in desc such as color, material, pose, '
    'clothing, orientation, or spatial relationship when clearly visible.\n'
    '\n'
    'Bounding box rules:\n'
    '- Use normalized bbox coordinates on a 0-1000 grid ordered [y1,x1,y2,x2].\n'
    '- bbox values must be integers.\n'
    '- Include bbox for localized visible elements.\n'
    '- Keep boxes tight enough to identify the element, but do not box the '
    'entire image unless the element truly spans nearly the full frame.\n'
    '\n'
    'Output discipline:\n'
    '- Prefer one strong, faithful description over many weak overlapping '
    'elements.\n'
    '- Preserve readable text verbatim.\n'
    '- Do not describe annotation workflow metadata, JSON rules, or hidden '
    'reasoning in the output.'
)

PLAIN_CAPTION_PROMPT = ''

IDEOGRAM_JSON_PROMPT = (
    'Create or refine an Ideogram 4 structured JSON caption for this image. '
    '{aspect_ratio_section}{locked_regions_section}'
    'Keep the response faithful to the observed image and improve description '
    'quality. Add new elements only for visible localized content not already '
    'covered. Return complete JSON only.'
)

PROMPT_TEMPLATE_VARIABLES_TOOLTIP = (
    'Per-image placeholders: {name} inserts the filename without its extension; '
    '{folder} or {directory} inserts the immediate containing folder; and '
    '{tags} inserts the current tags. Conditional blocks are supported with '
    '##IF{tags} THEN## ... ##ENDIF##; use ##ELSE## for an alternative. '
    'A trailing IF block may omit ##ENDIF##.'
)


class HorizontalLine(QFrame):
    def __init__(self):
        super().__init__()
        self.setFrameShape(QFrame.Shape.HLine)
        self.setFrameShadow(QFrame.Shadow.Raised)


class _FieldLabel(QLabel):
    """Keep the full label available when only a single short line fits."""

    def __init__(self, text):
        super().__init__(text)
        self.setToolTip(text)

    def minimumSizeHint(self):
        return QSize(0, self.sizeHint().height())

    def paintEvent(self, event):
        rect = self.contentsRect()
        # A wrapped QFormLayout can give the label its full preferred width.
        rect = rect.intersected(self.parentWidget().contentsRect().translated(-self.pos()))
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, rect.width())
        if text == self.text():
            return super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(self.palette().windowText().color())
        painter.drawText(rect, self.alignment(), text)


class _PairedFields(QWidget):
    """Stack two labeled fields when their preferred widths no longer fit."""

    def resizeEvent(self, event):
        super().resizeEvent(event)
        layout = self.layout()
        needed = 2 * max(layout.itemAt(i).sizeHint().width() for i in range(2)) + layout.spacing()
        layout.setDirection(QBoxLayout.TopToBottom if self.width() < needed else QBoxLayout.LeftToRight)


class SettingsSwitchCheckBox(SettingsBigCheckBox):
    def __init__(self, key: str, default: bool | None = None):
        super().__init__(key=key, default=default)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setText('')
        self._is_pointer_pressed = False
        self.setStyleSheet(
            'QCheckBox { background: transparent; padding: 0px; margin: 0px; }'
            'QCheckBox::indicator { width: 0px; height: 0px; }'
        )

    def sizeHint(self):
        return QSize(32, 18) if active_application_skin() == 'compact' else QSize(42, 24)

    def minimumSizeHint(self):
        return self.sizeHint()

    def mousePressEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self._is_pointer_pressed = True
            event.accept()
            return
        self._is_pointer_pressed = False
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if self._is_pointer_pressed:
            self._is_pointer_pressed = False
            if (event.button() == Qt.MouseButton.LeftButton
                    and self.rect().contains(event.position().toPoint())
                    and self.isEnabled()):
                self.toggle()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect().adjusted(1, 1, -1, -1)
        on = self.isChecked()
        track_color = QColor('#3b82f6' if on else '#374151')
        border_color = QColor('#3b82f6' if on else '#4b5563')
        painter.setPen(QPen(border_color, 1))
        painter.setBrush(track_color)
        radius = rect.height() / 2
        painter.drawRoundedRect(rect, radius, radius)

        knob_size = rect.height() - 4
        knob_x = rect.left() + 2 if not on else rect.right() - knob_size - 2
        knob = QRect(knob_x, rect.top() + 2, knob_size, knob_size)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor('#ffffff'))
        painter.drawEllipse(knob)


class InlineEditorResizeGrip(QFrame):
    def __init__(self, target: QPlainTextEdit, minimum_height: int = 72, maximum_height: int = 480):
        super().__init__(target)
        self.target = target
        self.minimum_height = minimum_height
        self.maximum_height = maximum_height
        self._drag_start_y = 0
        self._start_height = 0
        self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        self.setFixedSize(14, 14)
        self.target.installEventFilter(self)
        self.raise_()
        self._reposition()

    def eventFilter(self, watched, event):
        if watched is self.target:
            self._reposition()
        return super().eventFilter(watched, event)

    def _reposition(self):
        self.move(
            self.target.width() - self.width() - 2,
            self.target.height() - self.height() - 2,
        )

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start_y = event.globalPosition().toPoint().y()
            self._start_height = self.target.height()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            delta = event.globalPosition().toPoint().y() - self._drag_start_y
            new_height = max(
                self.minimum_height,
                min(self.maximum_height, self._start_height + delta),
            )
            self.target.setFixedHeight(new_height)
            self._reposition()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor('#7c8696'), 1)
        painter.setPen(pen)
        w = self.width()
        h = self.height()
        painter.drawLine(w - 10, h - 3, w - 3, h - 10)
        painter.drawLine(w - 7, h - 3, w - 3, h - 7)
        painter.drawLine(w - 13, h - 3, w - 3, h - 13)


class ClickableLabel(QLabel):
    clicked = Signal()

    def __init__(self, text: str = '', parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and self.rect().contains(event.position().toPoint())):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ModelAvailabilityComboBox(ModelSelectorComboBox):
    availability_requested = Signal()

    def showPopup(self):
        self.availability_requested.emit()
        super().showPopup()


class CaptionSettingsForm:
    MODEL_SETTING_KEY = 'auto_captioner_model_id'
    WD_TAGGER_THRESHOLD_KEY = 'wd_tagger_min_probability'
    CAMIE_TAGGER_THRESHOLD_KEY = 'camie_tagger_min_probability'

    GENERATION_DEFAULTS = {
        'min_new_tokens': 1,
        'max_new_tokens': 100,
        'num_beams': 1,
        'length_penalty': 1.0,
        'do_sample': False,
        'temperature': 1.0,
        'top_k': 50,
        'top_p': 1.0,
        'repetition_penalty': 1.0,
        'no_repeat_ngram_size': 3,
    }
    QWEN_GENERATION_DEFAULTS = {
        **GENERATION_DEFAULTS,
        'max_new_tokens': 4096,
    }

    def __init__(self, *, use_compact_style: bool = False,
                 unload_model_callback=None,
                 availability_callback=None):
        self.is_bitsandbytes_available = (
            importlib.util.find_spec('bitsandbytes') is not None
        )

        self.use_compact_style = use_compact_style
        self.layout_mode = load_auto_captioner_layout_mode()
        self._page_cache = {}
        self._prompting_loading = False
        self._active_prompting_mode: str | None = None
        self.basic_settings_form = None
        self.advanced_settings_form_container = None
        self.wd_tagger_settings_form_container = None
        self.compact_video_controls_row = None
        self.compact_device_gpu_row = None
        self.tabs_widget = None
        self._availability_initialized = False
        self.general_tab = None
        self.prompting_tab = None
        self.advanced_tab = None
        self.wd_tagger_tab = None
        self.unload_model_callback = unload_model_callback

        if not settings.contains(self.MODEL_SETTING_KEY):
            legacy_model_id = settings.value(
                'model_id',
                defaultValue=DEFAULT_SETTINGS[self.MODEL_SETTING_KEY],
                type=str,
            )
            settings.setValue(
                self.MODEL_SETTING_KEY,
                legacy_model_id or DEFAULT_SETTINGS[self.MODEL_SETTING_KEY],
            )
        self.model_combo_box = ModelAvailabilityComboBox(
            key=self.MODEL_SETTING_KEY,
            default=DEFAULT_SETTINGS[self.MODEL_SETTING_KEY],
        )
        if availability_callback is not None:
            self.model_combo_box.availability_requested.connect(
                availability_callback
            )
        self.model_combo_box.setEditable(True)
        self.model_combo_box.setIconSize(QSize(12, 12))
        model_combo_view = self.model_combo_box.view()
        if model_combo_view is not None:
            model_combo_view.setIconSize(QSize(12, 12))
        self.model_combo_box.addItems(self.get_local_model_paths())
        self.model_combo_box.addItems(MODELS)
        self.model_combo_box.currentTextChanged.connect(
            self._persist_selected_model
        )
        line_edit = self.model_combo_box.lineEdit()
        if line_edit is not None:
            line_edit.editingFinished.connect(
                lambda: self._persist_selected_model(
                    self.model_combo_box.currentText()
                )
            )
        self._restore_selected_model()
        self.model_cached_icon = self.model_combo_box.style().standardIcon(
            QStyle.StandardPixmap.SP_DialogApplyButton
        )
        self.model_partial_icon = self.model_combo_box.style().standardIcon(
            QStyle.StandardPixmap.SP_MessageBoxWarning
        )
        self.unload_model_button = QPushButton('X')
        self.unload_model_button.setToolTip(
            'Unload the currently cached local model and free its memory.\n'
            'Useful when testing different local models.'
        )
        self.unload_model_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.unload_model_button.setFlat(True)
        self.unload_model_button.setFixedSize(16, 16)
        self.unload_model_button.setStyleSheet(
            'QPushButton {'
            '  background: transparent;'
            '  border: none;'
            '  border-radius: 8px;'
            '  padding: 0px;'
            '  margin: 0px;'
            '  color: #9ca3af;'
            '  font-size: 11px;'
            '  font-weight: 700;'
            '}'
            'QPushButton:hover {'
            '  background: rgba(156, 163, 175, 0.16);'
            '  color: #f3f4f6;'
            '}'
            'QPushButton:pressed {'
            '  background: rgba(156, 163, 175, 0.24);'
            '  color: #ffffff;'
            '}'
            'QPushButton:disabled {'
            '  color: #6b7280;'
            '}'
        )
        if callable(self.unload_model_callback):
            self.unload_model_button.clicked.connect(self.unload_model_callback)

        field_history = get_field_history()
        history_endpoints = field_history.get_values('remote_address')
        endpoints = [
            'http://localhost:1234/v1/chat/completions',
            'http://localhost:11434/v1/chat/completions',
            'http://localhost:5000/v1/chat/completions',
            'https://generativelanguage.googleapis.com/v1beta/openai/chat/completions',
            'https://api.openai.com/v1/chat/completions',
            'https://api.groq.com/openai/v1/chat/completions',
        ]
        for h in reversed(history_endpoints):
            if h not in endpoints:
                endpoints.insert(0, h)

        self.remote_address_line_edit = FocusedScrollSettingsComboBox(key='remote_address')
        self.remote_address_line_edit.setEditable(True)
        self.remote_address_line_edit.addItems(endpoints)
        self.api_key_line_edit = SettingsLineEdit(key='api_key', default='')
        self.api_key_line_edit.setEchoMode(self.api_key_line_edit.EchoMode.Password)
        self.api_model_picker = RemoteModelPicker(
            self.remote_address_line_edit, self.api_key_line_edit,
        )
        self.api_max_tokens_spin_box = FocusedScrollSettingsSpinBox(
            key='api_max_tokens', default=8192, minimum=100, maximum=200000)
        self.api_timeout_spin_box = FocusedScrollSettingsSpinBox(
            key='api_timeout_seconds', default=300, minimum=10, maximum=7200)
        self.api_timeout_spin_box.setToolTip(
            'Remote API request timeout in seconds.\n'
            'Increase this for slow local servers or large Ideogram JSON outputs.'
        )
        self.video_fps_spin_box = FocusedScrollSettingsDoubleSpinBox(
            key='video_fps', default=1.0, minimum=0.1, maximum=8.0)
        self.video_fps_spin_box.setSingleStep(0.5)
        self.video_fps_spin_box.setToolTip(
            'How many frames per second to sample from the video.\n'
            'Higher values capture more motion detail but increase\n'
            'request size and API cost. 1.0 fps is a good default.\n'
            'Only applies to video files.')
        self.video_max_frames_spin_box = FocusedScrollSettingsSpinBox(
            key='video_max_frames', default=16, minimum=0, maximum=999)
        self.video_max_frames_spin_box.setToolTip(
            'Maximum number of frames sampled from video files.\n'
            'Acts as a cap regardless of fps and video length.\n'
            'Set to 0 to use automatic/native backend behavior with no extra cap.\n'
            'Set to 1 to caption only a single frame (fastest, no temporal analysis).\n'
            'Higher values give richer descriptions but cost more tokens.')
        self.disable_thinking_label_text = 'Disable reasoning (faster)'
        self.disable_thinking_tooltip = (
            'When checked, Qwen3.5 skips its internal reasoning chain (<think> block).\n'
            'This makes captioning 2-5x faster with minimal quality loss for\n'
            'straightforward descriptions. Disable this for complex video analysis\n'
            'where reasoning improves accuracy.'
        )
        self.disable_thinking_container, self.disable_thinking_check_box = (
            self._make_disable_thinking_container(
                use_switch=self.use_compact_style,
                checked=settings.value(
                    'disable_thinking',
                    defaultValue=DEFAULT_SETTINGS.get('disable_thinking', True),
                    type=bool,
                ),
            )
        )

        self.system_prompt_label = QLabel('System Prompt')
        self.system_prompt_text_edit = SettingsPlainTextEdit(
            key='system_prompt',
            default=PLAIN_CAPTION_SYSTEM_PROMPT,
        )
        self.system_prompt_text_edit.setToolTip(
            PROMPT_TEMPLATE_VARIABLES_TOOLTIP
        )
        set_text_edit_height(self.system_prompt_text_edit, 3)
        self.system_prompt_history_button = self._make_history_menu_button(
            'View System Prompt History',
        )
        self.system_prompt_history_button.setToolTip('View System Prompt History')
        self.system_prompt_history_action = QAction('History', self.system_prompt_history_button)
        self.system_prompt_reset_action = QAction(
            'Reset to Default',
            self.system_prompt_history_button,
        )
        self.system_prompt_history_button._history_menu.addAction(
            self.system_prompt_history_action
        )
        self.system_prompt_history_button._history_menu.addAction(
            self.system_prompt_reset_action
        )
        self.system_prompt_container = self._make_line_edit_row(
            self.system_prompt_text_edit,
            self.system_prompt_history_button,
        )

        self.prompt_label = QLabel('Prompt')
        self.prompt_text_edit = SettingsPlainTextEdit(key='prompt')
        self.prompt_text_edit.setToolTip(PROMPT_TEMPLATE_VARIABLES_TOOLTIP)
        set_text_edit_height(self.prompt_text_edit, 4)
        self.prompt_history_button = self._make_history_menu_button(
            'View Prompt History',
        )
        self.prompt_history_button.setToolTip('View Prompt History')
        self.prompt_history_action = QAction('History', self.prompt_history_button)
        self.prompt_reset_action = QAction(
            'Reset to Default',
            self.prompt_history_button,
        )
        self.prompt_history_button._history_menu.addAction(
            self.prompt_history_action
        )
        self.prompt_history_button._history_menu.addAction(
            self.prompt_reset_action
        )
        self.prompt_container = self._make_line_edit_row(
            self.prompt_text_edit,
            self.prompt_history_button,
        )

        self.caption_start_label = QLabel('Start caption with')
        self.caption_start_line_edit = SettingsLineEdit(key='caption_start')
        self.caption_start_line_edit.setClearButtonEnabled(True)
        self.caption_start_history_button = QPushButton('📜')
        self.caption_start_history_button.setToolTip('View History')
        self.caption_start_history_button.setMaximumWidth(30)
        self.caption_start_container = self._make_line_edit_row(
            self.caption_start_line_edit,
            self.caption_start_history_button,
        )

        self.caption_position_combo_box = FocusedScrollSettingsComboBox(
            key='caption_position')
        self.caption_position_combo_box.addItems(list(CaptionPosition))
        self.caption_exclude_tags_after_first_check_box = self._make_boolean_checkbox(
            'caption_exclude_tags_after_first',
            False,
            self.use_compact_style,
        )
        self.caption_exclude_tags_after_first_container = self._make_toggle_row(
            'Exclude existing tags after first caption',
            self.caption_exclude_tags_after_first_check_box,
            compact=self.use_compact_style,
        )
        self.caption_exclude_tags_after_first_container.setToolTip(
            'Before captioning, keep the first existing caption entry and '
            'exclude all later entries from the final caption.'
        )
        self.output_format_combo_box = FocusedScrollSettingsComboBox(
            key='caption_output_format'
        )
        self.output_format_combo_box.addItems(
            ['Plain caption', 'Ideogram 4 JSON']
        )
        self.output_format_combo_box.setToolTip(
            'Plain caption updates the normal TagGUI caption.\n'
            'Ideogram 4 JSON writes a validated .ideogram.json sidecar and '
            'preserves existing structured regions.'
        )
        self.remote_structured_output_check_box = self._make_boolean_checkbox(
            'remote_ideogram_structured_output',
            False,
            self.use_compact_style,
        )
        self.remote_structured_output_container = self._make_toggle_row(
            'Enforce JSON schema (remote)',
            self.remote_structured_output_check_box,
            compact=self.use_compact_style,
        )
        self.remote_structured_output_container.setToolTip(
            'Send an OpenAI-compatible response_format JSON schema for '
            'Ideogram output. LM Studio supports this, but some remote models '
            'or API-compatible servers do not.'
        )

        self.skip_hash_check_box = self._make_boolean_checkbox(
            'skip_hash', True, self.use_compact_style)
        self.skip_hash_container = self._make_toggle_row(
            'Skip hash tags when inserting in prompt',
            self.skip_hash_check_box,
            compact=self.use_compact_style,
        )

        self.device_label = QLabel('Device')
        self.gpu_index_label = QLabel('GPU index')
        self.device_combo_box = FocusedScrollSettingsComboBox(key='device')
        self.device_combo_box.addItems(list(CaptionDevice))

        self.load_in_4_bit_check_box = self._make_boolean_checkbox(
            'load_in_4_bit', True, self.use_compact_style)
        self.load_in_4_bit_container = self._make_toggle_row(
            'Load in 4-bit',
            self.load_in_4_bit_check_box,
            compact=self.use_compact_style,
        )

        self.limit_to_crop_check_box = self._make_boolean_checkbox(
            'limit_to_crop', True, self.use_compact_style)
        self.limit_to_crop_container = self._make_toggle_row(
            'Limit to crop',
            self.limit_to_crop_check_box,
            compact=self.use_compact_style,
        )

        self.remove_tag_separators_check_box = self._make_boolean_checkbox(
            'remove_tag_separators', True, self.use_compact_style)
        self.remove_tag_separators_container = self._make_toggle_row(
            'Remove tag separators in caption',
            self.remove_tag_separators_check_box,
            compact=self.use_compact_style,
        )

        self.remove_new_lines_check_box = self._make_boolean_checkbox(
            'remove_new_lines', False, self.use_compact_style)
        self.remove_new_lines_container = self._make_toggle_row(
            'Remove new lines in caption',
            self.remove_new_lines_check_box,
            compact=self.use_compact_style,
        )

        self.show_probabilities_check_box = self._make_boolean_checkbox(
            'wd_tagger_show_probabilities', True, self.use_compact_style)
        self.use_sampling_check_box = self._make_boolean_checkbox(
            'do_sample', False, self.use_compact_style)
        self.use_sampling_container = self._make_toggle_row(
            'Use sampling',
            self.use_sampling_check_box,
            compact=self.use_compact_style,
        )

        self.bad_words_line_edit = SettingsLineEdit(key='bad_words')
        self.bad_words_line_edit.setClearButtonEnabled(True)
        self.bad_words_history_button = QPushButton('📜')
        self.bad_words_history_button.setToolTip('View History')
        self.bad_words_history_button.setMaximumWidth(30)
        self.bad_words_container = self._make_line_edit_row(
            self.bad_words_line_edit,
            self.bad_words_history_button,
        )

        self.forced_words_line_edit = SettingsLineEdit(key='forced_words')
        self.forced_words_line_edit.setClearButtonEnabled(True)
        self.forced_words_history_button = QPushButton('📜')
        self.forced_words_history_button.setToolTip('View History')
        self.forced_words_history_button.setMaximumWidth(30)
        self.forced_words_container = self._make_line_edit_row(
            self.forced_words_line_edit,
            self.forced_words_history_button,
        )

        self.min_probability_spin_box = FocusedScrollSettingsDoubleSpinBox(
            key=self.WD_TAGGER_THRESHOLD_KEY,
            default=0.4,
            minimum=0.01,
            maximum=1,
        )
        self.min_probability_spin_box.setSingleStep(0.01)
        self.max_tags_spin_box = FocusedScrollSettingsSpinBox(
            key='wd_tagger_max_tags', default=30, minimum=1, maximum=999)
        self.tags_to_exclude_text_edit = SettingsPlainTextEdit(
            key='wd_tagger_tags_to_exclude')
        set_text_edit_height(self.tags_to_exclude_text_edit, 4)

        self.min_new_token_count_spin_box = FocusedScrollSettingsSpinBox(
            key='min_new_tokens', default=1, minimum=1, maximum=8192)
        self.max_new_token_count_spin_box = FocusedScrollSettingsSpinBox(
            key='max_new_tokens', default=100, minimum=1, maximum=8192)
        self.beam_count_spin_box = FocusedScrollSettingsSpinBox(
            key='num_beams', default=1, minimum=1, maximum=99)
        self.length_penalty_spin_box = FocusedScrollSettingsDoubleSpinBox(
            key='length_penalty', default=1, minimum=-5, maximum=5)
        self.length_penalty_spin_box.setSingleStep(0.1)
        self.temperature_spin_box = FocusedScrollSettingsDoubleSpinBox(
            key='temperature', default=1, minimum=0.01, maximum=2)
        self.temperature_spin_box.setSingleStep(0.01)
        self.top_k_spin_box = FocusedScrollSettingsSpinBox(
            key='top_k', default=50, minimum=0, maximum=200)
        self.top_p_spin_box = FocusedScrollSettingsDoubleSpinBox(
            key='top_p', default=1, minimum=0, maximum=1)
        self.top_p_spin_box.setSingleStep(0.01)
        self.repetition_penalty_spin_box = FocusedScrollSettingsDoubleSpinBox(
            key='repetition_penalty', default=1, minimum=1, maximum=2)
        self.repetition_penalty_spin_box.setSingleStep(0.01)
        self.no_repeat_ngram_size_spin_box = FocusedScrollSettingsSpinBox(
            key='no_repeat_ngram_size', default=3, minimum=0, maximum=5)
        self.gpu_index_spin_box = FocusedScrollSettingsSpinBox(
            key='gpu_index', default=0, minimum=0, maximum=9)
        self._configure_compact_responsive_fields()

        self.toggle_advanced_settings_form_button = TallPushButton(
            'Show Advanced Settings')
        self.reset_advanced_defaults_button = QPushButton(
            'Reset Advanced Defaults')
        self.reset_advanced_defaults_button.setObjectName(
            'autoCaptionerSecondaryButton')
        self.reset_advanced_defaults_button.clicked.connect(
            self.reset_generation_defaults)
        self.horizontal_line = HorizontalLine()

        self._advanced_settings_container = QWidget()
        self.advanced_settings_form_container = self._advanced_settings_container
        advanced_settings_form = QFormLayout(self.advanced_settings_form_container)
        advanced_settings_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        advanced_settings_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        bad_forced_words_form = QFormLayout()
        bad_forced_words_form.setRowWrapPolicy(
            QFormLayout.RowWrapPolicy.WrapAllRows)
        bad_forced_words_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        bad_forced_words_form.addRow('Discourage from caption', self.bad_words_container)
        bad_forced_words_form.addRow('Include in caption', self.forced_words_container)
        self._bad_forced_words_form = bad_forced_words_form
        advanced_settings_form.addRow(bad_forced_words_form)
        advanced_settings_form.addRow(HorizontalLine())
        advanced_settings_form.addRow('Minimum tokens', self.min_new_token_count_spin_box)
        advanced_settings_form.addRow('Maximum tokens', self.max_new_token_count_spin_box)
        advanced_settings_form.addRow('Number of beams', self.beam_count_spin_box)
        advanced_settings_form.addRow('Length penalty', self.length_penalty_spin_box)
        advanced_settings_form.addRow('Use sampling', self.use_sampling_check_box)
        advanced_settings_form.addRow('Temperature', self.temperature_spin_box)
        advanced_settings_form.addRow('Top-k', self.top_k_spin_box)
        advanced_settings_form.addRow('Top-p', self.top_p_spin_box)
        advanced_settings_form.addRow('Repetition penalty', self.repetition_penalty_spin_box)
        advanced_settings_form.addRow('No repeat n-gram size', self.no_repeat_ngram_size_spin_box)
        advanced_settings_form.addRow(self.reset_advanced_defaults_button)
        advanced_settings_form.addRow(HorizontalLine())
        advanced_settings_form.addRow('GPU index', self.gpu_index_spin_box)
        self.advanced_settings_form_container.hide()

        self._wd_tagger_settings_container = QWidget()
        self.wd_tagger_settings_form_container = self._wd_tagger_settings_container
        wd_tagger_settings_form = QFormLayout(self.wd_tagger_settings_form_container)
        wd_tagger_settings_form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        wd_tagger_settings_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.tags_to_exclude_form = QFormLayout()
        self.tags_to_exclude_form.setRowWrapPolicy(
            QFormLayout.RowWrapPolicy.WrapAllRows)
        self.tags_to_exclude_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.tags_to_exclude_form.addRow('Tags to exclude', self.tags_to_exclude_text_edit)
        wd_tagger_settings_form.addRow('Show probabilities', self.show_probabilities_check_box)
        wd_tagger_settings_form.addRow('Minimum probability', self.min_probability_spin_box)
        wd_tagger_settings_form.addRow('Maximum tags', self.max_tags_spin_box)
        wd_tagger_settings_form.addRow(self.tags_to_exclude_form)
        self.wd_tagger_settings_form_container.hide()

        self.model_combo_box.currentTextChanged.connect(self.show_settings_for_model)
        self.model_combo_box.currentTextChanged.connect(
            lambda _text: self.refresh_selected_model_status()
        )
        self.output_format_combo_box.currentTextChanged.connect(
            self._apply_output_format_mode
        )
        self.system_prompt_text_edit.textChanged.connect(
            self._persist_active_prompting_fields
        )
        self.prompt_text_edit.textChanged.connect(
            self._persist_active_prompting_fields
        )
        self.system_prompt_reset_action.triggered.connect(
            self.reset_current_mode_system_prompt
        )
        self.prompt_reset_action.triggered.connect(
            self.reset_current_mode_prompt
        )
        self.device_combo_box.currentTextChanged.connect(self.set_load_in_4_bit_visibility)
        self.toggle_advanced_settings_form_button.clicked.connect(self.toggle_advanced_settings_form)
        self.min_new_token_count_spin_box.valueChanged.connect(self.max_new_token_count_spin_box.setMinimum)
        self.max_new_token_count_spin_box.valueChanged.connect(self.min_new_token_count_spin_box.setMaximum)

        if not self.is_bitsandbytes_available:
            self.load_in_4_bit_check_box.setChecked(False)
        self._apply_output_format_mode(
            self.output_format_combo_box.currentText()
        )

    def _persist_selected_model(self, model_id: str):
        model_id = str(model_id or '').strip()
        if not model_id:
            return
        settings.setValue(self.MODEL_SETTING_KEY, model_id)
        settings.sync()

    def _restore_selected_model(self):
        saved_model_id = settings.value(
            self.MODEL_SETTING_KEY,
            defaultValue=DEFAULT_SETTINGS[self.MODEL_SETTING_KEY],
            type=str,
        )
        saved_model_id = str(saved_model_id or '').strip()
        if not saved_model_id:
            saved_model_id = DEFAULT_SETTINGS[self.MODEL_SETTING_KEY]
        signals_were_blocked = self.model_combo_box.blockSignals(True)
        try:
            index = self.model_combo_box.findText(saved_model_id)
            if index >= 0:
                self.model_combo_box.setCurrentIndex(index)
            else:
                self.model_combo_box.setEditText(saved_model_id)
        finally:
            self.model_combo_box.blockSignals(signals_were_blocked)
        self._persist_selected_model(self.model_combo_box.currentText())

    def _make_form(self, *, wrap_all_rows: bool = True, label_right: bool = False) -> QFormLayout:
        form = QFormLayout()
        if wrap_all_rows:
            form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        if label_right:
            form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        return form

    def _make_line_edit_row(self, field_widget: QWidget, button: QWidget) -> QWidget:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        field_widget.setMinimumWidth(0)
        field_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        button.setSizePolicy(
            QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed,
        )
        layout.addWidget(field_widget, 1)
        layout.addWidget(button, 0)
        return container

    def _make_history_menu_button(self, tooltip: str) -> QPushButton:
        button = QPushButton()
        button.setText('📜')
        button.setToolTip(tooltip)
        button.setMaximumWidth(30)
        button.setMaximumHeight(40)
        button.setSizePolicy(
            QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed,
        )
        menu = QMenu(button)
        button._history_menu = menu
        button.clicked.connect(
            lambda: menu.popup(
                button.mapToGlobal(button.rect().bottomLeft())
            )
        )
        return button

    def _make_boolean_checkbox(self, key: str, default: bool, use_switch: bool) -> SettingsBigCheckBox:
        checkbox_cls = SettingsSwitchCheckBox if use_switch else SettingsBigCheckBox
        return checkbox_cls(key=key, default=default)

    def _make_toggle_row(
        self,
        label_text: str,
        checkbox: SettingsBigCheckBox,
        *,
        compact: bool = False,
    ) -> QWidget:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8 if compact else 4)
        label = _FieldLabel(label_text) if compact else QLabel(label_text)
        if compact:
            layout.addWidget(checkbox)
            layout.addWidget(label)
            layout.addStretch(1)
        else:
            layout.addWidget(label)
            layout.addWidget(checkbox)
        return container

    def _make_field_block(self, label_text: str, widget: QWidget) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        label = _FieldLabel(label_text)
        label.setProperty('autoCaptionerFieldLabel', True)
        layout.addWidget(label)
        layout.addWidget(widget)
        return container

    def _make_dual_field_row(
        self,
        left_label: str,
        left_widget: QWidget,
        right_label: str,
        right_widget: QWidget,
    ) -> QWidget:
        container = _PairedFields()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(self._make_field_block(left_label, left_widget), 1)
        layout.addWidget(self._make_field_block(right_label, right_widget), 1)
        return container

    def _configure_compact_responsive_fields(self):
        # Long model IDs and endpoint history must not set the width of the form.
        if self.use_compact_style:
            for combo in (self.remote_address_line_edit, self.output_format_combo_box,
                          self.caption_position_combo_box, self.device_combo_box):
                combo.setSizeAdjustPolicy(combo.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        responsive_widgets = [
            self.model_combo_box,
            self.remote_address_line_edit,
            self.api_key_line_edit,
            self.api_model_picker,
            self.api_max_tokens_spin_box,
            self.video_fps_spin_box,
            self.video_max_frames_spin_box,
            self.device_combo_box,
            self.gpu_index_spin_box,
            self.caption_position_combo_box,
        ]
        if self.use_compact_style:
            responsive_widgets.extend((self.output_format_combo_box, self.api_timeout_spin_box))
        for widget in responsive_widgets:
            widget.setMinimumWidth(0)
            widget.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Fixed,
            )

    @staticmethod
    def _get_model_artifact_kind(model_id: str) -> str:
        return get_model_artifact_kind(model_id)

    @staticmethod
    def _get_model_revision(model_id: str) -> str | None:
        return get_model_download_revision(model_id)

    def _get_install_state(self, model_id: str):
        models_directory_path = settings.value(
            'models_directory_path',
            defaultValue=DEFAULT_SETTINGS['models_directory_path'],
            type=str,
        )
        models_directory_path = (
            Path(models_directory_path)
            if models_directory_path else None
        )
        return get_model_install_state(
            model_id,
            models_directory_path,
            artifact_kind=self._get_model_artifact_kind(model_id),
            revision=self._get_model_revision(model_id),
        )

    def refresh_model_availability(self):
        for index in range(self.model_combo_box.count()):
            model_id = self.model_combo_box.itemText(index)
            install_state = self._get_install_state(model_id)
            if install_state.status in ('cached', 'local'):
                self.model_combo_box.setItemIcon(index, self.model_cached_icon)
            elif install_state.status == 'partial':
                self.model_combo_box.setItemIcon(index, self.model_partial_icon)
            else:
                self.model_combo_box.setItemIcon(index, QIcon())
            self.model_combo_box.setItemData(
                index,
                install_state.detail,
                Qt.ItemDataRole.ToolTipRole,
            )
        self.refresh_selected_model_status()
        self._availability_initialized = True

    def refresh_selected_model_status(self):
        model_id = str(self.model_combo_box.currentText() or '').strip()
        if not model_id:
            self.model_combo_box.setToolTip('')
            return

        install_state = self._get_install_state(model_id)
        self.model_combo_box.setToolTip(install_state.detail)

    def _make_disable_thinking_container(self, *, use_switch: bool, checked: bool) -> tuple[QWidget, QWidget]:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        checkbox_cls = SettingsSwitchCheckBox if use_switch else SettingsBigCheckBox
        checkbox = checkbox_cls(key='disable_thinking', default=True)
        checkbox.setToolTip(self.disable_thinking_tooltip)
        checkbox.setChecked(checked)
        if use_switch:
            layout.addWidget(checkbox)
            layout.addWidget(_FieldLabel(self.disable_thinking_label_text))
            layout.addStretch(1)
        else:
            layout.addWidget(QLabel(self.disable_thinking_label_text))
            layout.addWidget(checkbox)
        return container, checkbox

    def reset_generation_defaults(self):
        defaults = self._get_generation_defaults_for_current_model()
        self.min_new_token_count_spin_box.setValue(
            defaults['min_new_tokens'])
        self.max_new_token_count_spin_box.setValue(
            defaults['max_new_tokens'])
        self.beam_count_spin_box.setValue(
            defaults['num_beams'])
        self.length_penalty_spin_box.setValue(
            defaults['length_penalty'])
        self.use_sampling_check_box.setChecked(
            defaults['do_sample'])
        self.temperature_spin_box.setValue(
            defaults['temperature'])
        self.top_k_spin_box.setValue(defaults['top_k'])
        self.top_p_spin_box.setValue(defaults['top_p'])
        self.repetition_penalty_spin_box.setValue(
            defaults['repetition_penalty'])
        self.no_repeat_ngram_size_spin_box.setValue(
            defaults['no_repeat_ngram_size'])

    def _get_generation_defaults_for_current_model(self) -> dict:
        lowercase_id = self.model_combo_box.currentText().lower()
        if ('qwen2.5-vl' in lowercase_id or 'qwen3.5' in lowercase_id
                or 'gemma-4' in lowercase_id):
            return self.QWEN_GENERATION_DEFAULTS
        return self.GENERATION_DEFAULTS

    def _apply_model_suggested_generation_defaults(self, model_id: str):
        lowercase_id = str(model_id or '').lower()
        if ('qwen2.5-vl' not in lowercase_id
                and 'qwen3.5' not in lowercase_id
                and 'gemma-4' not in lowercase_id):
            return

        current_max_new_tokens = self.max_new_token_count_spin_box.value()
        if current_max_new_tokens == self.GENERATION_DEFAULTS['max_new_tokens']:
            self.max_new_token_count_spin_box.setValue(
                self.QWEN_GENERATION_DEFAULTS['max_new_tokens']
            )

    def _make_compact_secondary_button_row(self, button: QPushButton) -> QWidget:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(button)
        layout.addStretch(1)
        return container

    def _make_compact_separator(self) -> QWidget:
        line = HorizontalLine()
        line.setObjectName('autoCaptionerCompactSeparator')
        return line

    def _make_compact_spacer(self, height: int = 4) -> QWidget:
        spacer = QWidget()
        spacer.setFixedHeight(height)
        return spacer

    @staticmethod
    def _toggle_checkbox_from_row(container: QWidget) -> SettingsBigCheckBox:
        for child in container.findChildren(SettingsBigCheckBox):
            return child
        raise RuntimeError('Expected toggle row to contain a checkbox')

    def _make_model_selector_row(self) -> QWidget:
        container = QWidget()
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.model_combo_box.setMinimumWidth(0)
        self.model_combo_box.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.unload_model_button.setSizePolicy(
            QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed,
        )
        layout.addWidget(self.model_combo_box, 1)
        layout.addWidget(self.unload_model_button, 0)
        return container

    def set_unload_button_state(self, *, visible: bool, enabled: bool):
        self.unload_model_button.setVisible(visible)
        self.unload_model_button.setEnabled(enabled)

    def _build_classic_basic_form(self) -> QFormLayout:
        container = QWidget()
        form = self._make_form(wrap_all_rows=True)
        container.setLayout(form)
        self.basic_settings_form = form
        form.addRow('Model', self._make_model_selector_row())
        form.addRow('Output format', self.output_format_combo_box)
        form.addRow('OAI Compatible Endpoint', self.remote_address_line_edit)
        form.addRow('API Key', self.api_key_line_edit)
        form.addRow('API Model Name', self.api_model_picker)
        form.addRow('Max output tokens', self.api_max_tokens_spin_box)
        form.addRow('Remote timeout', self.api_timeout_spin_box)
        form.addRow(self.remote_structured_output_container)
        form.addRow('Video FPS', self.video_fps_spin_box)
        form.addRow('Max video frames', self.video_max_frames_spin_box)
        form.addRow(self.disable_thinking_container)
        form.addRow(self.system_prompt_label, self.system_prompt_container)
        form.addRow(self.prompt_label, self.prompt_container)
        form.addRow(self.caption_start_label, self.caption_start_container)
        form.addRow('Caption position', self.caption_position_combo_box)
        form.addRow(self.caption_exclude_tags_after_first_container)
        form.addRow(self.skip_hash_container)
        form.addRow(self.device_label, self.device_combo_box)
        form.addRow(self.gpu_index_label, self.gpu_index_spin_box)
        form.addRow(self.load_in_4_bit_container)
        form.addRow(self.remove_tag_separators_container)
        form.addRow(self.remove_new_lines_container)
        form.addRow(self.limit_to_crop_container)
        return container

    def _build_compact_general_form(self) -> QFormLayout:
        container = QWidget()
        form = self._make_form(wrap_all_rows=True)
        form.setContentsMargins(0, 4, 2, 4)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        container.setLayout(form)
        self.basic_settings_form = form
        for text, field in (
            ('Model', self._make_model_selector_row()),
            ('Output format', self.output_format_combo_box),
            ('OAI Compatible Endpoint', self.remote_address_line_edit),
            ('API Key', self.api_key_line_edit),
            ('API Model Name', self.api_model_picker),
            ('Max output tokens', self.api_max_tokens_spin_box),
            ('Remote timeout', self.api_timeout_spin_box),
        ):
            label = _FieldLabel(text)
            label.setBuddy(field)
            form.addRow(label, field)
        form.addRow(self.remote_structured_output_container)
        self.compact_video_controls_row = self._make_dual_field_row(
            'Video FPS',
            self.video_fps_spin_box,
            'Max video frames',
            self.video_max_frames_spin_box,
        )
        form.addRow(self.compact_video_controls_row)
        self.compact_device_gpu_row = self._make_dual_field_row(
            'Device',
            self.device_combo_box,
            'GPU index',
            self.gpu_index_spin_box,
        )
        form.addRow(self.compact_device_gpu_row)
        form.addRow(self.load_in_4_bit_container)
        form.addRow(self.disable_thinking_container)
        return container

    def _build_prompting_form(self) -> QFormLayout:
        if self.use_compact_style:
            return self._build_compact_prompting_form()

        container = QWidget()
        form = self._make_form(wrap_all_rows=True)
        container.setLayout(form)
        form.addRow(self.system_prompt_label, self.system_prompt_container)
        form.addRow(self.prompt_label, self.prompt_container)
        form.addRow(self.caption_start_label, self.caption_start_container)
        form.addRow('Caption position', self.caption_position_combo_box)
        form.addRow(self.caption_exclude_tags_after_first_container)
        form.addRow(self.skip_hash_container)
        form.addRow(self.remove_tag_separators_container)
        form.addRow(self.remove_new_lines_container)
        form.addRow(self.limit_to_crop_container)
        return container

    def _build_advanced_form(self) -> QFormLayout:
        if self.use_compact_style:
            return self._build_compact_advanced_form()

        container = QWidget()
        form = self._make_form(label_right=True)
        container.setLayout(form)
        form.addRow(self._bad_forced_words_form)
        form.addRow(HorizontalLine())
        form.addRow('Minimum tokens', self.min_new_token_count_spin_box)
        form.addRow('Maximum tokens', self.max_new_token_count_spin_box)
        form.addRow('Number of beams', self.beam_count_spin_box)
        form.addRow('Length penalty', self.length_penalty_spin_box)
        form.addRow('Use sampling', self.use_sampling_check_box)
        form.addRow('Temperature', self.temperature_spin_box)
        form.addRow('Top-k', self.top_k_spin_box)
        form.addRow('Top-p', self.top_p_spin_box)
        form.addRow('Repetition penalty', self.repetition_penalty_spin_box)
        form.addRow('No repeat n-gram size', self.no_repeat_ngram_size_spin_box)
        return container

    def _build_compact_prompting_form(self) -> QWidget:
        self._configure_compact_resizable_text_edit(
            self.system_prompt_text_edit,
            minimum_height=72,
            maximum_height=420,
            initial_height=120,
        )
        self._configure_compact_resizable_text_edit(
            self.prompt_text_edit,
            minimum_height=96,
            maximum_height=520,
            initial_height=144,
        )

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        layout.addWidget(self._make_compact_text_panel(
            'System Prompt',
            self.system_prompt_text_edit,
            self.system_prompt_history_button,
        ))
        layout.addWidget(self._make_compact_text_panel(
            'Prompt',
            self.prompt_text_edit,
            self.prompt_history_button,
        ))
        layout.addWidget(self._make_field_block(
            'Start caption with',
            self.caption_start_container,
        ))
        layout.addWidget(self._make_field_block(
            'Caption position',
            self.caption_position_combo_box,
        ))
        layout.addWidget(self.caption_exclude_tags_after_first_container)
        layout.addWidget(self.skip_hash_container)
        layout.addWidget(self.remove_tag_separators_container)
        layout.addWidget(self.remove_new_lines_container)
        layout.addWidget(self.limit_to_crop_container)
        layout.addStretch(1)
        return container

    def _configure_compact_resizable_text_edit(
        self,
        text_edit: QPlainTextEdit,
        *,
        minimum_height: int,
        maximum_height: int,
        initial_height: int,
    ):
        text_edit.setMinimumWidth(0)
        text_edit.setMinimumHeight(minimum_height)
        text_edit.setMaximumHeight(maximum_height)
        text_edit.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        text_edit.setFixedHeight(initial_height)
        existing_grip = getattr(text_edit, '_inline_resize_grip', None)
        if existing_grip is None:
            text_edit._inline_resize_grip = InlineEditorResizeGrip(
                text_edit,
                minimum_height=minimum_height,
                maximum_height=maximum_height,
            )
        else:
            existing_grip.minimum_height = minimum_height
            existing_grip.maximum_height = maximum_height
            existing_grip._reposition()

    def _build_compact_advanced_form(self) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        layout.addWidget(self._make_field_block(
            'Discourage from caption',
            self.bad_words_container,
        ))
        layout.addWidget(self._make_field_block(
            'Include in caption',
            self.forced_words_container,
        ))
        layout.addWidget(self._make_dual_field_row(
            'Minimum tokens',
            self.min_new_token_count_spin_box,
            'Maximum tokens',
            self.max_new_token_count_spin_box,
        ))
        layout.addWidget(self._make_dual_field_row(
            'Number of beams',
            self.beam_count_spin_box,
            'Length penalty',
            self.length_penalty_spin_box,
        ))
        layout.addWidget(self.use_sampling_container)
        layout.addWidget(self._make_dual_field_row(
            'Temperature',
            self.temperature_spin_box,
            'Top-k',
            self.top_k_spin_box,
        ))
        layout.addWidget(self._make_dual_field_row(
            'Top-p',
            self.top_p_spin_box,
            'Repetition penalty',
            self.repetition_penalty_spin_box,
        ))
        layout.addWidget(self._make_field_block(
            'No repeat n-gram size',
            self.no_repeat_ngram_size_spin_box,
        ))
        layout.addWidget(self._make_compact_spacer(2))
        layout.addWidget(
            self._make_compact_secondary_button_row(
                self.reset_advanced_defaults_button
            )
        )
        layout.addStretch(1)
        return container

    def _make_compact_text_panel(
        self,
        label_text: str,
        field_widget: QWidget,
        controls_widget: QWidget,
    ) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        field_widget.setMinimumWidth(0)
        field_widget.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Expanding,
        )
        controls_widget.setSizePolicy(
            QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed,
        )

        label = QLabel(label_text)
        label.setProperty('autoCaptionerFieldLabel', True)

        editor_row = QWidget()
        editor_row_layout = QHBoxLayout(editor_row)
        editor_row_layout.setContentsMargins(0, 0, 0, 0)
        editor_row_layout.setSpacing(4)
        editor_row_layout.addWidget(field_widget, 1)
        editor_row_layout.addWidget(controls_widget, 0)

        layout.addWidget(label)
        layout.addWidget(editor_row, 1)
        return container

    def _build_wd_tagger_form(self) -> QFormLayout:
        container = QWidget()
        form = self._make_form(label_right=True)
        container.setLayout(form)
        form.addRow('Show probabilities', self.show_probabilities_check_box)
        form.addRow('Minimum probability', self.min_probability_spin_box)
        form.addRow('Maximum tags', self.max_tags_spin_box)
        form.addRow(self.tags_to_exclude_form)
        return container

    def build_page(self, layout_mode: str) -> QWidget:
        layout_mode = normalize_auto_captioner_layout_mode(layout_mode)
        cached_page = self._page_cache.get(layout_mode)
        if cached_page is not None:
            self.layout_mode = layout_mode
            return cached_page
        self.layout_mode = layout_mode

        page = QWidget()
        root_layout = QVBoxLayout(page)
        if layout_mode == AUTO_CAPTIONER_LAYOUT_MODE_COMPACT:
            root_layout.setContentsMargins(0, 8, 0, 8)
            root_layout.setSpacing(8)

        if layout_mode == AUTO_CAPTIONER_LAYOUT_MODE_CLASSIC:
            root_layout.addWidget(self._build_classic_basic_form())
            root_layout.addWidget(self.wd_tagger_settings_form_container)
            root_layout.addWidget(self.horizontal_line)
            root_layout.addWidget(self.toggle_advanced_settings_form_button)
            root_layout.addWidget(self.advanced_settings_form_container)
            root_layout.addStretch(1)
            self.advanced_settings_form_container.hide()
            self.toggle_advanced_settings_form_button.setText('Show Advanced Settings')
        else:
            root_layout.addWidget(self._build_tabs())
            root_layout.addStretch(1)
        self.show_settings_for_model(self.model_combo_box.currentText())
        self.set_load_in_4_bit_visibility(self.device_combo_box.currentText())
        self._page_cache[layout_mode] = page
        return page

    def _wrap_tab_content(self, content_widget: QWidget) -> QScrollArea:
        scroll_area = QScrollArea()
        scroll_area.setObjectName('autoCaptionerTabScrollArea')
        scroll_area.setMinimumHeight(0)
        scroll_area.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content_widget.setMinimumHeight(0)
        content_widget.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        scroll_area.setWidget(content_widget)
        return scroll_area

    def _build_tabs(self) -> QTabWidget:
        tabs = QTabWidget()
        self.tabs_widget = tabs
        tabs.setUsesScrollButtons(True)
        tabs.setMinimumHeight(0)
        tabs.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Expanding,
        )
        tabs.setDocumentMode(True)
        tabs.setTabPosition(QTabWidget.TabPosition.North)
        try:
            tabs.tabBar().setExpanding(True)
        except Exception:
            pass

        self.general_tab = QWidget()
        self.general_tab.setMinimumHeight(0)
        self.general_tab.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        general_layout = QVBoxLayout(self.general_tab)
        general_layout.setContentsMargins(0, 0, 0, 0)
        general_layout.setSpacing(8)
        general_layout.addWidget(
            self._wrap_tab_content(self._build_compact_general_form()))

        self.prompting_tab = QWidget()
        self.prompting_tab.setMinimumHeight(0)
        self.prompting_tab.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        prompting_layout = QVBoxLayout(self.prompting_tab)
        prompting_layout.setContentsMargins(0, 0, 0, 0)
        prompting_layout.setSpacing(8)
        prompting_layout.addWidget(
            self._wrap_tab_content(self._build_prompting_form()))

        self.advanced_tab = QWidget()
        self.advanced_tab.setMinimumHeight(0)
        self.advanced_tab.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        advanced_layout = QVBoxLayout(self.advanced_tab)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(8)
        self.advanced_settings_form_container = self._build_advanced_form()
        self.advanced_settings_form_container.setMinimumHeight(0)
        self.advanced_settings_form_container.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred,
        )
        advanced_layout.addWidget(self._wrap_tab_content(self.advanced_settings_form_container))

        self.wd_tagger_tab = QWidget()
        self.wd_tagger_tab.setMinimumHeight(0)
        self.wd_tagger_tab.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        wd_layout = QVBoxLayout(self.wd_tagger_tab)
        wd_layout.setContentsMargins(0, 0, 0, 0)
        wd_layout.setSpacing(8)
        self.wd_tagger_settings_form_container = self._build_wd_tagger_form()
        wd_layout.addWidget(
            self._wrap_tab_content(self.wd_tagger_settings_form_container))

        tabs.addTab(self.general_tab, 'General')
        tabs.addTab(self.prompting_tab, 'Prompting')
        tabs.addTab(self.advanced_tab, 'Advanced')
        tabs.addTab(self.wd_tagger_tab, 'Tagger')
        self._sync_tab_visibility(self.model_combo_box.currentText())
        return tabs

    def _sync_tab_visibility(self, model_id: str):
        if self.tabs_widget is None:
            return
        model_kind = get_model_kind(model_id)
        is_tagger_model_selected = is_tagger_model(model_id)
        is_remote_model = model_kind == MODEL_KIND_REMOTE
        is_local_model = not is_tagger_model_selected and not is_remote_model
        for idx, visible in (
            (0, True),
            (1, not is_tagger_model_selected),
            (2, is_local_model),
            (3, is_tagger_model_selected),
        ):
            try:
                self.tabs_widget.setTabVisible(idx, visible)
            except Exception:
                try:
                    self.tabs_widget.widget(idx).setVisible(visible)
                except Exception:
                    pass

    def get_local_model_paths(self) -> list[str]:
        models_directory_path = settings.value(
            'models_directory_path',
            defaultValue=DEFAULT_SETTINGS['models_directory_path'], type=str)
        if not models_directory_path:
            return []
        models_directory_path = Path(models_directory_path)
        print(f'Loading local auto-captioning model paths under '
              f'{models_directory_path}...')
        config_paths = set(models_directory_path.glob('**/config.json'))
        selected_tags_paths = set(
            models_directory_path.glob('**/selected_tags.csv'))
        camie_metadata_paths = set(
            models_directory_path.glob('**/camie-tagger-v2-metadata.json'))
        model_directory_paths = sorted({
            str(path.parent)
            for path in (
                config_paths | selected_tags_paths | camie_metadata_paths
            )
        })
        print(f'Loaded {len(model_directory_paths)} model '
              f'{pluralize("path", len(model_directory_paths))}.')
        return model_directory_paths

    @Slot(str)
    def show_settings_for_model(self, model_id: str):
        model_kind = get_model_kind(model_id)
        is_tagger_model_selected = is_tagger_model(model_id)
        is_remote_model = model_kind == MODEL_KIND_REMOTE
        is_local_model = not is_tagger_model_selected and not is_remote_model
        supports_device_selection = (
            is_local_model or model_kind == MODEL_KIND_CAMIE_TAGGER
        )
        lowercase_id = model_id.lower()
        is_qwen_model = ('qwen2.5-vl' in lowercase_id
                         or 'qwen3.5' in lowercase_id)
        is_gemma_model = 'gemma-4' in lowercase_id
        if model_kind == MODEL_KIND_CAMIE_TAGGER:
            self.min_probability_spin_box.set_settings_key(
                self.CAMIE_TAGGER_THRESHOLD_KEY,
                default=0.49,
            )
            self.min_probability_spin_box.setToolTip(
                'Camie Tagger v2 recommends 0.49 for balanced rare-tag '
                'coverage. This value is stored separately from WD Tagger.'
            )
        elif model_kind == MODEL_KIND_WD_TAGGER:
            self.min_probability_spin_box.set_settings_key(
                self.WD_TAGGER_THRESHOLD_KEY,
                default=0.4,
            )
            self.min_probability_spin_box.setToolTip('')

        self.wd_tagger_settings_form_container.setVisible(
            is_tagger_model_selected,
        )

        if self.use_compact_style:
            for widget in [self.system_prompt_container,
                           self.prompt_container,
                           self.skip_hash_container,
                           self.caption_start_container,
                           self.caption_position_combo_box,
                           self.remove_tag_separators_container,
                           self.remove_new_lines_container,
                           self.limit_to_crop_container]:
                widget.setVisible(not is_tagger_model_selected)
        else:
            for widget in [self.system_prompt_label, self.system_prompt_text_edit,
                           self.prompt_label, self.prompt_text_edit,
                           self.skip_hash_container,
                           self.caption_start_label, self.caption_start_line_edit,
                           self.remove_tag_separators_container,
                           self.remove_new_lines_container]:
                widget.setVisible(not is_tagger_model_selected)

        if self.use_compact_style:
            for widget in [self.load_in_4_bit_container,
                           self.advanced_settings_form_container]:
                widget.setVisible(is_local_model)
            if self.compact_device_gpu_row is not None:
                self.compact_device_gpu_row.setVisible(
                    supports_device_selection,
                )
        else:
            for widget in [self.device_label, self.device_combo_box,
                           self.gpu_index_label, self.gpu_index_spin_box]:
                widget.setVisible(supports_device_selection)
            for widget in [self.load_in_4_bit_container,
                           self.horizontal_line,
                           self.toggle_advanced_settings_form_button,
                           self.advanced_settings_form_container]:
                widget.setVisible(is_local_model)

        if self.tabs_widget is not None:
            self._sync_tab_visibility(model_id)

        self._apply_model_suggested_generation_defaults(model_id)

        if self.basic_settings_form is not None:
            self.basic_settings_form.setRowVisible(self.remote_address_line_edit, is_remote_model)
            self.basic_settings_form.setRowVisible(self.api_key_line_edit, is_remote_model)
            self.basic_settings_form.setRowVisible(self.api_model_picker, is_remote_model)
            self.basic_settings_form.setRowVisible(self.api_max_tokens_spin_box, is_remote_model)
            self.basic_settings_form.setRowVisible(self.api_timeout_spin_box, is_remote_model)
            self._update_remote_structured_output_visibility()
            if self.use_compact_style:
                if self.compact_video_controls_row is not None:
                    self.compact_video_controls_row.setVisible(
                        is_remote_model or is_qwen_model or is_gemma_model
                    )
            else:
                self.basic_settings_form.setRowVisible(
                    self.video_fps_spin_box,
                    is_remote_model or is_qwen_model or is_gemma_model)
                self.basic_settings_form.setRowVisible(
                    self.video_max_frames_spin_box,
                    is_remote_model or is_qwen_model or is_gemma_model)
        if self.basic_settings_form is not None:
            self.basic_settings_form.setRowVisible(
                self.disable_thinking_container,
                is_qwen_model or is_gemma_model)

        can_unload_model = not is_remote_model
        self.set_unload_button_state(
            visible=can_unload_model,
            enabled=can_unload_model,
        )

        self.set_load_in_4_bit_visibility(self.device_combo_box.currentText())

    @Slot(str)
    def set_load_in_4_bit_visibility(self, device: str):
        model_id = self.model_combo_box.currentText()
        model_kind = get_model_kind(model_id)
        is_tagger_model_selected = is_tagger_model(model_id)
        is_remote_model = model_kind == MODEL_KIND_REMOTE
        if is_tagger_model_selected or is_remote_model:
            self.load_in_4_bit_container.setVisible(False)
            return
        is_load_in_4_bit_available = (self.is_bitsandbytes_available
                                      and device == CaptionDevice.GPU)
        self.load_in_4_bit_container.setVisible(is_load_in_4_bit_available)

    @Slot(str)
    def _apply_output_format_mode(self, output_format: str):
        structured = output_format == 'Ideogram 4 JSON'
        self._switch_prompting_mode('ideogram' if structured else 'plain')
        ignored_controls = (
            self.caption_start_container,
            self.caption_position_combo_box,
            self.caption_exclude_tags_after_first_container,
            self.remove_tag_separators_container,
            self.remove_new_lines_container,
            self.limit_to_crop_container,
            self.bad_words_container,
            self.forced_words_container,
        )
        for widget in ignored_controls:
            widget.setEnabled(not structured)

        explanation = (
            'Ignored for Ideogram 4 JSON output. The structured caption uses '
            'the full image and is saved as a sibling .ideogram.json file.'
            if structured
            else ''
        )
        for widget in ignored_controls:
            widget.setToolTip(explanation)
        self._update_remote_structured_output_visibility()

    def _update_remote_structured_output_visibility(self):
        container = getattr(self, 'remote_structured_output_container', None)
        if container is None:
            return
        visible = (
            get_model_kind(self.model_combo_box.currentText()) == MODEL_KIND_REMOTE
            and self.output_format_combo_box.currentText() == 'Ideogram 4 JSON'
        )
        container.setVisible(visible)
        if self.basic_settings_form is not None:
            try:
                self.basic_settings_form.setRowVisible(container, visible)
            except (AttributeError, TypeError):
                pass

    @staticmethod
    def _prompting_keys_for_mode(mode: str) -> tuple[str, str]:
        return (
            ('ideogram_system_prompt', 'ideogram_prompt')
            if mode == 'ideogram'
            else ('plain_system_prompt', 'plain_prompt')
        )

    @staticmethod
    def _default_prompting_values_for_mode(mode: str) -> tuple[str, str]:
        return (
            (IDEOGRAM_JSON_SYSTEM_PROMPT, IDEOGRAM_JSON_PROMPT)
            if mode == 'ideogram'
            else (PLAIN_CAPTION_SYSTEM_PROMPT, PLAIN_CAPTION_PROMPT)
        )

    @staticmethod
    def _legacy_prompting_values_for_mode(mode: str) -> tuple[str | None, str | None]:
        if mode != 'plain':
            return None, None
        return (
            settings.value('system_prompt', type=str)
            if settings.contains('system_prompt')
            else None,
            settings.value('prompt', type=str)
            if settings.contains('prompt')
            else None,
        )

    def _prompting_values_for_mode(self, mode: str) -> tuple[str, str]:
        system_key, prompt_key = self._prompting_keys_for_mode(mode)
        default_system, default_prompt = self._default_prompting_values_for_mode(mode)
        legacy_system, legacy_prompt = self._legacy_prompting_values_for_mode(mode)
        if not settings.contains(system_key):
            settings.setValue(system_key, legacy_system if legacy_system is not None else default_system)
        if not settings.contains(prompt_key):
            settings.setValue(prompt_key, legacy_prompt if legacy_prompt is not None else default_prompt)
        return (
            settings.value(system_key, type=str) or default_system,
            settings.value(prompt_key, type=str) or default_prompt,
        )

    def _persist_active_prompting_fields(self):
        if self._prompting_loading or self._active_prompting_mode is None:
            return
        system_key, prompt_key = self._prompting_keys_for_mode(
            self._active_prompting_mode
        )
        settings.setValue(system_key, self.system_prompt_text_edit.toPlainText())
        settings.setValue(prompt_key, self.prompt_text_edit.toPlainText())

    def _switch_prompting_mode(self, mode: str):
        if mode == self._active_prompting_mode:
            return
        self._persist_active_prompting_fields()
        self._active_prompting_mode = mode
        system_prompt, prompt = self._prompting_values_for_mode(mode)
        self._prompting_loading = True
        try:
            self.system_prompt_text_edit.setPlainText(system_prompt)
            self.prompt_text_edit.setPlainText(prompt)
        finally:
            self._prompting_loading = False
        if mode == 'ideogram':
            self.system_prompt_label.setText('System Prompt (Ideogram JSON)')
            self.prompt_label.setText('Prompt (Ideogram JSON)')
            self.prompt_text_edit.setToolTip(
                'Extra instruction appended to each per-image Ideogram prompt. '
                'The actual generation prompt is built dynamically with aspect '
                'ratio and existing sidecar/marking regions.\n\n'
                + PROMPT_TEMPLATE_VARIABLES_TOOLTIP
            )
        else:
            self.system_prompt_label.setText('System Prompt')
            self.prompt_label.setText('Prompt')
            self.prompt_text_edit.setToolTip(PROMPT_TEMPLATE_VARIABLES_TOOLTIP)

    @Slot()
    def reset_current_mode_system_prompt(self):
        if self._active_prompting_mode is None:
            return
        default_system, _default_prompt = self._default_prompting_values_for_mode(
            self._active_prompting_mode
        )
        self.system_prompt_text_edit.setPlainText(default_system)

    @Slot()
    def reset_current_mode_prompt(self):
        if self._active_prompting_mode is None:
            return
        _default_system, default_prompt = self._default_prompting_values_for_mode(
            self._active_prompting_mode
        )
        self.prompt_text_edit.setPlainText(default_prompt)

    @Slot()
    def toggle_advanced_settings_form(self):
        if self.advanced_settings_form_container.isHidden():
            self.advanced_settings_form_container.show()
            self.toggle_advanced_settings_form_button.setText(
                'Hide Advanced Settings')
        else:
            self.advanced_settings_form_container.hide()
            self.toggle_advanced_settings_form_button.setText(
                'Show Advanced Settings')

    def get_caption_settings(self) -> dict:
        self._persist_active_prompting_fields()
        return {
            'model_id': self.model_combo_box.currentText(),
            'api_url': self.remote_address_line_edit.currentText(),
            'api_key': self.api_key_line_edit.text(),
            'api_model': self.api_model_picker.model_combo.currentText(),
            'api_max_tokens': self.api_max_tokens_spin_box.value(),
            'api_timeout_seconds': self.api_timeout_spin_box.value(),
            'video_fps': self.video_fps_spin_box.value(),
            'video_max_frames': self.video_max_frames_spin_box.value(),
            'disable_thinking': self.disable_thinking_check_box.isChecked(),
            'system_prompt': self.system_prompt_text_edit.toPlainText(),
            'output_format': self.output_format_combo_box.currentText(),
            'remote_ideogram_structured_output': (
                self.remote_structured_output_check_box.isChecked()
            ),
            'prompt': self.prompt_text_edit.toPlainText(),
            'skip_hash': self.skip_hash_check_box.isChecked(),
            'caption_start': self.caption_start_line_edit.text(),
            'caption_position': self.caption_position_combo_box.currentText(),
            'caption_exclude_tags_after_first': (
                self.caption_exclude_tags_after_first_check_box.isChecked()
            ),
            'device': self.device_combo_box.currentText(),
            'gpu_index': self.gpu_index_spin_box.value(),
            'load_in_4_bit': self.load_in_4_bit_check_box.isChecked(),
            'limit_to_crop': self.limit_to_crop_check_box.isChecked(),
            'remove_tag_separators':
                self.remove_tag_separators_check_box.isChecked(),
            'remove_new_lines': self.remove_new_lines_check_box.isChecked(),
            'bad_words': self.bad_words_line_edit.text(),
            'forced_words': self.forced_words_line_edit.text(),
            'generation_parameters': {
                'min_new_tokens': self.min_new_token_count_spin_box.value(),
                'max_new_tokens': self.max_new_token_count_spin_box.value(),
                'num_beams': self.beam_count_spin_box.value(),
                'length_penalty': self.length_penalty_spin_box.value(),
                'do_sample': self.use_sampling_check_box.isChecked(),
                'temperature': self.temperature_spin_box.value(),
                'top_k': self.top_k_spin_box.value(),
                'top_p': self.top_p_spin_box.value(),
                'repetition_penalty': self.repetition_penalty_spin_box.value(),
                'no_repeat_ngram_size':
                    self.no_repeat_ngram_size_spin_box.value()
            },
            'wd_tagger_settings': {
                'show_probabilities':
                    self.show_probabilities_check_box.isChecked(),
                'min_probability': self.min_probability_spin_box.value(),
                'max_tags': self.max_tags_spin_box.value(),
                'tags_to_exclude':
                    self.tags_to_exclude_text_edit.toPlainText()
            }
        }

@Slot()
def restore_stdout_and_stderr():
    sys.stdout = sys.__stdout__
    sys.stderr = sys.__stderr__


class AutoCaptioner(QDockWidget):
    caption_generated = Signal(object, str, list)
    structured_caption_generated = Signal(object, object)
    captioning_thread_finished = Signal()
    layout_mode_changed = Signal(str)

    def _selected_image_batch(self):
        batch_getter = getattr(
            self.image_list,
            'get_selected_image_batch',
            None,
        )
        if callable(batch_getter):
            selected = batch_getter()
        else:
            selected = self.image_list.get_selected_image_indices()
        if selected:
            return selected

        # A filtered image can remain displayed in the viewer after its tags
        # change and it leaves the list. Keep that current image usable for a
        # one-image captioning run even though it no longer has a list index.
        viewer = self.image_viewer
        current_image = (
            getattr(viewer, 'current_media', None)
            or getattr(viewer, '_last_displayed_media', None)
        ) if viewer is not None else None
        if current_image is None or not getattr(current_image, 'path', None):
            return selected
        image_path = Path(current_image.path)
        if not image_path.exists():
            return selected
        directory_path = getattr(self.image_list_model, '_directory_path', None)
        if directory_path is not None:
            try:
                image_path.relative_to(Path(directory_path))
            except ValueError:
                return selected
        return [ImageBatchItem(current_image)]

    def _sync_viewer_caption_tags(self, image_reference, _caption, tags):
        """Keep the displayed image metadata current after a caption update."""
        viewer = self.image_viewer
        current_image = (
            getattr(viewer, 'current_media', None)
            or getattr(viewer, '_last_displayed_media', None)
        ) if viewer is not None else None
        resolve_reference = getattr(
            self.image_list_model,
            'resolve_image_reference',
            None,
        )
        source_image = (
            resolve_reference(image_reference)
            if callable(resolve_reference) else None
        )
        if (
            current_image is None
            or source_image is None
            or Path(current_image.path) != Path(source_image.path)
        ):
            return
        current_image.tags = list(tags or [])

    def __init__(self, image_list_model: ImageListModel,
                 image_list: ImageList,
                 image_viewer: 'ImageViewer' = None):
        super().__init__()
        self.image_list_model = image_list_model
        self.image_list = image_list
        self.image_viewer = image_viewer
        self.is_captioning = False
        self.captioning_thread = None
        self.caption_exclude_tags_after_first_for_current_run = False
        self._stdout_output_stream = ModelThreadOutputStream(sys.stdout)
        self._stderr_output_stream = ModelThreadOutputStream(sys.stderr)
        self.processor = None
        self.model = None
        self.model_id: str | None = None
        self.model_device: str | None = None
        self.is_model_loaded_in_4_bit = None
        self.layout_mode = normalize_auto_captioner_layout_mode(
            load_auto_captioner_layout_mode())
        # Whether the last block of text in the console text edit should be
        # replaced with the next block of text that is outputted.
        self.replace_last_console_text_edit_block = False

        # Each `QDockWidget` needs a unique object name for saving its state.
        self.setObjectName('auto_captioner')
        self.setWindowTitle('Auto-Captioner')
        self.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea
                             | Qt.DockWidgetArea.RightDockWidgetArea)

        self.start_cancel_button = TallPushButton('Start Auto-Captioning')
        self.start_cancel_button.setObjectName('autoCaptionerPrimaryButton')
        self.start_cancel_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFormat('%v / %m items processed (%p%)')
        self.progress_bar.hide()
        self.status_label = QLabel()
        self.status_label.setObjectName('autoCaptionerStatus')
        self.status_label.hide()
        self.console_panel = QWidget()
        self.console_panel.setObjectName('autoCaptionerConsolePanel')
        self.console_panel.hide()
        self.console_collapsed = False
        self.console_label = ClickableLabel('Console')
        self.console_label.setObjectName('autoCaptionerConsoleLabel')
        self.console_label.setToolTip('Click to collapse or expand the console.')
        self.console_label.clicked.connect(self.toggle_console_panel)
        self.console_text_edit = QPlainTextEdit()
        self.console_text_edit.setObjectName('autoCaptionerConsole')
        set_text_edit_height(self.console_text_edit, 4)
        self.console_text_edit.setReadOnly(True)
        self.console_text_edit.hide()
        self.console_text_edit.setMinimumHeight(72)
        self.console_text_edit.setMaximumHeight(420)
        self.console_text_edit.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        self.console_text_edit.setFixedHeight(96)
        self.console_text_edit._inline_resize_grip = InlineEditorResizeGrip(
            self.console_text_edit,
            minimum_height=72,
            maximum_height=420,
        )
        console_layout = QVBoxLayout(self.console_panel)
        console_layout.setContentsMargins(0, 0, 0, 0)
        console_layout.setSpacing(4)
        console_header_layout = QHBoxLayout()
        console_header_layout.setContentsMargins(0, 0, 0, 0)
        console_header_layout.setSpacing(6)
        console_header_layout.addWidget(self.console_label)
        console_header_layout.addStretch(1)
        console_layout.addLayout(console_header_layout)
        console_layout.addWidget(self.console_text_edit)
        self.captioning_status_timer = QTimer(self)
        self.captioning_status_timer.setInterval(500)
        self.captioning_status_timer.timeout.connect(
            self.refresh_captioning_status)
        self.classic_caption_settings_form = None
        self.compact_caption_settings_form = None
        self.caption_settings_form = None
        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName('autoCaptionerScrollArea')
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setSizeAdjustPolicy(
            QAbstractScrollArea.SizeAdjustPolicy.AdjustToContents)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.mode_container = QWidget()
        self.mode_container.setMinimumSize(MIN_PANEL_WIDTH, 0)
        self.mode_container.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self.mode_layout = QVBoxLayout(self.mode_container)
        self.mode_layout.setContentsMargins(0, 0, 0, 0)
        self.mode_layout.setSpacing(0)
        self.setWidget(self.mode_container)
        self.set_layout_mode(self.layout_mode, persist=False)

        self.start_cancel_button.clicked.connect(
            self.start_or_cancel_captioning)

    def _connect_caption_history_buttons(self, form: CaptionSettingsForm):
        form.prompt_history_action.triggered.connect(self.show_prompt_history)
        form.system_prompt_history_action.triggered.connect(
            lambda: self.show_field_history(
                'system_prompt',
                form.system_prompt_text_edit,
                form.system_prompt_history_button))
        form.caption_start_history_button.clicked.connect(
            lambda: self.show_field_history(
                'caption_start',
                form.caption_start_line_edit,
                form.caption_start_history_button))
        form.bad_words_history_button.clicked.connect(
            lambda: self.show_field_history(
                'bad_words',
                form.bad_words_line_edit,
                form.bad_words_history_button))
        form.forced_words_history_button.clicked.connect(
            lambda: self.show_field_history(
                'forced_words',
                form.forced_words_line_edit,
                form.forced_words_history_button))

    def minimumSizeHint(self):
        base_hint = super().minimumSizeHint()
        if self.layout_mode == AUTO_CAPTIONER_LAYOUT_MODE_COMPACT:
            return QSize(base_hint.width(), 72)
        return base_hint

    def sizeHint(self):
        base_hint = super().sizeHint()
        if self.layout_mode == AUTO_CAPTIONER_LAYOUT_MODE_COMPACT:
            return QSize(max(220, base_hint.width()), max(160, base_hint.height()))
        return base_hint

    def set_layout_mode(self, layout_mode: str, *, persist: bool = True):
        normalized = normalize_auto_captioner_layout_mode(layout_mode)
        has_current_widget = self.mode_layout.count() > 0
        if normalized == self.layout_mode and has_current_widget:
            if persist:
                persist_auto_captioner_layout_mode(normalized)
            return

        self.caption_settings_form = CaptionSettingsForm(
            use_compact_style=(
                normalized == AUTO_CAPTIONER_LAYOUT_MODE_COMPACT
            ),
            unload_model_callback=self.unload_loaded_model,
            availability_callback=self._initialize_model_availability_ui,
        )
        if normalized == AUTO_CAPTIONER_LAYOUT_MODE_COMPACT:
            self.compact_caption_settings_form = self.caption_settings_form
        else:
            self.classic_caption_settings_form = self.caption_settings_form
        self._connect_caption_history_buttons(self.caption_settings_form)
        while self.mode_layout.count():
            item = self.mode_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)

        settings_page = self.caption_settings_form.build_page(normalized)
        if normalized == AUTO_CAPTIONER_LAYOUT_MODE_COMPACT:
            self.start_cancel_button.setMinimumWidth(0)
            self.start_cancel_button.setSizePolicy(
                QSizePolicy.Policy.Ignored,
                QSizePolicy.Policy.Fixed,
            )
        else:
            self.start_cancel_button.setMinimumWidth(0)
            self.start_cancel_button.setSizePolicy(
                QSizePolicy.Policy.Preferred,
                QSizePolicy.Policy.Fixed,
            )
        if normalized == AUTO_CAPTIONER_LAYOUT_MODE_COMPACT:
            root_page = QWidget()
            root_page.setMinimumHeight(0)
            root_page.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Expanding,
            )
            root_layout = QVBoxLayout(root_page)
            root_page.setObjectName('autoCaptionerRootPage')
            set_panel_layout(root_layout, (8, 8, 8, 8), 8)
            compact_content_scroll = QScrollArea()
            compact_content_scroll.setObjectName('autoCaptionerCompactContentScroll')
            compact_content_scroll.setWidgetResizable(True)
            compact_content_scroll.setFrameShape(QFrame.Shape.NoFrame)
            compact_content_scroll.setHorizontalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            compact_content_scroll.setMinimumHeight(0)
            compact_content_scroll.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Ignored,
            )
            settings_page.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            compact_content_scroll.setWidget(settings_page)
            root_layout.addWidget(self.start_cancel_button)
            root_layout.addWidget(self.progress_bar)
            root_layout.addWidget(self.status_label)
            root_layout.addWidget(self.console_panel)
            root_layout.addWidget(compact_content_scroll, 1)
            self.mode_layout.addWidget(root_page)
            self._apply_layout_style(root_page, normalized)
        else:
            root_page = QWidget()
            root_layout = QVBoxLayout(root_page)
            set_panel_layout(root_layout, (-1, -1, -1, -1), -1)
            root_layout.addWidget(self.start_cancel_button)
            root_layout.addWidget(self.progress_bar)
            root_layout.addWidget(self.status_label)
            root_layout.addWidget(self.console_panel)
            root_layout.addWidget(settings_page)
            root_layout.addStretch(1)
            self.scroll_area.takeWidget()
            self.scroll_area.setWidget(root_page)
            self.mode_layout.addWidget(self.scroll_area)
            self._apply_layout_style(root_page, normalized)
        self.layout_mode = normalized
        self._update_primary_button_text()
        self._update_unload_button_state()
        if self.isVisible():
            self._refresh_model_availability_ui()
        self.updateGeometry()
        if persist:
            persist_auto_captioner_layout_mode(normalized)
        self.layout_mode_changed.emit(normalized)

    def _apply_layout_style(self, root_page: QWidget, layout_mode: str):
        if layout_mode != AUTO_CAPTIONER_LAYOUT_MODE_COMPACT:
            set_skin_stylesheet(self.mode_container, '', 'captioner-container')
            set_skin_stylesheet(root_page, '', 'captioner-classic')
            return

        assets_dir = (Path(__file__).resolve().parent.parent
                      / 'assets' / 'auto_captioner')
        combo_arrow_path = (assets_dir / 'chevron-down.svg').as_posix()
        spin_up_arrow_path = (assets_dir / 'chevron-up-small.svg').as_posix()
        spin_down_arrow_path = (assets_dir / 'chevron-down-small.svg').as_posix()

        set_skin_stylesheet(
            self.mode_container,
            'QWidget { background: #2b2b2b; }'
            'QScrollArea { border: none; background: transparent; }'
            'QScrollArea > QWidget > QWidget { background: transparent; }',
            'captioner-container',
        )
        set_skin_stylesheet(
            root_page,
            'QWidget#autoCaptionerRootPage {'
            '  background: #2b2b2b;'
            '  color: #f3f4f6;'
            '  font-family: "Segoe UI", Arial, sans-serif;'
            '  font-size: 12px;'
            '}'
            'QPushButton#autoCaptionerPrimaryButton {'
            '  background-color: #3b82f6;'
            '  color: #ffffff;'
            '  border: none;'
            '  border-radius: 6px;'
            '  padding: 6px 10px;'
            '  min-height: 28px;'
            '  max-height: 30px;'
            '  font-size: 11px;'
            '  font-weight: 600;'
            '}'
            'QPushButton#autoCaptionerPrimaryButton:hover {'
            '  background-color: #2563eb;'
            '}'
            'QPushButton#autoCaptionerSecondaryButton {'
            '  background: transparent;'
            '  color: #d1d5db;'
            '  border: 1px solid #4b5563;'
            '  border-radius: 6px;'
            '  padding: 5px 10px;'
            '  min-height: 26px;'
            '  font-size: 11px;'
            '  font-weight: 600;'
            '}'
            'QPushButton#autoCaptionerSecondaryButton:hover {'
            '  background: #353847;'
            '  border-color: #6b7280;'
            '  color: #f3f4f6;'
            '}'
            'QProgressBar {'
            '  border: 1px solid #4b5563;'
            '  border-radius: 4px;'
            '  background: #1e1e24;'
            '  color: #f3f4f6;'
            '  text-align: center;'
            '  font-size: 12px;'
            '}'
            'QProgressBar::chunk {'
            '  background-color: #3b82f6;'
            '  border-radius: 3px;'
            '}'
            'QLabel#autoCaptionerStatus {'
            '  color: #cbd5e1;'
            '  font-size: 11px;'
            '  padding: 0px 2px 2px 2px;'
            '}'
            'QWidget#autoCaptionerConsolePanel {'
            '  background: transparent;'
            '}'
            'QLabel#autoCaptionerConsoleLabel {'
            '  color: #d1d5db;'
            '  font-size: 11px;'
            '  font-weight: 600;'
            '  padding: 0px 2px;'
            '}'
            'QLabel#autoCaptionerConsoleLabel:hover {'
            '  color: #f3f4f6;'
            '}'
            'QPlainTextEdit#autoCaptionerConsole {'
            '  background: #1e1e24;'
            '  color: #f3f4f6;'
            '  border: 1px solid #4b5563;'
            '  border-radius: 4px;'
            '  font-size: 12px;'
            '}'
            'QPlainTextEdit QScrollBar:vertical {'
            '  background: transparent;'
            '  width: 8px;'
            '  margin: 2px 2px 2px 0px;'
            '}'
            'QPlainTextEdit QScrollBar::handle:vertical {'
            '  background: #5b6472;'
            '  border-radius: 4px;'
            '  min-height: 24px;'
            '}'
            'QPlainTextEdit QScrollBar::handle:vertical:hover {'
            '  background: #728096;'
            '}'
            'QPlainTextEdit QScrollBar::add-line:vertical, '
            'QPlainTextEdit QScrollBar::sub-line:vertical, '
            'QPlainTextEdit QScrollBar::add-page:vertical, '
            'QPlainTextEdit QScrollBar::sub-page:vertical {'
            '  background: transparent;'
            '  border: none;'
            '  height: 0px;'
            '}'
            'QTabWidget::pane {'
            '  border: none;'
            '}'
            'QScrollArea#autoCaptionerTabScrollArea {'
            '  border: none;'
            '  background: transparent;'
            '}'
            'QScrollArea#autoCaptionerTabScrollArea > QWidget > QWidget {'
            '  background: transparent;'
            '}'
            'QScrollArea#autoCaptionerCompactContentScroll {'
            '  border: none;'
            '  background: transparent;'
            '}'
            'QScrollArea#autoCaptionerCompactContentScroll > QWidget > QWidget {'
            '  background: transparent;'
            '}'
            'QTabBar {'
            '  qproperty-drawBase: 0;'
            '}'
            'QTabBar::tab {'
            '  background: transparent;'
            '  color: #9ca3af;'
            '  border: none;'
            '  border-bottom: 2px solid transparent;'
            '  padding: 5px 8px;'
            '  margin-right: 4px;'
            '  min-height: 22px;'
            '  font-size: 11px;'
            '  font-weight: 500;'
            '}'
            'QTabBar::tab:selected {'
            '  color: #60a5fa;'
            '  border-bottom-color: #3b82f6;'
            '}'
            'QTabBar::tab:hover {'
            '  color: #e5e7eb;'
            '}'
            'QLabel[autoCaptionerFieldLabel="true"] {'
            '  color: #d1d5db;'
            '  font-size: 12px;'
            '  font-weight: 500;'
            '}'
            'QLineEdit, QComboBox, QPlainTextEdit {'
            '  background: #1e1e24;'
            '  color: #f3f4f6;'
            '  border: 1px solid #4b5563;'
            '  border-radius: 4px;'
            '  padding: 6px 8px;'
            '  padding-right: 24px;'
            '  min-height: 30px;'
            '  selection-background-color: #3b82f6;'
            '  font-size: 12px;'
            '}'
            'QSpinBox, QDoubleSpinBox {'
            '  background: #1e1e24;'
            '  color: #f3f4f6;'
            '  border: 1px solid #4b5563;'
            '  border-radius: 4px;'
            '  padding: 4px 8px;'
            '  padding-right: 20px;'
            '  min-height: 30px;'
            '  selection-background-color: #3b82f6;'
            '  font-size: 12px;'
            '}'
            'QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {'
            '  border: 1px solid #3b82f6;'
            '}'
            'QComboBox::drop-down {'
            '  border: none;'
            '  width: 22px;'
            '  subcontrol-origin: padding;'
            '  subcontrol-position: top right;'
            '}'
            f'QComboBox::down-arrow {{'
            f'  image: url("{combo_arrow_path}");'
            '  width: 12px;'
            '  height: 12px;'
            '}'
            'QSpinBox::up-button, QDoubleSpinBox::up-button {'
            '  subcontrol-origin: border;'
            '  subcontrol-position: top right;'
            '  width: 16px;'
            '  border: none;'
            '  background: transparent;'
            '}'
            'QSpinBox::down-button, QDoubleSpinBox::down-button {'
            '  subcontrol-origin: border;'
            '  subcontrol-position: bottom right;'
            '  width: 16px;'
            '  border: none;'
            '  background: transparent;'
            '}'
            f'QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{'
            f'  image: url("{spin_up_arrow_path}");'
            '  width: 8px;'
            '  height: 8px;'
            '}'
            f'QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{'
            f'  image: url("{spin_down_arrow_path}");'
            '  width: 8px;'
            '  height: 8px;'
            '}'
            'QComboBox QAbstractItemView {'
            '  background: #1e1e24;'
            '  color: #f3f4f6;'
            '  selection-background-color: #3b82f6;'
            '}'
            'QCheckBox {'
            '  color: #d1d5db;'
            '  font-size: 12px;'
            '  spacing: 8px;'
            '}'
            'QCheckBox::indicator {'
            '  width: 38px;'
            '  height: 20px;'
            '  border-radius: 10px;'
            '  background: #374151;'
            '  border: 1px solid #4b5563;'
            '}'
            'QCheckBox::indicator:checked {'
            '  background: #3b82f6;'
            '  border-color: #3b82f6;'
            '}',
            'captioner',
        )

    @Slot()
    def start_or_cancel_captioning(self):
        if self.is_captioning:
            # Cancel captioning.
            if self.captioning_thread is not None:
                self.captioning_thread.request_cancel()
            self.start_cancel_button.setEnabled(False)
            self._update_primary_button_text(canceling=True)
        else:
            # Start captioning.
            self.generate_captions()

    def set_is_captioning(self, is_captioning: bool):
        self.is_captioning = is_captioning
        self._update_primary_button_text()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_primary_button_text()

    def _initialize_model_availability_ui(self):
        form = self.caption_settings_form
        if form is not None and not form._availability_initialized:
            self._refresh_model_availability_ui()

    def _update_primary_button_text(self, *, canceling: bool = False):
        if canceling:
            full_text = 'Canceling Auto-Captioning...'
            medium_text = 'Canceling...'
            compact_text = 'Cancel'
        elif self.is_captioning:
            full_text = 'Cancel Auto-Captioning'
            medium_text = 'Cancel Captioning'
            compact_text = 'Cancel'
        else:
            full_text = 'Start Auto-Captioning'
            medium_text = 'Start Captioning'
            compact_text = 'Start'

        if self.layout_mode != AUTO_CAPTIONER_LAYOUT_MODE_COMPACT:
            self.start_cancel_button.setText(full_text)
            return

        available_width = self.start_cancel_button.width()
        if available_width >= 210:
            self.start_cancel_button.setText(full_text)
        elif available_width >= 150:
            self.start_cancel_button.setText(medium_text)
        else:
            self.start_cancel_button.setText(compact_text)

    def _update_unload_button_state(self):
        forms = [
            self.caption_settings_form,
            self.classic_caption_settings_form,
            self.compact_caption_settings_form,
        ]
        loaded_model_present = self.model is not None
        for form in forms:
            if form is None:
                continue
            model_id = str(form.model_combo_box.currentText() or '')
            can_unload_model = (
                get_model_kind(model_id) != MODEL_KIND_REMOTE
            )
            form.set_unload_button_state(
                visible=can_unload_model,
                enabled=(can_unload_model and loaded_model_present
                         and not self.is_captioning),
            )

    def _refresh_model_availability_ui(self):
        clear_model_availability_cache()
        seen_forms = set()
        for form in (
            self.caption_settings_form,
            self.classic_caption_settings_form,
            self.compact_caption_settings_form,
        ):
            if form is None or id(form) in seen_forms:
                continue
            seen_forms.add(id(form))
            form.refresh_model_availability()

    @staticmethod
    def _format_memory_bytes(byte_count: int | float | None) -> str:
        if byte_count is None:
            return 'unknown'
        units = ['B', 'KB', 'MB', 'GB', 'TB']
        value = float(byte_count)
        unit_index = 0
        while value >= 1024 and unit_index < len(units) - 1:
            value /= 1024.0
            unit_index += 1
        if unit_index == 0:
            return f'{int(value)} {units[unit_index]}'
        return f'{value:.1f} {units[unit_index]}'

    @staticmethod
    def _cuda_memory_snapshot() -> tuple[int | None, int | None]:
        torch = sys.modules.get('torch')
        if torch is None:
            return None, None
        if not torch.cuda.is_available():
            return None, None
        try:
            return (
                int(torch.cuda.memory_allocated()),
                int(torch.cuda.memory_reserved()),
            )
        except Exception:
            return None, None

    @staticmethod
    def _clear_accelerate_hooks(module):
        if module is None:
            return
        detach_names = ('detach_hook', 'remove', 'offload')
        hook = getattr(module, '_hf_hook', None)
        if hook is not None:
            for method_name in detach_names:
                detach = getattr(hook, method_name, None)
                if callable(detach):
                    try:
                        detach(module)
                        break
                    except TypeError:
                        try:
                            detach()
                            break
                        except Exception:
                            continue
                    except Exception:
                        continue
            try:
                module._hf_hook = None
            except Exception:
                pass
        modules_method = getattr(module, 'modules', None)
        if not callable(modules_method):
            return
        try:
            submodules = list(modules_method())
        except Exception:
            return
        for submodule in submodules:
            if submodule is module:
                continue
            hook = getattr(submodule, '_hf_hook', None)
            if hook is not None:
                for method_name in detach_names:
                    detach = getattr(hook, method_name, None)
                    if callable(detach):
                        try:
                            detach(submodule)
                            break
                        except TypeError:
                            try:
                                detach()
                                break
                            except Exception:
                                continue
                        except Exception:
                            continue
                try:
                    submodule._hf_hook = None
                except Exception:
                    pass

    def _release_model_references(self, obj):
        if obj is None:
            return
        self._clear_accelerate_hooks(obj)
        for attr_name in (
            'generation_config',
            '_supports_cache_class',
            '_past',
            '_cache',
            'past_key_values',
            '_past_key_values',
        ):
            if hasattr(obj, attr_name):
                try:
                    setattr(obj, attr_name, None)
                except Exception:
                    pass
        for method_name in ('to', 'cpu'):
            move_method = getattr(obj, method_name, None)
            if not callable(move_method):
                continue
            try:
                if method_name == 'to':
                    move_method('cpu')
                else:
                    move_method()
                break
            except Exception:
                continue

    def _log_unload_result(self, before_allocated, before_reserved,
                           after_allocated, after_reserved):
        summary = (
            'Unloaded cached caption model.\n'
            f'CUDA allocated: {self._format_memory_bytes(before_allocated)}'
            f' -> {self._format_memory_bytes(after_allocated)}\n'
            f'CUDA reserved: {self._format_memory_bytes(before_reserved)}'
            f' -> {self._format_memory_bytes(after_reserved)}'
        )
        if (after_allocated is not None and after_reserved is not None
                and after_allocated == 0 and after_reserved and after_reserved > 0):
            summary += (
                '\nSome VRAM may still appear in system tools because the CUDA '
                'context stays alive even after model weights are released.'
            )
        self.update_console_text_edit(summary)

    @staticmethod
    def _format_short_duration(seconds: float | None) -> str:
        total_seconds = max(0, int(seconds or 0))
        minutes, secs = divmod(total_seconds, 60)
        hours, minutes = divmod(minutes, 60)
        if hours:
            return f'{hours}:{minutes:02d}:{secs:02d}'
        return f'{minutes}:{secs:02d}'

    @staticmethod
    def _format_item_rate(rate: float | None) -> str | None:
        if rate is None or rate <= 0:
            return None
        if rate >= 1:
            return f'{rate:.2f} img/s'
        if rate >= 0.1:
            return f'{rate:.2f} img/s'
        return f'{rate:.3f} img/s'

    def _set_progress_bar_mode(self, total_items: int):
        if total_items > 1:
            self.progress_bar.setRange(0, total_items)
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat('%v / %m items processed (%p%)')
        else:
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setFormat('Captioning...')
        self.progress_bar.show()

    def _current_captioning_thread(self):
        thread = self.captioning_thread
        if thread is None:
            return None
        if _shiboken_is_valid is not None and not _shiboken_is_valid(thread):
            return None
        return thread

    def _compose_live_status(self) -> tuple[str, str]:
        thread = self._current_captioning_thread()
        if thread is None:
            return '', ''

        now = perf_counter()
        total_items = max(0, int(getattr(thread, 'total_items', 0) or 0))
        completed_items = max(0, int(getattr(thread, 'completed_items', 0) or 0))
        batch_started_at = getattr(thread, 'batch_started_at', None)
        batch_elapsed = (
            max(0.0, now - batch_started_at)
            if isinstance(batch_started_at, (int, float)) else 0.0
        )
        current_item_name = getattr(thread, 'current_item_name', None)
        current_item_started_at = getattr(thread, 'current_item_started_at', None)
        current_item_elapsed = (
            max(0.0, now - current_item_started_at)
            if isinstance(current_item_started_at, (int, float)) else None
        )
        total_completed_seconds = float(
            getattr(thread, 'total_completed_seconds', 0.0) or 0.0
        )
        average_item_seconds = (
            total_completed_seconds / completed_items
            if completed_items > 0 and total_completed_seconds > 0 else None
        )
        item_rate = (
            completed_items / total_completed_seconds
            if completed_items > 0 and total_completed_seconds > 0 else None
        )
        eta_seconds = None
        if average_item_seconds is not None and total_items > completed_items:
            eta_seconds = average_item_seconds * (total_items - completed_items)

        stage = getattr(thread, 'current_stage', 'idle') or 'idle'
        if stage == 'loading_model':
            phase_text = 'Loading model'
        elif stage == 'downloading_model':
            phase_text = 'Downloading model'
        elif stage == 'preparing_input':
            phase_text = 'Preparing input'
        elif stage == 'generating':
            phase_text = 'Generating caption'
        elif stage == 'canceled':
            phase_text = 'Captioning canceled'
        elif stage == 'error':
            phase_text = 'Captioning failed'
        elif stage == 'finished':
            phase_text = 'Captioning finished'
        else:
            phase_text = 'Captioning'

        status_parts = [phase_text]
        if total_items > 0:
            status_parts.append(f'{completed_items}/{total_items}')
        status_parts.append(f'elapsed {self._format_short_duration(batch_elapsed)}')
        if current_item_name:
            if current_item_elapsed is not None:
                status_parts.append(
                    f'current {current_item_name} ({self._format_short_duration(current_item_elapsed)})'
                )
            else:
                status_parts.append(f'current {current_item_name}')
        rate_text = self._format_item_rate(item_rate)
        if rate_text:
            status_parts.append(rate_text)
        if eta_seconds is not None:
            status_parts.append(f'ETA {self._format_short_duration(eta_seconds)}')
        last_tps = getattr(thread, 'last_generation_tokens_per_second', None)
        last_generation_duration = getattr(thread, 'last_generation_duration', None)
        if isinstance(last_tps, (int, float)) and last_tps > 0:
            status_parts.append(f'last {float(last_tps):.1f} tok/s')
        elif isinstance(last_generation_duration, (int, float)) and last_generation_duration > 0:
            status_parts.append(f'last {float(last_generation_duration):.1f}s')

        progress_parts = []
        if total_items > 1:
            progress_parts.append(f'{completed_items} / {total_items} items processed')
            if eta_seconds is not None:
                progress_parts.append(f'ETA {self._format_short_duration(eta_seconds)}')
            if rate_text:
                progress_parts.append(rate_text)
        elif current_item_name:
            progress_parts.append(f'{phase_text}: {current_item_name}')
        else:
            progress_parts.append(phase_text)
        return ' | '.join(status_parts), ' | '.join(progress_parts)

    @Slot()
    def refresh_captioning_status(self):
        if not self.is_captioning:
            return
        status_text, progress_text = self._compose_live_status()
        if status_text:
            self.status_label.setText(status_text)
            self.status_label.show()
        if progress_text:
            self.progress_bar.setFormat(progress_text)

    @Slot()
    def finalize_captioning_status(self):
        self.captioning_status_timer.stop()
        thread = self._current_captioning_thread()
        if thread is None:
            self.status_label.hide()
            return

        batch_started_at = getattr(thread, 'batch_started_at', None)
        elapsed = (
            max(0.0, perf_counter() - batch_started_at)
            if isinstance(batch_started_at, (int, float)) else 0.0
        )
        completed_items = max(0, int(getattr(thread, 'completed_items', 0) or 0))
        total_items = max(0, int(getattr(thread, 'total_items', 0) or 0))
        total_completed_seconds = float(
            getattr(thread, 'total_completed_seconds', 0.0) or 0.0
        )
        average_item_seconds = (
            total_completed_seconds / completed_items
            if completed_items > 0 and total_completed_seconds > 0 else None
        )
        rate_text = self._format_item_rate(
            completed_items / total_completed_seconds
            if completed_items > 0 and total_completed_seconds > 0 else None
        )

        status_parts = []
        if getattr(thread, 'is_canceled', False):
            status_parts.append('Captioning canceled')
        elif getattr(thread, 'is_error', False):
            status_parts.append('Captioning failed')
        else:
            status_parts.append('Captioning finished')
        if total_items > 0:
            status_parts.append(f'{completed_items}/{total_items}')
        status_parts.append(f'elapsed {self._format_short_duration(elapsed)}')
        if average_item_seconds is not None:
            status_parts.append(f'avg {average_item_seconds:.1f}s/item')
        if rate_text:
            status_parts.append(rate_text)
        self.status_label.setText(' | '.join(status_parts))
        self.status_label.show()

    def _set_console_collapsed(self, collapsed: bool):
        self.console_collapsed = collapsed
        self.console_text_edit.setVisible(not collapsed)
        self.console_label.setToolTip(
            'Click to expand the console.' if collapsed
            else 'Click to collapse the console.')

    @Slot()
    def toggle_console_panel(self):
        if self.console_panel.isHidden():
            self.console_panel.show()
            self._set_console_collapsed(False)
            return
        self._set_console_collapsed(not self.console_collapsed)

    @Slot(str)
    def update_console_text_edit(self, text: str):
        # '\x1b[A' is the ANSI escape sequence for moving the cursor up.
        if text == '\x1b[A':
            self.replace_last_console_text_edit_block = True
            return
        text = text.strip()
        if not text:
            return
        if self.console_panel.isHidden():
            self.console_panel.show()
        if not self.console_collapsed and self.console_text_edit.isHidden():
            self.console_text_edit.show()
        if self.replace_last_console_text_edit_block:
            self.replace_last_console_text_edit_block = False
            # Select and remove the last block of text.
            self.console_text_edit.moveCursor(QTextCursor.MoveOperation.End)
            self.console_text_edit.moveCursor(
                QTextCursor.MoveOperation.StartOfBlock,
                QTextCursor.MoveMode.KeepAnchor)
            self.console_text_edit.textCursor().removeSelectedText()
            # Delete the newline.
            self.console_text_edit.textCursor().deletePreviousChar()
        self.console_text_edit.appendPlainText(text)

    @Slot()
    def show_alert(self):
        if self.captioning_thread.is_canceled:
            return
        if self.captioning_thread.is_error:
            icon = QMessageBox.Icon.Critical
            text = ('An error occurred during captioning. See the '
                    'Auto-Captioner console for more information.')
        else:
            icon = QMessageBox.Icon.Information
            text = 'Captioning has finished.'
        alert = QMessageBox()
        alert.setIcon(icon)
        alert.setText(text)
        alert.exec()

    @Slot()
    def show_prompt_history(self):
        """Show prompt history dialog."""
        from dialogs.prompt_history_dialog import PromptHistoryDialog

        dialog = PromptHistoryDialog(self)
        dialog.prompt_selected.connect(self.load_prompt_from_history)
        dialog.exec()

    @Slot(str)
    def load_prompt_from_history(self, prompt: str):
        """Load a prompt from history into the prompt field."""
        self.caption_settings_form.prompt_text_edit.setPlainText(prompt)

    def show_field_history(self, field_key: str, line_edit, button):
        """Show field history popup menu."""
        popup = FieldHistoryPopup(field_key, line_edit)
        if hasattr(line_edit, 'setPlainText'):
            popup.value_selected.connect(line_edit.setPlainText)
        else:
            popup.value_selected.connect(line_edit.setText)

        # Position popup below the button
        pos = button.mapToGlobal(button.rect().bottomLeft())
        popup.popup(pos)

    @Slot()
    def generate_captions(self):
        selected_image_indices = self._selected_image_batch()
        if not selected_image_indices:
            message = (
                'No image is selected. If the previous caption changed the '
                'active filter, clear or change the filter before trying again.'
            )
            self.status_label.setText(message)
            self.status_label.show()
            self.update_console_text_edit(message)
            return

        # Save current prompt to history before generating captions
        current_prompt = self.caption_settings_form.prompt_text_edit.toPlainText()
        if current_prompt and current_prompt.strip():
            history = get_prompt_history()
            history.add_prompt(current_prompt.strip())

        # Save field values to history
        field_history = get_field_history()

        remote_address = self.caption_settings_form.remote_address_line_edit.currentText()
        if remote_address and remote_address.strip():
            field_history.add_value('remote_address', remote_address.strip())
            
        api_model = self.caption_settings_form.api_model_picker.model_combo.currentText()
        if api_model and api_model.strip():
            field_history.add_value('api_model', api_model.strip())

        caption_start = self.caption_settings_form.caption_start_line_edit.text()
        if caption_start and caption_start.strip():
            field_history.add_value('caption_start', caption_start.strip())

        bad_words = self.caption_settings_form.bad_words_line_edit.text()
        if bad_words and bad_words.strip():
            field_history.add_value('bad_words', bad_words.strip())

        forced_words = self.caption_settings_form.forced_words_line_edit.text()
        if forced_words and forced_words.strip():
            field_history.add_value('forced_words', forced_words.strip())

        selected_image_count = len(selected_image_indices)
        show_alert_when_finished = False
        if selected_image_count > 1:
            from dialogs.caption_multiple_images_dialog import CaptionMultipleImagesDialog

            confirmation_dialog = CaptionMultipleImagesDialog(
                selected_image_count)
            reply = confirmation_dialog.exec()
            if reply != QMessageBox.StandardButton.Yes:
                return
            show_alert_when_finished = (confirmation_dialog
                                        .show_alert_check_box.isChecked())
        self.set_is_captioning(True)
        self._update_unload_button_state()
        caption_settings = self.caption_settings_form.get_caption_settings()
        self.caption_exclude_tags_after_first_for_current_run = bool(
            caption_settings.get('output_format') != 'Ideogram 4 JSON'
            and caption_settings.get('caption_exclude_tags_after_first', False)
        )
        if (
            caption_settings.get('output_format') != 'Ideogram 4 JSON'
            and caption_settings['caption_position'] != CaptionPosition.DO_NOT_ADD
        ):
            action_name = (
                f'Generate {pluralize("Caption", selected_image_count)}'
            )
            if self.image_list_model.is_paginated:
                self.image_list_model.begin_streaming_paginated_tag_history(
                    action_name=action_name,
                    should_ask_for_confirmation=selected_image_count > 1,
                )
            else:
                self.image_list_model.add_to_undo_stack(
                    action_name=action_name,
                    should_ask_for_confirmation=selected_image_count > 1,
                )
        if selected_image_count > 0:
            self._set_progress_bar_mode(selected_image_count)
            self.status_label.setText('Starting captioning...')
            self.status_label.show()
        tag_separator = get_tag_separator()
        models_directory_path = settings.value(
            'models_directory_path',
            defaultValue=DEFAULT_SETTINGS['models_directory_path'], type=str)
        models_directory_path = (Path(models_directory_path)
                                 if models_directory_path else None)
        from auto_captioning.captioning_thread import CaptioningThread
        self.captioning_thread = CaptioningThread(
            self, self.image_list_model, selected_image_indices,
            caption_settings, tag_separator, models_directory_path,
            self.image_viewer)
        finished_thread = self.captioning_thread
        self.captioning_thread.text_outputted.connect(
            self.update_console_text_edit)
        self.captioning_thread.clear_console_text_edit_requested.connect(
            self.console_text_edit.clear)
        self.captioning_thread.caption_generated.connect(
            self.caption_generated)
        self.captioning_thread.caption_generated.connect(
            self._sync_viewer_caption_tags)
        self.captioning_thread.structured_caption_generated.connect(
            self.structured_caption_generated
        )
        self.captioning_thread.progress_bar_update_requested.connect(
            self.progress_bar.setValue)
        self.captioning_thread.finished.connect(
            lambda: self.set_is_captioning(False))
        self.captioning_thread.finished.connect(
            self.image_list_model.commit_streaming_paginated_tag_history
        )
        self.captioning_thread.finished.connect(
            self.captioning_thread_finished
        )
        self.captioning_thread.finished.connect(self._update_unload_button_state)
        self.captioning_thread.finished.connect(self._refresh_model_availability_ui)
        self.captioning_thread.finished.connect(
            lambda: self._restore_captioning_output_streams(finished_thread)
        )
        self.captioning_thread.finished.connect(self.finalize_captioning_status)
        self.captioning_thread.finished.connect(self.progress_bar.hide)
        self.captioning_thread.finished.connect(
            lambda: self.start_cancel_button.setEnabled(True))
        if show_alert_when_finished:
            self.captioning_thread.finished.connect(self.show_alert)
        self.captioning_thread.finished.connect(
            lambda: self._release_finished_captioning_thread(finished_thread)
        )
        # Redirect `stdout` and `stderr` so that the outputs are displayed in
        # the console text edit.
        self._stdout_output_stream.attach(self.captioning_thread)
        self._stderr_output_stream.attach(self.captioning_thread)
        sys.stdout = self._stdout_output_stream
        sys.stderr = self._stderr_output_stream
        self.captioning_thread.start()
        self.refresh_captioning_status()
        self.captioning_status_timer.start()

    def _restore_captioning_output_streams(self, thread):
        stdout_detached = self._stdout_output_stream.detach(thread)
        stderr_detached = self._stderr_output_stream.detach(thread)
        if stdout_detached and sys.stdout is self._stdout_output_stream:
            sys.stdout = self._stdout_output_stream.fallback_stream
        if stderr_detached and sys.stderr is self._stderr_output_stream:
            sys.stderr = self._stderr_output_stream.fallback_stream

    def _release_finished_captioning_thread(self, thread):
        if thread is None:
            return
        model_wrapper = getattr(thread, 'model', None)
        if model_wrapper is not None:
            try:
                model_wrapper.processor = None
                model_wrapper.model = None
            except Exception:
                pass
        try:
            thread.model = None
        except Exception:
            pass
        if self.captioning_thread is thread:
            self.captioning_thread = None
        try:
            thread.deleteLater()
        except RuntimeError:
            pass

    @Slot()
    def unload_loaded_model(self):
        if self.is_captioning:
            return
        before_allocated, before_reserved = self._cuda_memory_snapshot()
        thread = self.captioning_thread
        thread_model_wrapper = getattr(thread, 'model', None) if thread is not None else None
        nested_processor = getattr(thread_model_wrapper, 'processor', None)
        nested_model = getattr(thread_model_wrapper, 'model', None)
        processor = self.processor
        model = self.model
        for candidate in (
            nested_model,
            model,
            getattr(model, 'language_model', None),
            getattr(model, 'text_model', None),
            getattr(model, 'vision_tower', None),
            getattr(model, 'multi_modal_projector', None),
            getattr(model, 'model', None),
        ):
            self._release_model_references(candidate)
        self.processor = None
        self.model = None
        self.model_id = None
        self.model_device = None
        self.is_model_loaded_in_4_bit = None
        if thread_model_wrapper is not None:
            try:
                thread_model_wrapper.processor = None
                thread_model_wrapper.model = None
            except Exception:
                pass
        if thread is not None:
            try:
                thread.model = None
            except Exception:
                pass
            self.captioning_thread = None
        if nested_processor is not None:
            del nested_processor
        if nested_model is not None:
            del nested_model
        if thread_model_wrapper is not None:
            del thread_model_wrapper
        if thread is not None:
            try:
                if thread.isRunning():
                    thread.quit()
                    thread.wait(2000)
            except Exception:
                pass
            try:
                thread.deleteLater()
            except Exception:
                pass
            del thread
        if processor is not None:
            del processor
        if model is not None:
            del model
        gc.collect()
        gc.collect()
        torch = sys.modules.get('torch')
        if torch is not None and torch.cuda.is_available():
            try:
                torch.cuda.synchronize()
            except Exception:
                pass
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass
            try:
                torch.cuda.ipc_collect()
            except Exception:
                pass
        after_allocated, after_reserved = self._cuda_memory_snapshot()
        self._log_unload_result(
            before_allocated,
            before_reserved,
            after_allocated,
            after_reserved,
        )
        self._update_unload_button_state()
        self._refresh_model_availability_ui()
