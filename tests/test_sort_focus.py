"""Sort controls should return mouse users to their image-list navigation."""

import sys
import threading
import time

import pytest
from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDockWidget, QToolBar

from shiboken6 import isValid

from qt_test_helpers import APP, dispose_widget, pump
from test_generation_prompt_navigation import prompt_browser
from widgets.image_list_view import ImageListView


@pytest.fixture
def sort_browser(prompt_browser):
    window, directory, mode = prompt_browser
    dock = window.image_list
    # Make the real sort control wide enough to interact with in the isolated
    # desktop; the full application's toolbars otherwise exceed the test screen.
    for toolbar in window.findChildren(QToolBar):
        toolbar.hide()
    for other in window.findChildren(QDockWidget):
        if other is not dock:
            other.hide()
    dock.setMinimumWidth(600)
    window.resize(1200, 800)
    window.resizeDocks([dock], [600], Qt.Orientation.Horizontal)
    QTest.qWait(250)
    window.activateWindow()
    yield window, dock, directory, mode


def choose_sort_with_mouse(dock, label):
    combo = dock.sort_combo_box
    dock.window().activateWindow()
    combo.setFocus(Qt.FocusReason.MouseFocusReason)
    pump(lambda: combo.hasFocus())
    QTest.mouseClick(combo, Qt.MouseButton.LeftButton)
    popup = combo.view()
    pump(lambda: popup.isVisible())
    index = combo.model().index(combo.findText(label), 0)
    popup.scrollTo(index)
    # Native combo popups briefly ignore releases from the opening click.
    QTest.qWait(QApplication.doubleClickInterval() + 100)
    assert popup.isVisible(), (f'Popup closed before selection: '
                               f'focus={QApplication.focusWidget()}, '
                               f'active={QApplication.activeWindow()}')
    visible_rect = popup.visualRect(index).intersected(popup.viewport().rect())
    assert visible_rect.isValid()
    point = visible_rect.center()
    QTest.mouseMove(popup.viewport(), point, delay=20)
    assert popup.indexAt(point) == index
    QTest.mouseClick(popup.viewport(), Qt.MouseButton.LeftButton, pos=point, delay=20)
    try:
        pump(lambda: not popup.isVisible())
    except AssertionError:
        pytest.fail(
            f'Popup stayed open: target={label!r}, point={point}, '
            f'row={popup.indexAt(point).row()}, current={combo.currentText()!r}, '
            f'focus={QApplication.focusWidget()}, active={QApplication.activeWindow()}, '
            f'popup={QApplication.activePopupWidget()}'
        )
    assert combo.currentText() == label


def wait_for_sort(dock):
    source = dock.proxy_image_list_model.sourceModel()
    pump(lambda: source._view_prepare_owner is None
         and not getattr(source, '_initial_page_load_pending', False), seconds=20)
    # Include the sort-restoration fallback and any subsequent layout work.
    QTest.qWait(1300)
    pump(lambda: source._view_prepare_owner is None
         and not dock.list_view._masonry_calculating, seconds=20)


def selected_rank_and_path(dock):
    view, proxy = dock.list_view, dock.proxy_image_list_model
    current = view.currentIndex()
    if not current.isValid():
        return None, None
    image = current.data(Qt.ItemDataRole.UserRole)
    source_index = proxy.mapToSource(current)
    source = proxy.sourceModel()
    if image is None or not source_index.isValid():
        return None, None
    return source.get_global_index_for_row(source_index.row()), image.path


