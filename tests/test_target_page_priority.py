from concurrent.futures import CancelledError
import threading

from qt_test_helpers import APP, pump
from models.image_list_model import ImageListModel
from utils.image import Image


def make_model(tmp_path, monkeypatch, loader):
    model = ImageListModel(120, ',')
    model._paginated_mode = True
    model._total_count = 13000
    model._directory_path = tmp_path
    model._db = object()
    model._bootstrap_complete = True
    monkeypatch.setattr(model, '_load_images_from_db', loader)
    monkeypatch.setattr(model, '_start_paginated_enrichment', lambda **kwargs: None)
    return model


def close_model(model):
    executor = model._page_executor
    model._db = None
    model.shutdown_background_workers()
    executor.shutdown(wait=True, cancel_futures=True)
    model.deleteLater()
    APP.processEvents()


def prepare(model, target, **kwargs):
    return model.prepare_target_window(target * 1000, sync_target_page=False,
        adjacent_only=True, target_first=True, restart_enrichment=False, **kwargs)


def test_target_runs_alone_then_both_neighbors_are_available(tmp_path, monkeypatch):
    calls = []
    started, release = threading.Event(), threading.Event()
    def load(page, **kwargs):
        calls.append(page)
        if page == 9:
            started.set()
            assert release.wait(3)
        return [Image(tmp_path / f'{page}.png', (800, 600))], []
    model = make_model(tmp_path, monkeypatch, load)
    try:
        prepare(model, 9)
        assert started.wait(3)
        model._request_page_load(8)  # Direct geometry/boundary request must also wait.
        model._request_page_load(10)
        assert calls == [9]
        release.set()
        pump(lambda: bool(model._pages.get(9)))
        assert model._target_page_first is None
        model.prepare_target_window(9000, sync_target_page=False, adjacent_only=True,
            restart_enrichment=False)
        pump(lambda: {8, 9, 10}.issubset(model._pages))
        assert set(calls) == {8, 9, 10}
    finally:
        release.set()
        close_model(model)


def test_replacement_cancels_running_neighbor_before_target(tmp_path, monkeypatch):
    old_started, canceled = threading.Event(), threading.Event()
    calls = []
    def load(page, **kwargs):
        calls.append(page)
        if page == 8:
            old_started.set()
            assert kwargs['cancel_event'].wait(3)
            canceled.set()
            raise CancelledError()
        return [Image(tmp_path / f'{page}.png', (800, 600))], []
    model = make_model(tmp_path, monkeypatch, load)
    try:
        model._request_page_load(8)
        assert old_started.wait(3)
        prepare(model, 9)
        pump(lambda: bool(model._pages.get(9)))
        assert canceled.wait(3)
        assert 8 not in model._pages
        assert calls == [8, 9]
        # Delivery is queued before the worker's finally releases its token.
        # Seeing the page does not establish completion of worker cleanup.
        pump(lambda: not model._page_load_cancellations)
    finally:
        close_model(model)


def test_failed_target_does_not_leave_neighbor_requests_blocked(tmp_path, monkeypatch):
    calls = []
    def load(page, **kwargs):
        calls.append(page)
        if page == 9:
            raise OSError('Synthetic failed page read')
        return [Image(tmp_path / f'{page}.png', (800, 600))], []
    model = make_model(tmp_path, monkeypatch, load)
    try:
        prepare(model, 9)
        pump(lambda: 9 not in model._loading_pages)
        model._request_page_load(8)
        pump(lambda: bool(model._pages.get(8)))
        assert calls == [9, 8]
        model._advance_page_load_generation()
        assert model._target_page_first is None
    finally:
        close_model(model)


def test_new_jump_owns_gate_when_an_old_delivery_is_already_queued(tmp_path, monkeypatch):
    finished, new_started, release = threading.Event(), threading.Event(), threading.Event()
    def load(page, **kwargs):
        if page == 3:
            new_started.set()
            assert release.wait(3)
        if page == 9:
            finished.set()
        return [Image(tmp_path / f'{page}.png', (800, 600))], []
    model = make_model(tmp_path, monkeypatch, load)
    try:
        prepare(model, 9)
        assert finished.wait(3)
        # Wait on the worker future only in the harness, without delivering Qt
        # events, to exercise an already-queued old result during replacement.
        model._page_load_futures[(model._page_load_generation, 9)].result(timeout=3)
        prepare(model, 3)
        assert new_started.wait(3)
        APP.processEvents()
        assert model._target_page_first == (model._page_load_generation, 3)
        model._request_page_load(2)
        assert 2 not in model._loading_pages
        release.set()
        pump(lambda: bool(model._pages.get(3)))
        assert model._target_page_first is None
    finally:
        release.set()
        close_model(model)


