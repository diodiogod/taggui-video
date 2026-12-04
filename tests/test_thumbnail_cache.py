from pathlib import Path
from concurrent.futures import Future
import os
import sys
import threading
from types import MethodType

import pytest
from PySide6.QtCore import QRect

ROOT = Path(__file__).resolve().parents[1]
TAGGUI_ROOT = ROOT / "taggui"
sys.path.insert(0, str(TAGGUI_ROOT))

from utils.thumbnail_cache import ThumbnailCache
from models.image_list_model import ImageListModel


def test_cache_probe_does_not_create_bucket_or_decode(tmp_path):
    cache = ThumbnailCache.__new__(ThumbnailCache)
    cache.enabled = True
    cache.cache_dir = tmp_path

    image_path = tmp_path / "source.jpg"
    cache_key = cache._get_cache_key(image_path, 123.0, 512)
    cache_path = cache._get_cache_path(cache_key)

    assert not cache.has_thumbnail(image_path, 123.0, 512)
    assert not cache_path.parent.exists()

    cache_path.parent.mkdir()
    cache_path.touch()
    assert cache.has_thumbnail(image_path, 123.0, 512)


def test_cropped_thumbnail_uses_a_distinct_cache_key(tmp_path):
    cache = ThumbnailCache.__new__(ThumbnailCache)
    image_path = tmp_path / "source.jpg"

    full_key = cache._get_cache_key(image_path, 123.0, 512)
    crop_key = cache._get_cache_key(
        image_path,
        123.0,
        512,
        QRect(10, 20, 300, 200),
    )

    assert full_key != crop_key


def test_thumbnail_future_cleanup_handles_fast_and_replaced_tasks(tmp_path):
    tracker = type("Tracker", (), {})()
    tracker._thumbnail_lock = threading.Lock()
    tracker._thumbnail_futures = {}
    tracker._forget_thumbnail_future = MethodType(
        ImageListModel._forget_thumbnail_future, tracker
    )

    already_done = Future()
    already_done.set_result(None)
    ImageListModel._track_thumbnail_future(
        tracker, 3, tmp_path / "fast.webp", already_done
    )
    assert 3 not in tracker._thumbnail_futures

    old_future = Future()
    new_future = Future()
    ImageListModel._track_thumbnail_future(
        tracker, 7, tmp_path / "old.webp", old_future
    )
    ImageListModel._track_thumbnail_future(
        tracker, 7, tmp_path / "new.webp", new_future
    )
    old_future.set_result(None)
    assert tracker._thumbnail_futures[7][0] is new_future
    new_future.set_result(None)
    assert 7 not in tracker._thumbnail_futures


