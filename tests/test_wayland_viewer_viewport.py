"""Regression tests for Wayland-scoped raster viewport and opaque palette background."""

from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QApplication, QGraphicsScene, QWidget

from qt_test_helpers import APP, dispose_qobject, dispose_widget
from utils.settings import settings
from widgets.marking_view import ImageGraphicsView


def _make_stub_viewer():
    return SimpleNamespace(
        is_zoom_to_fit=False,
        is_spawned_viewer=False,
        marking_to_add=None,
        current_media=None,
        zoom_fit=lambda: None,
    )


@pytest.mark.parametrize('platform_name', ['wayland', 'wayland-egl'])
@pytest.mark.parametrize('backend', ['mpv_experimental', 'qt_hybrid'])
def test_wayland_uses_raster_viewport(monkeypatch, platform_name, backend):
    read_setting = settings.value
    monkeypatch.setattr(
        settings,
        'value',
        lambda key, *args, **kwargs: (
            backend if key == 'video_playback_backend' else read_setting(key, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(QApplication, 'platformName', staticmethod(lambda: platform_name))

    scene = QGraphicsScene()
    view = ImageGraphicsView(scene, _make_stub_viewer())
    try:
        assert isinstance(view.viewport(), QWidget)
        assert not isinstance(view.viewport(), QOpenGLWidget)
    finally:
        dispose_widget(view)
        dispose_qobject(scene)
        APP.processEvents()


@pytest.mark.parametrize('platform_name', ['xcb', 'windows'])
def test_non_wayland_keeps_opengl_viewport(monkeypatch, platform_name):
    read_setting = settings.value
    monkeypatch.setattr(
        settings,
        'value',
        lambda key, *args, **kwargs: (
            'mpv_experimental' if key == 'video_playback_backend' else read_setting(key, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(QApplication, 'platformName', staticmethod(lambda: platform_name))

    scene = QGraphicsScene()
    view = ImageGraphicsView(scene, _make_stub_viewer())
    try:
        assert isinstance(view.viewport(), QOpenGLWidget)
    finally:
        dispose_widget(view)
        dispose_qobject(scene)
        APP.processEvents()


def test_opaque_palette_background_brush_and_custom_override(monkeypatch):
    monkeypatch.setattr(QApplication, 'platformName', staticmethod(lambda: 'wayland'))

    scene = QGraphicsScene()
    view = ImageGraphicsView(scene, _make_stub_viewer())
    try:
        initial_brush = view.backgroundBrush()
        assert initial_brush.style() == Qt.BrushStyle.SolidPattern
        assert initial_brush.color().alpha() == 255
        expected_initial = view.palette().color(view.viewport().backgroundRole())
        assert initial_brush.color().rgb() == expected_initial.rgb()

        updated_palette = QPalette(view.palette())
        updated_palette.setColor(view.viewport().backgroundRole(), QColor(34, 45, 56, 128))
        view.setPalette(updated_palette)
        APP.processEvents()
        synced_brush = view.backgroundBrush()
        assert synced_brush.style() == Qt.BrushStyle.SolidPattern
        assert synced_brush.color() == QColor(34, 45, 56, 255)

        view.setBackgroundBrush(Qt.GlobalColor.black)
        another_palette = QPalette(view.palette())
        another_palette.setColor(view.viewport().backgroundRole(), QColor(200, 210, 220, 255))
        view.setPalette(another_palette)
        APP.processEvents()
        assert view.backgroundBrush().color() == QColor(Qt.GlobalColor.black)
    finally:
        dispose_widget(view)
        dispose_qobject(scene)
        APP.processEvents()


@pytest.mark.parametrize('platform_name', ['xcb', 'windows'])
def test_non_wayland_leaves_background_brush_unset(monkeypatch, platform_name):
    monkeypatch.setattr(QApplication, 'platformName', staticmethod(lambda: platform_name))

    scene = QGraphicsScene()
    view = ImageGraphicsView(scene, _make_stub_viewer())
    try:
        assert view.backgroundBrush().style() == Qt.BrushStyle.NoBrush

        updated_palette = QPalette(view.palette())
        updated_palette.setColor(view.viewport().backgroundRole(), QColor(34, 45, 56, 255))
        view.setPalette(updated_palette)
        APP.processEvents()
        assert view.backgroundBrush().style() == Qt.BrushStyle.NoBrush
    finally:
        dispose_widget(view)
        dispose_qobject(scene)
        APP.processEvents()
