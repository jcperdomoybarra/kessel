"""Pure-stdlib Wayland ``zwlr_virtual_pointer_manager_v1`` client (zero daemons, zero udev lag).

Speaks the Wayland wire protocol directly over ``$XDG_RUNTIME_DIR/$WAYLAND_DISPLAY`` so clicks and
scrolls go straight into the compositor's ``wl_seat`` event loop with synchronous ``wl_display.sync``
acknowledgement — eliminating ``/dev/uinput`` udev/libinput hotplug races on Hyprland, Sway, River,
Niri and other wlroots-compatible compositors.

Falls back cleanly (raises :class:`WlrPointerUnavailable`) on compositors that do not expose
``zwlr_virtual_pointer_manager_v1`` (e.g. KWin, Mutter, X11).
"""

from __future__ import annotations

import os
import socket
import struct
import time
from typing import Any

from .uinput import BUTTONS, CLICK_GAP

WL_DISPLAY_ID = 1

WLR_INTERFACE = "zwlr_virtual_pointer_manager_v1"

# Wayland wl_pointer.axis: 0 = vertical (positive = down), 1 = horizontal (positive = right).
WLR_SCROLL_AXES: dict[str, tuple[int, int, float]] = {
    "up": (0, -1, -15.0),
    "down": (0, 1, 15.0),
    "left": (1, -1, -15.0),
    "right": (1, 1, 15.0),
}


class WlrPointerUnavailable(OSError):
    """Raised when the Wayland socket or ``zwlr_virtual_pointer_manager_v1`` is unavailable."""


def wl_fixed(value: float) -> int:
    """Convert float to Wayland 24.8 signed fixed-point integer."""
    return int(round(value * 256.0))


def wl_string(text: str) -> bytes:
    """Encode a Wayland NUL-terminated, 4-byte-padded string."""
    raw = text.encode("utf-8") + b"\x00"
    pad = (-len(raw)) & 3
    return struct.pack("<I", len(raw)) + raw + (b"\x00" * pad)


def wl_msg(obj_id: int, opcode: int, payload: bytes = b"") -> bytes:
    """Encode one Wayland wire message (8-byte header + payload)."""
    size = 8 + len(payload)
    return struct.pack("<II", obj_id, (size << 16) | opcode) + payload


def wayland_socket_path(env: dict[str, str] | None = None) -> str | None:
    env = os.environ if env is None else env
    disp = (env.get("WAYLAND_DISPLAY") or "").strip()
    if not disp:
        return None
    if os.path.isabs(disp):
        return disp
    rt = (env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}").strip()
    return os.path.join(rt, disp)


