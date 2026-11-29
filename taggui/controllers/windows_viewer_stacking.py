"""Keep floating viewers above TagGUI's main windows in the Windows z-order."""

import ctypes
from ctypes import wintypes

import pywintypes
import win32con
import win32gui
from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import QWidget

from utils.settings import DEFAULT_SETTINGS, settings


_WINDOW_ROLE = 'TagGUI.FloatingViewerStacking.Role'
_MAIN = 1
_VIEWER = 2
_SETTING = 'floating_viewers_above_taggui'
_STACK_FLAGS = (
    win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
    | win32con.SWP_NOOWNERZORDER | win32con.SWP_ASYNCWINDOWPOS
)

_get_role = ctypes.windll.user32.GetPropW
_get_role.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
_get_role.restype = wintypes.HANDLE
_set_role = ctypes.windll.user32.SetPropW
_set_role.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.HANDLE)
_set_role.restype = wintypes.BOOL
_get_dwm_attribute = ctypes.windll.dwmapi.DwmGetWindowAttribute
_get_dwm_attribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
_get_dwm_attribute.restype = ctypes.c_long
_DWMWA_CLOAKED = 14


def _is_on_current_desktop(hwnd):
    if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
        return False
    cloaked = wintypes.DWORD()
    _get_dwm_attribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return not cloaked.value


def _is_topmost(hwnd):
    return bool(win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST)


def _z_order():
    hwnd = win32gui.GetTopWindow(0)
    seen = set()
    while hwnd and hwnd not in seen:
        seen.add(hwnd)
        yield hwnd
        hwnd = win32gui.GetWindow(hwnd, win32con.GW_HWNDNEXT)


class WindowsViewerStacking(QObject):
    def __init__(self, main_window):
        super().__init__(main_window)
        self._restack = QTimer(self)
        self._restack.setSingleShot(True)
        self._restack.timeout.connect(self._raise_covered_viewers)
        self.watch(main_window)
        settings.change.connect(self._setting_changed)

    def watch(self, window):
        window.installEventFilter(self)
        self._register_handle(window)

    def _register_handle(self, window):
        hwnd = window.internalWinId()
        if hwnd:
            _set_role(int(hwnd), _WINDOW_ROLE, _MAIN if window is self.parent() else _VIEWER)

    def eventFilter(self, window, event):
        kind = event.type()
        if kind in (QEvent.Type.Show, QEvent.Type.WinIdChange):
            self._register_handle(window)
        if kind in (QEvent.Type.Show, QEvent.Type.WindowActivate, QEvent.Type.ZOrderChange):
            self._restack.start()
        return False

    def _setting_changed(self, key, _value):
        if key == _SETTING:
            self._restack.start()

    def _raise_covered_viewers(self):
        if not settings.value(_SETTING, DEFAULT_SETTINGS[_SETTING], type=bool):
            return
        foreground = win32gui.GetForegroundWindow()
        if not foreground or QWidget.find(foreground) is None or not _get_role(foreground, _WINDOW_ROLE):
            return

        try:
            anchor = win32con.HWND_TOP
            covered = []
            found_main = False
            for hwnd in _z_order():
                role = _get_role(hwnd, _WINDOW_ROLE)
                if not found_main:
                    # Keep windows already above the first main window in place.
                    # Inserting after a topmost HWND would promote a normal viewer.
                    if role == _MAIN and _is_on_current_desktop(hwnd) and not _is_topmost(hwnd):
                        found_main = True
                    elif not _is_topmost(hwnd):
                        anchor = hwnd
                elif role == _VIEWER and _is_on_current_desktop(hwnd) and not _is_topmost(hwnd):
                    covered.append(hwnd)
        except pywintypes.error:
            return  # A window disappeared while taking the z-order snapshot.

        # Insert bottom-first so each instance processes its viewers in stacking
        # order. Async positioning avoids waiting on another instance's UI thread.
        for hwnd in reversed(covered):
            if win32gui.GetForegroundWindow() != foreground:
                break
            try:
                win32gui.SetWindowPos(hwnd, anchor, 0, 0, 0, 0, _STACK_FLAGS)
            except pywintypes.error:
                continue