def test_timed_out_masonry_jump_restores_list_and_allows_another_jump(tmp_path, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QIcon, QPixmap
    from PySide6.QtTest import QTest
    from models.proxy_image_list_model import ProxyImageListModel
    from qt_test_helpers import dispose_qobject, dispose_widget
    from utils.settings import settings
    from widgets.image_list_view import ImageListView

    original_value = settings.value
    overrides = {'image_list_view_mode': 'icon', 'image_list_thumbnail_size': 96}
    monkeypatch.setattr(settings, 'value', lambda key, *a, **kw:
                        overrides[key] if key in overrides else original_value(key, *a, **kw))
    pixmap = QPixmap(96, 72)
    pixmap.fill(Qt.green)
    icon = QIcon(pixmap)
    entered = threading.Event()
    release_neighbor = threading.Event()

    def load(page, **kwargs):
        if page == 9:
            entered.set()
            kwargs['cancel_event'].wait(4)
            raise CancelledError()
        if page == 11:
            assert release_neighbor.wait(8)
        return [Image(tmp_path / f'{page}.png', (96, 72), thumbnail=icon)], []

    model = make_model(tmp_path, monkeypatch, load)
    model._pages = {0: load(0)[0]}
    model._page_load_order = [0]
    proxy = ProxyImageListModel(model, None, ',')
    model.proxy_image_list_model = proxy
    view = ImageListView(None, proxy, ',', 96)
    model.image_list_selection_model = view.selectionModel()
    view.resize(500, 320)
    try:
        assert view.use_masonry
        view.show()
        pump(lambda: view._get_masonry_item_rect(0).isValid() and not view._masonry_calculating
             and not view._resize_timer.isActive())
        original = model._pages[0][0]
        QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=view.visualRect(proxy.index(0, 0)).center())
        assert view.currentIndex().data(Qt.UserRole) is original
        assert view._start_one_shot_targeted_jump(9000, reason='page_drag', source_model=model)
        pump(entered.is_set)
        assert view._has_pending_explicit_jump_hold()
        view._strict_jump_until = view._restore_anchor_until = 0
        pump(lambda: view._one_shot_jump_target_global is None and not view._masonry_calculating)
        assert view.currentIndex().data(Qt.UserRole) is original
        assert view._current_page == 0
        assert view._selected_global_index == 0
        assert view.visualRect(view.currentIndex()).intersects(view.viewport().rect())

        assert view._start_one_shot_targeted_jump(12000, reason='page_drag', source_model=model)
        pump(lambda: view._one_shot_jump_target_global is None
             and view._current_global_from_current_index(model) == 12000, seconds=8)
        target = model._pages[12][0]
        assert view.currentIndex().data(Qt.UserRole) is target
        assert 11 not in model._pages
        release_neighbor.set()
        pump(lambda: 11 in model._pages and proxy.has_current_page_mapping()
             and not view._masonry_calculating and view.currentIndex().data(Qt.UserRole) is target)
        assert view._selected_global_index == 12000
        assert view.visualRect(view.currentIndex()).intersects(view.viewport().rect())
    finally:
        release_neighbor.set()
        model.cancel_pending_loads_except(set())
        model._page_executor.shutdown(wait=True, cancel_futures=True)
        model._load_executor.shutdown(wait=True, cancel_futures=True)
        view._masonry_executor.shutdown(wait=True, cancel_futures=True)
        model.shutdown_background_workers()
        dispose_widget(view)
        dispose_qobject(proxy)
        dispose_qobject(model)


