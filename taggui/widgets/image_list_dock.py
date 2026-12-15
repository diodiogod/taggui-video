import hashlib
import time

from widgets.image_list_shared import *  # noqa: F401,F403
from widgets.image_list_view import ImageListView
from skins.application import active_application_skin, set_panel_layout, set_skin_stylesheet
from PySide6.QtWidgets import (
    QApplication,
    QInputDialog,
    QSizePolicy,
    QStyle,
    QStyleOptionComboBox,
    QStylePainter,
    QTabBar,
    QToolButton,
)
from utils.settings import DEFAULT_SETTINGS, settings

RANDOM_SEED_MAX = 999_999
RANDOM_SEED_GENERATED_MIN = 100_000
RANDOM_SEED_GENERATED_SPACE = RANDOM_SEED_MAX - RANDOM_SEED_GENERATED_MIN + 1


class ClickableLabel(QLabel):
    clicked = Signal()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class SidePanelToggleStrip(QFrame):
    """Narrow, optional handle for a dock positioned left of Images."""

    clicked = Signal()
    resize_started = Signal()
    resize_delta = Signal(int)
    resize_finished = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(7)
        self.setCursor(Qt.CursorShape.SizeHorCursor)
        self.setToolTip('Click to hide the left panel; drag to resize it')
        self._press_global_x = None
        self._dragging = False
        self.setStyleSheet(
            "QFrame { border: none; border-left: 1px solid palette(mid); "
            "border-right: 1px solid palette(mid); background: transparent; }"
            "QFrame:hover { background: palette(alternate-base); }"
        )
        self.hide()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global_x = int(event.globalPosition().x())
            self._dragging = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_global_x is None or not (event.buttons() & Qt.MouseButton.LeftButton):
            super().mouseMoveEvent(event)
            return
        delta = int(event.globalPosition().x()) - self._press_global_x
        if not self._dragging and abs(delta) >= QApplication.startDragDistance():
            self._dragging = True
            self.resize_started.emit()
        if self._dragging:
            self.resize_delta.emit(delta)
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._press_global_x is not None:
            was_dragging = self._dragging
            self._press_global_x = None
            self._dragging = False
            if was_dragging:
                self.resize_finished.emit()
            else:
                self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ControlsToggleStrip(QFrame):
    clicked = Signal()

    def __init__(
        self,
        parent=None,
        *,
        height_setting_key: str = 'image_list_title_strip_height',
        variant: str = 'top',
        title: str = 'Images',
        toggle_tooltip: str = 'Click to show or hide image list controls',
        floating_tooltip: str = 'Drag to dock or move this panel',
        close_tooltip: str = 'Close this panel',
    ):
        super().__init__(parent)
        self._height_setting_key = str(height_setting_key or 'image_list_title_strip_height')
        self._variant = 'footer' if str(variant).lower() == 'footer' else 'top'
        self._toggle_tooltip = str(toggle_tooltip or '')
        self._floating_tooltip = str(floating_tooltip or '')
        self._close_tooltip = str(close_tooltip or '')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self._press_pos = None
        self._dragging = False
        self._floating_mode = False
        self._activity_active = False
        self._activity_message = ''
        self._title_text = str(title or 'Images')
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 2, 0)
        layout.setSpacing(2)
        self.title_label = QLabel()
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        layout.addWidget(self.title_label)
        self.close_button = QToolButton()
        self.close_button.setAutoRaise(True)
        self.close_button.setText('x')
        self.close_button.setToolTip(self._close_tooltip)
        layout.addWidget(self.close_button)
        self.set_title(title)
        self._apply_compact_style()
        self.set_strip_height(
            settings.value(
                self._height_setting_key,
                defaultValue=DEFAULT_SETTINGS.get(
                    self._height_setting_key,
                    DEFAULT_SETTINGS['image_list_title_strip_height'],
                ),
                type=int,
            )
        )
        self.set_floating_mode(False)

    def set_title(self, title: str):
        self._title_text = str(title or 'Images')
        if not self._activity_active:
            self.title_label.setText(self._title_text)

    def set_activity_state(self, active: bool, message: str = ''):
        self._activity_active = bool(active)
        self._activity_message = str(message or '')
        self.title_label.setText('' if self._activity_active else self._title_text)
        tooltip = self._activity_message or self._toggle_tooltip
        if self._activity_active:
            self.setToolTip(tooltip)
            self._apply_activity_style()
            return
        self.set_floating_mode(self._floating_mode)

    def _apply_activity_style(self):
        if self._variant == 'footer':
            self.setStyleSheet(
                """
                QFrame {
                    border: none;
                    background: rgba(190, 40, 36, 90);
                }
                QLabel {
                    color: palette(text);
                    font-size: 8px;
                    font-weight: 700;
                }
                QToolButton {
                    border: none;
                    color: palette(text);
                    padding: 0px;
                    margin: 0px;
                }
                QFrame:hover {
                    background: rgba(210, 55, 45, 130);
                }
                """
            )
            return
        self.setStyleSheet(
            """
            QFrame {
                border: none;
                border-top: 1px solid rgba(255, 95, 75, 180);
                border-bottom: 1px solid rgba(255, 95, 75, 180);
                background: rgba(190, 40, 36, 105);
            }
            QLabel {
                color: palette(text);
                font-size: 8px;
                font-weight: 700;
            }
            QToolButton {
                border: none;
                color: palette(text);
                padding: 0px;
                margin: 0px;
            }
            QFrame:hover {
                background: rgba(210, 55, 45, 145);
            }
            """
        )

    def _apply_compact_style(self):
        if self._activity_active:
            self._apply_activity_style()
            return
        if self._variant == 'footer':
            self.setStyleSheet(
                """
                QFrame {
                    border: none;
                    background: transparent;
                }
                QLabel {
                    color: palette(mid);
                    font-size: 8px;
                }
                QToolButton {
                    border: none;
                    color: palette(mid);
                    padding: 0px;
                    margin: 0px;
                }
                QToolButton:hover {
                    color: palette(text);
                }
                QFrame:hover {
                    background: palette(alternate-base);
                }
                """
            )
            return
        self.setStyleSheet(
            """
            QFrame {
                border: none;
                border-top: 1px dotted palette(mid);
                border-bottom: 1px dotted palette(mid);
                background: palette(window);
            }
            QLabel {
                color: palette(mid);
                font-size: 8px;
            }
            QToolButton {
                border: none;
                color: palette(mid);
                padding: 0px;
                margin: 0px;
            }
            QToolButton:hover {
                color: palette(text);
            }
            QFrame:hover {
                background: palette(alternate-base);
            }
            """
        )

    def _apply_floating_style(self):
        if self._activity_active:
            self._apply_activity_style()
            return
        self.setStyleSheet(
            """
            QFrame {
                border: none;
                background: palette(window);
            }
            QLabel {
                color: palette(text);
                font-size: 16px;
            }
            QToolButton {
                border: none;
                color: palette(mid);
                padding: 0px;
                margin: 0px;
                font-size: 18px;
            }
            QToolButton:hover {
                color: palette(text);
                background: palette(alternate-base);
            }
            """
        )

    def _dock_widget(self):
        widget = self.parentWidget()
        while widget is not None and not isinstance(widget, QDockWidget):
            widget = widget.parentWidget()
        return widget

    def sizeHint(self):
        hint = super().sizeHint()
        # QDockWidget reserves the title's hint even when the strip is fixed shorter.
        if self._variant == 'top' and not self._floating_mode and active_application_skin() == 'compact':
            hint.setHeight(min(hint.height(), self.maximumHeight()))
        return hint

    def set_strip_height(self, height: int):
        height = max(
            4,
            min(
                32,
                int(height or DEFAULT_SETTINGS.get(
                    self._height_setting_key,
                    DEFAULT_SETTINGS['image_list_title_strip_height'],
                )),
            ),
        )
        if self._floating_mode:
            return
        self.setFixedHeight(height)
        self.setMinimumHeight(height)
        self.setMaximumHeight(height)
        button_size = max(4, min(24, height - 1))
        self.close_button.setFixedSize(button_size, button_size)

    def set_floating_mode(self, floating: bool):
        self._floating_mode = bool(floating)
        if self._floating_mode:
            height = 32
            self.setFixedHeight(height)
            self.setMinimumHeight(height)
            self.setMaximumHeight(height)
            self.close_button.setFixedSize(28, 28)
            self.title_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.setToolTip(self._floating_tooltip)
            self._apply_floating_style()
            return

        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setToolTip(self._toggle_tooltip)
        self._apply_compact_style()
        self.set_strip_height(settings.value(
            self._height_setting_key,
            defaultValue=DEFAULT_SETTINGS.get(
                self._height_setting_key,
                DEFAULT_SETTINGS['image_list_title_strip_height'],
            ),
            type=int,
        ))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.position().toPoint() if hasattr(event, 'position') else event.pos()
            self._dragging = False
            # Let QDockWidget also see the press so native dock dragging,
            # previews, and re-docking behavior stay intact.
            event.ignore()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press_pos is None or not (event.buttons() & Qt.MouseButton.LeftButton):
            super().mouseMoveEvent(event)
            return
        pos = event.position().toPoint() if hasattr(event, 'position') else event.pos()
        if (pos - self._press_pos).manhattanLength() < QApplication.startDragDistance():
            event.ignore()
            return
        self._dragging = True
        event.ignore()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if not self._dragging:
                self.clicked.emit()
            self._press_pos = None
            self._dragging = False
            # Press/move are passed through to QDockWidget for native dragging;
            # release must pass through too so Qt does not keep a stale drag.
            event.ignore()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class MediaTypeTabBar(QTabBar):
    currentTextChanged = Signal(str)

    def __init__(self, key: str, parent=None):
        super().__init__(parent)
        self.key = key
        self._labels: list[str] = []
        self.setDocumentMode(True)
        self.setDrawBase(False)
        self.setExpanding(False)
        self.setUsesScrollButtons(False)
        self.setElideMode(Qt.TextElideMode.ElideNone)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.currentChanged.connect(self._on_current_changed)

        if not settings.contains(key):
            settings.setValue(key, DEFAULT_SETTINGS.get(key, 'All'))

    def addItems(self, texts: list[str]):
        for text in texts:
            label = str(text)
            self.addTab(label)
            self._labels.append(label)
        saved = str(settings.value(self.key, type=str) or '')
        if saved:
            self.setCurrentText(saved)
        elif self.count() > 0:
            self.setCurrentIndex(0)

    def currentText(self) -> str:
        index = self.currentIndex()
        if 0 <= index < len(self._labels):
            return self._labels[index]
        return ''

    def setCurrentText(self, text: str):
        try:
            index = self._labels.index(str(text))
        except ValueError:
            return
        self.setCurrentIndex(index)

    def itemText(self, index: int) -> str:
        if 0 <= index < len(self._labels):
            return self._labels[index]
        return ''

    def _on_current_changed(self, index: int):
        text = self.itemText(index)
        if text:
            settings.setValue(self.key, text)
        self.currentTextChanged.emit(text)


