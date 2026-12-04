from pathlib import Path
import threading
import pytest
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'taggui'))
from widgets import image_viewer as module


@pytest.mark.parametrize('switch', ['stay', 'selection', 'folder'])
def test_selection_while_extension_repair_commits(tmp_path, monkeypatch, switch):
    from PySide6.QtCore import Qt, QSortFilterProxyModel
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QListView, QApplication
    from models.image_list_model import ImageListModel
    from utils.image import Image
    from utils.image_index_db import ImageIndexDB
    from qt_test_helpers import APP, dispose_qobject, dispose_widget, pump

    source = ImageListModel(96, ',')
    source._directory_path = tmp_path
    db = ImageIndexDB(tmp_path)
    source._db = db
    for name, color in [('a.jpg', 'red'), ('b.png', 'blue')]:
        path = tmp_path / name
        pixels = QImage(96, 96, QImage.Format_RGB32)
        pixels.fill(QColor(color))
        assert pixels.save(str(path), 'PNG')
        source.images.append(Image(path, (96, 96)))
        db.conn.execute('INSERT INTO images(file_name, mtime, is_video) VALUES (?, 1, 0)', (name,))
    db.conn.commit()
    first, second = source.images
    proxy = QSortFilterProxyModel()
    proxy.setSourceModel(source)
    viewer = module.ImageViewer(proxy)
    listing = QListView()
    listing.setModel(proxy)
    listing.selectionModel().currentChanged.connect(lambda index, prev: viewer.load_image(index))
    entered, release = threading.Event(), threading.Event()
    gui_thread = threading.get_ident()
    update = db.update_indexed_media_path
    threads = []
    def slow_update(*args):
        threads.append(threading.get_ident())
        entered.set()
        assert release.wait(8)
        return update(*args)
    monkeypatch.setattr(ImageIndexDB, 'update_indexed_media_path', staticmethod(slow_update))
    saves, results = [], []
    monkeypatch.setattr(viewer, '_persist_repaired_selection_path', saves.append)
    source.extension_repair_committed.connect(results.append)
    def click(row):
        index = proxy.index(row, 0)
        QTest.mouseClick(listing.viewport(), Qt.LeftButton, pos=listing.visualRect(index).center())
    try:
        listing.setGeometry(20, 50, 240, 240)
        viewer.setGeometry(280, 50, 380, 340)
        listing.show()
        viewer.show()
        APP.processEvents()
        click(0)
        pump(entered.is_set)
        assert len(threads) == 1 and threads[0] != gui_thread
        assert (tmp_path / 'a.png').exists()
        def visible_center_is(color):
            viewport = viewer.view.viewport()
            point = viewport.mapToGlobal(viewport.rect().center())
            screen = QApplication.screenAt(point)
            capture = screen.grabWindow(0, point.x(), point.y(), 3, 3).toImage()
            return not capture.isNull() and capture.pixelColor(1, 1) == QColor(color)
        native = QApplication.platformName() == 'windows'
        if native:
            pump(lambda: visible_center_is('red'))
        assert db.conn.execute("SELECT file_name FROM images WHERE id=1").fetchone()[0] == 'a.jpg'
        if switch != 'stay':
            click(1)
            pump(lambda: viewer.current_media is second and viewer._image_decode_owner is None)
            assert viewer._static_source_qimage.pixelColor(0, 0) == QColor('blue')
            if native:
                pump(lambda: visible_center_is('blue'))
        if switch == 'folder':
            source._directory_path = tmp_path / 'different-folder'
        release.set()
        pump(lambda: len(results) == 1)
        assert db.conn.execute("SELECT file_name FROM images WHERE id=1").fetchone()[0] == 'a.png'
        assert first.path.name == ('a.jpg' if switch == 'folder' else 'a.png')
        assert saves == ([tmp_path / 'a.png'] if switch == 'stay' else [])
        if switch != 'stay':
            assert viewer.current_media is second and listing.currentIndex().row() == 1
    finally:
        release.set()
        viewer.quiesce_image_decode()
        source._refresh_executor.submit(lambda: None).result()
        dispose_widget(listing)
        dispose_widget(viewer)
        source.shutdown_background_workers()
        dispose_qobject(proxy)
        dispose_qobject(source)
        db.close()


def test_jpeg_alias_and_replaced_source(tmp_path):
    from models.image_list_model import prepare_image_extension_repair, apply_image_extension_repair
    jpeg = tmp_path / 'photo.jpeg'
    jpeg.write_bytes(b'\xff\xd8\xff')
    assert prepare_image_extension_repair(jpeg) is None
    assert list(tmp_path.iterdir()) == [jpeg]
    jpeg.write_bytes(b'\x89PNG\r\n\x1a\n')
    plan = prepare_image_extension_repair(jpeg)
    assert plan.suffix == '.png'
    jpeg.write_bytes(b'replaced after discovery')
    assert apply_image_extension_repair(plan, allow_cached_copy=False) == jpeg
    assert jpeg.is_file()


def test_cancel_before_rename_and_index_failure_after_rename(tmp_path):
    from models.image_list_model import prepare_image_extension_repair, commit_image_extension_repair
    from utils.image_index_db import ImageIndexDB
    original = tmp_path / 'original.jpg'
    original.write_bytes(b'\x89PNG\r\n\x1a\n')
    plan = prepare_image_extension_repair(original)
    db = ImageIndexDB(tmp_path)
    try:
        for name in ('original.jpg', 'original.png'):
            db.conn.execute('INSERT INTO images(file_name,mtime,is_video) VALUES (?,1,0)', (name,))
        db.conn.commit()
        cancelled = threading.Event()
        cancelled.set()
        assert commit_image_extension_repair(plan, tmp_path, db.db_path, cancelled) == original
        assert original.is_file()
        cancelled.clear()
        assert commit_image_extension_repair(plan, tmp_path, db.db_path, cancelled) == original
        assert original.is_file() and not original.with_suffix('.png').exists()
        assert db.conn.execute('SELECT file_name FROM images ORDER BY id').fetchall()[0][0] == original.name
    finally:
        db.close()