def test_strict_scrollbar_releases_on_the_previewed_page(tmp_path, monkeypatch):
    from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QPoint, QPointF, QRect, Qt
    from PySide6.QtGui import QIcon, QPixmap, QWheelEvent
    from models.proxy_image_list_model import ProxyImageListModel
    from qt_test_helpers import assert_capture_contains_color, dispose_qobject, dispose_widget
    from utils.settings import settings
    from widgets.image_list_view import ImageListView

    original_value = settings.value
    overrides = {'image_list_view_mode': 'icon', 'image_list_thumbnail_size': 96}
    monkeypatch.setattr(settings, 'value', lambda key, *a, **kw:
                        overrides[key] if key in overrides else original_value(key, *a, **kw))
    pixmap = QPixmap(96, 96)
    pixmap.fill(Qt.green)
    icon = QIcon(pixmap)

    def load(page, **kwargs):
        return [Image(tmp_path / f'{page}-{offset}.png', (96, 96), thumbnail=icon)
                for offset in range(20)], []

    model = make_model(tmp_path, monkeypatch, load)
    model.PAGE_SIZE = 20
    model._total_count = 20_000
    model._pages = {0: load(0)[0]}
    model._page_load_order = [0]
    proxy = ProxyImageListModel(model, None, ',')
    model.proxy_image_list_model = proxy
    view = ImageListView(None, proxy, ',', 96)
    model.image_list_selection_model = view.selectionModel()
    view.resize(440, 360)
    try:
        view.show()
        pump(lambda: view._get_masonry_item_rect(0).isValid() and not view._masonry_calculating)
        scrollbar = view.verticalScrollBar()
        view._show_page_indicator()
        view._fade_out_page_indicator()
        for page, edge in ((571, None), (4, None), (10, None), (990, None),
                           (1000, None), (1000, 'bottom'), (1, 'top')):
            scrollbar.setSliderDown(True)
            assert view._page_fade_animation.state() == QAbstractAnimation.Stopped
            domain = scrollbar.maximum()
            # Send two moves in one event-loop turn to catch a stale preview.
            previous_page = page - 1 if page > 1 else 2
            scrollbar.setSliderPosition(round(domain * (previous_page - 0.5) / 1000))
            assert view._page_indicator_label.text() == f'Page {previous_page} / 1000'
            position = round(domain * (page - 0.5) / 1000)
            if edge:
                position = 0 if edge == 'top' else domain
            scrollbar.setSliderPosition(position)
            assert view._page_indicator_label.text() == f'Page {page} / 1000'
            scrollbar.setMaximum(domain // 2)  # Qt layout temporarily shrinks the domain.
            assert scrollbar.maximum() == domain
            assert scrollbar.sliderPosition() == position
            APP.processEvents()
            assert scrollbar.isSliderDown()
            label = view._page_indicator_label
            origin = label.mapToGlobal(QPoint())
            label_rect = QRect(view.viewport().mapFromGlobal(origin), label.size())
            assert label.isVisible() and view.viewport().rect().contains(label_rect)
            assert label_rect.top() == 20
            assert label_rect.right() == view.viewport().rect().right() - 20
            if page == 571:
                capture = view.grab(QRect(view.mapFromGlobal(origin), label.size())).toImage()
                assert_capture_contains_color(capture, (255, 255, 255), minimum_fraction=.01)
            scrollbar.setSliderDown(False)
            rank = (page - 1) * model.PAGE_SIZE
            if edge == 'bottom':
                rank = model._total_count - 1
            assert view._one_shot_jump_target_global == rank
            assert view._page_indicator_label.text() == f'Page {page} / 1000'
            pump(lambda: view._one_shot_jump_target_global is None and not view._masonry_calculating)
            pump(lambda: proxy.has_current_page_mapping() and not model._loading_pages)
            # Use the actual mapped path after adjacent pages and geometry
            # settle rather than trusting the cached selected rank alone.
            expected = tmp_path / f'{page - 1}-{rank % model.PAGE_SIZE}.png'
            pump(lambda: view.currentIndex().isValid() and view.currentIndex().data(Qt.UserRole).path == expected)
            assert view._current_page == page - 1
            rect = view.visualRect(view.currentIndex())
            assert rect.intersects(view.viewport().rect())
            if edge == 'bottom':
                assert abs(rect.bottom() + 1 - view.viewport().height()) <= 1
            else:
                assert abs(rect.top()) <= 1
            if page == 571:
                # Layout/dimension callbacks must keep the landing offset.
                model._pages[page - 1][0].dimensions = (96, 144)
                model._recent_dimension_update_pages.add(page - 1)
                model.dimensions_updated.emit()
                pump(lambda: view.visualRect(view.currentIndex()).height() > rect.height()
                     and abs(view.visualRect(view.currentIndex()).top()) <= 1
                     and not view._masonry_calculating)
                snapped = scrollbar.value()
                point = QPointF(100, 100)
                wheel = QWheelEvent(point, point, QPoint(), QPoint(0, -120), Qt.NoButton,
                                    Qt.NoModifier, Qt.ScrollUpdate, False)
                QCoreApplication.sendEvent(view.viewport(), wheel)
                pump(lambda: scrollbar.value() > snapped)
                assert view._active_page_drag_target() is None
    finally:
        model.cancel_pending_loads_except(set())
        model._page_executor.shutdown(wait=True, cancel_futures=True)
        model._load_executor.shutdown(wait=True, cancel_futures=True)
        view._masonry_executor.shutdown(wait=True, cancel_futures=True)
        model.shutdown_background_workers()
        dispose_widget(view)
        dispose_qobject(proxy)
        dispose_qobject(model)
