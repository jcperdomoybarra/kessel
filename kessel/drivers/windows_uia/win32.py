"""Thin ctypes wrapper over user32/gdi32/kernel32/dwmapi; nothing is loaded until first use.

``WindowsUiaDriver`` only calls the public methods of :class:`Win32Api`, so tests replace the whole object.
All coordinates are physical screen pixels (the process is made per-monitor DPI aware on first use).
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

SW_MAXIMIZE, SW_RESTORE = 3, 9
WM_CLOSE = 0x0010
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = 0x20, 0x80, 0x40000
GW_OWNER, GA_ROOT = 4, 2
DWMWA_EXTENDED_FRAME_BOUNDS, DWMWA_CLOAKED = 9, 14
CLOAKED_SHELL = 2  # how a window on another virtual desktop is reported
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x1, 0x2, 0x4
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
_BUTTON_FLAGS = {"left": (0x02, 0x04), "right": (0x08, 0x10), "middle": (0x20, 0x40)}  # (down, up)
WHEEL_DELTA = 120
_EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B, 0x5D}


class Win32Error(OSError):
    """A Win32 call failed, or Win32 is not there at all."""


@dataclass
class WindowInfo:
    hwnd: int
    pid: int = 0
    title: str = ""
    class_name: str = ""
    exe: str = ""
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)  # x, y, w, h
    visible: bool = True
    minimized: bool = False
    maximized: bool = False
    owner: int = 0
    enabled: bool = True
    toolwindow: bool = False  # tool window that is not forced onto the taskbar
    transparent: bool = False  # click-through overlay
    cloaked: int = 0


@dataclass
class Monitor:
    name: str
    x: int
    y: int
    w: int
    h: int
    primary: bool = False


class _MouseInput(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _KeybdInput(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _InputUnion(ctypes.Union):
    _fields_ = [("mi", _MouseInput), ("ki", _KeybdInput)]


class _Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _InputUnion)]


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


class _MonitorInfoEx(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


class Win32Api:
    def __init__(self) -> None:
        self._libs: tuple[Any, Any, Any, Any] | None = None
        self.error = ""

    # -- loading -----------------------------------------------------------
    @property
    def available(self) -> bool:
        try:
            self._load()
        except Win32Error:
            return False
        return True

    def _load(self) -> tuple[Any, Any, Any, Any]:
        if self._libs is not None:
            return self._libs
        if sys.platform != "win32":
            self.error = f"Windows only (this is {sys.platform})"
            raise Win32Error(self.error)
        try:
            u, g, k, d = (ctypes.WinDLL(n, use_last_error=True) for n in ("user32", "gdi32", "kernel32", "dwmapi"))
            _declare(u, g, k, d)
        except (OSError, AttributeError) as e:
            self.error = f"Win32 API unavailable: {e}"
            raise Win32Error(self.error) from e
        try:  # per-monitor v2: window, UIA, capture and input coordinates all become physical pixels
            u.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except AttributeError:  # before Windows 10 1703
            u.SetProcessDPIAware()
        self._libs = (u, g, k, d)
        return self._libs

    def input_desktop_available(self) -> bool:
        """False on a locked screen, the secure desktop or a session with no desktop."""
        u = self._load()[0]
        desk = u.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not desk:
            return False
        u.CloseDesktop(desk)
        return True

    # -- windows -----------------------------------------------------------
    def enum_windows(self) -> list[int]:
        """Top-level window handles, topmost first."""
        u = self._load()[0]
        found: list[int] = []
        proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def collect(hwnd, _lparam):
            found.append(int(hwnd or 0))
            return True

        if not u.EnumWindows(proc_type(collect), 0):
            raise Win32Error(f"EnumWindows failed ({ctypes.get_last_error()})")
        return found

    def window_info(self, hwnd: int) -> WindowInfo | None:
        u, _, _, d = self._load()
        if not u.IsWindow(hwnd):
            return None
        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        title = ctypes.create_unicode_buffer(u.GetWindowTextLengthW(hwnd) + 1)
        u.GetWindowTextW(hwnd, title, len(title))
        cls = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(hwnd, cls, len(cls))
        r = wintypes.RECT()
        # the DWM frame excludes the invisible resize borders that GetWindowRect includes
        if d.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)) != 0:
            u.GetWindowRect(hwnd, ctypes.byref(r))
        cloaked = wintypes.DWORD()
        d.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
        return WindowInfo(
            hwnd=hwnd, pid=pid.value, title=title.value, class_name=cls.value, exe=self._exe(pid.value),
            rect=(r.left, r.top, r.right - r.left, r.bottom - r.top),
            visible=bool(u.IsWindowVisible(hwnd)), minimized=bool(u.IsIconic(hwnd)),
            maximized=bool(u.IsZoomed(hwnd)), owner=int(u.GetWindow(hwnd, GW_OWNER) or 0),
            enabled=bool(u.IsWindowEnabled(hwnd)),
            toolwindow=bool(ex & WS_EX_TOOLWINDOW) and not ex & WS_EX_APPWINDOW,
            transparent=bool(ex & WS_EX_TRANSPARENT), cloaked=cloaked.value,
        )

    def _exe(self, pid: int) -> str:
        k = self._load()[2]
        handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            buf, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
            return buf.value if k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) else ""
        finally:
            k.CloseHandle(handle)

    def window_exists(self, hwnd: int) -> bool:
        return bool(self._load()[0].IsWindow(hwnd))

    def foreground_window(self) -> int:
        return int(self._load()[0].GetForegroundWindow() or 0)

    def wait_input_idle(self, pid: int, timeout_s: float = 0.0) -> bool:
        """True once the process is waiting for input again (its pending click/key has been handled).

        ``timeout_s`` bounds the wait; 0 only tests whether it is idle right now. A process we cannot open or
        that has no message queue is reported as idle so callers do not pay a blind timeout.
        """
        if pid <= 0:
            return True
        try:
            u, _, k, _ = self._load()
        except Win32Error:
            return True
        handle = k.OpenProcess(0x00100000 | 0x0400, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_INFORMATION
        if not handle:
            return True
        try:
            result = u.WaitForInputIdle(handle, max(0, int(timeout_s * 1000)))
            return result != 0x00000102  # only WAIT_TIMEOUT means still busy; WAIT_OBJECT_0/WAIT_FAILED -> idle
        finally:
            k.CloseHandle(handle)

    def set_foreground(self, hwnd: int) -> None:
        """Best effort: Windows may refuse, so callers check :meth:`foreground_window`."""
        u, _, k, _ = self._load()
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, SW_RESTORE)
        u.SetForegroundWindow(hwnd)
        current = self.foreground_window()
        if current == hwnd:
            return
        # sharing the input queue of the foreground thread lifts the foreground lock
        me, other = k.GetCurrentThreadId(), u.GetWindowThreadProcessId(current, None) if current else 0
        attached = bool(other) and other != me and bool(u.AttachThreadInput(me, other, True))
        try:
            u.BringWindowToTop(hwnd)
            u.SetForegroundWindow(hwnd)
        finally:
            if attached:
                u.AttachThreadInput(me, other, False)

    def maximize(self, hwnd: int) -> None:
        self._load()[0].ShowWindowAsync(hwnd, SW_MAXIMIZE)

    def restore(self, hwnd: int) -> None:
        self._load()[0].ShowWindowAsync(hwnd, SW_RESTORE)

    def post_close(self, hwnd: int) -> bool:
        return bool(self._load()[0].PostMessageW(hwnd, WM_CLOSE, 0, 0))

    def root_window_at(self, x: int, y: int) -> int:
        u = self._load()[0]
        hwnd = u.WindowFromPoint(wintypes.POINT(x, y))
        return int(u.GetAncestor(hwnd, GA_ROOT) or 0) if hwnd else 0

    # -- screen ------------------------------------------------------------
    def monitors(self) -> list[Monitor]:
        u = self._load()[0]
        found: list[Monitor] = []
        proc_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
        )

        def collect(handle, _hdc, _rect, _lparam):
            info = _MonitorInfoEx()
            info.cbSize = ctypes.sizeof(info)
            if u.GetMonitorInfoW(handle, ctypes.byref(info)):
                r = info.rcMonitor
                found.append(Monitor(info.szDevice.lstrip("\\.\\"), r.left, r.top,
                                     r.right - r.left, r.bottom - r.top, bool(info.dwFlags & 1)))
            return True

        u.EnumDisplayMonitors(None, None, proc_type(collect), 0)
        return found

    def virtual_screen(self) -> tuple[int, int, int, int]:
        u = self._load()[0]
        return tuple(u.GetSystemMetrics(i) for i in (76, 77, 78, 79))  # SM_[XY|CX|CY]VIRTUALSCREEN

    def capture_rgb(self, x: int, y: int, width: int, height: int) -> bytes:
        u, g, _, _ = self._load()
        screen = u.GetDC(None)
        if not screen:
            raise Win32Error("GetDC failed")
        mem = bitmap = old = None
        try:
            mem = g.CreateCompatibleDC(screen)
            bitmap = g.CreateCompatibleBitmap(screen, width, height)
            if not mem or not bitmap:
                raise Win32Error("could not allocate the capture bitmap")
            old = g.SelectObject(mem, bitmap)
            if not g.BitBlt(mem, 0, 0, width, height, screen, x, y, 0x00CC0020 | 0x40000000):  # SRCCOPY|CAPTUREBLT
                raise Win32Error(f"BitBlt failed ({ctypes.get_last_error()})")
            header = _BitmapInfoHeader(ctypes.sizeof(_BitmapInfoHeader), width, -height, 1, 32)
            raw = ctypes.create_string_buffer(width * height * 4)
            g.SelectObject(mem, old)  # GetDIBits wants the bitmap out of any DC
            old = None
            if g.GetDIBits(mem, bitmap, 0, height, raw, ctypes.byref(header), 0) != height:
                raise Win32Error("GetDIBits failed")
            data = raw.raw
            rgb = bytearray(width * height * 3)
            rgb[0::3], rgb[1::3], rgb[2::3] = data[2::4], data[1::4], data[0::4]
            return bytes(rgb)
        finally:
            if old:
                g.SelectObject(mem, old)
            if bitmap:
                g.DeleteObject(bitmap)
            if mem:
                g.DeleteDC(mem)
            u.ReleaseDC(None, screen)

    # -- input -------------------------------------------------------------
    def _send(self, *inputs: _Input) -> None:
        u = self._load()[0]
        array = (_Input * len(inputs))(*inputs)
        if u.SendInput(len(inputs), array, ctypes.sizeof(_Input)) != len(inputs):
            raise Win32Error(f"SendInput was blocked ({ctypes.get_last_error()})")

    def set_cursor_pos(self, x: int, y: int) -> None:
        if not self._load()[0].SetCursorPos(x, y):
            raise Win32Error(f"SetCursorPos failed ({ctypes.get_last_error()})")

    def mouse_button(self, button: str, down: bool) -> None:
        """``button`` is logical: ``left`` is the primary button even on a left-handed setup."""
        if button != "middle" and self._load()[0].GetSystemMetrics(23):  # SM_SWAPBUTTON
            button = "right" if button == "left" else "left"
        flag = _BUTTON_FLAGS[button][0 if down else 1]
        self._send(_Input(INPUT_MOUSE, _InputUnion(mi=_MouseInput(0, 0, 0, flag, 0, 0))))

    def wheel(self, delta: int, *, horizontal: bool = False) -> None:
        flag = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
        self._send(_Input(INPUT_MOUSE, _InputUnion(mi=_MouseInput(0, 0, delta & 0xFFFFFFFF, flag, 0, 0))))

    def key(self, vk: int, down: bool) -> None:
        u = self._load()[0]
        flags = (0 if down else KEYEVENTF_KEYUP) | (KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0)
        self._send(_Input(INPUT_KEYBOARD, _InputUnion(ki=_KeybdInput(vk, u.MapVirtualKeyW(vk, 0), flags, 0, 0))))

    def unicode_char(self, char: str) -> None:
        units = char.encode("utf-16-le")
        events = []
        for i in range(0, len(units), 2):
            unit = int.from_bytes(units[i:i + 2], "little")
            for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                events.append(_Input(INPUT_KEYBOARD, _InputUnion(ki=_KeybdInput(0, unit, flags, 0, 0))))
        self._send(*events)

    def vk_for_char(self, char: str) -> tuple[int, int] | None:
        """``(virtual key, shift state)`` in the current layout; state bits: 1 Shift, 2 Ctrl, 4 Alt."""
        got = self._load()[0].VkKeyScanW(char)
        return None if got == -1 else (got & 0xFF, (got >> 8) & 0xFF)


def _declare(u, g, k, d) -> None:
    """Prototypes: without them 64-bit handles are truncated to C ``int``."""
    hwnd, dword, boolean, handle = wintypes.HWND, wintypes.DWORD, wintypes.BOOL, wintypes.HANDLE
    ptr = ctypes.c_void_p
    table = {
        u: {
            "EnumWindows": (boolean, [ptr, wintypes.LPARAM]),
            "IsWindow": (boolean, [hwnd]),
            "IsWindowVisible": (boolean, [hwnd]),
            "IsWindowEnabled": (boolean, [hwnd]),
            "IsIconic": (boolean, [hwnd]),
            "IsZoomed": (boolean, [hwnd]),
            "GetWindowThreadProcessId": (dword, [hwnd, ptr]),
            "GetWindowTextLengthW": (ctypes.c_int, [hwnd]),
            "GetWindowTextW": (ctypes.c_int, [hwnd, wintypes.LPWSTR, ctypes.c_int]),
            "GetClassNameW": (ctypes.c_int, [hwnd, wintypes.LPWSTR, ctypes.c_int]),
            "GetWindowRect": (boolean, [hwnd, ptr]),
            "GetWindowLongW": (wintypes.LONG, [hwnd, ctypes.c_int]),
            "GetWindow": (hwnd, [hwnd, wintypes.UINT]),
            "GetAncestor": (hwnd, [hwnd, wintypes.UINT]),
            "WindowFromPoint": (hwnd, [wintypes.POINT]),
            "GetForegroundWindow": (hwnd, []),
            "WaitForInputIdle": (dword, [handle, dword]),
            "SetForegroundWindow": (boolean, [hwnd]),
            "BringWindowToTop": (boolean, [hwnd]),
            "ShowWindow": (boolean, [hwnd, ctypes.c_int]),
            "ShowWindowAsync": (boolean, [hwnd, ctypes.c_int]),
            "AttachThreadInput": (boolean, [dword, dword, boolean]),
            "PostMessageW": (boolean, [hwnd, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]),
            "OpenInputDesktop": (handle, [dword, boolean, dword]),
            "CloseDesktop": (boolean, [handle]),
            "EnumDisplayMonitors": (boolean, [wintypes.HDC, ptr, ptr, wintypes.LPARAM]),
            "GetMonitorInfoW": (boolean, [wintypes.HMONITOR, ptr]),
            "GetSystemMetrics": (ctypes.c_int, [ctypes.c_int]),
            "GetDC": (wintypes.HDC, [hwnd]),
            "ReleaseDC": (ctypes.c_int, [hwnd, wintypes.HDC]),
            "SetCursorPos": (boolean, [ctypes.c_int, ctypes.c_int]),
            "SendInput": (wintypes.UINT, [wintypes.UINT, ptr, ctypes.c_int]),
            "MapVirtualKeyW": (wintypes.UINT, [wintypes.UINT, wintypes.UINT]),
            "VkKeyScanW": (ctypes.c_short, [wintypes.WCHAR]),
        },
        g: {
            "CreateCompatibleDC": (wintypes.HDC, [wintypes.HDC]),
            "CreateCompatibleBitmap": (handle, [wintypes.HDC, ctypes.c_int, ctypes.c_int]),
            "SelectObject": (handle, [wintypes.HDC, handle]),
            "BitBlt": (boolean, [wintypes.HDC] + [ctypes.c_int] * 4 + [wintypes.HDC, ctypes.c_int, ctypes.c_int, dword]),
            "GetDIBits": (ctypes.c_int, [wintypes.HDC, handle, wintypes.UINT, wintypes.UINT, ptr, ptr, wintypes.UINT]),
            "DeleteObject": (boolean, [handle]),
            "DeleteDC": (boolean, [wintypes.HDC]),
        },
        k: {
            "OpenProcess": (handle, [dword, boolean, dword]),
            "CloseHandle": (boolean, [handle]),
            "QueryFullProcessImageNameW": (boolean, [handle, dword, wintypes.LPWSTR, ptr]),
            "GetCurrentThreadId": (dword, []),
        },
        d: {"DwmGetWindowAttribute": (ctypes.c_long, [hwnd, dword, ptr, dword])},
    }
    for lib, functions in table.items():
        for name, (restype, argtypes) in functions.items():
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = restype, argtypes