class SortComboBox(SettingsComboBox):
    random_seed_menu_requested = Signal(QPoint)
    mouse_item_activated = Signal()

    def __init__(self, key: str, default: str | None = None):
        super().__init__(key=key, default=default)
        self._sort_direction = 'ASC'
        self._display_text_override = ''
        self._mouse_release_row = -1
        self.view().installEventFilter(self)
        self.view().viewport().installEventFilter(self)
        self.activated.connect(self._on_item_activated)

    def showPopup(self):
        self._mouse_release_row = -1
        super().showPopup()

    def keyPressEvent(self, event):
        self._mouse_release_row = -1
        super().keyPressEvent(event)

    def eventFilter(self, watched, event):
        popup = self.view()
        if watched is popup or watched is popup.viewport():
            if event.type() == QEvent.Type.KeyPress:
                self._mouse_release_row = -1
            elif (watched is popup.viewport()
                  and event.type() == QEvent.Type.MouseButtonRelease):
                self._mouse_release_row = (
                    popup.indexAt(event.position().toPoint()).row()
                    if event.button() == Qt.MouseButton.LeftButton else -1
                )
        return super().eventFilter(watched, event)

    def _on_item_activated(self, index: int):
        mouse_activated = index == self._mouse_release_row
        self._mouse_release_row = -1
        if mouse_activated:
            self.mouse_item_activated.emit()

    def set_sort_direction(self, sort_dir: str):
        normalized_dir = 'DESC' if str(sort_dir).upper() == 'DESC' else 'ASC'
        if self._sort_direction == normalized_dir:
            return
        self._sort_direction = normalized_dir
        self.update()

    def sort_direction(self) -> str:
        return self._sort_direction

    def set_display_text_override(self, text: str | None):
        normalized_text = str(text or '')
        if self._display_text_override == normalized_text:
            return
        self._display_text_override = normalized_text
        self.update()

    def contextMenuEvent(self, event):
        self.random_seed_menu_requested.emit(event.globalPos())
        event.accept()

    def paintEvent(self, event):
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        if self._display_text_override:
            option.currentText = self._display_text_override
        option.subControls = (
            QStyle.SubControl.SC_ComboBoxFrame
            | QStyle.SubControl.SC_ComboBoxEditField
        )
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)

        arrow_rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            option,
            QStyle.SubControl.SC_ComboBoxArrow,
            self,
        )
        arrow_option = QStyleOptionComboBox(option)
        arrow_option.rect = arrow_rect
        arrow_primitive = (
            QStyle.PrimitiveElement.PE_IndicatorArrowUp
            if self._sort_direction == 'DESC'
            else QStyle.PrimitiveElement.PE_IndicatorArrowDown
        )
        painter.drawPrimitive(arrow_primitive, arrow_option)


