#!/usr/bin/env python3
"""Deterministic live smoke gate for Kessel's Windows UI Automation driver.

Run on Windows (interactive desktop, Session 1)::

    C:\\kessel\\.venv\\Scripts\\python.exe tests\\e2e\\smoke_windows.py

The script starts its own small Win32 test window in a child Python process (never
touches any other application window), drives it through the real
``WindowsUiaDriver`` / ``KesselEngine`` and prints PASS/FAIL with the median latency
of every timed operation. A machine-readable results file is written next to the
script (``smoke_windows_results.json``). Every window/process it opened is closed
in ``finally``, even on failure.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import io
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

TITLE = "Kessel Smoke Test Window"
UNICODE_TEXT = "ñ á €"
REPEATS = 5
SLOW_REPEATS = 3
RESULTS_NAME = "smoke_windows_results.json"


class Fail(Exception):
    """A smoke check failed; the message is the reason."""


# ======================================================================================
# Child test window (Win32, stdlib ctypes only; launched as: python smoke_windows.py --test-app)
# ======================================================================================

def run_test_app(ready_file: str = "") -> int:
    import threading

    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    try:  # physical pixels, same as the driver
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        pass

    LRESULT = ctypes.c_ssize_t
    ULONG_PTR = ctypes.c_size_t
    HGDIOBJ = wintypes.HANDLE
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE),
            ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR),
        ]

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND), ("message", wintypes.UINT), ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM), ("time", wintypes.DWORD), ("pt", wintypes.POINT),
        ]

    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = ctypes.c_ushort
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.UpdateWindow.argtypes = [wintypes.HWND]
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = LRESULT
    user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
    user32.EnableWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetFocus.argtypes = [wintypes.HWND]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
    user32.GetDlgItem.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetDlgItem.restype = wintypes.HWND
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    user32.LoadCursorW.restype = wintypes.HANDLE
    gdi32.GetStockObject.argtypes = [ctypes.c_int]
    gdi32.GetStockObject.restype = HGDIOBJ

    WS_OVERLAPPEDWINDOW = 0x00CF0000
    WS_POPUP, WS_CAPTION, WS_SYSMENU = 0x80000000, 0x00C00000, 0x00080000
    WS_CHILD, WS_VISIBLE, WS_BORDER, WS_VSCROLL = 0x40000000, 0x10000000, 0x00800000, 0x00200000
    WS_EX_DLGMODALFRAME = 0x00000001
    BS_PUSHBUTTON, BS_DEFPUSHBUTTON = 0x00000000, 0x00000001
    ES_AUTOHSCROLL = 0x0080
    LBS_NOTIFY = 0x0001
    WM_COMMAND, WM_CLOSE, WM_DESTROY, WM_SETFONT = 0x0111, 0x0010, 0x0002, 0x0030
    BN_CLICKED = 0
    LB_ADDSTRING = 0x0180
    DEFAULT_GUI_FONT = 17

    ID_COUNT, ID_INC, ID_ASK, ID_EDIT, ID_LIST = 1001, 1002, 1003, 1004, 1005
    ID_DIALOG_TEXT, ID_SAVE, ID_DISCARD, ID_CANCEL = 2000, 2001, 2002, 2003

    state: dict[str, Any] = {"main": None, "dialog": None, "count": 0}
    instance = kernel32.GetModuleHandleW(None)

    def set_font(hwnd: int) -> None:
        user32.SendMessageW(hwnd, WM_SETFONT, gdi32.GetStockObject(DEFAULT_GUI_FONT), 1)

    def close_dialog() -> None:
        dlg = state.get("dialog")
        if dlg:
            state["dialog"] = None
            user32.DestroyWindow(dlg)
        main = state.get("main")
        if main:
            user32.EnableWindow(main, True)
            user32.SetForegroundWindow(main)

    def open_dialog() -> None:
        main = state["main"]
        if state.get("dialog"):
            return
        dlg = user32.CreateWindowExW(
            WS_EX_DLGMODALFRAME, "KesselSmokeSaveDialog", "Save changes", WS_POPUP | WS_CAPTION | WS_SYSMENU | WS_VISIBLE,
            280, 220, 400, 190, main, None, instance, None,
        )
        state["dialog"] = dlg
        controls = [
            ("STATIC", "Save changes to Untitled?", 0, 20, 24, 360, 28, ID_DIALOG_TEXT),
            ("BUTTON", "Save", BS_PUSHBUTTON, 35, 100, 90, 34, ID_SAVE),
            ("BUTTON", "Discard", BS_PUSHBUTTON, 145, 100, 110, 34, ID_DISCARD),
            ("BUTTON", "Cancel", BS_DEFPUSHBUTTON, 275, 100, 90, 34, ID_CANCEL),
        ]
        for cls, text, style, x, y, w, h, cid in controls:
            child = user32.CreateWindowExW(
                0, cls, text, WS_CHILD | WS_VISIBLE | style, x, y, w, h, dlg, cid, instance, None,
            )
            set_font(child)
        user32.EnableWindow(main, False)
        user32.ShowWindow(dlg, 5)
        user32.UpdateWindow(dlg)
        user32.SetForegroundWindow(dlg)
        user32.SetFocus(user32.GetDlgItem(dlg, ID_CANCEL))

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_COMMAND:
            cid, code = wparam & 0xFFFF, (wparam >> 16) & 0xFFFF
            if code == BN_CLICKED:
                if cid == ID_INC:
                    state["count"] += 1
                    user32.SetWindowTextW(
                        user32.GetDlgItem(state["main"], ID_COUNT),
                        f"count: {state['count']}",
                    )
                elif cid == ID_ASK:
                    open_dialog()
                elif cid in (ID_SAVE, ID_DISCARD, ID_CANCEL):
                    close_dialog()
            return 0
        if msg == WM_CLOSE:
            if hwnd == state.get("dialog"):
                close_dialog()
                return 0
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY and hwnd == state.get("main"):
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc_ref = WNDPROC(wndproc)
    wc = WNDCLASSW()
    wc.lpfnWndProc = proc_ref
    wc.hInstance = instance
    wc.lpszClassName = "KesselSmokeTestWindow"
    wc.hbrBackground = wintypes.HANDLE(6)  # COLOR_WINDOW + 1
    wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(32512))
    if not user32.RegisterClassW(ctypes.byref(wc)):
        return 2
    wc.lpszClassName = "KesselSmokeSaveDialog"
    if not user32.RegisterClassW(ctypes.byref(wc)):
        return 2

    main = user32.CreateWindowExW(
        0, "KesselSmokeTestWindow", TITLE, WS_OVERLAPPEDWINDOW | WS_VISIBLE,
        120, 100, 720, 640, None, None, instance, None,
    )
    if not main:
        return 3
    state["main"] = main

    children = [
        ("STATIC", "count: 0", 0, 20, 16, 660, 26, ID_COUNT),
        ("BUTTON", "Increment", BS_PUSHBUTTON, 20, 50, 150, 34, ID_INC),
        ("BUTTON", "Ask save", BS_PUSHBUTTON, 190, 50, 160, 34, ID_ASK),
        ("EDIT", "initial text", ES_AUTOHSCROLL, 20, 100, 660, 32, ID_EDIT),
        ("LISTBOX", None, LBS_NOTIFY, 20, 150, 660, 400, ID_LIST),
    ]
    for cls, text, style, x, y, w, h, cid in children:
        extra = WS_VSCROLL if cls == "LISTBOX" else 0
        border = WS_BORDER if cls in ("EDIT", "LISTBOX") else 0
        child = user32.CreateWindowExW(
            0, cls, text, WS_CHILD | WS_VISIBLE | border | extra | style,
            x, y, w, h, main, cid, instance, None,
        )
        set_font(child)
        if cls == "LISTBOX":
            for i in range(300):
                buf = ctypes.create_unicode_buffer(f"Row {i:03d}")
                user32.SendMessageW(child, LB_ADDSTRING, 0, ctypes.addressof(buf))

    # If the parent disappears (even killed), its stdin pipe closes and the window exits.
    def watch_parent() -> None:
        try:
            sys.stdin.buffer.read()
        except Exception:
            pass
        user32.PostMessageW(main, WM_CLOSE, 0, 0)

    threading.Thread(target=watch_parent, daemon=True).start()

    user32.ShowWindow(main, 5)
    user32.UpdateWindow(main)
    if ready_file:
        with open(ready_file, "w", encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(), "hwnd": int(main)}, fh)
    msg = MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


# ======================================================================================
# Helpers for the parent smoke process
# ======================================================================================

class ParentWin32:
    """A few read-only Win32 queries used to verify effects independently of the driver."""

    def __init__(self) -> None:
        from ctypes import wintypes

        self.wintypes = wintypes
        self.u = ctypes.WinDLL("user32", use_last_error=True)
        self.u.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.u.SendMessageW.restype = ctypes.c_ssize_t
        self.u.EnumChildWindows.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.LPARAM]
        self.u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self.u.GetClassNameW.restype = ctypes.c_int
        self.u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.u.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.c_void_p]
        self.u.GetWindowRect.restype = wintypes.BOOL
        try:
            self.u.GetDpiForWindow.argtypes = [wintypes.HWND]
            self.u.GetDpiForWindow.restype = wintypes.UINT
            self.u.GetDpiForSystem.restype = wintypes.UINT
        except AttributeError:
            pass
        try:
            self.u.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
            self.u.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            self.u.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int
        except AttributeError:
            pass

    def child_by_class(self, parent: int, class_name: str) -> int:
        found: list[int] = []
        proc_type = ctypes.WINFUNCTYPE(self.wintypes.BOOL, self.wintypes.HWND, self.wintypes.LPARAM)

        def collect(hwnd, _lparam):
            cls = ctypes.create_unicode_buffer(256)
            self.u.GetClassNameW(hwnd, cls, 256)
            if cls.value == class_name:
                found.append(int(hwnd))
            return True

        self.u.EnumChildWindows(parent, proc_type(collect), 0)
        if not found:
            raise Fail(f"test window has no child {class_name!r}")
        return found[0]

    def listbox_top(self, listbox: int) -> int:
        return int(self.u.SendMessageW(listbox, 0x018E, 0, 0))

    def rect(self, hwnd: int) -> tuple[int, int, int, int]:
        r = self.wintypes.RECT()
        if not self.u.GetWindowRect(hwnd, ctypes.byref(r)):
            raise Fail(f"GetWindowRect failed for {hwnd}")
        return r.left, r.top, r.right - r.left, r.bottom - r.top

    def dpi(self, hwnd: int) -> tuple[int, int]:
        try:
            return int(self.u.GetDpiForSystem()), int(self.u.GetDpiForWindow(hwnd))
        except Exception:
            return 0, 0

    def awareness(self) -> int | None:
        try:
            ctx = self.u.GetThreadDpiAwarenessContext()
            return int(self.u.GetAwarenessFromDpiAwarenessContext(ctx))
        except Exception:
            return None


def png_image(png: bytes):
    from PIL import Image
    return Image.open(io.BytesIO(png)).convert("RGB")


def pixel_variance(png: bytes) -> tuple[float, int, int]:
    img = png_image(png)
    data = img.tobytes()
    n = len(data)
    if not n:
        return 0.0, 0, 0
    total = sum(data)
    total_sq = sum(v * v for v in data)
    mean = total / n
    return total_sq / n - mean * mean, min(data), max(data)


def png_bytes(snap) -> bytes:
    if not snap.image_b64:
        raise Fail(f"no image returned ({snap.note})")
    return base64.b64decode(snap.image_b64)


def median_ms(samples: list[float]) -> float:
    return round(statistics.median(samples), 2) if samples else 0.0


def poll(fn: Callable[[], Any], timeout: float = 2.0, interval: float = 0.03) -> Any:
    deadline = time.monotonic() + timeout
    last = None
    while True:
        last = fn()
        if last:
            return last
        if time.monotonic() >= deadline:
            return last
        time.sleep(interval)


class Smoke:
    def __init__(self) -> None:
        from kessel.core.engine import KesselEngine
        from kessel.core.safety import RiskGuard
        from kessel.drivers.windows_uia import WindowsUiaDriver

        self.WindowsUiaDriver = WindowsUiaDriver
        self.driver = WindowsUiaDriver()
        self.engine = KesselEngine(self.driver, risk_guard=RiskGuard())
        self.pw = ParentWin32()
        self.proc: subprocess.Popen | None = None
        self.app_pid: int | None = None
        self.ready_dir: str = ""
        self.main_id: str | None = None
        self.main_hwnd: int = 0
        self.results: list[dict[str, Any]] = []

    # -- test app lifecycle ---------------------------------------------------------

    def start_app(self) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        self.ready_dir = tempfile.mkdtemp(prefix="kessel_smoke_")
        ready_file = Path(self.ready_dir) / "ready.json"
        self.proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--test-app", "--ready-file", str(ready_file)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            creationflags=flags,
        )

        def ready() -> Any:
            if self.proc.poll() is not None:
                err = self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else ""
                raise Fail(f"test app exited early ({self.proc.returncode}): {err[-500:]}")
            if not ready_file.exists():
                return None
            try:
                meta = json.loads(ready_file.read_text(encoding="utf-8"))
            except ValueError:
                return None  # still being written
            return meta if meta.get("pid") and meta.get("hwnd") else None

        meta = poll(ready, 10.0, 0.03)
        if meta is None:
            raise Fail("test app did not report its window within 10s")
        self.app_pid = int(meta["pid"])
        self.main_hwnd = int(meta["hwnd"])

        def found() -> Any:
            return next((w for w in self.driver.list_windows()
                         if w.pid == self.app_pid and w.title == TITLE), None)

        win = poll(found, 5.0, 0.05)
        if win is None:
            raise Fail("test window did not appear within 5s")
        self.main_id = win.id
        self.driver.focus_window(self.main_id)

    def own_windows(self) -> list:
        pids = {pid for pid in (self.app_pid, self.proc.pid if self.proc else None) if pid}
        if not pids:
            return []
        return [w for w in self.driver.list_windows() if w.pid in pids]

    def cleanup(self) -> None:
        if self.proc is not None:
            try:
                pids = {pid for pid in (self.app_pid, self.proc.pid) if pid}
                for _ in range(2):  # dialogs (modal) first; never touch a window of another process
                    own = [w for w in self.driver.list_windows() if w.pid in pids]
                    if not own:
                        break
                    own.sort(key=lambda w: (w.transient_for is None, w.modal), reverse=True)
                    for w in own:
                        try:
                            self.driver.close_window(w.id)
                        except Exception:
                            pass
                    time.sleep(0.15)
                if self.proc.stdin:
                    try:
                        self.proc.stdin.close()
                    except Exception:
                        pass
                if self.proc.poll() is None:
                    self.proc.wait(timeout=1.0)
            except Exception:
                pass
            try:
                if self.proc.poll() is None:
                    self.proc.terminate()
                    self.proc.wait(timeout=2.0)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(timeout=2.0)
                except Exception:
                    pass
            if self.proc.stderr:
                try:
                    self.proc.stderr.close()
                except Exception:
                    pass
            if self.own_windows():
                for pid in pids:
                    self._terminate_pid(pid)
            self.proc = None
        if self.ready_dir:
            shutil.rmtree(self.ready_dir, ignore_errors=True)
            self.ready_dir = ""
        self.app_pid = None
        self.main_id = None
        self.main_hwnd = 0

    @staticmethod
    def _terminate_pid(pid: int) -> None:
        try:
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenProcess.restype = wintypes.HANDLE
            k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = k.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
            if handle:
                try:
                    k.TerminateProcess(handle, 1)
                finally:
                    k.CloseHandle(handle)
        except Exception:
            pass

    # -- shared helpers -------------------------------------------------------------

    def window(self):
        win = next((w for w in self.driver.list_windows() if w.id == self.main_id), None)
        if win is None:
            raise Fail("test window disappeared")
        return win

    def inspect_main(self):
        snap = self.driver.inspect(self.window())
        if snap.window is None:
            raise Fail(f"inspect returned no window: {snap.note}")
        return snap

    @staticmethod
    def find(snap, *, control_type: int | None = None, role: str | None = None,
             label: str | None = None, label_prefix: str | None = None):
        for e in snap.elements:
            if control_type is not None and e.attributes.get("control_type") != control_type:
                continue
            if role is not None and e.role != role:
                continue
            if label is not None and e.label != label:
                continue
            if label_prefix is not None and not e.label.startswith(label_prefix):
                continue
            return e
        raise Fail(f"control not found (type={control_type}, role={role}, label={label!r}) "
                   f"among {[(e.role, e.label) for e in snap.elements]}")

    def button(self, label: str):
        from kessel.drivers.windows_uia import uia as U
        return self.find(self.inspect_main(), control_type=U.BUTTON, label=label)

    def edit(self):
        from kessel.drivers.windows_uia import uia as U
        return self.find(self.inspect_main(), control_type=U.EDIT)

    def listbox(self):
        from kessel.drivers.windows_uia import uia as U
        return self.find(self.inspect_main(), control_type=U.LIST)

    def count(self) -> int:
        from kessel.drivers.windows_uia import uia as U
        el = self.find(self.inspect_main(), control_type=U.TEXT, label_prefix="count:")
        m = re.search(r"count:\s*(\d+)", el.label)
        if not m:
            raise Fail(f"unexpected count label: {el.label!r}")
        return int(m.group(1))

    def wait_count(self, expected: int) -> int:
        got = poll(lambda: self.count() == expected, 2.0)
        if not got:
            raise Fail(f"count label did not reach {expected} (shows {self.count()})")
        return expected

    def wait_dialog(self):
        def found():
            return next((w for w in self.driver.list_windows()
                         if self.app_pid and w.pid == self.app_pid and w.id != self.main_id), None)

        dlg = poll(found, 3.0)
        if dlg is None:
            raise Fail("save-changes dialog did not appear")
        if not dlg.modal or dlg.transient_for != self.main_id:
            raise Fail(f"dialog not reported modal for {self.main_id}: modal={dlg.modal} "
                       f"transient_for={dlg.transient_for}")
        return dlg

    def open_save_dialog(self):
        res = self.driver.press(self.button("Ask save"), delivery_mode="background")
        if not res.ok:
            raise Fail(f"pressing 'Ask save' failed: {res.code}: {res.message}")
        return self.wait_dialog()

    def close_save_dialog(self, dlg) -> None:
        snap = self.driver.inspect(dlg, seen_only=True, max_elements=200)
        try:
            cancel = next(e for e in snap.elements if e.role == "button" and e.label.casefold() == "cancel")
        except StopIteration as exc:
            raise Fail(f"Cancel button not read from dialog: {[(e.role, e.label) for e in snap.elements]}")
        res = self.driver.press(cancel, delivery_mode="background")
        if not res.ok:
            raise Fail(f"pressing Cancel failed: {res.code}: {res.message}")
        if not poll(lambda: all(w.id != dlg.id for w in self.driver.list_windows()), 2.0):
            raise Fail("dialog did not close after Cancel")
        if not poll(lambda: self.driver.win32.window_info(self.main_hwnd).enabled, 2.0):
            raise Fail("owner window stayed disabled after dialog closed")

    def run_check(self, name: str, fn: Callable[[], dict[str, Any]]) -> None:
        t0 = time.perf_counter()
        try:
            info = fn() or {}
            ok, error = True, ""
        except Fail as exc:
            info, ok, error = {}, False, str(exc)
        except Exception as exc:
            info, ok, error = {}, False, f"{type(exc).__name__}: {exc}"
        median = info.get("median_ms")
        if median is None:
            median = median_ms(info.get("samples_ms", []))
        entry = {
            "name": name, "ok": ok, "median_ms": median, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            **info,
        }
        if not ok:
            entry["error"] = error
        self.results.append(entry)
        detail = info.get("detail", "") if ok else error
        print(f"{'PASS' if ok else 'FAIL'}  {name:<22} {median:>8.2f} ms  {detail}", flush=True)

    # -- checks ---------------------------------------------------------------------

    def check_inspect(self) -> dict[str, Any]:
        from kessel.drivers.windows_uia import uia as U

        samples, snaps = [], []
        for _ in range(REPEATS):
            t0 = time.perf_counter()
            snap = self.inspect_main()
            samples.append((time.perf_counter() - t0) * 1000)
            snaps.append(snap)
        snap = snaps[-1]
        if snap.mode != "ax":
            raise Fail(f"inspect mode is {snap.mode!r}, expected 'ax'")
        for e in snap.elements:
            if not isinstance(e.role, str) or not isinstance(e.label, str) or not isinstance(e.value, str):
                raise Fail(f"non-string element fields: {e!r}")
            for text in (e.role, e.label, e.value, e.attributes.get("name", "")):
                if "NotSupported" in str(text) or "POINTER(IUnknown" in str(text):
                    raise Fail(f"UIA NotSupported sentinel leaked into element: {e.label!r} {e.value!r}")
        roles = {(e.role, e.label) for e in snap.elements}
        for role, label in (("button", "Increment"), ("button", "Ask save"), ("label", "count: 0")):
            if (role, label) not in roles:
                raise Fail(f"missing {role} {label!r} in inspect: {sorted(roles)[:15]}")
        self.find(snap, control_type=U.EDIT)
        self.find(snap, role="list item", label="Row 000")
        return {"median_ms": median_ms(samples), "samples_ms": [round(s, 2) for s in samples],
                "detail": f"{len(snap.elements)} elements, {snap.width}x{snap.height}"}

    def check_capture_visual(self) -> dict[str, Any]:
        win = self.window()
        samples, annotated = [], []
        plain = None
        for i in range(SLOW_REPEATS):
            t0 = time.perf_counter()
            snap = self.driver.capture_visual(win, annotate_som=True)
            samples.append((time.perf_counter() - t0) * 1000)
            annotated.append(snap)
            if i == 0:
                plain = self.driver.capture_visual(win, annotate_som=False)
        snap = annotated[-1]
        png = png_bytes(snap)
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise Fail("capture is not a PNG")
        var, mn, mx = pixel_variance(png)
        if mx <= 10 or var < 5.0:
            raise Fail(f"capture looks black/blank: min={mn} max={mx} variance={var:.2f}")
        if snap.mode != "som":
            raise Fail(f"annotated window capture mode is {snap.mode!r}, expected 'som'")
        if not snap.elements:
            raise Fail("annotated capture has no elements")
        img = png_image(png)
        rgb = img.tobytes()
        red_pixels = sum(1 for i in range(0, len(rgb), 3)
                         if rgb[i] > 180 and rgb[i + 1] < 100 and rgb[i + 2] < 100)
        if red_pixels < 50:
            raise Fail(f"set-of-marks overlay not visible (red pixels={red_pixels})")
        if plain is not None and plain.width != snap.width:
            raise Fail(f"plain/annotated sizes differ: {plain.width} vs {snap.width}")
        return {"median_ms": median_ms(samples), "samples_ms": [round(s, 2) for s in samples],
                "detail": f"{snap.width}x{snap.height} variance={var:.1f} marks_px={red_pixels}"}

    def check_press(self) -> dict[str, Any]:
        start = self.count()
        samples = []
        last = None
        for i in range(REPEATS):
            btn = self.button("Increment")
            t0 = time.perf_counter()
            res = self.driver.press(btn, delivery_mode="background")
            samples.append((time.perf_counter() - t0) * 1000)
            if not res.ok:
                raise Fail(f"press failed: {res.code}: {res.message}")
            if not (res.path or "").startswith("uia_"):
                raise Fail(f"press did not use a UIA pattern: path={res.path!r}")
            self.wait_count(start + i + 1)
            last = res
        return {"median_ms": median_ms(samples), "samples_ms": [round(s, 2) for s in samples],
                "detail": f"count {start}->{start + REPEATS}, path={last.path}"}

    def check_fill_unicode(self) -> dict[str, Any]:
        from kessel.drivers.linux_common.atspi_actions import shows_written

        samples = []
        last = None
        for _ in range(REPEATS):
            edit = self.edit()
            before = next((e.value for e in self.inspect_main().elements
                           if e.attributes.get("control_type") == edit.attributes.get("control_type")
                           and e.role == "entry"), "")
            t0 = time.perf_counter()
            res = self.driver.fill(edit, UNICODE_TEXT, delivery_mode="background")
            samples.append((time.perf_counter() - t0) * 1000)
            if not res.ok:
                raise Fail(f"fill failed: {res.code}: {res.message}")
            if res.readback != UNICODE_TEXT or not shows_written(res.readback or "", UNICODE_TEXT, before):
                raise Fail(f"fill readback mismatch: got={res.readback!r} text={UNICODE_TEXT!r} before={before!r}")
            if res.effect != "confirmed" or res.verified is not True:
                raise Fail(f"fill not verified: effect={res.effect} verified={res.verified}")
            live = next((e.value for e in self.inspect_main().elements
                         if e.attributes.get("control_type") == edit.attributes.get("control_type")
                         and e.role == "entry"), None)
            if live != UNICODE_TEXT:
                raise Fail(f"inspect readback mismatch after fill: {live!r}")
            last = res
        return {"median_ms": median_ms(samples), "samples_ms": [round(s, 2) for s in samples],
                "detail": f"readback={last.readback!r} path={last.path}"}

    def check_keys(self) -> dict[str, Any]:
        from kessel.drivers.windows_uia import uia as U

        samples = []
        for _ in range(REPEATS):
            edit = self.edit()
            res = self.driver.fill(edit, "combo baseline", delivery_mode="background")
            if not res.ok:
                raise Fail(f"setup fill failed: {res.code}: {res.message}")
            edit = self.edit()
            box = edit.rect.global_rect
            click = self.driver.click_xy(box[0] + box[2] / 2, box[1] + box[3] / 2, delivery_mode="foreground")
            if not click.ok:
                raise Fail(f"focus click failed: {click.code}: {click.message}")
            t0 = time.perf_counter()
            res = self.driver.keys("ctrl+a", delivery_mode="foreground")
            samples.append((time.perf_counter() - t0) * 1000)
            if not res.ok:
                raise Fail(f"keys failed: {res.code}: {res.message}")
            typed = self.driver.type_text("ñ", delivery_mode="foreground")
            if not typed.ok:
                raise Fail(f"type_text failed: {typed.code}: {typed.message}")
            def replaced():
                e = self.find(self.inspect_main(), control_type=U.EDIT)
                return e.value == "ñ"
            if not poll(replaced, 2.0):
                got = self.find(self.inspect_main(), control_type=U.EDIT).value
                raise Fail(f"ctrl+a + unicode type did not replace field: {got!r}")
        return {"median_ms": median_ms(samples), "samples_ms": [round(s, 2) for s in samples],
                "detail": "ctrl+a + typed 'ñ' replaced field"}

    def check_click_xy(self) -> dict[str, Any]:
        start = self.count()
        self.driver.focus_window(self.main_id)
        samples = []
        for i in range(REPEATS):
            btn = self.button("Increment")
            x0, y0, w, h = btn.rect.global_rect
            t0 = time.perf_counter()
            res = self.driver.click_xy(x0 + w / 2, y0 + h / 2, delivery_mode="foreground")
            samples.append((time.perf_counter() - t0) * 1000)
            if not res.ok:
                raise Fail(f"click_xy failed: {res.code}: {res.message}")
            self.wait_count(start + i + 1)
        return {"median_ms": median_ms(samples), "samples_ms": [round(s, 2) for s in samples],
                "detail": f"clicked Increment centre x{REPEATS}, count {start}->{start + REPEATS}"}

    def check_scroll(self) -> dict[str, Any]:
        listbox_hwnd = self.pw.child_by_class(self.main_hwnd, "ListBox")
        lx, ly, lw, lh = self.pw.rect(listbox_hwnd)
        cx, cy = lx + lw / 2, ly + lh / 2
        self.driver.focus_window(self.main_id)
        click = self.driver.click_xy(cx, cy, delivery_mode="foreground")
        if not click.ok:
            raise Fail(f"focus click on list failed: {click.code}: {click.message}")
        before = self.pw.listbox_top(listbox_hwnd)
        samples = []
        for i in range(REPEATS):
            t0 = time.perf_counter()
            res = self.driver.scroll("down", 3, x=cx, y=cy, delivery_mode="foreground")
            samples.append((time.perf_counter() - t0) * 1000)
            if not res.ok:
                raise Fail(f"scroll failed: {res.code}: {res.message}")
            moved = poll(lambda: self.pw.listbox_top(listbox_hwnd) > before, 2.0)
            if not moved:
                raise Fail(f"scroll did not move list (top stayed {before})")
            before = self.pw.listbox_top(listbox_hwnd)
        return {"median_ms": median_ms(samples), "samples_ms": [round(s, 2) for s in samples],
                "detail": f"list top moved to row {before}"}

    def check_read_dialog(self) -> dict[str, Any]:
        dlg = self.open_save_dialog()
        try:
            samples, last = [], None
            for _ in range(SLOW_REPEATS):
                t0 = time.perf_counter()
                parsed = self.driver.read_dialog(dlg)
                samples.append((time.perf_counter() - t0) * 1000)
                if parsed is None:
                    raise Fail("read_dialog returned None")
                buttons, focused, texts = parsed
                labels = [b[0] for b in buttons]
                for want in ("Save", "Discard", "Cancel"):
                    if want not in labels:
                        raise Fail(f"read_dialog missing button {want!r}: {buttons}")
                question = " ".join(texts)
                if "Save changes" not in question:
                    raise Fail(f"read_dialog missed the question text: {texts}")
                last = parsed
            return {"median_ms": median_ms(samples), "samples_ms": [round(s, 2) for s in samples],
                    "detail": f"buttons={[b[0] for b in last[0]]} text={last[2][:1]}"}
        finally:
            self.close_save_dialog(dlg)

    def check_riskguard(self) -> dict[str, Any]:
        dlg = self.open_save_dialog()
        try:
            snap = self.engine.inspect(dlg.id, fallback_visual=False)
            try:
                idx = next(e.index for e in snap.elements
                           if e.role == "button" and e.label.casefold() == "discard")
            except StopIteration:
                raise Fail(f"Discard not in dialog snapshot: {[(e.role, e.label) for e in snap.elements]}")
            samples = []
            for _ in range(SLOW_REPEATS):
                t0 = time.perf_counter()
                res = self.engine.press(idx, snapshot_id=snap.snapshot_id, confirmed=False)
                samples.append((time.perf_counter() - t0) * 1000)
                if res.ok or res.code != "confirmation_required":
                    raise Fail(f"Discard was not blocked: ok={res.ok} code={res.code} msg={res.message}")
                if not any(w.id == dlg.id for w in self.driver.list_windows()):
                    raise Fail("dialog closed although Discard was blocked")
            return {"median_ms": median_ms(samples), "samples_ms": [round(s, 2) for s in samples],
                    "detail": f"confirmation_required ({res.message.split('.')[0]})"}
        finally:
            self.close_save_dialog(dlg)

    def check_dpi_coordinates(self) -> dict[str, Any]:
        win = self.window()
        snap = self.driver.capture_visual(win, annotate_som=False)
        if not snap.image_b64:
            raise Fail(f"capture failed: {snap.note}")
        if snap.width != round(win.rect.w) or snap.height != round(win.rect.h):
            raise Fail(f"capture size {snap.width}x{snap.height} != window rect {win.rect.w}x{win.rect.h}")
        origin = re.search(r"origin=(-?\d+),(-?\d+)", snap.note or "")
        if not origin or (int(origin.group(1)), int(origin.group(2))) != (round(win.rect.global_rect[0]),
                                                                          round(win.rect.global_rect[1])):
            raise Fail(f"capture origin {origin.groups() if origin else None} != window rect {win.rect.global_rect}")
        btn = self.button("Increment")
        gx, gy = btn.rect.global_rect[:2]
        if not (win.rect.global_rect[0] <= gx <= win.rect.global_rect[0] + win.rect.w):
            raise Fail(f"UIA element rect {btn.rect.global_rect} is outside window {win.rect.global_rect}")
        sys_dpi, win_dpi = self.pw.dpi(self.main_hwnd)
        aware = self.pw.awareness()
        if aware is not None and aware != 2:
            raise Fail(f"driver process DPI awareness is {aware}, expected 2 (per-monitor aware)")
        scale = sys_dpi / 96.0 if sys_dpi else 0
        note = f"dpi={sys_dpi}/{win_dpi} scale={scale:.2f} awareness={aware} capture={snap.width}x{snap.height}"
        if sys_dpi and sys_dpi != 96:
            note += " (scaled coordinates/capture verified)"
        else:
            note += " (100% scaling: scaling itself not exercised)"
        t0 = time.perf_counter()
        snap2 = self.driver.capture_visual(win, annotate_som=False)
        dt = (time.perf_counter() - t0) * 1000
        if not snap2.image_b64:
            raise Fail("second capture failed")
        return {"median_ms": round(dt, 2), "samples_ms": [round(dt, 2)], "detail": note}

    def check_launch_cmd_injection(self) -> dict[str, Any]:
        from kessel.adapters.mcp.launch import resolve_launch_command, spawn_detached
        from kessel.core import cdp as cdp_mod

        old_cwd = os.getcwd()
        old_path = os.environ.get("PATH")
        folder = Path(tempfile.mkdtemp(prefix="kessel_smoke_inject_"))
        ran = folder / "kessel_smoke_ran.txt"
        marca = folder / "marca"
        refused: list[str] = []
        try:
            script = folder / "kessel_smoke_inject.cmd"
            script.write_bytes(b"@echo off\r\necho ran > kessel_smoke_ran.txt\r\n")
            cdp_browser = folder / "kessel_smoke_kbrave.cmd"
            cdp_browser.write_bytes(b"@echo off\r\n")
            os.chdir(folder)
            os.environ["PATH"] = str(folder) + os.pathsep + (old_path or "")

            t0 = time.perf_counter()

            def ran_ok() -> bool:
                try:
                    return (ran.exists()
                            and ran.read_text(encoding="utf-8", errors="replace").strip() == "ran")
                except OSError:
                    return False

            def no_marca(what: str) -> None:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not marca.exists():
                    time.sleep(0.05)
                if marca.exists():
                    raise Fail(f"{what} created 'marca'")

            def refuse(what: str, action: Callable[[], Any]) -> None:
                rejected = None
                try:
                    action()
                except (OSError, ValueError) as exc:
                    rejected = exc
                no_marca(what)
                if rejected is None:
                    raise Fail(f"{what} was not refused with an exception")
                refused.append(f"{what}:{type(rejected).__name__}")

            def launch_resolved(app: str, args: list[str]) -> None:
                argv, extra_env, _ = resolve_launch_command(app, extra_args=args)
                spawn_detached(argv, extra_env=extra_env)

            argv, extra_env, source = resolve_launch_command(script.name, extra_args=["normal-arg"])
            spawn_detached(argv, extra_env=extra_env)
            if not poll(ran_ok, 5.0, 0.05):
                raise Fail(f"positive control: {script.name} did not run "
                           f"(source={source}, argv={argv}, files={sorted(p.name for p in folder.iterdir())})")

            for payload in ("a&echo.>marca", "http://h/?q=1&echo.>marca"):
                refuse(f"cmd.exe injection with {payload!r}",
                       lambda p=payload: launch_resolved(script.name, [p]))

            for suffix in (".", " "):
                dotted = str(script) + suffix
                refuse(f"resolve+spawn trailing {suffix!r} path",
                       lambda app=dotted: launch_resolved(app, ["a&echo.>marca"]))
                refuse(f"direct spawn trailing {suffix!r} path",
                       lambda app=dotted: spawn_detached([app, "a&echo.>marca"]))

            for weird in (str(script) + "\\.", str(script) + "/.", str(script) + "\\x\\.."):
                refuse(f"resolve+spawn weird path {weird!r}",
                       lambda app=weird: launch_resolved(app, ["a&echo.>marca"]))
                refuse(f"direct spawn weird path {weird!r}",
                       lambda app=weird: spawn_detached([app, "a&echo.>marca"]))

            comspec = (os.environ.get("COMSPEC")
                       or os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe"))
            comspec_dot = comspec + "."
            refuse("resolve+spawn comspec + '.'",
                   lambda: launch_resolved(comspec_dot, ["/c", "echo.>marca"]))
            refuse("direct spawn comspec + '.'",
                   lambda: spawn_detached([comspec_dot, "/c", "echo.>marca"]))

            res = cdp_mod.launch_cdp_browser(
                cdp_mod.CdpConfig(enabled=True, browser=str(cdp_browser), port=9333),
                url="http://127.0.0.1/?a=1&echo.>marca",
            )
            no_marca("launch_cdp_browser with unsafe .cmd shim")
            if res.get("ok") or res.get("spawned"):
                raise Fail(f"launch_cdp_browser accepted unsafe .cmd shim URL: {res}")
            if "metacharacter" not in str(res.get("message", "")).lower():
                raise Fail(f"launch_cdp_browser refusal lacked a clear message: {res}")
            refused.append(f"cdp:{res.get('code')}")

            safe = cdp_mod.launch_cdp_browser(
                cdp_mod.CdpConfig(enabled=True, browser=str(cdp_browser), port=9333),
                url="http://127.0.0.1/safe",
            )
            if not safe.get("ok"):
                raise Fail(f"positive control: launch_cdp_browser rejected safe .cmd shim: {safe}")
            no_marca("launch_cdp_browser with safe .cmd shim URL")

            elapsed = round((time.perf_counter() - t0) * 1000, 2)
            return {"median_ms": elapsed,
                    "detail": f"positive controls ran .cmd; refused {len(refused)} unsafe variants"}
        finally:
            try:
                os.chdir(old_cwd)
            finally:
                if old_path is None:
                    os.environ.pop("PATH", None)
                else:
                    os.environ["PATH"] = old_path
                for _ in range(20):
                    shutil.rmtree(folder, ignore_errors=True)
                    if not folder.exists():
                        break
                    time.sleep(0.1)

    # -- run ------------------------------------------------------------------------

    def run(self) -> bool:
        started = time.time()
        env: dict[str, Any] = {}
        try:
            self.start_app()
            win = self.window()
            sys_dpi, win_dpi = self.pw.dpi(self.main_hwnd)
            env = {
                "main_window": win.id, "pid": win.pid, "rect": list(win.rect.global_rect or ()),
                "screen": list(self.driver.win32.virtual_screen()),
                "dpi_system": sys_dpi, "dpi_window": win_dpi,
                "dpi_awareness": self.pw.awareness(),
            }
            for name, fn in (
                ("inspect", self.check_inspect),
                ("capture_visual", self.check_capture_visual),
                ("press", self.check_press),
                ("fill_unicode", self.check_fill_unicode),
                ("keys_combo", self.check_keys),
                ("click_xy", self.check_click_xy),
                ("scroll", self.check_scroll),
                ("read_dialog", self.check_read_dialog),
                ("riskguard_discard", self.check_riskguard),
                ("dpi_coordinates", self.check_dpi_coordinates),
                ("launch_cmd_injection", self.check_launch_cmd_injection),
            ):
                self.run_check(name, fn)
        except Exception as exc:
            self.results.append({"name": "setup", "ok": False, "median_ms": 0.0,
                                 "error": f"{type(exc).__name__}: {exc}", "detail": ""})
            print(f"FAIL  {'setup':<22} {'':>11}  {type(exc).__name__}: {exc}", flush=True)
        finally:
            self.cleanup()
        passed = bool(self.results) and all(r["ok"] for r in self.results)
        results = {
            "ok": passed,
            "platform": sys.platform,
            "elapsed_ms": round((time.time() - started) * 1000, 1),
            "environment": env,
            "checks": self.results,
        }
        out = Path(self.output).resolve() if self.output else Path(__file__).with_name(RESULTS_NAME)
        out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n{sum(r['ok'] for r in self.results)}/{len(self.results)} checks passed; "
              f"results: {out}", flush=True)
        return passed


def main(argv: list[str] | None = None) -> int:
    if sys.platform != "win32" and "--test-app" not in sys.argv:
        print("smoke_windows.py is a Windows-only end-to-end smoke test.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="Kessel Windows live smoke test")
    parser.add_argument("--test-app", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--ready-file", default="", help=argparse.SUPPRESS)
    parser.add_argument("--output", default="", help="path of the JSON results file")
    args = parser.parse_args(argv)
    if args.test_app:
        return run_test_app(args.ready_file)
    smoke = Smoke()
    smoke.output = args.output
    ok = smoke.run()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