@pytest.mark.parametrize('prompt_browser', ['memory', 'masonry', 'virtual'], indirect=True)
def test_mouse_sort_returns_focus_to_image_list(sort_browser):
    window, dock, _directory, _mode = sort_browser
    choose_sort_with_mouse(dock, 'Size')
    assert dock.sort_combo_box.currentText() == 'Size'
    pump(lambda: QApplication.focusWidget() is dock.list_view)
    wait_for_sort(dock)
    assert dock.list_view.hasFocus()

    source = dock.proxy_image_list_model.sourceModel()
    total = source._total_count if source._paginated_mode else len(source.images)
    for key, rank in ((Qt.Key.Key_End, total - 1), (Qt.Key.Key_Home, 0)):
        QTest.keyClick(QApplication.focusWidget(), key)
        pump(lambda: selected_rank_and_path(dock)[0] == rank, seconds=20)
        path = selected_rank_and_path(dock)[1]
        pump(lambda: window.image_viewer.current_media is not None
             and window.image_viewer.current_media.path == path, seconds=15)
        QTest.qWait(800)
        assert selected_rank_and_path(dock) == (rank, path)
        assert window.image_viewer.current_media.path == path
        assert dock.sort_combo_box.currentText() == 'Size'

    # Selecting the active entry again still reverses its direction.
    direction = dock.current_sort_direction()
    choose_sort_with_mouse(dock, 'Size')
    pump(lambda: dock.list_view.hasFocus())
    assert dock.current_sort_direction() != direction
    wait_for_sort(dock)

    choose_sort_with_mouse(dock, 'Love / Rate / Bomb')
    pump(lambda: dock.list_view.hasFocus())
    assert dock.sort_combo_box.currentText() == 'Love / Rate / Bomb'
    wait_for_sort(dock)
    QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_End)
    pump(lambda: selected_rank_and_path(dock)[0] == total - 1, seconds=20)
    QTest.qWait(800)
    assert selected_rank_and_path(dock)[0] == total - 1
    assert dock.sort_combo_box.currentText() == 'Love / Rate / Bomb'


@pytest.mark.parametrize('prompt_browser', ['memory', 'masonry', 'virtual'], indirect=True)
def test_review_time_reorders_latest_curation_and_keeps_selected_path(sort_browser):
    window, dock, directory, _mode = sort_browser
    view = dock.list_view
    proxy = dock.proxy_image_list_model
    source = proxy.sourceModel()
    choose_sort_with_mouse(dock, 'Review Time')
    assert dock.current_sort_direction() == 'DESC'
    wait_for_sort(dock)

    def visible_paths():
        return [
            getattr(proxy.index(row, 0).data(Qt.ItemDataRole.UserRole), 'path', None)
            for row in range(proxy.rowCount())
        ]

    def select(name):
        path = directory / name
        row = source.get_loaded_row_for_path(path)
        index = proxy.mapFromSource(source.index(row, 0))
        assert index.isValid()
        pump(lambda: view.visualRect(index).isValid())
        point = view.visualRect(index).center()
        assert view.indexAt(point) == index
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=point)
        pump(lambda: selected_rank_and_path(dock)[1] == path
             and getattr(window.image_viewer.current_media, 'path', None) == path)

    def check_order(names, selected=None):
        expected = [directory / name for name in names]
        # Keep processing events while the worker and deferred layout settle,
        # even if the previous page already happened to have the right order.
        settle_by = time.monotonic() + 1.3
        pump(lambda: time.monotonic() >= settle_by
             and not source._metadata_filter_refresh_pending
             and source._view_prepare_owner is None
             and not view._masonry_calculating
             and visible_paths() == expected, seconds=15)
        assert visible_paths() == expected
        if selected:
            assert selected_rank_and_path(dock)[1] == directory / selected
            assert getattr(window.image_viewer.current_media, 'path', None) == directory / selected

    select('a.png')
    window.set_reactions(True, None, True, changed_kind='love')
    check_order(['a.png', 'b.png', 'c.png'], selected='a.png')
    select('b.png')
    window.set_reactions(True, None, True, changed_kind='love')
    check_order(['b.png', 'a.png', 'c.png'], selected='b.png')

    select('a.png')
    window.set_review_rank(1, True)
    check_order(['a.png', 'b.png', 'c.png'], selected='a.png')
    select('b.png')
    window.set_review_rank(2, True)
    check_order(['b.png', 'a.png', 'c.png'], selected='b.png')

    select('a.png')
    window.set_rating(0.8, True)
    check_order(['a.png', 'b.png', 'c.png'], selected='a.png')
    select('b.png')
    window.set_reactions(None, True, True, changed_kind='bomb')
    check_order(['b.png', 'a.png', 'c.png'], selected='b.png')
    undated_row = source.get_loaded_row_for_path(directory / 'c.png')
    source.write_meta_to_disk(source.get_image_at_row(undated_row))

    dock.filter_line_edit.setText('love:true AND (review:1 OR review:2)')
    window.apply_image_list_filter_now()
    check_order(['b.png', 'a.png'])
    select('b.png')
    choose_sort_with_mouse(dock, 'Review Time')
    assert dock.current_sort_direction() == 'ASC'
    check_order(['a.png', 'b.png'], selected='b.png')

    source.undo()
    check_order(['b.png', 'a.png'], selected='b.png')
    source.redo()
    check_order(['a.png', 'b.png'], selected='b.png')

    window.reload_directory()
    check_order(['a.png', 'b.png'])
    assert dock.sort_combo_box.currentText() == 'Review Time'
    assert dock.current_sort_direction() == 'ASC'
    dock.filter_line_edit.clear()
    window.apply_image_list_filter_now()
    check_order(['a.png', 'b.png', 'c.png'])