class ImageList(QDockWidget):
    deletion_marking_changed = Signal()
    directory_reload_requested = Signal()
    sort_state_changed = Signal(str, str)
    left_companion_toggle_requested = Signal()

    def __init__(self, proxy_image_list_model: ProxyImageListModel,
                 tag_separator: str, image_width: int):
        super().__init__()
        self.proxy_image_list_model = proxy_image_list_model
        source_model = proxy_image_list_model.sourceModel()
        if hasattr(source_model, 'ordered_view_ready'):
            source_model.ordered_view_ready.connect(self._on_ordered_view_ready)
            source_model.ordered_view_failed.connect(self._on_ordered_view_failed)
        if hasattr(source_model, 'review_time_changed'):
            self._review_time_refresh_timer = QTimer(self)
            self._review_time_refresh_timer.setSingleShot(True)
            self._review_time_refresh_timer.timeout.connect(self._refresh_in_memory_review_time_sort)
            source_model.review_time_changed.connect(self._review_time_refresh_timer.start)
        self._background_activity_active = False
        self._background_activity_status = ''
        self._initial_page_activity_active = False
        self._default_sort_dirs = {
            'Default': 'ASC',
            'Name': 'ASC',
            'Modified': 'DESC',
            'Created': 'DESC',
            'Review Time': 'DESC',
            'Size': 'DESC',
            'Type': 'ASC',
            'Love / Rate / Bomb': 'ASC',
            'Random': 'ASC',
        }
        self._active_sort_by = ''
        self._sort_dir = 'ASC'
        self._text_filter_selection = (None, None)
        self._skip_next_sort_activation = False
        self._max_random_seed_history = 12
        # Each `QDockWidget` needs a unique object name for saving its state.
        self.setObjectName('image_list')
        self.setWindowTitle('Images')
        self.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea
                             | Qt.DockWidgetArea.RightDockWidgetArea)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self.filter_line_edit = FilterLineEdit()
        self.filter_line_edit.setMinimumWidth(0)
        self.filter_line_edit.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        self.filter_line_edit.setPlaceholderText('Filter images')

        self.controls_container = QWidget()
        set_skin_stylesheet(self.controls_container, '', 'browser-header')
        self.controls_container.setMinimumWidth(0)
        self.controls_container.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        self.controls_layout = QHBoxLayout(self.controls_container)
        set_panel_layout(self.controls_layout, (4, 2, 4, 2), 6, compact_margins=(4, 0, 4, 2))
        self.sort_label = QLabel('Sort')
        self.sort_label.setSizePolicy(
            QSizePolicy.Policy.Maximum,
            QSizePolicy.Policy.Preferred,
        )
        self.sort_combo_box = SortComboBox(key='image_list_sort_by')
        self.sort_combo_box.addItems(['Default', 'Name', 'Modified', 'Created',
                                     'Review Time', 'Size', 'Type', 'Love / Rate / Bomb', 'Random'])
        self.sort_combo_box.setMinimumWidth(0)
        self.sort_combo_box.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        self.sort_combo_box.setMinimumContentsLength(8)

        self.media_type_combo_box = MediaTypeTabBar(key='media_type_filter')
        self.media_type_combo_box.addItems(['All', 'Images', 'Videos'])
        self.media_type_combo_box.setSizePolicy(
            QSizePolicy.Policy.Maximum,
            QSizePolicy.Policy.Fixed,
        )
        set_skin_stylesheet(
            self.media_type_combo_box,
            """
            QTabBar {
                min-width: 168px;
            }
            QTabBar::tab {
                padding: 5px 12px;
                margin: 0 1px;
                border: 1px solid palette(mid);
                border-radius: 8px;
                background: palette(base);
                color: palette(text);
            }
            QTabBar::tab:selected {
                background: palette(alternate-base);
                color: palette(text);
                border-color: palette(dark);
                font-weight: 600;
            }
            QTabBar::tab:hover:!selected {
                background: palette(button);
                border-color: palette(dark);
            }
            """,
            'browser-tabs',
        )

        self.controls_layout.addWidget(self.filter_line_edit, stretch=5)
        self.controls_layout.addWidget(self.sort_label)
        self.controls_layout.addWidget(self.sort_combo_box, stretch=2)
        self.controls_layout.addWidget(self.media_type_combo_box)

        self.controls_toggle_strip = ControlsToggleStrip()
        self.controls_toggle_strip.set_title(self.windowTitle())
        self.windowTitleChanged.connect(self.controls_toggle_strip.set_title)
        self.setTitleBarWidget(self.controls_toggle_strip)
        self.controls_toggle_strip.close_button.clicked.connect(self.close)
        self.controls_toggle_strip.clicked.connect(
            self.toggle_controls_collapsed
        )
        self.topLevelChanged.connect(self._sync_title_bar_widget_for_float_state)
        self._controls_collapsed = False
        self.footer_toggle_strip = ControlsToggleStrip(
            height_setting_key='image_list_footer_strip_height',
            variant='footer',
            title='Status',
            toggle_tooltip='Click to show or hide thumbnail controls',
            floating_tooltip='Thumbnail controls stay docked here',
            close_tooltip='Close this panel',
        )
        self.footer_toggle_strip.clicked.connect(self.toggle_footer_collapsed)
        self.footer_toggle_strip.close_button.clicked.connect(self.close)
        self._footer_collapsed = False

        self.list_view = ImageListView(self, proxy_image_list_model,
                                       tag_separator, image_width)
        self.list_view.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.list_view.selectionModel().selectionChanged.connect(
            lambda *_: self.update_image_index_label(
                self.list_view.currentIndex()
            )
        )
        self.list_view.selection_summary_changed.connect(
            lambda: self.update_image_index_label(
                self.list_view.currentIndex()
            )
        )

        # Status bar with image index (left) and cache status (right) on same line
        self.image_index_label = ClickableLabel()
        self.cache_status_label = QLabel()
        self.decrease_thumbnail_size_button = QPushButton('-')
        self.thumbnail_size_label = ClickableLabel()
        self.increase_thumbnail_size_button = QPushButton('+')
        self.image_index_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.image_index_label.setToolTip("Click to jump to image index")
        self.image_index_label.clicked.connect(self._on_image_index_label_clicked)
        self.cache_status_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        for button, tooltip in (
            (self.decrease_thumbnail_size_button, 'Smaller thumbnails'),
            (self.increase_thumbnail_size_button, 'Larger thumbnails'),
        ):
            button.setFixedSize(22, 20)
            button.setToolTip(tooltip)

        self.thumbnail_size_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumbnail_size_label.setMinimumWidth(0)
        self.thumbnail_size_label.setSizePolicy(
            QSizePolicy.Policy.Minimum,
            QSizePolicy.Policy.Preferred,
        )
        self.thumbnail_size_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.thumbnail_size_label.setToolTip('Click to set thumbnail size')
        self.thumbnail_size_label.clicked.connect(
            self._on_thumbnail_size_label_clicked
        )

        self.decrease_thumbnail_size_button.clicked.connect(
            lambda: self._step_thumbnail_size(-1)
        )
        self.increase_thumbnail_size_button.clicked.connect(
            lambda: self._step_thumbnail_size(1)
        )

        self.footer_controls_container = QWidget()
        self.footer_controls_container.setProperty('skinRole', 'browser-footer')
        self.footer_controls_container.setMinimumWidth(0)
        self.footer_controls_container.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        self.footer_controls_container.setStyleSheet(
            """
            QWidget {
                background: transparent;
            }
            """
        )
        status_layout = QHBoxLayout(self.footer_controls_container)
        status_layout.setContentsMargins(5, 2, 5, 2)
        self.image_index_label.setMinimumWidth(84)
        self.image_index_label.setProperty('skinRole', 'count')
        self.cache_status_label.setProperty('skinRole', 'count')
        self.image_index_label.setSizePolicy(
            QSizePolicy.Policy.MinimumExpanding,
            QSizePolicy.Policy.Preferred,
        )
        self.cache_status_label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )
        status_layout.addWidget(self.image_index_label, stretch=1)
        status_layout.addWidget(self.cache_status_label)
        status_layout.addSpacing(8)
        status_layout.addWidget(self.decrease_thumbnail_size_button)
        status_layout.addWidget(self.thumbnail_size_label)
        status_layout.addWidget(self.increase_thumbnail_size_button)

        self.footer_container = QWidget()
        self.footer_container.setMinimumWidth(0)
        self.footer_container.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        footer_layout = QVBoxLayout(self.footer_container)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(0)
        footer_layout.addWidget(self.footer_toggle_strip)
        footer_layout.addWidget(self.footer_controls_container)

        # A container widget is required to use a layout with a `QDockWidget`.
        container = QWidget()
        container.setProperty('skinRole', 'browser-body')
        container.setMinimumWidth(0)
        container.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Expanding,
        )
        outer_layout = QHBoxLayout(container)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(0)
        self.left_companion_strip = SidePanelToggleStrip(container)
        self.left_companion_strip.clicked.connect(
            self.left_companion_toggle_requested
        )
        outer_layout.addWidget(self.left_companion_strip)
        content = QWidget(container)
        content.setMinimumWidth(0)
        content.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.controls_container)
        self.list_view.setMinimumWidth(0)
        self.list_view.setProperty('skinRole', 'browser-gallery')
        self.list_view.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Expanding,
        )
        layout.addWidget(self.list_view)
        layout.addWidget(self.footer_container)
        outer_layout.addWidget(content, 1)
        self.setWidget(container)
        self.restore_controls_collapsed_state()
        self.restore_footer_collapsed_state()

        initial_sort = str(self.sort_combo_box.currentText() or 'Default')
        self._active_sort_by = initial_sort
        self._sort_dir = self._normalize_sort_dir(
            initial_sort,
            settings.value('image_list_sort_dir', '', type=str),
        )
        initial_random_seed = self._normalize_random_seed(
            settings.value('image_list_random_seed', 0, type=int),
        )
        source_model = self._get_source_model()
        if source_model is not None and hasattr(source_model, 'background_validation_progress'):
            source_model.background_validation_progress.connect(
                self._on_background_validation_progress
            )
        if source_model is not None and hasattr(source_model, 'initial_page_load_started'):
            source_model.initial_page_load_started.connect(
                self._on_initial_page_load_started
            )
            source_model.initial_page_load_finished.connect(
                self._on_initial_page_load_finished
            )
        if source_model is not None and initial_random_seed > 0:
            source_model._random_seed = initial_random_seed
        self.sort_combo_box.set_sort_direction(self._sort_dir)
        self.sort_combo_box.random_seed_menu_requested.connect(
            self._show_sort_combo_context_menu,
        )
        settings.setValue('image_list_sort_dir', self._sort_dir)
        self.sort_combo_box.currentTextChanged.connect(self._on_sort_combo_text_changed)
        self.sort_combo_box.activated.connect(self._on_sort_combo_activated)
        self.sort_combo_box.mouse_item_activated.connect(self._queue_focus_after_mouse_sort)
        self._update_sort_combo_display()
        QTimer.singleShot(0, self, self._update_sort_label_visibility)

    @Slot(str, int, int, bool)
    def _on_background_validation_progress(self, label: str, current: int, maximum: int, done: bool):
        if done:
            self._background_activity_active = False
            self._background_activity_status = ''
            self._refresh_title_strip_activity()
            return
        self._background_activity_active = True
        status = str(label or 'Updating folder index...')
        if maximum and maximum > 0 and current >= 0:
            status = f"{status} {int(current):,}/{int(maximum):,}"
        self._background_activity_status = status
        self._refresh_title_strip_activity()

        # DISABLED: Cache warming causes UI blocking
        # Connect cache warming signal to update cache status label
        # source_model = proxy_image_list_model.sourceModel()
        # if hasattr(source_model, 'cache_warm_progress'):
        #     source_model.cache_warm_progress.connect(self._update_cache_status)
        #     # Trigger initial update
        #     QTimer.singleShot(1000, lambda: self._update_cache_status(0, 0))
        self.update_thumbnail_size_controls()

    @Slot()
    def _on_initial_page_load_started(self):
        self._initial_page_activity_active = True
        self._refresh_title_strip_activity()

    @Slot()
    def _on_initial_page_load_finished(self):
        self._initial_page_activity_active = False
        self._refresh_title_strip_activity()

    def _refresh_title_strip_activity(self):
        if self._initial_page_activity_active:
            self.controls_toggle_strip.set_activity_state(
                True,
                'Loading initial media page...',
            )
            return
        if self._background_activity_active:
            self.controls_toggle_strip.set_activity_state(
                True,
                self._background_activity_status,
            )
            return
        self.controls_toggle_strip.set_activity_state(False)

    def set_title_strip_height(self, height: int):
        self.controls_toggle_strip.set_strip_height(height)

    def set_footer_strip_height(self, height: int):
        self.footer_toggle_strip.set_strip_height(height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        QTimer.singleShot(0, self, self._update_sort_label_visibility)

    def _update_sort_label_visibility(self):
        if not hasattr(self, 'controls_container') or not hasattr(self, 'sort_label'):
            return
        if not self.controls_container.isVisible():
            return
        if not self.filter_line_edit.isVisible():
            self.sort_label.setVisible(False)
            return

        filter_width = int(self.filter_line_edit.width() or 0)
        if filter_width <= 0:
            return

        # Keep the existing layout behavior and only let the Sort label yield
        # once the filter has already been squeezed down substantially.
        self.sort_label.setVisible(filter_width >= 120)

    def setObjectName(self, name: str):
        super().setObjectName(name)
        if hasattr(self, 'controls_container'):
            self.restore_controls_collapsed_state()
        if hasattr(self, 'footer_controls_container'):
            self.restore_footer_collapsed_state()

    def _controls_collapsed_settings_key(self) -> str:
        object_name = str(self.objectName() or 'image_list')
        return f'{object_name}_controls_collapsed'

    def restore_controls_collapsed_state(self):
        collapsed = settings.value(
            self._controls_collapsed_settings_key(),
            False,
            type=bool,
        )
        self.set_controls_collapsed(bool(collapsed), persist=False)

    def _sync_title_bar_widget_for_float_state(self, floating: bool):
        self.controls_toggle_strip.set_floating_mode(bool(floating))
        self.setTitleBarWidget(self.controls_toggle_strip)

    def add_controls_widget(self, widget: QWidget, stretch: int = 0):
        """Add a widget to the existing image-list controls row."""
        self.controls_layout.addWidget(widget, stretch)

    @Slot()
    def toggle_controls_collapsed(self):
        self.set_controls_collapsed(not self._controls_collapsed)

    def set_controls_collapsed(self, collapsed: bool, *, persist: bool = True):
        self._controls_collapsed = bool(collapsed)
        self.controls_container.setVisible(not self._controls_collapsed)
        if persist:
            settings.setValue(
                self._controls_collapsed_settings_key(),
                self._controls_collapsed,
            )
        state = 'show' if self._controls_collapsed else 'hide'
        self.controls_toggle_strip.setToolTip(
            f'Click to {state} image list controls'
        )

    def _footer_collapsed_settings_key(self) -> str:
        object_name = str(self.objectName() or 'image_list')
        return f'{object_name}_footer_collapsed'

    def restore_footer_collapsed_state(self):
        collapsed = settings.value(
            self._footer_collapsed_settings_key(),
            False,
            type=bool,
        )
        self.set_footer_collapsed(bool(collapsed), persist=False)

    @Slot()
    def toggle_footer_collapsed(self):
        self.set_footer_collapsed(not self._footer_collapsed)

    def set_footer_collapsed(self, collapsed: bool, *, persist: bool = True):
        self._footer_collapsed = bool(collapsed)
        self.footer_controls_container.setVisible(not self._footer_collapsed)
        if persist:
            settings.setValue(
                self._footer_collapsed_settings_key(),
                self._footer_collapsed,
            )
        state = 'show' if self._footer_collapsed else 'hide'
        self.footer_toggle_strip.setToolTip(
            f'Click to {state} thumbnail controls'
        )

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def set_left_companion_handle(self, visible: bool, *, collapsed: bool = False):
        visible = bool(visible)
        if self.left_companion_strip.isVisible() != visible:
            self.left_companion_strip.setVisible(visible)
        self.left_companion_strip.setToolTip(
            'Click to show the panel to the left of Images; drag to restore and resize it'
            if collapsed
            else 'Click to hide the panel to the left of Images; drag to resize it'
        )

    @Slot()
    def update_image_index_label(self, proxy_image_index: QModelIndex):
        image_count = self.proxy_image_list_model.rowCount()
        source_model = self.proxy_image_list_model.sourceModel()

        # In buffered pagination mode, use _total_count instead of rowCount
        if source_model and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
            unfiltered_image_count = source_model._total_count if hasattr(source_model, '_total_count') else source_model.rowCount()
        else:
            unfiltered_image_count = source_model.rowCount()

        current_pos = proxy_image_index.row() + 1
        if source_model and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
            try:
                src_index = self.proxy_image_list_model.mapToSource(proxy_image_index)
                if src_index.isValid() and hasattr(source_model, 'get_global_index_for_row'):
                    global_idx = source_model.get_global_index_for_row(src_index.row())
                    if global_idx >= 0:
                        current_pos = global_idx + 1
            except Exception:
                pass

        # In buffered mode, denominator should reflect total filtered dataset size, not loaded rowCount.
        denom = image_count
        if source_model and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
            denom = unfiltered_image_count

        label_text = f'Image {current_pos:,} / {denom:,}'
        if image_count != unfiltered_image_count and denom != unfiltered_image_count:
            label_text += f' ({unfiltered_image_count:,} total)'
        selected_count = self.list_view.get_selected_image_count()
        if selected_count > 1:
            is_all_selected = (
                getattr(self.list_view, '_virtual_select_all_active', False)
                and getattr(
                    self.list_view,
                    '_virtual_selection_mode',
                    'all_except',
                ) == 'all_except'
                and not getattr(
                    self.list_view,
                    '_virtual_selection_paths',
                    {},
                )
            )
            if is_all_selected:
                label_text += f' · All {selected_count:,} selected'
            else:
                label_text += f' · {selected_count:,} selected'
            if getattr(self.list_view, '_virtual_select_all_active', False):
                self.image_index_label.setToolTip(
                    'Click to jump to image index. Dataset-wide selections '
                    'are streamed by Auto-Captioner, Auto-Markings, Pipeline, '
                    'and Export. Unsupported actions stop before changing files.'
                )
            else:
                self.image_index_label.setToolTip(
                    'Click to jump to image index'
                )
        else:
            self.image_index_label.setToolTip('Click to jump to image index')
        self.image_index_label.setText(label_text)

    @Slot()
    def _on_image_index_label_clicked(self):
        """Open quick jump dialog for image index."""
        self.list_view.show_go_to_image_index_dialog()

    def _on_thumbnail_size_label_clicked(self):
        """Open direct-entry dialog for thumbnail size."""
        from PySide6.QtWidgets import QInputDialog

        list_view = getattr(self, 'list_view', None)
        if list_view is None:
            return

        current_size = int(getattr(list_view, 'current_thumbnail_size', 0) or 0)
        min_size = int(getattr(list_view, 'min_thumbnail_size', 64) or 64)
        max_size = int(getattr(list_view, 'max_thumbnail_size', 512) or 512)

        target_size, ok = QInputDialog.getInt(
            self,
            'Set Thumbnail Size',
            'Thumbnail size (px):',
            current_size,
            min_size,
            max_size,
            1,
        )
        if not ok:
            return

        main_window = self.window()
        apply_size = getattr(main_window, '_set_image_list_thumbnail_size', None)
        if callable(apply_size):
            apply_size(target_size, persist=True)
        else:
            self._adjust_thumbnail_size(target_size - current_size)

    def update_thumbnail_size_controls(self):
        """Refresh footer thumbnail-size readout and button enabled state."""
        list_view = getattr(self, 'list_view', None)
        if list_view is None:
            return

        current_size = int(getattr(list_view, 'current_thumbnail_size', 0) or 0)
        min_size = int(getattr(list_view, 'min_thumbnail_size', 64) or 64)
        max_size = int(getattr(list_view, 'max_thumbnail_size', 512) or 512)

        self.thumbnail_size_label.setText(f'{current_size}px')
        self.decrease_thumbnail_size_button.setEnabled(current_size > min_size)
        self.increase_thumbnail_size_button.setEnabled(current_size < max_size)

    def _adjust_thumbnail_size(self, delta_px: int):
        """Adjust list thumbnail size using the same stepping as Ctrl+wheel."""
        list_view = getattr(self, 'list_view', None)
        if list_view is None:
            return

        current_size = int(getattr(list_view, 'current_thumbnail_size', 0) or 0)
        target_size = current_size + int(delta_px)

        main_window = self.window()
        apply_size = getattr(main_window, '_set_image_list_thumbnail_size', None)
        if callable(apply_size):
            apply_size(target_size, persist=True)
        else:
            min_size = int(getattr(list_view, 'min_thumbnail_size', 64) or 64)
            max_size = int(getattr(list_view, 'max_thumbnail_size', 512) or 512)
            size = max(min_size, min(max_size, int(target_size)))
            list_view.current_thumbnail_size = size
            list_view.setIconSize(QSize(size, size * 3))
            list_view._update_view_mode()
            settings.setValue('image_list_thumbnail_size', size)
            self.update_thumbnail_size_controls()

    def _step_thumbnail_size(self, zoom_direction: int):
        """Advance thumbnail size by one zoom step, matching Ctrl+wheel behavior."""
        main_window = self.window()
        step_size = getattr(main_window, '_step_image_list_thumbnail_size', None)
        if callable(step_size):
            step_size(zoom_direction, persist=True)
            return
        self._adjust_thumbnail_size(20 if int(zoom_direction or 0) > 0 else -20)

    # DISABLED: Cache warming causes UI blocking
    # def _update_cache_status(self, progress: int, total: int):
    #     """Update cache status label (right side of status bar)."""
    #     source_model = self.proxy_image_list_model.sourceModel()
    #     if total == 0:
    #         # No warming active, show real cache stats
    #         if hasattr(source_model, 'get_cache_stats'):
    #             cached, total_images = source_model.get_cache_stats()
    #             if total_images > 0:
    #                 percent = int((cached / total_images) * 100)
    #                 self.cache_status_label.setText(f"💾 Cache: {cached:,} / {total_images:,} ({percent}%)")
    #             else:
    #                 self.cache_status_label.setText("")
    #         else:
    #             self.cache_status_label.setText("")
    #     else:
    #         # Warming active, show progress
    #         percent = int((progress / total) * 100) if total > 0 else 0
    #         self.cache_status_label.setText(f"🔥 Building cache: {progress:,} / {total:,} ({percent}%)")

    def apply_image_filter(self, filter_) -> bool:
        """Apply the browser's filters and restore the selected file on text clear."""
        proxy = self.proxy_image_list_model
        source = proxy.sourceModel()
        directory = source._directory_path
        clearing = filter_ is None and proxy.filter is not None
        pending = source._view_prepare_owner
        # A pending filter can still be showing rows from the previous query.
        if (filter_ is not None or clearing) and (pending is None or pending['reason'] != 'filter'):
            current = self.list_view.currentIndex()
            image = current.data(Qt.ItemDataRole.UserRole) if current.isValid() else None
            if image is not None:
                self._text_filter_selection = directory, image.path
        saved_directory, saved_path = self._text_filter_selection
        restore_path = saved_path if clearing and directory == saved_directory else None

        proxy.set_media_type_filter(self.media_type_combo_box.currentText())
        proxy.set_filter(filter_, restore_path=restore_path)
        if clearing:
            self._text_filter_selection = (None, None)
            if not source._paginated_mode:
                row = source.get_loaded_row_for_path(restore_path) if restore_path is not None else -1
                index = proxy.mapFromSource(source.index(row, 0))
                if not index.isValid():
                    index = proxy.index(0, 0)
                self.list_view._user_click_selection_frozen_until = 0.0
                self.list_view.setCurrentIndex(index)
                image = index.data(Qt.ItemDataRole.UserRole) if index.isValid() else None
                if image is not None:
                    self._queue_in_memory_selection_restore(image)
        return clearing

    def navigate_relative(self, offset: int):
        """Step in the active order, including across a paginated window."""
        view = self.list_view
        proxy = self.proxy_image_list_model
        source = proxy.sourceModel()
        current = view.currentIndex()
        if not current.isValid():
            return
        if not source._paginated_mode:
            target = proxy.index(current.row() + offset, 0)
            if target.isValid():
                self.cancel_pending_sort_restore()
                view._user_click_selection_frozen_until = 0.0
                view.setCurrentIndex(target)
                view.scrollTo(target, QAbstractItemView.ScrollHint.EnsureVisible)
                view._commit_navigation_index(view.currentIndex())
            return
        if source._view_prepare_owner is not None:
            return
        rank = view._proxy_index_to_global_index(current)
        target_rank = rank + offset
        if rank < 0 or not 0 <= target_rank < source._total_count:
            return
        anchor = QPersistentModelIndex(current)
        generation = source._page_load_generation
        deadline = time.monotonic() + 2.0

        def move():
            if (generation != source._page_load_generation or not anchor.isValid()
                    or QModelIndex(anchor) != view.currentIndex()):
                return
            row = source.get_loaded_row_for_global_index(target_rank)
            target = proxy.mapFromSource(source.index(row, 0))
            selected = view.select_resident_neighbor(target, target_rank, reason='media_navigation')
            if selected is None:
                if time.monotonic() < deadline:
                    QTimer.singleShot(30, self, move)
                return
            self.cancel_pending_sort_restore()
            if selected:
                view._commit_navigation_index(view.currentIndex())
            elif target.isValid():
                view.start_targeted_relocation(target_rank, reason='index_input', source_model=source)
            else:
                source.prepare_ordered_view(reason='media_navigation', target_global=target_rank,
                                            restore_selection=False)

        move()

    @Slot()
    def jump_to_first_untagged_image(self):
        """
        Select the first image that has no tags, or the last image if all
        images are tagged.
        """
        proxy_image_index = None
        for proxy_image_index in range(self.proxy_image_list_model.rowCount()):
            image: Image = self.proxy_image_list_model.data(
                self.proxy_image_list_model.index(proxy_image_index, 0),
                Qt.ItemDataRole.UserRole)
            if not image.tags:
                break
        if proxy_image_index is None:
            return
        self.list_view.clearSelection()
        self.list_view.setCurrentIndex(
            self.proxy_image_list_model.index(proxy_image_index, 0))

    def get_selected_image_indices(self) -> list[QModelIndex]:
        return self.list_view.get_selected_image_indices()

    def get_selected_image_batch(self):
        return self.list_view.get_selected_image_batch()

    def get_selected_image_count(self) -> int:
        return self.list_view.get_selected_image_count()

    def ensure_materialized_selection(self, action_name: str) -> bool:
        return self.list_view.ensure_materialized_selection(action_name)

    def _normalize_sort_dir(self, sort_by: str, sort_dir: str | None = None) -> str:
        normalized_sort = str(sort_by or 'Default')
        normalized_dir = str(sort_dir or '').upper()
        if normalized_dir in {'ASC', 'DESC'}:
            return normalized_dir
        if normalized_sort == self._active_sort_by and self._sort_dir in {'ASC', 'DESC'}:
            return self._sort_dir
        return self._default_sort_dirs.get(normalized_sort, 'ASC')

    def current_sort_direction(self) -> str:
        return self._sort_dir

    def _get_source_model(self):
        source_model = self.proxy_image_list_model.sourceModel()
        if source_model is None or not hasattr(source_model, 'images'):
            return None
        return source_model

    def _normalize_random_seed(self, seed_value, default: int = 0) -> int:
        try:
            normalized_seed = int(seed_value)
        except (TypeError, ValueError):
            return int(default)
        if normalized_seed <= 0:
            return int(default)
        if normalized_seed <= RANDOM_SEED_MAX:
            return normalized_seed
        return ((normalized_seed - 1) % RANDOM_SEED_MAX) + 1

    def _generate_random_seed(self) -> int:
        return RANDOM_SEED_GENERATED_MIN + (
            int(time.time_ns()) % RANDOM_SEED_GENERATED_SPACE
        )

    def _random_seed_history(self) -> list[int]:
        history = settings.value('image_list_random_seed_history', [], type=list) or []
        normalized_history: list[int] = []
        for entry in history:
            normalized_seed = self._normalize_random_seed(entry)
            if normalized_seed > 0 and normalized_seed not in normalized_history:
                normalized_history.append(normalized_seed)
        return normalized_history

    def _remember_random_seed(self, seed: int, *, remember_history: bool = True) -> int:
        normalized_seed = self._normalize_random_seed(seed)
        if normalized_seed <= 0:
            return 0

        source_model = self._get_source_model()
        if source_model is not None:
            source_model._random_seed = normalized_seed

        settings.setValue('image_list_random_seed', normalized_seed)

        if remember_history:
            history = [normalized_seed]
            history.extend(
                existing_seed
                for existing_seed in self._random_seed_history()
                if existing_seed != normalized_seed
            )
            settings.setValue(
                'image_list_random_seed_history',
                history[:self._max_random_seed_history],
            )
        self._update_sort_combo_display()
        return normalized_seed

    def _current_random_seed(self) -> int:
        source_model = self._get_source_model()
        if source_model is not None:
            source_seed = self._normalize_random_seed(
                getattr(source_model, '_random_seed', 0),
            )
            if source_seed > 0:
                return source_seed
        return self._normalize_random_seed(
            settings.value('image_list_random_seed', 0, type=int),
        )

    def current_random_seed(self) -> int:
        return self._current_random_seed()

    def _update_sort_combo_display(self):
        current_seed = self._current_random_seed()
        display_text = None
        tooltip_text = 'Sort images. Click the active sort again to reverse the order.'

        if self._active_sort_by == 'Review Time':
            tooltip_text = ('Last change to a badge, heart, star rating, or bomb. '
                            'Click the active sort again to reverse the order.')
        elif self._active_sort_by == 'Random':
            display_text = (
                f'Random ({current_seed})'
                if current_seed > 0
                else 'Random'
            )
            tooltip_text = (
                f'Random order seed: {current_seed}. Right-click for seed actions.'
                if current_seed > 0
                else 'Random order. Right-click for seed actions.'
            )

        self.sort_combo_box.set_display_text_override(display_text)
        self.sort_combo_box.setMinimumContentsLength(
            max(8, min(len(display_text or 'Random'), 24)),
        )
        self.sort_combo_box.setToolTip(tooltip_text)

    def _apply_random_seed(self, seed: int, *, preserve_selection: bool = True) -> bool:
        normalized_seed = self._remember_random_seed(seed)
        if normalized_seed <= 0:
            return False

        target_dir = (
            self._sort_dir
            if self._active_sort_by == 'Random'
            else self._default_sort_dirs.get('Random', 'ASC')
        )
        self.set_sort_state(
            'Random',
            target_dir,
            preserve_selection=preserve_selection,
            apply_sort=True,
            emit_signal=True,
            reshuffle_random=False,
            reapply_sort=True,
        )
        return True

    def _prompt_for_random_seed(self):
        current_seed = self._current_random_seed() or self._generate_random_seed()
        seed, accepted = QInputDialog.getInt(
            self,
            'Apply Random Seed',
            'Random seed:',
            current_seed,
            1,
            RANDOM_SEED_MAX,
            1,
        )
        if accepted:
            self._apply_random_seed(seed)

    @Slot(QPoint)
    def _show_sort_combo_context_menu(self, global_pos: QPoint):
        menu = QMenu(self)

        current_seed = self._current_random_seed()
        current_seed_action = menu.addAction(
            f'Current Random Seed: {current_seed}'
            if current_seed > 0
            else 'Current Random Seed: unavailable'
        )
        if current_seed > 0:
            current_seed_action.setToolTip('Click to copy the current random seed.')
        else:
            current_seed_action.setEnabled(False)

        copy_seed_action = menu.addAction('Copy Random Seed')
        copy_seed_action.setEnabled(current_seed > 0)

        reshuffle_action = menu.addAction('New Random Order')
        apply_seed_action = menu.addAction('Apply Random Seed...')

        recent_menu = menu.addMenu('Recent Random Seeds')
        recent_seed_actions = {}
        for seed in self._random_seed_history():
            action = recent_menu.addAction(f'Random ({seed})')
            recent_seed_actions[action] = seed
        if not recent_seed_actions:
            empty_action = recent_menu.addAction('No saved seeds')
            empty_action.setEnabled(False)

        chosen_action = menu.exec(global_pos)
        if chosen_action is None:
            return

        if chosen_action is current_seed_action and current_seed > 0:
            QApplication.clipboard().setText(str(current_seed))
            return
        if chosen_action is copy_seed_action and current_seed > 0:
            QApplication.clipboard().setText(str(current_seed))
            return
        if chosen_action is reshuffle_action:
            self._apply_random_seed(self._generate_random_seed())
            return
        if chosen_action is apply_seed_action:
            self._prompt_for_random_seed()
            return

        chosen_seed = recent_seed_actions.get(chosen_action)
        if chosen_seed is not None:
            self._apply_random_seed(chosen_seed)

    def set_sort_state(
        self,
        sort_by: str,
        sort_dir: str | None = None,
        *,
        preserve_selection: bool = True,
        apply_sort: bool = True,
        emit_signal: bool = True,
        reshuffle_random: bool = False,
        reapply_sort: bool = False,
        random_seed: int | None = None,
        remember_random_seed_history: bool = False,
    ):
        normalized_sort = str(sort_by or 'Default')
        if normalized_sort not in self._default_sort_dirs:
            normalized_sort = 'Default'
        normalized_dir = self._normalize_sort_dir(normalized_sort, sort_dir)
        sort_changed = normalized_sort != self._active_sort_by
        dir_changed = normalized_dir != self._sort_dir

        if normalized_sort == 'Random' and random_seed is not None:
            self._remember_random_seed(
                random_seed,
                remember_history=remember_random_seed_history,
            )

        if self.sort_combo_box.currentText() != normalized_sort:
            previous = self.sort_combo_box.blockSignals(True)
            try:
                self.sort_combo_box.setCurrentText(normalized_sort)
            finally:
                self.sort_combo_box.blockSignals(previous)

        self._active_sort_by = normalized_sort
        self._sort_dir = normalized_dir
        self.sort_combo_box.set_sort_direction(normalized_dir)
        settings.setValue('image_list_sort_dir', normalized_dir)
        self._update_sort_combo_display()

        if apply_sort and (sort_changed or dir_changed or reshuffle_random or reapply_sort):
            self._on_sort_changed(
                normalized_sort,
                preserve_selection=preserve_selection,
                sort_dir=normalized_dir,
                reshuffle_random=reshuffle_random,
            )
        if emit_signal and (sort_changed or dir_changed):
            self.sort_state_changed.emit(normalized_sort, normalized_dir)

    @Slot()
    def _queue_focus_after_mouse_sort(self):
        # Let Qt close the popup before transferring focus, without stealing it
        # from another control the user has already chosen.
        QTimer.singleShot(0, self, self._focus_list_after_mouse_sort)

    def _focus_list_after_mouse_sort(self):
        if self.sort_combo_box.hasFocus() and self.list_view.isVisible():
            self.list_view.setFocus(Qt.FocusReason.MouseFocusReason)

    def cancel_pending_sort_restore(self):
        """Let explicit navigation supersede a queued sort selection restore."""
        self._image_to_scroll_to = None
        self._sort_restore_target_global = None

    @Slot(str)
    def _on_sort_combo_text_changed(self, sort_by: str):
        previous_sort = self._active_sort_by
        self._skip_next_sort_activation = str(sort_by or '') != previous_sort
        self.set_sort_state(
            sort_by,
            self._normalize_sort_dir(sort_by),
            preserve_selection=True,
            apply_sort=True,
            emit_signal=True,
            reshuffle_random=(str(sort_by or '') == 'Random' and previous_sort != 'Random'),
        )

    @Slot(int)
    def _on_sort_combo_activated(self, index: int):
        activated_sort = str(self.sort_combo_box.itemText(index) or '')
        if self._skip_next_sort_activation:
            self._skip_next_sort_activation = False
            return
        if not activated_sort or activated_sort != self._active_sort_by:
            return
        toggled_dir = 'DESC' if self._sort_dir == 'ASC' else 'ASC'
        self.set_sort_state(
            activated_sort,
            toggled_dir,
            preserve_selection=True,
            apply_sort=True,
            emit_signal=True,
            reshuffle_random=False,
        )

    @Slot(str)
    @Slot()
    def _refresh_in_memory_review_time_sort(self):
        if self._active_sort_by == 'Review Time':
            self._on_sort_changed('Review Time')

    def _on_sort_changed(self, sort_by: str, preserve_selection: bool = True, sort_dir: str | None = None, reshuffle_random: bool = False):
        """Sort images when sort option changes."""
        # Get the source model
        source_model = self._get_source_model()
        if source_model is None:
            return
        sort_dir = self._normalize_sort_dir(sort_by, sort_dir)
        random_seed_used = 0

        # Cancel any ongoing background enrichment (indices will be invalid after sort)
        if hasattr(source_model, '_enrichment_cancelled'):
            source_model._enrichment_cancelled.set()
            print("[SORT] Cancelled background enrichment (reordering images)")

        # Safe file stat getter with fallback
        def safe_stat(img, attr, default=0):
            try:
                return getattr(img.path.stat(), attr)
            except (OSError, AttributeError):
                return default

        def reaction_sort_bucket(img):
            rating_value = float(getattr(img, 'rating', 0.0) or 0.0)
            has_rating = rating_value > 0.0
            has_love = bool(getattr(img, 'love', False))
            has_bomb = bool(getattr(img, 'bomb', False))
            if has_love and not has_bomb and has_rating:
                return 0
            if has_love and not has_bomb:
                return 1
            if has_love and has_bomb and has_rating:
                return 2
            if has_love and has_bomb:
                return 3
            if not has_love and not has_bomb:
                return 4
            return 5

        def reaction_sort_time_value(img):
            rating_value = float(getattr(img, 'rating', 0.0) or 0.0)
            active_curated = (
                rating_value > 0.0
                or bool(getattr(img, 'love', False))
                or bool(getattr(img, 'bomb', False))
            )
            if active_curated:
                return float(
                    getattr(img, 'reaction_updated_at', None)
                    or getattr(img, 'ctime', None)
                    or safe_stat(img, 'st_ctime')
                )
            return float(getattr(img, 'ctime', None) or safe_stat(img, 'st_ctime'))

        # Sort the images list
        try:
            selected_image = None
            if preserve_selection:
                # Get currently selected image BEFORE sorting (to scroll to it after).
                # During folder-load replay, currentIndex can be stale while models churn.
                current_index = self.list_view.currentIndex()
                if (current_index.isValid()
                        and current_index.model() is self.proxy_image_list_model):
                    source_index = self.proxy_image_list_model.mapToSource(current_index)
                    if source_index.isValid():
                        selected_image = source_model.data(
                            source_index, Qt.ItemDataRole.UserRole
                        )
                if selected_image:
                    print(f"[SORT] Will scroll to selected image: {selected_image.path.name}")
                else:
                    print(f"[SORT] No valid current index to scroll to")
            else:
                print("[SORT] Skipping selection capture during folder-load sort replay")

            # BUFFERED PAGINATION MODE: Update DB sort params and reload pages
            if hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
                # Map UI sort option to DB field
                sort_map = {
                    'Default': 'file_name',
                    'Name': 'file_name',
                    'Modified': 'mtime',
                    'Created': 'ctime',
                    'Review Time': 'review_time',
                    'Size': 'file_size',
                    'Type': 'file_type',
                    'Love / Rate / Bomb': 'love_rate_bomb',
                    'Random': 'RANDOM()',  # Now supported in DB
                }

                db_sort_field = sort_map.get(sort_by, 'file_name')
                db_sort_dir = sort_dir
                previous_order = (source_model._sort_field,source_model._sort_dir,source_model._random_seed)
                source_model._sort_field = db_sort_field
                source_model._sort_dir = db_sort_dir
                
                # STABLE RANDOM: Generate a new seed if sorting by Random, to shuffle view
                if sort_by == 'Random' and reshuffle_random:
                    source_model._random_seed = self._generate_random_seed()
                if sort_by == 'Random':
                    random_seed_used = self._normalize_random_seed(
                        getattr(source_model, '_random_seed', 0),
                    )
                
                print(f"[SORT] Buffered mode: changed DB sort to {db_sort_field} {db_sort_dir} (Seed: {getattr(source_model, '_random_seed', 0)})")

                self._image_to_scroll_to = selected_image
                if sort_by == 'Random':
                    self._remember_random_seed(random_seed_used)
                else:
                    self._update_sort_combo_display()
                source_model.prepare_ordered_view(
                    reason='sort', selected_path=selected_image.path if selected_image else None,
                    previous_order=previous_order,restore_selection=preserve_selection)
                return

            else:
                # NORMAL MODE: Sort in-memory list
                if sort_by == 'Review Time':
                    self.list_view._user_click_selection_frozen_until = 0.0
                source_model.beginResetModel()
                try:
                    reverse = sort_dir == 'DESC'
                    if sort_by == 'Default':
                        # Use natural sort from image_list_model (same as initial load)
                        source_model.images.sort(
                            key=lambda img: natural_sort_key(img.path),
                            reverse=reverse,
                        )
                    elif sort_by == 'Name':
                        # Natural sort by filename only (not full path)
                        source_model.images.sort(
                            key=lambda img: natural_sort_key(Path(img.path.name)),
                            reverse=reverse,
                        )
                    elif sort_by == 'Modified':
                        source_model.images.sort(
                            key=lambda img: safe_stat(img, 'st_mtime'),
                            reverse=reverse,
                        )
                    elif sort_by == 'Created':
                        source_model.images.sort(
                            key=lambda img: safe_stat(img, 'st_ctime'),
                            reverse=reverse,
                        )
                    elif sort_by == 'Review Time':
                        def review_time_key(img):
                            latest = max(img.review_updated_at or 0, img.reaction_updated_at or 0)
                            return (latest == 0, -latest if reverse else latest, str(img.path))

                        source_model.images.sort(key=review_time_key)
                    elif sort_by == 'Size':
                        source_model.images.sort(
                            key=lambda img: safe_stat(img, 'st_size'),
                            reverse=reverse,
                        )
                    elif sort_by == 'Type':
                        source_model.images.sort(
                            key=lambda img: (img.path.suffix.lower(), natural_sort_key(img.path.name)),
                            reverse=reverse,
                        )
                    elif sort_by == 'Love / Rate / Bomb':
                        source_model.images.sort(
                            key=lambda img: (
                                reaction_sort_bucket(img),
                                -float(img.rating or 0.0),
                                -reaction_sort_time_value(img),
                                natural_sort_key(img.path),
                            ),
                            reverse=reverse,
                        )
                    elif sort_by == 'Random':
                        if reshuffle_random or not isinstance(getattr(source_model, '_random_seed', None), int):
                            source_model._random_seed = self._generate_random_seed()
                        random_seed = int(getattr(source_model, '_random_seed', 0) or 0)
                        random_seed_used = self._normalize_random_seed(random_seed)
                        source_model.images.sort(
                            key=lambda img: hashlib.sha1(
                                f"{random_seed}:{img.path}".encode('utf-8', 'ignore')
                            ).hexdigest(),
                            reverse=reverse,
                        )

                    # Rebuild aspect ratio cache after reordering
                    if hasattr(source_model, '_rebuild_aspect_ratio_cache'):
                        source_model._rebuild_aspect_ratio_cache()
                finally:
                    source_model.endResetModel()

                # Restart background enrichment with new sorted order
                if hasattr(source_model, '_restart_enrichment'):
                    source_model._restart_enrichment()

            if sort_by == 'Random' and random_seed_used > 0:
                self._remember_random_seed(random_seed_used)
            else:
                self._update_sort_combo_display()

            # --- SELECTION RESTORATION ---
            if selected_image:
                self._queue_in_memory_selection_restore(selected_image)
            else:
                 self.list_view.verticalScrollBar().setValue(0)

        except Exception as e:
            import traceback
            print(f"Sort error: {e}")
            traceback.print_exc()
            self._update_sort_combo_display()

    def _queue_in_memory_selection_restore(self, image):
        self._image_to_scroll_to = image
        try:
            self.list_view.layout_ready.disconnect(self._do_scroll_after_sort)
        except (RuntimeError, TypeError):
            pass
        self.list_view.layout_ready.connect(self._do_scroll_after_sort)
        QTimer.singleShot(1000, self, self._do_scroll_after_sort)

    def _on_ordered_view_failed(self, message):
        source = self.proxy_image_list_model.sourceModel()
        sort_names = {'file_name':'Name','mtime':'Modified','ctime':'Created',
                      'review_time':'Review Time',
                      'file_size':'Size','file_type':'Type','love_rate_bomb':'Love / Rate / Bomb',
                      'RANDOM()':'Random'}
        restored = sort_names.get(source._sort_field,'Default')
        if source._sort_field == 'file_name' and self._active_sort_by == 'Default':
            restored = 'Default'
        self.set_sort_state(restored,source._sort_dir,apply_sort=False,emit_signal=False)
        self._image_to_scroll_to = None
        self._sort_restore_target_global = None
        dialog = QMessageBox(QMessageBox.Warning,'Could not update the image list',
            f'The previous list is still available.\n\n{message}',QMessageBox.Ok,self)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        dialog.open()

    def _on_ordered_view_ready(self, result):
        reason = result['request']['reason']
        if reason == 'filter':
            if result['total'] > 0:
                self._select_accepted_filter_result(result['target'])
            return
        if reason in ('metadata', 'refresh'):
            if (result['total'] > 0 and result['request']['restore_selection']
                    and result['request']['selected_path'] is not None):
                # Page rows and SQL ranks both move when a generated clip is
                # inserted. Retire old rank-based restoration before the model
                # restores the selected path, even while masonry is busy.
                self._rebind_refresh_selection_anchor(result['target'])
            return
        if reason not in ('sort', 'delete', 'keyboard_endpoint', 'filter_clear', 'media_navigation'):
            return
        if (result['total'] <= 0 or (reason == 'sort' and (
                not result['request']['restore_selection']
                or result['request']['selected_path'] is None))):
            self._image_to_scroll_to = None
            self._sort_restore_target_global = None
            self.list_view.verticalScrollBar().setValue(0)
            return
        if reason in ('filter_clear', 'media_navigation'):
            self._rebind_refresh_selection_anchor(result['target'])
            self.list_view._user_click_selection_frozen_until = 0.0
        else:
            if reason == 'sort' and result['request']['sort_field'] == 'review_time':
                # Allow the restored path to rebind the viewer after the model reset.
                self.list_view._user_click_selection_frozen_until = 0.0
            self._arm_sort_restore_anchor(self.proxy_image_list_model.sourceModel(), result['target'])
        self._sort_restore_reason = {
            'delete': 'delete_restore',
            'keyboard_endpoint': 'index_input',
            'media_navigation': 'index_input',
        }.get(reason, 'sort_restore')
        self._sort_restore_target_global = result['target']
        try:
            self.list_view.layout_ready.disconnect(self._do_scroll_after_sort)
        except (RuntimeError, TypeError):
            pass
        self.list_view.layout_ready.connect(self._do_scroll_after_sort)
        QTimer.singleShot(0, self, self._do_scroll_after_sort)
        QTimer.singleShot(1000, self, self._do_scroll_after_sort)

    def _select_accepted_filter_result(self, target_global: int):
        """Select the result already loaded by filter preparation."""
        proxy = self.proxy_image_list_model
        source = proxy.sourceModel()
        row = source.get_loaded_row_for_global_index(target_global)
        index = proxy.mapFromSource(source.index(row, 0))
        if not index.isValid():
            return
        self._rebind_refresh_selection_anchor(target_global)
        self.list_view._user_click_selection_frozen_until = 0.0
        self.list_view.set_current_index_preserving_virtual_selection(index)

    def _rebind_refresh_selection_anchor(self, target_global: int):
        """Keep delayed layout work attached to the refreshed selected path."""
        view = self.list_view
        view._clear_explicit_jump_tracking()
        view._clear_pending_targeted_relocation()
        view._selected_global_lock_until = 0.0
        view._selected_global_lock_value = None
        view._strict_jump_until = 0.0
        view._strict_jump_target_global = None
        self._image_to_scroll_to = None
        self._sort_restore_target_global = None
        self._arm_sort_restore_anchor(self.proxy_image_list_model.sourceModel(), target_global)

    @Slot()
    def _arm_sort_restore_anchor(self, source_model, target_global: int):
        """Keep the selected global item as the masonry restore target after sort."""
        if not (
            source_model
            and hasattr(source_model, '_paginated_mode')
            and source_model._paginated_mode
        ):
            return
        try:
            target_global = int(target_global)
        except Exception:
            return
        if target_global < 0:
            return

        try:
            page_size = int(getattr(source_model, 'PAGE_SIZE', 1000) or 1000)
        except Exception:
            page_size = 1000

        import time as _t

        self.list_view._selected_global_index = int(target_global)
        self.list_view._restore_target_global_index = int(target_global)
        self.list_view._restore_target_page = max(
            0,
            int(target_global) // max(1, page_size),
        )
        self.list_view._restore_anchor_until = max(
            float(getattr(self.list_view, '_restore_anchor_until', 0.0) or 0.0),
            _t.time() + 4.0,
        )

    def _start_sort_restore_to_global(
        self, source_model, target_global: int, *, reason: str = 'sort_restore',
    ) -> bool:
        """Route sort restore through the shared relocation pipeline."""
        if not (
            source_model
            and hasattr(source_model, '_paginated_mode')
            and source_model._paginated_mode
        ):
            return False
        try:
            target_global = int(target_global)
        except Exception:
            return False
        if target_global < 0:
            return False

        self._arm_sort_restore_anchor(source_model, int(target_global))
        if hasattr(self.list_view, 'start_targeted_relocation'):
            try:
                return bool(
                    self.list_view.start_targeted_relocation(
                        int(target_global),
                        reason=reason,
                        source_model=source_model,
                    )
                )
            except Exception:
                return False
        return False

    @Slot()
    def _do_scroll_after_sort(self):
        """Scroll to the previously selected image after a sort operation completes."""
        target_global_override = getattr(self, '_reaction_sort_selection_global_override', None)
        has_global_override = isinstance(target_global_override, int) and target_global_override >= 0
        sort_restore_target = getattr(self, '_sort_restore_target_global', None)
        restore_reason = getattr(self, '_sort_restore_reason', 'sort_restore')
        self._sort_restore_reason = 'sort_restore'
        has_sort_restore_target = isinstance(sort_restore_target, int) and sort_restore_target >= 0
        if not hasattr(self, '_image_to_scroll_to') or not self._image_to_scroll_to:
            if not has_global_override and not has_sort_restore_target:
                return
        if has_global_override:
            try:
                delattr(self, '_reaction_sort_selection_global_override')
            except Exception:
                pass
            selected_image = None
        elif has_sort_restore_target:
            try:
                delattr(self, '_sort_restore_target_global')
            except Exception:
                pass
            selected_image = None
        else:
            selected_image = self._image_to_scroll_to
        if not has_global_override:
            self._image_to_scroll_to = None  # Clear to prevent multiple triggers
        else:
            self._image_to_scroll_to = None
        
        try:
            # Disconnect to prevent re-triggering from future layouts
            try:
                self.list_view.layout_ready.disconnect(self._do_scroll_after_sort)
            except Exception:
                pass
                
            source_model = self.proxy_image_list_model.sourceModel()
            new_proxy_index = QModelIndex()
            
            if has_sort_restore_target and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
                if self._start_sort_restore_to_global(
                        source_model, int(sort_restore_target), reason=restore_reason):
                    return
                local_row = (
                    source_model.get_loaded_row_for_global_index(int(sort_restore_target))
                    if hasattr(source_model, 'get_loaded_row_for_global_index')
                    else -1
                )
                if local_row >= 0:
                    new_proxy_index = self.proxy_image_list_model.mapFromSource(
                        source_model.index(local_row, 0)
                    )
            elif has_global_override and hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
                if self._start_sort_restore_to_global(source_model, int(target_global_override)):
                    return
                local_row = (
                    source_model.get_loaded_row_for_global_index(int(target_global_override))
                    if hasattr(source_model, 'get_loaded_row_for_global_index')
                    else -1
                )
                if local_row >= 0:
                    new_proxy_index = self.proxy_image_list_model.mapFromSource(
                        source_model.index(local_row, 0)
                    )
            elif selected_image is not None:
                try:
                    if hasattr(source_model, '_paginated_mode') and source_model._paginated_mode:
                        target_global = (
                            source_model.get_global_rank_for_path(selected_image.path)
                            if hasattr(source_model, 'get_global_rank_for_path')
                            else -1
                        )
                        if isinstance(target_global, int) and target_global >= 0:
                            if self._start_sort_restore_to_global(source_model, int(target_global)):
                                return
                            local_row = (
                                source_model.get_loaded_row_for_global_index(int(target_global))
                                if hasattr(source_model, 'get_loaded_row_for_global_index')
                                else -1
                            )
                            if local_row >= 0:
                                new_proxy_index = self.proxy_image_list_model.mapFromSource(
                                    source_model.index(local_row, 0)
                                )
                    else:
                        new_source_row = source_model.images.index(selected_image)
                        new_proxy_index = self.proxy_image_list_model.mapFromSource(source_model.index(new_source_row, 0))
                except (ValueError, AttributeError):
                    pass

            if new_proxy_index.isValid():
                from PySide6.QtWidgets import QAbstractItemView
                self.list_view.setCurrentIndex(new_proxy_index)
                self.list_view.scrollTo(new_proxy_index, QAbstractItemView.ScrollHint.PositionAtCenter)
            else:
                # Not loaded or filtered out
                pass
        except Exception as e:
            print(f"[SORT] Scroll restoration failed: {e}")
            pass

    @Slot()
    def toggle_deletion_marking(self):
        """Toggle the deletion marking for selected images."""
        if not self.list_view.ensure_materialized_selection('Deletion Marking'):
            return
        selected_indices = self.list_view.selectedIndexes()
        print(f"[DEBUG] toggle_deletion_marking called, selected_indices: {len(selected_indices)}")
        if not selected_indices:
            return

        # Get the images and toggle their marking
        for proxy_index in selected_indices:
            source_index = self.proxy_image_list_model.mapToSource(proxy_index)
            image = self.proxy_image_list_model.sourceModel().data(
                source_index, Qt.ItemDataRole.UserRole)
            if image:
                old_value = image.marked_for_deletion
                image.marked_for_deletion = not image.marked_for_deletion
                print(f"[DEBUG] Toggled image {image.path.name}: {old_value} -> {image.marked_for_deletion}")

        # Trigger repaint
        self.list_view.viewport().update()

        # Emit signal to update delete button visibility
        print(f"[DEBUG] Emitting deletion_marking_changed signal")
        self.deletion_marking_changed.emit()

    def get_marked_for_deletion_count(self):
        """Get count of images marked for deletion."""
        source_model = self.proxy_image_list_model.sourceModel()
        count = 0
        for row in range(source_model.rowCount()):
            index = source_model.index(row, 0)
            image = source_model.data(index, Qt.ItemDataRole.UserRole)
            if image and hasattr(image, 'marked_for_deletion') and image.marked_for_deletion:
                count += 1
        return count

    @Slot()
    def unmark_all_images(self):
        """Remove deletion marking from all images."""
        source_model = self.proxy_image_list_model.sourceModel()
        for row in range(source_model.rowCount()):
            index = source_model.index(row, 0)
            image = source_model.data(index, Qt.ItemDataRole.UserRole)
            if image and hasattr(image, 'marked_for_deletion'):
                image.marked_for_deletion = False

        # Trigger repaint
        self.list_view.viewport().update()

        # Emit signal to update delete button visibility
        self.deletion_marking_changed.emit()

    def collect_marked_for_deletion(self):
        """Return marked images with their current proxy rows."""
        marked_images = []
        marked_indices = []
        for row in range(self.proxy_image_list_model.rowCount()):
            proxy_index = self.proxy_image_list_model.index(row, 0)
            image = self.proxy_image_list_model.data(proxy_index, Qt.ItemDataRole.UserRole)
            if image and hasattr(image, 'marked_for_deletion') and image.marked_for_deletion:
                marked_images.append(image)
                marked_indices.append(row)
        return marked_images, marked_indices

    def compute_post_delete_focus_index(self, marked_indices):
        """Choose the proxy row to focus after marked images are removed."""
        if not marked_indices:
            return None
        max_marked_row = marked_indices[-1]
        total_rows = self.proxy_image_list_model.rowCount()
        next_index = max_marked_row + 1 - len(marked_indices)
        if next_index >= total_rows - len(marked_indices):
            next_index = max(0, marked_indices[0] - 1)
        return next_index

    def focus_proxy_row(self, target_row):
        """Restore selection and scroll to one proxy row when possible."""
        if target_row is None:
            return
        row_count = self.proxy_image_list_model.rowCount()
        if row_count <= 0:
            return
        clamped_row = min(int(target_row), max(0, row_count - 1))
        proxy_index = self.proxy_image_list_model.index(clamped_row, 0)
        if not proxy_index.isValid():
            return
        self.list_view.setCurrentIndex(proxy_index)
        try:
            self.list_view.scrollTo(proxy_index)
        except Exception:
            pass

    @Slot()
    def delete_marked_images(self):
        """Delete all images marked for deletion."""
        main_window = self.parent()
        if main_window is not None and hasattr(main_window, 'delete_marked_images_globally'):
            main_window.delete_marked_images_globally([self])

__all__ = ["ImageList"]
