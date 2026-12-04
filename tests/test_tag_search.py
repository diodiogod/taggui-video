"""Exercise Ctrl+F through gallery filtering and the painted tag lists."""
import os
from pathlib import Path

import pytest
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QInputDialog, QLineEdit

from qt_test_helpers import APP, dispose_widget, pump
from test_directory_scan_responsiveness import dispose_window
from utils.latest_task import LatestTask
from utils.settings import settings
from widgets.image_list_shared import FilterLineEdit
from widgets.main_window import MainWindow


def test_search_preserves_quoted_text_and_existing_boolean_filter():
    field = FilterLineEdit()
    try:
        base_filter = 'tag:"yellow" OR name:"red AND (green)"'
        term = r'100%_ "C:\tags\*"'
        field.setText(base_filter)
        field.set_tag_search(term)
        assert field.tag_search_parts() == (term, base_filter)
        assert field.parse_filter_text() == [
            ['search', term], 'AND',
            [['tag', 'yellow'], 'OR', ['name', 'red AND (green)']],
        ]
        field.set_tag_search('under_score')
        assert field.tag_search_parts() == ('under_score', base_filter)
        field.set_tag_search('')
        assert field.text() == base_filter
    finally:
        dispose_widget(field)


def _search_from_keyboard(window, term):
    dialogs = []

    def enter_term():
        dialog = APP.activeModalWidget()
        if not isinstance(dialog, QInputDialog):
            return
        dialogs.append(dialog.textValue())
        field = dialog.findChild(QLineEdit)
        field.setText(term)
        QTest.keyClick(field, Qt.Key.Key_Return)

    window.activateWindow()
    APP.processEvents()
    open_dialog = QTimer(window)
    open_dialog.setSingleShot(True)
    open_dialog.timeout.connect(enter_term)
    open_dialog.start(10)
    try:
        QTest.keyClick(APP.focusWidget() or window, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
    finally:
        open_dialog.stop()
    assert len(dialogs) == 1
    return dialogs[0]


def _has_marker(view, tag):
    for row in range(view.model().rowCount()):
        index = view.model().index(row, 0)
        if index.data(Qt.ItemDataRole.EditRole) == tag:
            rect = view.visualRect(index)
            if view.viewport().rect().contains(rect.left() + 1, rect.center().y()):
                capture = view.viewport().grab().toImage()
                scale = capture.devicePixelRatio()
                return any(
                    capture.pixelColor(int(x * scale), int(rect.center().y() * scale))
                    == QColor('#f4b942')
                    for x in range(rect.left(), min(rect.right(), rect.left() + 8))
                )
    return None


def _write_image(folder, name, tags):
    image = QImage(120, 90, QImage.Format.Format_RGB32)
    image.fill(QColor('#538076'))
    assert image.save(str(folder / f'{name}.png'))
    (folder / f'{name}.txt').write_text(tags, encoding='utf-8')


@pytest.mark.parametrize(('mode', 'threshold'), [
    ('icon', 0),
    ('list', 0),
    ('icon', 1000),
], ids=['paginated-masonry', 'paginated-list', 'in-memory'])
def test_ctrl_f_search_filters_and_marks_visible_matching_tags(tmp_path, monkeypatch, mode, threshold):
    assert Path(settings.fileName()).resolve() == Path(os.environ['TAGGUI_SETTINGS_PATH']).resolve()
    monkeypatch.setenv('TAGGUI_FORCE_CLEAN_EXIT_ON_CLOSE', '0')
    monkeypatch.setenv('TAGGUI_PRIMARY_RESTORE_DELAY_MS', '0')
    settings.setValue('secondary_browser_restore_on_startup', False)
    settings.setValue('secondary_browser_visible', False)
    settings.setValue('pagination_threshold', threshold)
    settings.setValue('image_list_view_mode', mode)
    settings.setValue('image_list_thumbnail_size', 64 if mode == 'icon' else 240)
    settings.setValue('main_viewer_visible', True)
    matched_tag = 'Straße%_ sign'
    for name, tags in (
        ('a', f'{matched_tag}, keep'),
        ('b', 'strasseXX sign, retain'),
        ('c', f'{matched_tag}, skip'),
        ('d', 'blue coat, ignore'),
    ):
        _write_image(tmp_path, name, tags)

    window = MainWindow(APP, startup_directory=tmp_path)
    try:
        window.resize(1440, 1000)
        window.show()
        window.activateWindow()
        window.image_tags_editor.show()
        window.all_tags_editor.show()
        proxy = window.proxy_image_list_model
        gallery = window.image_list
        base_filter = 'tag:"keep" OR tag:"retain"'
        pump(lambda: proxy.rowCount() == 4, seconds=15)
        model = window.image_list_model
        assert model._paginated_mode == (threshold == 0)
        assert gallery.list_view.use_masonry == (mode == 'icon')
        assert gallery.list_view.use_virtual_list == (mode == 'list' and threshold == 0)
        if model._paginated_mode:
            # Cold pagination can expose rows before the caption import finishes.
            pump(lambda: 'retain' in model._db.get_tags_for_image(
                model._db.get_image_id('b.png')), seconds=10)
        gallery.filter_line_edit.setText(base_filter)
        window.apply_image_list_filter_now()
        pump(lambda: proxy.rowCount() == 2)
        assert {
            proxy.index(row, 0).data(Qt.ItemDataRole.UserRole).path.name
            for row in range(proxy.rowCount())
        } == {'a.png', 'b.png'}
        view = gallery.list_view
        pump(lambda: view.visualRect(proxy.index(0, 0)).isValid())
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                         pos=view.visualRect(proxy.index(0, 0)).center())

        lists = (
            (window.image_tags_editor, window.image_tags_editor.image_tags_list),
            (window.all_tags_editor, window.all_tags_editor.all_tags_list),
        )
        for dock, view in lists:
            dock.raise_()
            pump(lambda: _has_marker(view, matched_tag) is False)

        assert _search_from_keyboard(window, 'STRASSE%_') == ''
        pump(lambda: proxy.rowCount() == 1)
        assert proxy.index(0, 0).data(Qt.ItemDataRole.UserRole).path.name == 'a.png'
        for dock, view in lists:
            dock.raise_()
            pump(lambda: _has_marker(view, matched_tag) is True)
            assert _has_marker(view, 'keep') is False
        QTest.qWait(300)
        selected = gallery.list_view.currentIndex().data(Qt.ItemDataRole.UserRole)
        assert selected is not None and selected.path == tmp_path / 'a.png'

        assert _search_from_keyboard(window, 'strasseXX') == 'STRASSE%_'
        pump(lambda: gallery.list_view.currentIndex().isValid()
             and gallery.list_view.currentIndex().data(Qt.ItemDataRole.UserRole).path
             == tmp_path / 'b.png')
        assert _search_from_keyboard(window, '') == 'strasseXX'
        assert gallery.filter_line_edit.text() == base_filter
        pump(lambda: proxy.rowCount() == 2)
        for dock, view in lists:
            dock.raise_()
            pump(lambda: _has_marker(view, matched_tag) is False)
    finally:
        dispose_window(window)