@pytest.mark.parametrize('prompt_browser', ['memory', 'masonry', 'virtual'], indirect=True)
def test_clearing_typed_filter_reveals_selected_file_and_resumes_navigation(sort_browser):
    window, dock, directory, mode = sort_browser
    gallery = directory / 'typed-filter'
    gallery.mkdir()
    for index in range(72):
        Image.new('RGB', (80, 64), 'green').save(gallery / f'item-{index:03}.png')
    window.load_directory(gallery, select_path=str(gallery / 'item-000.png'))
    source = window.image_list_model
    proxy = dock.proxy_image_list_model
    view = dock.list_view
    editor = dock.filter_line_edit

    def count():
        return source._total_count if source._paginated_mode else proxy.rowCount()

    pump(lambda: count() == 72 and getattr(window.image_viewer.current_media, 'path', None)
         == gallery / 'item-000.png', seconds=20)
    if mode == 'virtual':
        choose_sort_with_mouse(dock, 'Random')
        wait_for_sort(dock)
        rows = source._db.get_page(0, 72, sort_field='RANDOM()', sort_dir=source._sort_dir,
                                   random_seed=source._random_seed)
        order = [gallery / row['file_name'] for row in rows]
    else:
        order = sorted(gallery.glob('*.png'))
    target_rank = 57 if order[59] == gallery / 'item-000.png' else 59
    target_path = order[target_rank]

    def filter_for(text):
        editor.setFocus()
        if text:
            editor.setText(text)
            QTest.keyClick(editor, Qt.Key.Key_Return)
        else:
            QTest.keyClick(editor, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
            QTest.keyClick(editor, Qt.Key.Key_Backspace)
            assert editor.text() == ''

    def visible_selection(path, rank):
        return (
            selected_rank_and_path(dock) == (rank, path)
            and getattr(window.image_viewer.current_media, 'path', None) == path
            and view.viewport().rect().intersects(view.visualRect(view.currentIndex()))
        )

    def check_selection(path, rank):
        pump(lambda: visible_selection(path, rank), seconds=20)
        # Include the layout fallback and any later enrichment or page remapping.
        settle_by = time.monotonic() + 1.3
        pump(lambda: time.monotonic() >= settle_by and source._view_prepare_owner is None
             and not view._masonry_calculating, seconds=20)
        assert visible_selection(path, rank)

    filter_for(f'name:{order[13].name} OR name:{target_path.name}')
    pump(lambda: count() == 2 and source._view_prepare_owner is None
         and not view._masonry_calculating, seconds=20)
    target = proxy.mapFromSource(source.index(source.get_loaded_row_for_path(target_path), 0))
    pump(lambda: target.isValid() and view.visualRect(target).isValid())
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.visualRect(target).center())
    check_selection(target_path, 1 if source._paginated_mode else target_rank)

    filter_for('')
    pump(lambda: count() == 72, seconds=20)
    check_selection(target_path, target_rank)

    prepared_reasons = []
    model_resets = []
    source.ordered_view_ready.connect(lambda result: prepared_reasons.append(result['request']['reason']))
    source.modelReset.connect(lambda: model_resets.append(True))
    window.toolbar_manager.next_media_action.trigger()
    check_selection(order[target_rank + 1], target_rank + 1)
    window.toolbar_manager.previous_media_action.trigger()
    check_selection(target_path, target_rank)
    assert prepared_reasons == []
    assert model_resets == []

    if source._paginated_mode:
        # Keep the selected page resident and evict the next page through the
        # model's normal pruning path before using the same toolbar action.
        page = target_rank // source.PAGE_SIZE
        source._prune_loaded_pages_to_window(min(source._pages), page)
        assert source.get_loaded_row_for_global_index(target_rank + 1) == -1
        window.toolbar_manager.next_media_action.trigger()
        check_selection(order[target_rank + 1], target_rank + 1)
        assert prepared_reasons == ['media_navigation']
        view.setFocus()
        QTest.keyClick(view, Qt.Key.Key_Up, Qt.KeyboardModifier.ControlModifier)
        check_selection(target_path, target_rank)

    filter_for('name:missing-file.png')
    pump(lambda: count() == 0 and source._view_prepare_owner is None, seconds=15)
    filter_for('')
    pump(lambda: count() == 72, seconds=20)
    check_selection(target_path, target_rank)

    # A clear before the typing debounce fires still leaves the file selected.
    editor.setText('name:missing-file.png')
    filter_for('')
    check_selection(target_path, target_rank)


