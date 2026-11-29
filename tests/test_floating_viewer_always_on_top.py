"""The floating viewer menu owns its pin and shows temporary layout-free feedback."""

import pytest
from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtGui import QContextMenuEvent, QCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QWidget

from qt_test_helpers import APP, dispose_widget, pump
from widgets.floating_viewer_window import FloatingViewerWindow


def test_always_on_top_menu_affects_only_the_hosted_window():
    first = FloatingViewerWindow(QWidget(), 'First viewer')
    second = FloatingViewerWindow(QWidget(), 'Second viewer')
    try:
        for window in (first, second):
            window.resize(260, 160)
            window.show()
        APP.processEvents()

        for checked in (False, True):
            geometry = first.geometry(), first.viewer.geometry()
            native_handle = first.winId()
            menu_states = []

            def select_item():
                menu = APP.activePopupWidget()
                if menu is None:
                    return
                action = next((item for item in menu.actions() if item.text() == 'Always on top'), None)
                if action is None:
                    menu.close()
                    return
                menu_states.append(action.isChecked())
                QTimer.singleShot(500, menu, menu.close)
                QTest.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(action).center())

            QTimer.singleShot(0, first, select_item)
            pos = first.viewer.rect().center()
            event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, first.viewer.mapToGlobal(pos))
            APP.sendEvent(first.viewer, event)

            assert menu_states == [checked]
            assert first.is_always_on_top() is not checked
            assert not second.is_always_on_top()
            assert first.winId() == native_handle
            if APP.platformName() == 'windows':
                import win32con
                import win32gui

                style = win32gui.GetWindowLong(native_handle, win32con.GWL_EXSTYLE)
                assert bool(style & win32con.WS_EX_TOPMOST) is not checked
                assert bool(style & win32con.WS_EX_NOACTIVATE) is not checked
            assert first._topmost_feedback.isVisible()
            assert (first.geometry(), first.viewer.geometry()) == geometry
            pump(lambda: not first._topmost_feedback.isVisible())
            assert (first.geometry(), first.viewer.geometry()) == geometry
    finally:
        dispose_widget(first)
        dispose_widget(second)


@pytest.mark.skipif(APP.platformName() != 'windows', reason='Windows background mouse capture')
def test_pinned_resize_finishes_when_release_goes_to_another_window(monkeypatch):
    import win32api

    window = FloatingViewerWindow(QWidget(), 'Pinned viewer')
    button_down = True
    monkeypatch.setattr(win32api, 'GetAsyncKeyState', lambda _key: 0x8000 if button_down else 0)
    try:
        window.resize(260, 160)
        window.show()
        window._set_always_on_top(True)
        pos = QPoint(window.width() - 3, window.height() // 2)
        QTest.mousePress(window.viewer, Qt.MouseButton.LeftButton, pos=pos)
        assert window._resize_active
        outside = window.viewer.mapToGlobal(pos) + QPoint(75, 0)
        monkeypatch.setattr(QCursor, 'pos', lambda: outside)
        pump(lambda: window.width() == 335)

        button_down = False
        pump(lambda: not window._resize_active)
        assert not window._pinned_gesture_timer.isActive()
        assert window.width() == 335
        QTest.mouseRelease(window.viewer, Qt.MouseButton.LeftButton, pos=pos)
    finally:
        dispose_widget(window)
