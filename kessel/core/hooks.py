"""Observer hooks + zero-overhead UNIX socket overlay sink. Hook failures never break engine actions."""

from __future__ import annotations

import json
import os
import socket
import time
from typing import Callable

from .types import Rect

ActionRectHook = Callable[[Rect, str, str], None]

ENV_OVERLAY = "KESSEL_OVERLAY"
ENV_OVERLAY_SOCK = "KESSEL_OVERLAY_SOCK"
_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})


def default_overlay_socket_path() -> str:
    """Return the UNIX socket path for the passive overlay, or '' when disabled/unsupported."""
    if not hasattr(socket, "AF_UNIX"):
        return ""
    flag = (os.environ.get(ENV_OVERLAY) or "").strip().lower()
    if flag in _DISABLED_VALUES:
        return ""
    explicit = (os.environ.get(ENV_OVERLAY_SOCK) or "").strip()
    if explicit:
        return explicit
    runtime_dir = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
    if runtime_dir:
        return os.path.join(runtime_dir, "kessel-overlay.sock")
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"/tmp/kessel-overlay-{uid}.sock"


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
    path = default_overlay_socket_path() if socket_path is None else socket_path
    if not path or not hasattr(socket, "AF_UNIX"):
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
