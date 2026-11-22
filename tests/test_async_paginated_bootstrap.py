import os
import json
from pathlib import Path
import sys
import threading


os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

ROOT = Path(__file__).resolve().parents[1]
TAGGUI_ROOT = ROOT / 'taggui'
sys.path.insert(0, str(TAGGUI_ROOT))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from qt_test_helpers import dispose_qobject
from models import image_list_model as image_list_model_module
from models.image_list_model import ImageListModel
from utils.image import Image
from utils.load_options import LimitedLoadOptions


def test_reloading_restored_sidecar_rehydrates_loop_markers(tmp_path):
    app = QApplication.instance() or QApplication([])
    model = ImageListModel(256, ', ')
    video_path = tmp_path / 'restored.mp4'
    video_path.write_bytes(b'video')
    sidecar_path = tmp_path / 'restored.taggui.json'
    sidecar_path.write_text(
        json.dumps({
            'version': 1,
            'loop_start_frame': 0,
            'loop_end_frame': 168,
            'viewer_loop_markers': {
                'main': {'loop_start_frame': 0, 'loop_end_frame': 168},
            },
        }),
        encoding='utf-8',
    )
    image = Image(
        video_path,
        (720, 720),
        is_video=True,
        loop_start_frame=None,
        loop_end_frame=None,
    )

    try:
        assert model.reload_image_metadata_from_sidecar(image) is True
        assert (image.loop_start_frame, image.loop_end_frame) == (0, 168)
        assert image.viewer_loop_markers['main'] == {
            'loop_start_frame': 0,
            'loop_end_frame': 168,
        }
    finally:
        model.shutdown_background_workers()
        model.deleteLater()
        app.processEvents()


def test_invalid_video_is_rejected_before_in_process_decode(tmp_path, monkeypatch):
    invalid_video = tmp_path / 'incomplete.mp4'
    invalid_video.write_bytes(b'not a complete mp4 container')

    dimensions, metadata, preview = image_list_model_module.extract_video_info(
        invalid_video
    )

    assert dimensions is None
    assert metadata is None
    assert preview is None


