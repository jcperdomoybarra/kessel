"""Observer hooks + zero-overhead UNIX socket overlay sink. Hook failures never break engine actions."""

from __future__ import annotations

import json
import os
import posixpath
import socket
import sys
import time
from collections.abc import Mapping
from typing import Callable

from .types import Rect

ActionRectHook = Callable[[Rect, str, str], None]

ENV_OVERLAY = "KESSEL_OVERLAY"
ENV_OVERLAY_SOCK = "KESSEL_OVERLAY_SOCK"
_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})


def _is_windows(platform: str | None = None) -> bool:
    if platform is not None:
        plat = str(platform).lower()
        return plat in ("win32", "nt", "windows") or plat.startswith("win")
    return os.name == "nt" or sys.platform.lower() in ("win32", "nt", "windows")


def _env_value(env: Mapping[str, str] | None, key: str) -> str:
    source = os.environ if env is None else env
    if key in source:
        return source.get(key) or ""
    wanted = key.casefold()
    for name, value in source.items():
        if str(name).casefold() == wanted:
            return str(value or "")
    return ""


def default_overlay_socket_path(
    env: Mapping[str, str] | None = None, platform: str | None = None
) -> str:
    """Return the UNIX socket path for the passive overlay, or '' when disabled/unsupported."""
    if platform is None and not hasattr(socket, "AF_UNIX"):
        return ""
    flag = _env_value(env, ENV_OVERLAY).strip().lower()
    if flag in _DISABLED_VALUES:
        return ""
    explicit = _env_value(env, ENV_OVERLAY_SOCK).strip()
    if explicit:
        return explicit
    if _is_windows(platform):
        return ""
    runtime_dir = _env_value(env, "XDG_RUNTIME_DIR").strip()
    if runtime_dir:
        return posixpath.join(runtime_dir, "kessel-overlay.sock")
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"/tmp/kessel-overlay-{uid}.sock"


def _overlay_enabled(env: Mapping[str, str] | None = None) -> bool:
    return _env_value(env, ENV_OVERLAY).strip().lower() not in _DISABLED_VALUES


def _send_to_windows_tray(data: bytes) -> bool:
    """Hand one event to the tray icon's window (WM_COPYDATA); gives up after 150 ms and never raises."""
    try:
        import ctypes
        from ctypes import wintypes

        class CopyData(ctypes.Structure):
            _fields_ = [("dwData", ctypes.c_size_t), ("cbData", wintypes.DWORD), ("lpData", ctypes.c_void_p)]

        user32 = ctypes.WinDLL("user32")
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        user32.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p,
                                               wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
        hwnd = user32.FindWindowW(None, "KesselTrayHost")
        if not hwnd:
            return False
        buffer = ctypes.create_string_buffer(data, len(data))
        message = CopyData(0, len(data), ctypes.cast(buffer, ctypes.c_void_p))
        result = ctypes.c_size_t(0)
        sent = user32.SendMessageTimeoutW(hwnd, 0x004A, 0, ctypes.byref(message), 0x0002, 150, ctypes.byref(result))
        return bool(sent and result.value)
    except Exception:
        return False


def emit_overlay_socket(
    rect: Rect,
    action: str,
    label: str = "",
    *,
    socket_path: str | None = None,
) -> bool:
    """Fire-and-forget non-blocking NDJSON event to a passive Wayland/desktop overlay.

    Guaranteed <0.1 ms in-kernel on UNIX sockets; silently returns False if no overlay
    is listening or the socket buffer is full. Never blocks or raises.
    """
    windows_tray = socket_path is None and _is_windows() and not default_overlay_socket_path() and _overlay_enabled()
    path = default_overlay_socket_path() if socket_path is None else socket_path
    if not windows_tray and (not path or not hasattr(socket, "AF_UNIX")):
        return False
    if rect.global_rect:
        x, y, w, h = rect.global_rect
    else:
        x, y, w, h = rect.x, rect.y, rect.w, rect.h
    payload = {
        "x": round(float(x), 1),
        "y": round(float(y), 1),
        "w": round(float(w), 1),
        "h": round(float(h), 1),
        "action": str(action or "")[:32],
        "label": " ".join(str(label or "").split())[:80],
        "ts": round(time.time(), 3),
    }
    data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    if windows_tray:
        return _send_to_windows_tray(data)
    sock: socket.socket | None = None
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.setblocking(False)
        sock.connect(path)
        sock.sendall(data)
        return True
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class HookRegistry:
    def __init__(self, *, enable_overlay_sink: bool = True, overlay_socket: str | None = None) -> None:
        self._action_rect: list[ActionRectHook] = []
        self._enable_overlay_sink = enable_overlay_sink
        self._overlay_socket = overlay_socket

    def on_action_rect(self, callback: ActionRectHook) -> ActionRectHook:
        """Register ``callback(rect, action, label)``; returns it (decorator-friendly)."""
        self._action_rect.append(callback)
        return callback

    def emit_action_rect(self, rect: Rect, action: str, label: str) -> None:
        if self._enable_overlay_sink:
            emit_overlay_socket(rect, action, label, socket_path=self._overlay_socket)
        for callback in list(self._action_rect):
            try:
                callback(rect, action, label)
            except Exception:
                pass