def test_clearing_secondary_filter_keeps_navigation_in_that_browser(sort_browser):
    window, primary, directory, _mode = sort_browser
    gallery = directory / 'secondary-filter'
    gallery.mkdir()
    for name in ('first.png', 'second.png', 'third.png'):
        Image.new('RGB', (80, 64), 'green').save(gallery / name)
    primary_path = selected_rank_and_path(primary)[1]
    window._ensure_secondary_browser()
    secondary = window._secondary_browser
    dock = secondary.dock
    primary.hide()
    dock.setMinimumWidth(600)
    dock.show()
    secondary.load_directory(gallery)
    proxy = secondary.proxy_image_list_model
    editor = dock.filter_line_edit
    view = dock.list_view
    pump(lambda: proxy.rowCount() == 3 and not view._masonry_calculating, seconds=15)

    editor.setFocus()
    editor.setText('name:second.png')
    QTest.keyClick(editor, Qt.Key.Key_Return)
    pump(lambda: proxy.rowCount() == 1 and view.visualRect(proxy.index(0, 0)).isValid())
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton,
                     pos=view.visualRect(proxy.index(0, 0)).center())
    pump(lambda: getattr(window.image_viewer.current_media, 'path', None) == gallery / 'second.png')

    editor.setFocus()
    QTest.keyClick(editor, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    pump(lambda: proxy.rowCount() == 3 and selected_rank_and_path(dock)[1] == gallery / 'second.png')
    window.toolbar_manager.next_media_action.trigger()
    pump(lambda: selected_rank_and_path(dock)[1] == gallery / 'third.png'
         and getattr(window.image_viewer.current_media, 'path', None) == gallery / 'third.png')
    assert selected_rank_and_path(primary)[1] == primary_path


def test_keyboard_sort_keeps_focus_on_the_combo(sort_browser):
    _window, dock, _directory, _mode = sort_browser
    combo = dock.sort_combo_box
    combo.setFocus(Qt.FocusReason.TabFocusReason)
    pump(lambda: combo.hasFocus())
    QTest.keyClick(combo, Qt.Key.Key_Down)
    assert combo.hasFocus()
    assert combo.currentText() == 'Name'
    QTest.keyClick(combo, Qt.Key.Key_F4)
    pump(lambda: combo.view().isVisible())
    QTest.keyClick(combo.view(), Qt.Key.Key_Down)
    QTest.keyClick(combo.view(), Qt.Key.Key_Return)
    pump(lambda: not combo.view().isVisible())
    assert combo.hasFocus()
    assert combo.currentText() == 'Modified'


def test_sort_does_not_take_focus_from_another_control(sort_browser):
    _window, dock, _directory, _mode = sort_browser
    combo = dock.sort_combo_box
    combo.activated.connect(lambda _index: dock.filter_line_edit.setFocus())
    choose_sort_with_mouse(dock, 'Size')
    pump(lambda: dock.filter_line_edit.hasFocus())
    QTest.qWait(100)
    assert dock.filter_line_edit.hasFocus()
    wait_for_sort(dock)


def test_cancelled_sort_popup_does_not_transfer_focus(sort_browser):
    _window, dock, _directory, _mode = sort_browser
    combo = dock.sort_combo_box
    combo.setFocus(Qt.FocusReason.MouseFocusReason)
    pump(lambda: combo.hasFocus())
    QTest.mouseClick(combo, Qt.MouseButton.LeftButton)
    pump(lambda: combo.view().isVisible())
    QTest.keyClick(combo.view(), Qt.Key.Key_Escape)
    pump(lambda: not combo.view().isVisible())
    assert combo.hasFocus()


def test_mouse_sort_focuses_the_secondary_browser(sort_browser):
    window, primary, directory, _mode = sort_browser
    other_dir = directory / 'secondary'
    other_dir.mkdir()
    Image.new('RGB', (20, 20), 'red').save(other_dir / 'x.png')
    Image.new('RGB', (30, 30), 'blue').save(other_dir / 'y.png')
    window._ensure_secondary_browser()
    secondary = window._secondary_browser
    primary.hide()
    secondary.dock.setMinimumWidth(600)
    secondary.dock.show()
    secondary.load_directory(other_dir)
    source, proxy, dock = secondary.image_list_model, secondary.proxy_image_list_model, secondary.dock
    pump(lambda: len(source.images) == 2 and source._view_prepare_owner is None, seconds=15)
    index = proxy.mapFromSource(source.index(source.get_loaded_row_for_path(other_dir / 'x.png'), 0))
    dock.list_view.setCurrentIndex(index)
    secondary.commit_thumbnail_click_selection(index)
    primary_path = selected_rank_and_path(primary)[1]
    QTest.qWait(800)
    dock.raise_()
    window.activateWindow()
    pump(lambda: dock.isVisible() and dock.sort_combo_box.isVisible())
    choose_sort_with_mouse(dock, 'Size')
    try:
        pump(lambda: dock.list_view.hasFocus())
    except AssertionError:
        pytest.fail(f'Secondary focus: {QApplication.focusWidget()}, '
                    f'combo={dock.sort_combo_box.hasFocus()}, '
                    f'visible={dock.list_view.isVisible()}, '
                    f'active={QApplication.activeWindow()}')
    wait_for_sort(dock)
    for key, rank in ((Qt.Key.Key_Home, 0), (Qt.Key.Key_End, 1), (Qt.Key.Key_End, 1)):
        QTest.keyClick(QApplication.focusWidget(), key)
        pump(lambda: selected_rank_and_path(dock)[0] == rank, seconds=15)
        expected_path = other_dir / ('y.png' if rank == 0 else 'x.png')
        assert selected_rank_and_path(dock)[1] == expected_path
        pump(lambda: window.image_viewer.current_media is not None
             and window.image_viewer.current_media.path == expected_path, seconds=15)
        QTest.qWait(100)
    assert selected_rank_and_path(primary)[1] == primary_path


@pytest.mark.parametrize('prompt_browser', ['masonry', 'virtual'], indirect=True)
@pytest.mark.parametrize('keys,rank', [((Qt.Key.Key_End,), 2),
                                       ((Qt.Key.Key_End, Qt.Key.Key_Home), 0)])
def test_home_end_during_sort_uses_the_new_order(sort_browser, monkeypatch, keys, rank):
    window, dock, directory, _mode = sort_browser
    source = dock.proxy_image_list_model.sourceModel()
    original = source._prepare_ordered_view_worker
    started, release = threading.Event(), threading.Event()

    def held_sort(request, cancelled):
        if request['reason'] == 'sort':
            started.set()
            release.wait(8)
        return original(request, cancelled)

    monkeypatch.setattr(source, '_prepare_ordered_view_worker', held_sort)
    try:
        choose_sort_with_mouse(dock, 'Size')
        pump(started.is_set)
        pump(lambda: dock.list_view.hasFocus())
        for key in keys:
            QTest.keyClick(QApplication.focusWidget(), key)
    finally:
        release.set()

    wait_for_sort(dock)
    pump(lambda: selected_rank_and_path(dock)[0] == rank, seconds=20)
    path = selected_rank_and_path(dock)[1]
    rows = source._db.get_page(0, 3, source._sort_field, source._sort_dir,
                               filter_sql=source._filter_sql,
                               bindings=source._filter_bindings,
                               random_seed=source._random_seed)
    assert source._sort_field == 'file_size' and source._sort_dir == 'DESC'
    assert path == directory / rows[rank]['file_name']
    pump(lambda: window.image_viewer.current_media is not None
         and window.image_viewer.current_media.path == path, seconds=15)
    QTest.qWait(800)
    assert selected_rank_and_path(dock) == (rank, path)
    assert window.image_viewer.current_media.path == path
    assert dock.sort_combo_box.currentText() == 'Size'
    next_rank = 2 if rank == 0 else 0
    next_key = Qt.Key.Key_End if next_rank == 2 else Qt.Key.Key_Home
    QTest.keyClick(QApplication.focusWidget(), next_key)
    pump(lambda: selected_rank_and_path(dock)[0] == next_rank, seconds=20)
    next_path = selected_rank_and_path(dock)[1]
    pump(lambda: window.image_viewer.current_media is not None
         and window.image_viewer.current_media.path == next_path, seconds=15)
    QTest.qWait(800)
    assert selected_rank_and_path(dock) == (next_rank, next_path)
    assert window.image_viewer.current_media.path == next_path


@pytest.mark.parametrize('prompt_browser', ['masonry', 'virtual'], indirect=True)
def test_home_end_supersedes_queued_sort_restore(sort_browser, monkeypatch):
    window, dock, directory, _mode = sort_browser
    source = dock.proxy_image_list_model.sourceModel()
    original = source._prepare_ordered_view_worker
    started, release = threading.Event(), threading.Event()

    def held_sort(request, cancelled):
        if request['reason'] == 'sort':
            started.set()
            release.wait(8)
        return original(request, cancelled)

    def navigate_as_sort_is_accepted(result):
        if result['request']['reason'] == 'sort':
            QTest.keyClick(dock.list_view, Qt.Key.Key_End)

    monkeypatch.setattr(source, '_prepare_ordered_view_worker', held_sort)
    source.ordered_view_ready.connect(navigate_as_sort_is_accepted)
    try:
        choose_sort_with_mouse(dock, 'Size')
        pump(started.is_set)
        pump(lambda: dock.list_view.hasFocus())
    finally:
        release.set()

    wait_for_sort(dock)
    rows = source._db.get_page(0, 3, source._sort_field, source._sort_dir,
                               filter_sql=source._filter_sql,
                               bindings=source._filter_bindings,
                               random_seed=source._random_seed)
    expected_path = directory / rows[-1]['file_name']
    pump(lambda: selected_rank_and_path(dock) == (2, expected_path), seconds=20)
    pump(lambda: window.image_viewer.current_media is not None
         and window.image_viewer.current_media.path == expected_path, seconds=15)
    QTest.qWait(800)
    assert selected_rank_and_path(dock) == (2, expected_path)
    assert window.image_viewer.current_media.path == expected_path


@pytest.mark.parametrize('prompt_browser', ['virtual'], indirect=True)
def test_virtual_home_end_loads_cold_endpoints_after_sort(sort_browser):
    window, dock, directory, _mode = sort_browser
    folder = directory / 'many_images'
    folder.mkdir()
    for index in range(40):
        Image.new('RGB', (16 + index * 3, 20), 'red').save(
            folder / f'{index:02}.png', compress_level=0)
    window.load_directory(folder, select_path=str(folder / '39.png'))
    source = dock.proxy_image_list_model.sourceModel()
    pump(lambda: source._total_count == 40 and source._view_prepare_owner is None
         and not source._initial_page_load_pending
         and window.image_viewer.current_media is not None
         and window.image_viewer.current_media.path == folder / '39.png', seconds=20)
    choose_sort_with_mouse(dock, 'Size')
    pump(lambda: dock.list_view.hasFocus())
    wait_for_sort(dock)

    rows = source._db.get_page(0, 40, source._sort_field, source._sort_dir,
                               filter_sql=source._filter_sql,
                               bindings=source._filter_bindings,
                               random_seed=source._random_seed)
    for key, rank in ((Qt.Key.Key_End, 39), (Qt.Key.Key_Home, 0)):
        assert source.get_loaded_row_for_global_index(rank) < 0
        QTest.keyClick(QApplication.focusWidget(), key)
        expected_path = folder / rows[rank]['file_name']
        pump(lambda: selected_rank_and_path(dock) == (rank, expected_path), seconds=20)
        pump(lambda: window.image_viewer.current_media is not None
             and window.image_viewer.current_media.path == expected_path, seconds=15)
        QTest.qWait(1000)
        assert selected_rank_and_path(dock) == (rank, expected_path)
        assert window.image_viewer.current_media.path == expected_path

    QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Down)
    next_path = folder / rows[1]['file_name']
    pump(lambda: selected_rank_and_path(dock) == (1, next_path), seconds=15)
    pump(lambda: window.image_viewer.current_media.path == next_path, seconds=15)


def test_model_callbacks_stop_when_a_list_view_is_destroyed(sort_browser, monkeypatch):
    _window, dock, _directory, _mode = sort_browser
    errors = []
    monkeypatch.setattr(sys, 'excepthook', lambda *error: errors.append(error))
    proxy = dock.proxy_image_list_model
    sibling = dock.list_view
    first = ImageListView(dock, proxy, ', ', 120)
    executor = first._masonry_executor
    try:
        first._painting = True
        proxy.layoutChanged.emit()
        executor.shutdown(wait=True, cancel_futures=True)
        dispose_widget(first)
        proxy.beginResetModel()
        proxy.endResetModel()
        proxy.layoutChanged.emit()
        QTest.qWait(100)
        assert not isValid(first) and isValid(sibling)
        assert sibling.model() is proxy
        assert not errors
    finally:
        if isValid(first):
            dispose_widget(first)