def test_selected_video_size_mismatch_refreshes_only_that_row(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    model = ImageListModel(256, ', ')
    video_path = tmp_path / 'restored.mp4'
    video_path.write_bytes(b'restored video bytes')
    saved = []

    class FakeDB:
        def get_cached_info(self, *_args):
            return None

        def get_image_id(self, relative_path):
            return 7 if relative_path == video_path.name else None

        def get_image_by_id(self, _image_id):
            return {'rating': 3.0}

        def save_info(self, *args, **kwargs):
            saved.append((args, kwargs))

        def commit(self):
            saved.append(('commit', {}))

    monkeypatch.setattr(
        image_list_model_module,
        'extract_video_info',
        lambda _path: (
            (720, 720),
            {'fps': 30.0, 'duration': 17.5, 'frame_count': 525},
            None,
        ),
    )

    try:
        assert model._refresh_cached_video_if_stale(
            FakeDB(), tmp_path, video_path
        ) is True
        assert saved[0][0][0] == video_path.name
        assert saved[0][0][5]['frame_count'] == 525
        assert saved[0][1]['file_size'] == video_path.stat().st_size
        assert saved[1] == ('commit', {})
    finally:
        model.shutdown_background_workers()
        model.deleteLater()
        app.processEvents()


def test_initial_paginated_page_is_queued_without_sync_loading(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    model = ImageListModel(256, ', ')
    requested_pages = []
    synchronous_pages = []
    activity_started = []

    monkeypatch.setattr(model, '_request_page_load', requested_pages.append)
    monkeypatch.setattr(model, '_load_page_sync', synchronous_pages.append)
    monkeypatch.setattr(model, '_emit_paginated_layout_refresh', lambda: None)
    model.initial_page_load_started.connect(lambda: activity_started.append(True))

    try:
        model._load_directory_paginated(
            Path(tmp_path),
            image_paths=None,
            file_paths=None,
            db_synced=True,
            preindexed_count=1000,
        )

        assert requested_pages == [0]
        assert synchronous_pages == []
        assert activity_started == [True]
        assert model._initial_page_load_pending is True
    finally:
        if model._db is not None:
            model._db.close()
        model.shutdown_background_workers()
        model.deleteLater()
        app.processEvents()


def test_adjacent_bootstrap_pages_wait_for_page_zero(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    model = ImageListModel(256, ', ')
    requested_pages = []

    monkeypatch.setattr(model, '_request_page_load', requested_pages.append)
    monkeypatch.setattr(model, '_emit_paginated_layout_refresh', lambda: None)

    try:
        model._load_directory_paginated(
            Path(tmp_path),
            image_paths=None,
            file_paths=None,
            db_synced=True,
            preindexed_count=3000,
        )

        assert requested_pages == [0]
        assert model._initial_warm_pages == (1, 2)
    finally:
        if model._db is not None:
            model._db.close()
        model.shutdown_background_workers()
        model.deleteLater()
        app.processEvents()


def test_initial_page_completion_reuses_existing_debounce_timer(monkeypatch):
    app = QApplication.instance() or QApplication([])
    model = ImageListModel(256, ', ')
    enrichment_requests = []
    model._paginated_mode = True
    model._pages = {0: []}
    model._bootstrap_complete = True
    model._initial_page_load_pending = True
    model._initial_warm_pages = ()
    model._post_bootstrap_debounce_timer = QTimer()
    model._post_bootstrap_debounce_timer.setSingleShot(True)
    model._post_bootstrap_debounce_timer.timeout.connect(model._emit_pages_updated)
    monkeypatch.setattr(
        model,
        '_start_paginated_enrichment',
        lambda **kwargs: enrichment_requests.append(kwargs),
    )

    try:
        model._on_page_loaded_signal(0)

        assert model._initial_page_load_pending is False
        assert enrichment_requests == [{'window_pages': {0}, 'scope': 'window'}]
    finally:
        model.shutdown_background_workers()
        model.deleteLater()
        app.processEvents()


def test_stale_page_worker_cannot_mutate_reloaded_model(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    model = ImageListModel(256, ', ')
    load_started = threading.Event()
    release_load = threading.Event()
    emitted_pages = []

    def blocking_load(_page_num, **_kwargs):
        load_started.set()
        assert release_load.wait(timeout=5)
        return [object()], []

    monkeypatch.setattr(model, '_load_images_from_db', blocking_load)
    model.page_loaded.connect(lambda page, generation: emitted_pages.append((page, generation)))
    model._loading_pages.add(0)
    old_generation = model._page_load_generation
    snapshot = {
        'db': object(),
        'directory_path': Path(tmp_path),
        'sort_field': 'mtime',
        'sort_dir': 'DESC',
        'filter_sql': '',
        'filter_bindings': (),
        'random_seed': 0,
    }
    worker = threading.Thread(
        target=model._load_page_async,
        args=(0, old_generation, snapshot),
    )

    try:
        worker.start()
        assert load_started.wait(timeout=5)
        model._advance_page_load_generation()
        model._loading_pages.add(0)  # A new-generation request for the same page.
        release_load.set()
        worker.join(timeout=5)
        app.processEvents()

        assert worker.is_alive() is False
        assert model._pages == {}
        assert model._loading_pages == {0}
        assert emitted_pages == []
    finally:
        release_load.set()
        worker.join(timeout=5)
        model.shutdown_background_workers()
        model.deleteLater()
        app.processEvents()


def test_refresh_page_zero_completes_superseded_initial_activity(monkeypatch):
    app = QApplication.instance() or QApplication([])
    model = ImageListModel(256, ', ')
    activity_finished = []
    model._paginated_mode = True
    model._total_count = 1
    model._pages = {}
    model._initial_page_load_pending = True
    model._initial_warm_pages = (1, 2)
    model.initial_page_load_finished.connect(lambda: activity_finished.append(True))
    monkeypatch.setattr(model, '_emit_paginated_layout_refresh', lambda: None)
    monkeypatch.setattr(model, '_start_paginated_enrichment', lambda **_kwargs: None)

    try:
        reloaded = model._reload_paginated_model_after_db_update(
            new_total=1,
            preloaded_pages={0: [object()]},
        )

        assert reloaded == [0]
        assert model._initial_page_load_pending is False
        assert model._initial_warm_pages == ()
        assert activity_finished == [True]
    finally:
        model.shutdown_background_workers()
        model.deleteLater()
        app.processEvents()


def test_limited_validation_refreshes_current_model_without_folder_reload(
    tmp_path,
    monkeypatch,
):
    app = QApplication.instance() or QApplication([])
    model = ImageListModel(256, ', ')
    directory_path = Path(tmp_path)
    limited_paths = ['new.png', 'existing.png']
    reload_calls, preparations = [], []

    class FakeDB:
        def get_limited_paths(self, _load_options):
            return list(limited_paths)

        def count(self, **_kwargs):
            return len(limited_paths)

    model._paginated_mode = True
    model._directory_path = directory_path
    model._db = FakeDB()
    model._active_load_options = LimitedLoadOptions(limit=1000)
    model._path_validation_generation = 7
    model._pending_path_validation_result = {
        'generation': 7,
        'directory_path': directory_path,
        'changes_detected': True,
        'added_count': 1,
        'removed_count': 0,
        'added_db_paths': ['new.png'],
        'tag_updates_count': 0,
        'ideogram_updates_count': 0,
        'db_synced': True,
    }
    monkeypatch.setattr(
        model,
        '_reload_paginated_model_after_db_update',
        lambda **kwargs: reload_calls.append(kwargs) or [0],
    )
    monkeypatch.setattr(model, 'prepare_ordered_view', lambda **kwargs: preparations.append(kwargs))
    monkeypatch.setattr(
        model,
        'load_directory',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError('limited validation must not reload the folder')
        ),
    )

    try:
        model._apply_pending_path_validation()

        assert model._scope_rel_paths == ()  # Scope changes only with accepted worker rows.
        assert reload_calls == []
        assert preparations == [dict(reason='refresh', refresh_scope=True)]
        assert model._path_validation_satisfied_generation != 7
    finally:
        model._db = None
        model.shutdown_background_workers()
        model.deleteLater()
        app.processEvents()


def test_background_validation_apply_waits_for_native_drag(monkeypatch):
    app = QApplication.instance() or QApplication([])
    model = ImageListModel(256, ', ')

    class TimerSpy:
        calls = []

        @staticmethod
        def singleShot(delay, context, callback):
            TimerSpy.calls.append((delay, context, callback))

    monkeypatch.setattr(image_list_model_module, 'QTimer', TimerSpy)
    model._native_qt_drag_active = True
    model._pending_path_validation_result = {'generation': 1}

    try:
        model._apply_pending_path_validation()
        model._apply_pending_path_validation()

        assert model._pending_path_validation_result == {'generation': 1}
        assert model._path_validation_drag_retry_pending is True
        assert len(TimerSpy.calls) == 1
        assert TimerSpy.calls[0][:2] == (50, model)

        applied = []
        monkeypatch.setattr(
            model,
            '_apply_pending_path_validation',
            lambda: applied.append(True),
        )
        model._native_qt_drag_active = False
        TimerSpy.calls[0][2]()

        assert model._path_validation_drag_retry_pending is False
        assert applied == [True]
    finally:
        model.shutdown_background_workers()
        model.deleteLater()
        app.processEvents()


def test_late_obsolete_validation_does_not_displace_current_result(tmp_path, monkeypatch):
    model = ImageListModel(256, ', ')
    model._path_validation_generation = 7
    current = {'generation': 7, 'directory_path': tmp_path}
    obsolete = {'generation': 6, 'directory_path': tmp_path / 'previous'}
    deliveries = []

    class DeliverySpy:
        @staticmethod
        def invokeMethod(*args):
            deliveries.append(args)

    monkeypatch.setattr(image_list_model_module, 'QMetaObject', DeliverySpy)
    try:
        model._queue_path_validation_result(current)
        model._queue_path_validation_result(obsolete)
        assert model._pending_path_validation_result == current
        assert len(deliveries) == 1
    finally:
        model.shutdown_background_workers()
        dispose_qobject(model)


def test_additions_refresh_does_not_read_paths_until_directory_changes(tmp_path, monkeypatch):
    import sqlite3
    import pytest
    from utils.image_index_db import ImageIndexDB

    db = ImageIndexDB(tmp_path)
    model = ImageListModel(256, ', ')
    read_paths = []
    original_get_all_paths = ImageIndexDB.get_all_paths

    def record_paths(index, **kwargs):
        read_paths.append(index.db_path)
        return original_get_all_paths(index, **kwargs)

    monkeypatch.setattr(ImageIndexDB, 'get_all_paths', record_paths)
    snapshot = dict(generation=1, filter_sql='', filter_bindings=(), loaded_pages_snapshot=(),
                    sort_field='mtime', sort_dir='DESC', random_seed=0,
                    image_suffixes=frozenset({'.png'}), repair_extensionless_images=False,
                    dimension_cache_enabled=True)
    try:
        db.replace_directory_signatures({'': tmp_path.stat().st_mtime})
        same = model._compute_new_media_refresh_result(tmp_path, **snapshot)
        assert same['changed_root_count'] == 0
        assert read_paths == []

        (tmp_path / 'added.png').touch()
        db.replace_directory_signatures({'': 1.0})
        with db.conn:
            db.conn.execute("""
                CREATE TRIGGER reject_addition BEFORE INSERT ON images
                BEGIN SELECT RAISE(ABORT, 'simulated insert failure'); END
            """)
        with pytest.raises(sqlite3.IntegrityError, match='simulated insert failure'):
            model._compute_new_media_refresh_result(tmp_path, **snapshot)
        assert db.get_directory_signatures() == {'': 1.0}
        assert original_get_all_paths(db) == []
        with db.conn:
            db.conn.execute('DROP TRIGGER reject_addition')

        changed = model._compute_new_media_refresh_result(tmp_path, **snapshot)
        assert changed['added_count'] == 1
        assert read_paths == [db.db_path, db.db_path]
        assert original_get_all_paths(db) == ['added.png']

        rerun = model._compute_new_media_refresh_result(tmp_path, **snapshot)
        assert rerun['changed_root_count'] == 0
        assert read_paths == [db.db_path, db.db_path]
    finally:
        db.close()
        model.shutdown_background_workers()
        dispose_qobject(model)
