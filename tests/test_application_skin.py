from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QDockWidget, QLineEdit, QMainWindow, QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from qt_test_helpers import APP, dispose_widget
from skins.application import ApplicationSkinController, set_skin_stylesheet
from utils.settings import settings
from widgets.image_list_dock import ControlsToggleStrip


def test_live_skin_preserves_latest_original_stylesheet():
    previous_skin = settings.value('application_skin')
    settings.setValue('application_skin', 'original')
    window = QMainWindow()
    window_palette = window.palette()
    window_palette.setColor(QPalette.ColorRole.Window, QColor('#323232'))
    window.setPalette(window_palette)
    dock = QDockWidget('Tags', window)
    dock_palette = dock.palette()
    dock_palette.setColor(QPalette.ColorRole.Window, QColor('#1e1e1e'))
    dock.setPalette(dock_palette)
    panel = QWidget(dock)
    layout = QVBoxLayout(panel)
    field = QLineEdit(panel)
    field.setText('Current edit')
    strip = ControlsToggleStrip()
    strip.set_strip_height(8)
    dock.setTitleBarWidget(strip)
    button = QToolButton(panel)
    button.setFixedSize(16, 16)
    layout.addWidget(field)
    layout.addWidget(button)
    dock.setWidget(panel)
    window.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, dock)
    controller = ApplicationSkinController(window, settings)
    original = 'padding: 8px;'
    set_skin_stylesheet(field, original, 'tag-input')
    window.show()
    APP.processEvents()
    original_height = field.sizeHint().height()
    original_strip_style = strip.styleSheet()
    try:
        controller.select('compact')
        assert settings.value('application_skin') == 'compact'
        assert window.styleSheet() == ''
        assert field.font().pixelSize() == 13
        assert field.sizeHint().height() < original_height
        assert strip.styleSheet() == original_strip_style
        assert strip.title_label.font().pixelSize() == strip.height() == 8
        body_point = panel.mapTo(window, QPoint(2, 2))
        assert window.grab().toImage().pixelColor(body_point).name() == '#323232'

        window_palette.setColor(QPalette.ColorRole.Window, QColor('#393939'))
        window.setPalette(window_palette)
        APP.processEvents()
        assert window.grab().toImage().pixelColor(body_point).name() == '#393939'

        # A validation state can update a widget's original style during Compact.
        invalid = 'padding: 8px; background-color: #442222;'
        set_skin_stylesheet(field, invalid, 'browser-filter')
        assert '#442222' in field.styleSheet()
        assert field.font().pixelSize() == 13

        controller.select('original')
        assert window.styleSheet() == ''
        assert field.styleSheet() == invalid
        assert field.text() == 'Current edit'
        assert field.sizeHint().height() == original_height
        assert button.minimumHeight() == button.maximumHeight() == 16
        assert strip.styleSheet() == original_strip_style
        assert strip.title_label.font().pixelSize() == strip.height() == 8
    finally:
        dispose_widget(window)
        if previous_skin is None:
            settings.remove('application_skin')
        else:
            settings.setValue('application_skin', previous_skin)


def test_folder_tree_zoom_updates_after_returning_to_original():
    previous_skin = settings.value('application_skin')
    window = QMainWindow()
    dock = QDockWidget('Folders', window)
    body = QWidget(dock)
    tree = QTreeWidget(body)
    row = QTreeWidgetItem(tree, ['Example folder'])
    QVBoxLayout(body).addWidget(tree)
    dock.setWidget(body)
    window.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, dock)
    controller = ApplicationSkinController(window, settings)
    try:
        window.show()
        controller.select('compact')
        dock._panel_zoom_scale = 1.2
        controller.refresh_subtree(dock)
        APP.processEvents()

        controller.select('original')
        APP.processEvents()
        original_zoomed_height = tree.visualItemRect(row).height()
        assert original_zoomed_height > 0

        dock._panel_zoom_scale = 1.4
        controller.refresh_subtree(dock)
        APP.processEvents()
        assert tree.visualItemRect(row).height() > original_zoomed_height
    finally:
        dispose_widget(window)
        if previous_skin is None:
            settings.remove('application_skin')
        else:
            settings.setValue('application_skin', previous_skin)