def test_ctrl_f_targets_the_focused_browser(tmp_path, monkeypatch):
    assert Path(settings.fileName()).resolve() == Path(os.environ['TAGGUI_SETTINGS_PATH']).resolve()
    monkeypatch.setenv('TAGGUI_FORCE_CLEAN_EXIT_ON_CLOSE', '0')
    monkeypatch.setenv('TAGGUI_PRIMARY_RESTORE_DELAY_MS', '0')
    settings.setValue('secondary_browser_restore_on_startup', False)
    settings.setValue('secondary_browser_visible', False)
    settings.setValue('pagination_threshold', 1000)
    primary = tmp_path / 'primary'
    secondary = tmp_path / 'secondary'
    primary.mkdir()
    secondary.mkdir()
    _write_image(primary, 'a', 'red, keep')
    _write_image(primary, 'b', 'blue, keep')
    _write_image(secondary, 'c', 'red, keep')
    _write_image(secondary, 'd', 'green, keep')
    window = MainWindow(APP, startup_directory=primary)
    other = None
    try:
        window.resize(1440, 1000)
        window.show()
        pump(lambda: window.proxy_image_list_model.rowCount() == 2, seconds=15)
        window._session_settings_set_value('secondary_browser_directory_path', str(secondary))
        window.open_secondary_browser_bottom()
        other = window._secondary_browser
        pump(lambda: other.proxy_image_list_model.rowCount() == 2)
        first_filter = window.image_list.filter_line_edit
        other_filter = other.dock.filter_line_edit

        first_filter.setFocus()
        assert _search_from_keyboard(window, 'blue') == ''
        pump(lambda: window.proxy_image_list_model.rowCount() == 1)
        other_filter.setFocus()
        assert _search_from_keyboard(window, 'green') == ''
        pump(lambda: other.proxy_image_list_model.rowCount() == 1)
        assert first_filter.tag_search_parts() == ('blue', '')
        assert other_filter.tag_search_parts() == ('green', '')
        assert window.proxy_image_list_model.index(0, 0).data(Qt.ItemDataRole.UserRole).path == primary / 'b.png'
        assert other.proxy_image_list_model.index(0, 0).data(Qt.ItemDataRole.UserRole).path == secondary / 'd.png'
    finally:
        if other is not None:
            other.dock.hide()
            for task in other.image_list_model.findChildren(LatestTask):
                task.drain()
            other.image_list_model.shutdown_background_workers()
            executor = other.dock.list_view._masonry_executor
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)
        dispose_window(window)