def test_tall_thumbnail_preserves_crop_and_centers_inside_its_offset(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtGui import QImage, QColor
    from models.image_list_model import load_thumbnail_data
    from utils import thumbnail_cache

    # No singleton initialization or access to the user's cache/settings.
    monkeypatch.setattr(thumbnail_cache, "get_thumbnail_cache", lambda: SimpleNamespace(enabled=False))
    image = QImage(100, 800, QImage.Format_RGB32)
    image.fill(QColor("red"))
    for y in range(250, 550):
        for x in range(20, 70):
            image.setPixelColor(x, y, QColor("blue"))
    path = tmp_path / "tall.png"
    assert image.save(str(path))
    crop = QRect(20, 200, 50, 400)

    thumbnail, _, _, _ = load_thumbnail_data(path, crop, 50, False)

    assert crop == QRect(20, 200, 50, 400)
    assert thumbnail.size().toTuple() == (50, 150)
    assert thumbnail.pixelColor(25, 0) == QColor("blue")
    assert thumbnail.pixelColor(25, 149) == QColor("blue")


def test_jxl_thumbnail_applies_crop_without_mutating_it(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PIL import Image as PILImage
    from PySide6.QtGui import QColor
    from models import image_list_model
    from utils import thumbnail_cache

    monkeypatch.setattr(thumbnail_cache, "get_thumbnail_cache", lambda: SimpleNamespace(enabled=False))
    decoded = PILImage.new("RGB", (100, 100), "red")
    decoded.paste("blue", (50, 0, 100, 100))
    monkeypatch.setattr(image_list_model.pilimage, "open", lambda path: decoded)
    crop = QRect(50, 0, 50, 100)

    thumbnail, _, _, _ = image_list_model.load_thumbnail_data(tmp_path / "source.jxl", crop, 50, False)

    assert crop == QRect(50, 0, 50, 100)
    assert thumbnail.size().toTuple() == (50, 100)
    assert thumbnail.pixelColor(0, 50) == QColor("blue")


def test_paginated_thumbnail_job_survives_prepend_and_checks_crop():
    from types import SimpleNamespace
    from PySide6.QtCore import Qt
    from utils.image import Image

    calls = []
    def submit(*args):
        future = Future()
        calls.append((args, future))
        return future

    target = Image(Path("target.png"), (800, 1200))
    placeholder = object()
    model = SimpleNamespace(
        _paginated_mode=True, PAGE_SIZE=1000,
        _pages={14: [target]}, _page_load_lock=threading.Lock(),
        _touch_page=lambda page: None, _pause_thumbnail_loading=False,
        _thumbnail_lock=threading.Lock(), _thumbnail_futures={},
        _load_executor=SimpleNamespace(submit_priority=lambda priority, *args: submit(*args)),
        _load_thumbnail_async=lambda *args: None,
        _get_placeholder_icon=lambda: placeholder,
    )
    def request(row):
        index = SimpleNamespace(row=lambda: row, isValid=lambda: True)
        return ImageListModel.data(model, index, Qt.DecorationRole)

    assert request(0) is placeholder
    assert calls[0][0][-1] == 14000
    model._pages[13] = [Image(Path(f"previous-{i}.png"), (100, 100)) for i in range(1000)]
    assert request(1000) is placeholder
    assert len(calls) == 1

    # Even a completed old crop must be ignored after editing the image.
    calls[0][1].set_result((None, True))
    target.crop = QRect(0, 0, 400, 400)
    assert request(1000) is placeholder
    assert len(calls) == 2


def test_thumbnail_completion_resolves_global_identity_after_prepend():
    from types import SimpleNamespace
    from utils.image import Image

    target = Image(Path("target.png"), None)
    previous = Image(Path("previous.png"), (100, 100))
    model = SimpleNamespace(
        _paginated_mode=True, PAGE_SIZE=1000,
        get_loaded_row_for_global_index=lambda idx: 1000 if idx == 14000 else -1,
        get_image_at_row=lambda row: target if row == 1000 else previous,
        get_global_index_for_row=lambda row: 14000,
        _recent_dimension_update_pages=set(), _db=None, _save_executor=None,
        _schedule_dimensions_updated=lambda: None,
        _pending_thumbnail_updates=set(),
        _thumbnail_batch_timer=SimpleNamespace(isActive=lambda: False, start=lambda: None),
    )
    ImageListModel._notify_thumbnail_ready(model, 14000, 800, 1200, str(target.path))
    assert target.dimensions == (800, 1200)
    assert previous.dimensions == (100, 100)
    assert model._pending_thumbnail_updates == {1000}
    assert model._recent_dimension_update_pages == {14}
    # Evicted or reordered completion cannot modify the new occupant.
    ImageListModel._notify_thumbnail_ready(model, 13000, 1, 2, str(target.path))
    ImageListModel._notify_thumbnail_ready(model, 14000, 1, 2, "other.png")
    assert target.dimensions == (800, 1200)


def test_restart_thumbnail_preload_cancels_outside_callback_lock(monkeypatch):
    from types import SimpleNamespace
    from utils import thumbnail_cache

    # Stop at the cache accessor after cancellation; no Qt timers or disk I/O.
    class StopAfterCancellation(Exception):
        pass
    monkeypatch.setattr(thumbnail_cache, "get_thumbnail_cache",
                        lambda: (_ for _ in ()).throw(StopAfterCancellation()))
    tracker = SimpleNamespace(images=[None] * 5001,
                              _thumbnail_lock=threading.Lock(), _thumbnail_futures={})
    future = Future()
    lock_available = []
    def callback(completed):
        acquired = tracker._thumbnail_lock.acquire(blocking=False)
        lock_available.append(acquired)
        if acquired:
            tracker._thumbnail_lock.release()
    future.add_done_callback(callback)
    tracker._thumbnail_futures[0] = (future, Path("queued.png"))
    try:
        ImageListModel._preload_thumbnails_async(tracker)
    except StopAfterCancellation:
        pass
    assert future.cancelled()
    assert lock_available == [True]
    assert tracker._thumbnail_futures == {}

@pytest.mark.parametrize('indexed_dimensions', [None, (512, 512)])
def test_cached_portrait_repairs_missing_dimensions_through_masonry_view(
    tmp_path, monkeypatch, indexed_dimensions
):
    from PIL import Image as PilImage
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtTest import QTest
    from models import image_list_model
    from models.proxy_image_list_model import ProxyImageListModel
    from qt_test_helpers import APP, pump, dispose_widget, dispose_qobject
    from utils.image import Image
    from utils.settings import settings
    from utils.thumbnail_cache import get_thumbnail_cache
    from widgets.image_list_view import ImageListView

    source = ImageListModel(96, ',')
    proxy = ProxyImageListModel(source, None, ',')
    source.proxy_image_list_model = proxy
    path = tmp_path / 'portrait.jpg'
    pixels = QImage(240, 320, QImage.Format_RGB32)
    pixels.fill(QColor('lime'))
    photo = PilImage.new('RGB', (320, 240), 'lime')
    exif = photo.getexif()
    exif[274] = 6  # 90-degree rotation makes the stored landscape a visible portrait.
    photo.save(path, exif=exif)
    cache = get_thumbnail_cache()
    assert cache.save_thumbnail_qimage(path, path.stat().st_mtime, source.thumbnail_generation_width,
                                       pixels.scaledToWidth(source.thumbnail_generation_width))
    image = Image(path, indexed_dimensions)
    source._paginated_mode = True
    source._bootstrap_complete = True
    source._total_count = 1
    source._directory_path = tmp_path
    source._pages = {0: [image]}
    source._page_load_order = [0]
    entered, release = threading.Event(), threading.Event()
    read_size = image_list_model._read_cached_thumbnail_source_size

    def slow_size(path):
        entered.set()
        assert release.wait(8)
        return read_size(path)

    monkeypatch.setattr(image_list_model, '_read_cached_thumbnail_source_size', slow_size)
    assert Path(settings.fileName()).resolve() == Path(os.environ['TAGGUI_SETTINGS_PATH']).resolve()
    original_value = settings.value
    test_settings = {'image_list_view_mode': 'icon', 'image_list_thumbnail_size': 96}

    def masonry_settings(key, *args, **kwargs):
        if key in test_settings:
            return test_settings[key]
        return original_value(key, *args, **kwargs)

    monkeypatch.setattr(settings, 'value', masonry_settings)
    view = ImageListView(None, proxy, ',', 96)
    assert view.use_masonry and not view.use_virtual_list
    source.image_list_selection_model = view.selectionModel()
    view.setGeometry(90, 120, 420, 360)
    if APP.platformName() == 'windows':
        view.setWindowFlag(Qt.WindowStaysOnTopHint)

    def capture_tile():
        rect = view.visualRect(proxy.index(0, 0))
        origin = view.viewport().mapToGlobal(rect.topLeft())
        screen = APP.screenAt(origin)
        return screen.grabWindow(0, origin.x(), origin.y(), rect.width(), rect.height()).toImage()

    def has_color(color, fractions):
        capture = capture_tile()
        if capture.isNull():
            return False
        expected = color.getRgb()[:3]
        for fraction in fractions:
            pixel = capture.pixelColor(capture.width() // 2, int(capture.height() * fraction))
            if any(abs(a - b) > 30 for a, b in zip(pixel.getRgb()[:3], expected)):
                return False
        return True

    try:
        view.show()
        view.raise_()
        view._calculate_masonry_layout()
        pump(entered.is_set)
        pump(lambda: view.visualRect(proxy.index(0, 0)).isValid())
        before = view.visualRect(proxy.index(0, 0))
        assert before.isValid() and abs(before.height() - before.width()) <= 2
        if APP.platformName() == 'windows':
            pump(lambda: has_color(QColor(40, 40, 40), (.5,)))

        pump(lambda: not view._masonry_calculating and not view._resize_timer.isActive())
        QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=before.center())
        assert view.currentIndex().data(Qt.UserRole) is image
        assert view._selected_global_index == 0
        release.set()
        pump(lambda: image.dimensions == (240, 320))

        def portrait_tile():
            rect = view.visualRect(proxy.index(0, 0))
            return rect.width() > 0 and abs(rect.height() / rect.width() - 4 / 3) < .04

        pump(portrait_tile)
        if APP.platformName() == 'windows':
            pump(lambda: has_color(QColor('lime'), (.1, .5, .9)))
        assert view.currentIndex().data(Qt.UserRole) is image
        assert view._selected_global_index == 0
    finally:
        release.set()
        source._load_executor.shutdown(wait=True, cancel_futures=True)
        view._masonry_executor.shutdown(wait=True, cancel_futures=True)
        source.shutdown_background_workers()
        dispose_widget(view)
        dispose_qobject(proxy)
        dispose_qobject(source)


def test_normal_paint_reuses_preload_while_decode_is_blocked(tmp_path, monkeypatch):
    from PySide6.QtCore import QSize, Qt
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QListView
    from models import image_list_model
    from qt_test_helpers import APP, assert_capture_contains_color, pump, dispose_qobject, dispose_widget
    from utils.image import Image

    path = tmp_path / 'normal.png'
    pixels = QImage(32, 64, QImage.Format_RGB32)
    pixels.fill(QColor('blue'))
    assert pixels.save(str(path))
    model = ImageListModel(96, ',')
    model.images = [Image(path, (32, 64))]
    view = QListView()
    view.setModel(model)
    view.setIconSize(QSize(40, 64))
    view.resize(360, 280)
    entered, release = threading.Event(), threading.Event()
    calls, paints = [], []
    decode = image_list_model.load_thumbnail_data
    def slow_decode(*args, **kwargs):
        calls.append(threading.get_ident())
        entered.set()
        assert release.wait(4)
        return decode(*args, **kwargs)
    monkeypatch.setattr(image_list_model, 'load_thumbnail_data', slow_decode)
    model.dataChanged.connect(lambda *_: paints.append(True))
    try:
        model.queue_thumbnail_load(0)
        assert entered.wait(2)
        index = model.index(0, 0)
        view.show()
        pump(lambda: view.visualRect(index).isValid())
        QTest.mouseClick(view.viewport(), Qt.LeftButton, pos=view.visualRect(index).center())
        assert view.currentIndex().data(Qt.UserRole) is model.images[0]
        for _ in range(2):
            assert model.data(index, Qt.DecorationRole) is model._get_placeholder_icon()
        assert len(calls) == 1 and calls[0] != threading.get_ident()
        release.set()
        pump(lambda: bool(paints))
        icon = model.data(index, Qt.DecorationRole)
        assert icon.pixmap(32, 64).toImage().pixelColor(16, 32) == QColor('blue')
        assert len(calls) == 1
        assert view.currentIndex().data(Qt.UserRole) is model.images[0]
        view.clearSelection()
        APP.processEvents()
        assert_capture_contains_color(
            view.viewport().grab(view.visualRect(index)).toImage(), (0, 0, 255),
            minimum_fraction=.005,
        )
    finally:
        release.set()
        model._load_executor.shutdown(wait=True, cancel_futures=True)
        model._save_executor.shutdown(wait=True, cancel_futures=True)
        model.shutdown_background_workers()
        dispose_widget(view)
        dispose_qobject(model)