class WlrVirtualPointer:
    """Ephemeral Wayland virtual pointer bound inside a ``with`` block; always destroyed on exit."""

    def __init__(
        self,
        socket_path: str | None = None,
        *,
        sock: socket.socket | None = None,
        timeout_s: float = 1.5,
        sleep_fn=time.sleep,
    ) -> None:
        self._socket_path = socket_path
        self._injected_sock = sock
        self._timeout_s = timeout_s
        self._sleep = sleep_fn
        self._sock: socket.socket | None = None
        self._buf = b""
        self._next_id = 2
        self._mgr_id = 0
        self._ptr_id = 0
        self._bound = False
        self._t0 = time.monotonic()

    def _ms(self) -> int:
        return int((time.monotonic() - self._t0) * 1000) & 0xFFFFFFFF

    def _alloc_id(self) -> int:
        oid = self._next_id
        self._next_id += 1
        return oid

    def _sync(self) -> list[tuple[int, int, bytes]]:
        """Send ``wl_display.sync`` and read events until the compositor acknowledges ``done``."""
        assert self._sock is not None
        cb_id = self._alloc_id()
        self._sock.sendall(wl_msg(WL_DISPLAY_ID, 0, struct.pack("<I", cb_id)))
        events: list[tuple[int, int, bytes]] = []
        done = False
        while not done:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise WlrPointerUnavailable("Wayland compositor closed the connection during sync.")
            self._buf += chunk
            off = 0
            while off + 8 <= len(self._buf):
                oid, op_sz = struct.unpack_from("<II", self._buf, off)
                op, sz = op_sz & 0xFFFF, op_sz >> 16
                if sz < 8 or off + sz > len(self._buf):
                    break
                payload = self._buf[off + 8 : off + sz]
                events.append((oid, op, payload))
                if oid == cb_id and op == 0:
                    done = True
                elif oid == WL_DISPLAY_ID and op == 0 and len(payload) >= 12:
                    err_oid, err_code, slen = struct.unpack_from("<III", payload, 0)
                    msg = payload[12 : 12 + max(0, slen - 1)].decode("utf-8", "replace")
                    raise WlrPointerUnavailable(f"Wayland protocol error (oid={err_oid}, code={err_code}): {msg}")
                off += sz
            self._buf = self._buf[off:]
        return events

    def __enter__(self) -> WlrVirtualPointer:
        if self._injected_sock is not None:
            s = self._injected_sock
        else:
            path = self._socket_path or wayland_socket_path()
            if not path or not os.path.exists(path):
                raise WlrPointerUnavailable("No active Wayland display socket found.")
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(path)
            except OSError as e:
                s.close()
                raise WlrPointerUnavailable(f"Cannot connect to Wayland socket {path}: {e}") from e
        s.settimeout(self._timeout_s)
        self._sock = s
        try:
            # 1. Enumerate compositor globals via wl_display.get_registry (strict sequential Wayland IDs!)
            reg_id = self._alloc_id()
            s.sendall(wl_msg(WL_DISPLAY_ID, 1, struct.pack("<I", reg_id)))
            events = self._sync()
            found: tuple[int, int] | None = None
            for oid, op, payload in events:
                if oid == reg_id and op == 0 and len(payload) >= 8:
                    name, slen = struct.unpack_from("<II", payload, 0)
                    iface = payload[8 : 8 + max(0, slen - 1)].decode("utf-8", "replace")
                    ver_off = 8 + ((slen + 3) & ~3)
                    ver = struct.unpack_from("<I", payload, ver_off)[0] if ver_off + 4 <= len(payload) else 1
                    if iface == WLR_INTERFACE:
                        found = (name, ver)
                        break
            if found is None:
                raise WlrPointerUnavailable(f"Compositor does not expose {WLR_INTERFACE}.")
            global_name, global_ver = found
            # 2. Bind manager and create virtual pointer (seat=NULL)
            self._mgr_id = self._alloc_id()
            self._ptr_id = self._alloc_id()
            bind_payload = (
                struct.pack("<I", global_name)
                + wl_string(WLR_INTERFACE)
                + struct.pack("<II", min(global_ver, 2), self._mgr_id)
            )
            s.sendall(
                wl_msg(reg_id, 0, bind_payload)
                + wl_msg(self._mgr_id, 0, struct.pack("<II", 0, self._ptr_id))
            )
            self._sync()
            self._bound = True
            return self
        except BaseException:
            self._teardown()
            raise

    def __exit__(self, *exc: Any) -> None:
        self._teardown()

    def _teardown(self) -> None:
        s, self._sock = self._sock, None
        bound, self._bound = self._bound, False
        if s is None:
            return
        try:
            if bound:
                s.sendall(wl_msg(self._ptr_id, 8) + wl_msg(self._mgr_id, 1))
                try:
                    self._sock = s
                    self._sync()
                except OSError:
                    pass
                finally:
                    self._sock = None
        except OSError:
            pass
        finally:
            if self._injected_sock is None:
                try:
                    s.close()
                except OSError:
                    pass

    def motion_rel(self, dx: float, dy: float) -> None:
        assert self._sock is not None
        self._sock.sendall(
            wl_msg(self._ptr_id, 0, struct.pack("<Iii", self._ms(), wl_fixed(dx), wl_fixed(dy)))
            + wl_msg(self._ptr_id, 4)  # frame
        )
        self._sync()

    def nudge(self) -> None:
        """Deliver real compositor pointer enter/motion events without net cursor drift."""
        self.motion_rel(1.0, 0.0)
        self._sleep(0.01)
        self.motion_rel(-1.0, 0.0)
        self._sleep(0.015)

    def click(self, button: str = "left", count: int = 1) -> None:
        assert self._sock is not None
        code = BUTTONS[button]
        for _ in range(max(1, count)):
            self._sock.sendall(
                wl_msg(self._ptr_id, 2, struct.pack("<III", self._ms(), code, 1))
                + wl_msg(self._ptr_id, 4)
            )
            self._sync()
            self._sleep(CLICK_GAP)
            self._sock.sendall(
                wl_msg(self._ptr_id, 2, struct.pack("<III", self._ms(), code, 0))
                + wl_msg(self._ptr_id, 4)
            )
            self._sync()
            self._sleep(CLICK_GAP)

    def scroll(self, direction: str, amount: int = 3) -> None:
        assert self._sock is not None
        axis, discrete, value = WLR_SCROLL_AXES[direction]
        for _ in range(max(1, amount)):
            self._sock.sendall(
                wl_msg(self._ptr_id, 5, struct.pack("<I", 0))  # axis_source = wheel
                + wl_msg(self._ptr_id, 7, struct.pack("<IIii", self._ms(), axis, wl_fixed(value), discrete))
                + wl_msg(self._ptr_id, 4)
            )
            self._sync()
            self._sleep(CLICK_GAP / 2)
