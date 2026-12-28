"""X11 access through ``ctypes`` on ``libX11.so.6`` (+ optional ``libXrandr.so.2``) and pure EWMH helpers.

No ``xdotool``/``wmctrl``/``scrot`` and no daemon: windows, workspaces and focus go through EWMH
properties and ``ClientMessage`` events; captures are ``XGetImage`` -> RGB -> PNG in memory.
A non-fatal ``XSetErrorHandler`` keeps a ``BadWindow``/``BadDrawable``/``BadMatch`` (a window that
vanished mid-call) from killing the Python process. Importable without an X server, ``gi`` or ``PIL``.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
import time
from typing import Any

from ...core import geometry
from ...core.types import ActionResult, Rect, Window
from ..linux_common.atspi import client_area
from ..linux_common.som import encode_rgb_png

# ---------------------------------------------------------------------------
# Pure helpers (no X server needed)
# ---------------------------------------------------------------------------

STICKY_DESKTOP = 0xFFFFFFFF  # _NET_WM_DESKTOP of a window shown on every desktop
NET_WM_STATE_TOGGLE = 2  # _NET_WM_STATE client message action: 0 remove, 1 add, 2 toggle
SKIP_WINDOW_TYPES = {
    "_NET_WM_WINDOW_TYPE_DESKTOP",
    "_NET_WM_WINDOW_TYPE_DOCK",
    "_NET_WM_WINDOW_TYPE_SPLASH",
}


def format_xid(xid: int) -> str:
    """X window id -> ``"0x1e00007"`` (what ``KesselBackend._wid_int()`` parses back)."""
    return "0x%x" % int(xid)


def parse_xid(window_id: str | int) -> int:
    """``"0x1e00007"`` or ``"31457287"`` (or an int) -> X window id; ``ValueError`` otherwise."""
    if isinstance(window_id, int):
        xid = window_id
    else:
        text = str(window_id).strip().lower()
        xid = int(text, 16) if text.startswith("0x") else int(text)
    if xid <= 0:
        raise ValueError(f"invalid X window id {window_id!r}")
    return xid


def parse_wm_class(raw: bytes) -> str:
    """``WM_CLASS`` (``b"instance\\0Class\\0"``) -> ``"Class"``, or the instance when there is no class."""
    parts = [p for p in bytes(raw or b"").split(b"\x00") if p]
    if not parts:
        return ""
    return (parts[1] if len(parts) > 1 else parts[0]).decode("utf-8", errors="replace")


def parse_desktop_names(raw: bytes) -> list[str]:
    """``_NET_DESKTOP_NAMES`` (UTF-8 strings separated by NUL) -> names, empty ones kept in place."""
    data = bytes(raw or b"")
    if not data:
        return []
    if data.endswith(b"\x00"):
        data = data[:-1]
    return [p.decode("utf-8", errors="replace") for p in data.split(b"\x00")]


def desktop_label(desktop_idx: int | None, names: list[str] | None = None) -> str:
    """Human label of an EWMH desktop: ``"all"`` (sticky), its name if set, else the 1-based number."""
    if desktop_idx is None:
        return "1"
    if desktop_idx == STICKY_DESKTOP or desktop_idx < 0:
        return "all"
    if names and desktop_idx < len(names) and names[desktop_idx].strip():
        return names[desktop_idx]
    return str(desktop_idx + 1)


def resolve_workspace_index(workspace: str | int, names: list[str] | None = None) -> int:
    """Workspace given by a human/agent -> 0-based EWMH desktop index.

    Convention (EWMH counts from 0, people and :func:`desktop_label` count from 1):

    * ``"all"`` -> :data:`STICKY_DESKTOP` (show on every desktop);
    * an exact, case-insensitive match in ``names`` (``_NET_DESKTOP_NAMES``) -> that index, so
      labels returned by :func:`desktop_label` always round-trip;
    * an integer ``n >= 1`` (``"2"`` or ``2``) -> ``n - 1`` (1-based, like ``desktop_label``);
    * ``0`` / ``"0"`` -> ``0`` (accepted as the first desktop for 0-based callers).

    Raises ``ValueError`` for anything else (negative numbers, unknown names).
    """
    if isinstance(workspace, bool):
        raise ValueError(f"invalid workspace {workspace!r}")
    text = str(workspace).strip()
    if not text:
        raise ValueError("empty workspace")
    if text.casefold() == "all":
        return STICKY_DESKTOP
    low = text.casefold()
    for i, name in enumerate(names or []):
        if name.strip() and name.strip().casefold() == low:
            return i
    try:
        n = int(text)
    except ValueError:
        raise ValueError(f"unknown workspace {workspace!r}") from None
    if n < 0:
        raise ValueError(f"invalid workspace {workspace!r}")
    return n - 1 if n >= 1 else 0


def _overlap_ratio(target: tuple, other: tuple) -> float:
    """Fraction of ``target``'s area covered by ``other`` (both ``(x, y, w, h)``)."""
    tx, ty, tw, th = target
    ox, oy, ow, oh = other
    if tw <= 0 or th <= 0:
        return 0.0
    ix = max(0.0, min(tx + tw, ox + ow) - max(tx, ox))
    iy = max(0.0, min(ty + th, oy + oh) - max(ty, oy))
    return ix * iy / (tw * th)


def detect_x11_occlusion(target_id: str, stacking: list[Window], current_workspace: str) -> str | None:
    """Why ``XGetImage`` on the target's rect would photograph another window; ``None`` if it is on top.

    ``stacking`` is bottom-to-top (``_NET_CLIENT_LIST_STACKING``): only windows after the target can
    cover it. A window covers when it is on screen, on the same workspace (or sticky / the current
    one), has a global rect and hides more than 50 % of the target's area.
    """
    idx = next((i for i, w in enumerate(stacking) if w.id == target_id), None)
    if idx is None:
        return None
    target = stacking[idx]
    if target.rect is None or not target.rect.global_rect:
        return None
    workspaces = {target.workspace, "all", current_workspace}
    for other in stacking[idx + 1:]:
        if not other.on_screen or other.workspace not in workspaces:
            continue
        if other.rect is None or not other.rect.global_rect:
            continue
        if _overlap_ratio(target.rect.global_rect, other.rect.global_rect) > 0.5:
            return f"covered by '{other.app}' ('{other.title}')"
    return None


def _mask_shift_scale(mask: int) -> tuple[int, int]:
    """(shift, max value) of a channel bitmask, e.g. ``0xF800`` -> ``(11, 31)``."""
    if mask <= 0:
        return 0, 0
    shift = (mask & -mask).bit_length() - 1
    return shift, mask >> shift


def ximage_to_rgb(
    data: bytes,
    width: int,
    height: int,
    bits_per_pixel: int,
    bytes_per_line: int,
    red_mask: int,
    green_mask: int,
    blue_mask: int,
    byte_order: int = 0,
) -> bytes:
    """ZPixmap ``XImage`` bytes -> packed RGB (``width*height*3``).

    Fast path (Xorg/Xvnc, 24/32 bpp, 8-bit channels): channel bytes are pulled out with extended
    slices, no per-pixel Python loop. Anything else (16 bpp, odd masks) goes through a generic
    mask-based loop. ``byte_order`` is ``LSBFirst`` (0) or ``MSBFirst`` (1).
    """
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid image size {width}x{height}")
    bpp_bytes = bits_per_pixel // 8
    if bits_per_pixel not in (16, 24, 32) or bytes_per_line < width * bpp_bytes:
        raise ValueError(f"unsupported XImage layout: {bits_per_pixel} bpp, {bytes_per_line} bytes/line")
    if len(data) < bytes_per_line * (height - 1) + width * bpp_bytes:
        raise ValueError(f"XImage data too short: {len(data)} bytes for {width}x{height}")
    row = width * bpp_bytes
    buf = bytes(data[: bytes_per_line * height]) if bytes_per_line == row else b"".join(
        data[y * bytes_per_line: y * bytes_per_line + row] for y in range(height)
    )
    out = bytearray(width * height * 3)
    std = (red_mask, green_mask, blue_mask) == (0xFF0000, 0x00FF00, 0x0000FF)
    if std and bits_per_pixel in (24, 32):
        # byte offset of each channel inside one pixel
        if byte_order == 0:  # LSBFirst: B, G, R[, X]
            r_off, g_off, b_off = 2, 1, 0
        else:                # MSBFirst: [X,] R, G, B
            pad = bpp_bytes - 3
            r_off, g_off, b_off = pad, pad + 1, pad + 2
        out[0::3] = buf[r_off::bpp_bytes]
        out[1::3] = buf[g_off::bpp_bytes]
        out[2::3] = buf[b_off::bpp_bytes]
        return bytes(out)
    order = "little" if byte_order == 0 else "big"
    chans = [_mask_shift_scale(m) for m in (red_mask, green_mask, blue_mask)]
    pos = 0
    for i in range(0, len(buf), bpp_bytes):
        pixel = int.from_bytes(buf[i:i + bpp_bytes], order)
        for (shift, maxv), mask in zip(chans, (red_mask, green_mask, blue_mask)):
            out[pos] = ((pixel & mask) >> shift) * 255 // maxv if maxv else 0
            pos += 1
    return bytes(out)


def clip_region(x: int, y: int, w: int, h: int, screen_w: int, screen_h: int) -> tuple[int, int, int, int] | None:
    """Intersection of ``(x, y, w, h)`` with the root window; ``None`` if nothing is left."""
    x0, y0 = max(0, int(x)), max(0, int(y))
    x1, y1 = min(int(screen_w), int(x) + int(w)), min(int(screen_h), int(y) + int(h))
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1 - x0, y1 - y0


def monitor_at(cx: float, cy: float, monitors: list[dict]) -> dict | None:
    """Monitor containing the point; else the primary one; else the first."""
    for m in monitors:
        if m["x"] <= cx < m["x"] + m["width"] and m["y"] <= cy < m["y"] + m["height"]:
            return m
    return next((m for m in monitors if m.get("primary")), monitors[0] if monitors else None)


def global_rect(gx: float, gy: float, gw: float, gh: float, monitors: list[dict]) -> Rect:
    """Global root-window rectangle -> monitor-local :class:`Rect` that keeps the global rect."""
    glob = (round(gx, 1), round(gy, 1), round(gw, 1), round(gh, 1))
    mon = monitor_at(gx + gw / 2.0, gy + gh / 2.0, monitors)
    if mon is None:
        return Rect(glob[0], glob[1], glob[2], glob[3], "", glob)
    return Rect(round(gx - mon["x"], 1), round(gy - mon["y"], 1), glob[2], glob[3], str(mon.get("name", "")), glob)


def _is_frame_extents(win_ext: tuple, client_w: float, client_h: float, frame: tuple, tol: float = 2) -> bool:
    """Do the AT-SPI window extents describe the WM frame (server-side title bar) around the client?"""
    left, right, top, bottom = frame
    x, y, w, h = win_ext
    return (abs(x + left) <= tol and abs(y + top) <= tol
            and abs(w - (client_w + left + right)) <= tol and abs(h - (client_h + top + bottom)) <= tol)


def map_x11_atspi_rect(
    ctrl_ext, win_ext, window: Window | None, monitors: list[dict], *, coord_type: int = 1,
    frame: tuple[int, ...] | None = None, csd: tuple[int, ...] | None = None,
) -> Rect | None:
    """AT-SPI extents -> :class:`Rect` with an exact ``global_rect`` and the monitor name.

    ``coord_type=1`` (window coordinates, what ``inspect_window_mapped`` reads): anchored on the
    X11 window's root position and rescaled by X11 size / AT-SPI window size when the toolkit
    uses an internal scale (Chromium). ``coord_type=0`` (screen coordinates): on X11 these are
    already root coordinates and are used as is.

    ``frame`` is ``_NET_FRAME_EXTENTS``: GTK under xfwm4 reports the window extents of the frame but
    control extents from the client origin, so such window extents are read as the client's.
    ``csd`` is ``_GTK_FRAME_EXTENTS``: GTK 4 counts from inside its shadow, which the X11 window includes.
    """
    if not ctrl_ext or len(ctrl_ext) != 4:
        return None
    cx, cy, cw, ch = (float(v) for v in ctrl_ext)
    if cw <= 0 or ch <= 0:
        return None
    if coord_type == 0:
        return global_rect(cx, cy, cw, ch, monitors)
    grect = window.rect.global_rect if window is not None and window.rect else None
    if not grect:
        return None
    wx, wy, sx, sy = 0.0, 0.0, 1.0, 1.0
    if win_ext and len(win_ext) == 4:
        wx, wy, ww, wh = (float(v) for v in win_ext)
        if frame and len(frame) == 4 and any(frame) and _is_frame_extents((wx, wy, ww, wh), grect[2], grect[3], frame):
            wx, wy, ww, wh = 0.0, 0.0, grect[2], grect[3]
        if wx == wy == 0 and (area := client_area(grect, csd, (ww, wh))):
            grect = area[:4]
        if ww > 0 and wh > 0 and grect[2] > 0 and grect[3] > 0:
            rx, ry = grect[2] / ww, grect[3] / wh
            if 0.25 <= rx <= 4.0 and 0.25 <= ry <= 4.0:
                sx, sy = rx, ry
    return global_rect(grect[0] + (cx - wx) * sx, grect[1] + (cy - wy) * sy, cw * sx, ch * sy, monitors)


# ---------------------------------------------------------------------------
# ctypes bindings
# ---------------------------------------------------------------------------

c_ulong_p = ctypes.POINTER(ctypes.c_ulong)

Success = 0
AnyPropertyType = 0
XA_ATOM = 4
XA_CARDINAL = 6
XA_STRING = 31
XA_WINDOW = 33
ZPixmap = 2
IsViewable = 2
ClientMessage = 33
SubstructureNotifyMask = 1 << 19
SubstructureRedirectMask = 1 << 20
RevertToParent = 2
CurrentTime = 0
ALL_PLANES = 0xFFFFFFFFFFFFFFFF if ctypes.sizeof(ctypes.c_ulong) == 8 else 0xFFFFFFFF


class XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


class XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int), ("y", ctypes.c_int),
        ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("border_width", ctypes.c_int), ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p), ("root", ctypes.c_ulong),
        ("class_", ctypes.c_int), ("bit_gravity", ctypes.c_int), ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int), ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong), ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong), ("map_installed", ctypes.c_int), ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long), ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long), ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class XImageFuncs(ctypes.Structure):
    _fields_ = [
        ("create_image", ctypes.c_void_p),
        ("destroy_image", ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)),
        ("get_pixel", ctypes.c_void_p),
        ("put_pixel", ctypes.c_void_p),
        ("sub_image", ctypes.c_void_p),
        ("add_pixel", ctypes.c_void_p),
    ]


class XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int), ("height", ctypes.c_int), ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int), ("data", ctypes.c_void_p), ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int), ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int), ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int), ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong), ("green_mask", ctypes.c_ulong), ("blue_mask", ctypes.c_ulong),
        ("obdata", ctypes.c_void_p), ("f", XImageFuncs),
    ]


class XClientMessageData(ctypes.Union):
    _fields_ = [("b", ctypes.c_char * 20), ("s", ctypes.c_short * 10), ("l", ctypes.c_long * 5)]


class XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int), ("data", XClientMessageData),
    ]


class XSelectionRequestEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p), ("owner", ctypes.c_ulong), ("requestor", ctypes.c_ulong),
        ("selection", ctypes.c_ulong), ("target", ctypes.c_ulong), ("property", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
    ]


class XSelectionEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p), ("requestor", ctypes.c_ulong), ("selection", ctypes.c_ulong),
        ("target", ctypes.c_ulong), ("property", ctypes.c_ulong), ("time", ctypes.c_ulong),
    ]


class XEvent(ctypes.Union):
    _fields_ = [
        ("type", ctypes.c_int),
        ("xclient", XClientMessageEvent),
        ("xselectionrequest", XSelectionRequestEvent),
        ("xselection", XSelectionEvent),
        ("pad", ctypes.c_long * 24),
    ]


class XRRMonitorInfo(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_ulong), ("primary", ctypes.c_int), ("automatic", ctypes.c_int),
        ("noutput", ctypes.c_int), ("x", ctypes.c_int), ("y", ctypes.c_int),
        ("width", ctypes.c_int), ("height", ctypes.c_int),
        ("mwidth", ctypes.c_int), ("mheight", ctypes.c_int), ("outputs", c_ulong_p),
    ]


_SIGNATURES: dict[str, tuple[Any, list[Any]]] = {
    "XInitThreads": (ctypes.c_int, []),
    "XOpenDisplay": (ctypes.c_void_p, [ctypes.c_char_p]),
    "XCloseDisplay": (ctypes.c_int, [ctypes.c_void_p]),
    "XDisplayString": (ctypes.c_char_p, [ctypes.c_void_p]),
    "XDefaultRootWindow": (ctypes.c_ulong, [ctypes.c_void_p]),
    "XDefaultScreen": (ctypes.c_int, [ctypes.c_void_p]),
    "XDisplayWidth": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_int]),
    "XDisplayHeight": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_int]),
    "XConnectionNumber": (ctypes.c_int, [ctypes.c_void_p]),
    "XInternAtom": (ctypes.c_ulong, [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]),
    "XGetAtomName": (ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_ulong]),
    "XFree": (ctypes.c_int, [ctypes.c_void_p]),
    "XGetWindowProperty": (ctypes.c_int, [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_long, ctypes.c_long, ctypes.c_int,
        ctypes.c_ulong, c_ulong_p, ctypes.POINTER(ctypes.c_int), c_ulong_p, c_ulong_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]),
    "XChangeProperty": (ctypes.c_int, [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_int,
    ]),
    "XDeleteProperty": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong]),
    "XGetWindowAttributes": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(XWindowAttributes)]),
    "XQueryTree": (ctypes.c_int, [
        ctypes.c_void_p, ctypes.c_ulong, c_ulong_p, c_ulong_p, ctypes.POINTER(c_ulong_p),
        ctypes.POINTER(ctypes.c_uint),
    ]),
    "XTranslateCoordinates": (ctypes.c_int, [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int), c_ulong_p,
    ]),
    "XSendEvent": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_long, ctypes.POINTER(XEvent)]),
    "XMapRaised": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_ulong]),
    "XSetInputFocus": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]),
    "XFlush": (ctypes.c_int, [ctypes.c_void_p]),
    "XSync": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_int]),
    "XPending": (ctypes.c_int, [ctypes.c_void_p]),
    "XSelectInput": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_long]),
    "XNextEvent": (ctypes.c_int, [ctypes.c_void_p, ctypes.POINTER(XEvent)]),
    "XGetImage": (ctypes.POINTER(XImage), [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_uint,
        ctypes.c_ulong, ctypes.c_int,
    ]),
    "XCreateSimpleWindow": (ctypes.c_ulong, [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int, ctypes.c_uint, ctypes.c_uint,
        ctypes.c_uint, ctypes.c_ulong, ctypes.c_ulong,
    ]),
    "XDestroyWindow": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_ulong]),
    "XSetSelectionOwner": (ctypes.c_int, [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]),
    "XGetSelectionOwner": (ctypes.c_ulong, [ctypes.c_void_p, ctypes.c_ulong]),
    "XGetInputFocus": (ctypes.c_int, [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
    ]),
    "XConvertSelection": (ctypes.c_int, [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong,
    ]),
    "XStringToKeysym": (ctypes.c_ulong, [ctypes.c_char_p]),
    "XKeysymToKeycode": (ctypes.c_ubyte, [ctypes.c_void_p, ctypes.c_ulong]),
    "XDisplayKeycodes": (ctypes.c_int, [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]),
    "XGetKeyboardMapping": (c_ulong_p, [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]),
    "XSetErrorHandler": (ctypes.c_void_p, [ctypes.c_void_p]),
}

_ERROR_HANDLER_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(XErrorEvent))
_lib_lock = threading.Lock()
_libs: dict[str, Any] = {}
_error_handler = None            # live module reference: the GC must never collect the C callback
last_x_error: dict[str, int] = {}  # most recent X protocol error, for diagnostics


def _on_x_error(_display, event) -> int:
    """Non-fatal X error handler: record it and carry on (Xlib's default handler calls ``exit(1)``)."""
    try:
        e = event.contents
        last_x_error.update(
            error_code=int(e.error_code), request_code=int(e.request_code), resourceid=int(e.resourceid)
        )
    except (ValueError, AttributeError):  # pragma: no cover - NULL event
        pass
    return 0


def _find_lib(soname: str, short: str) -> Any:
    for name in (soname, ctypes.util.find_library(short)):
        if not name:
            continue
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    return None


def load_xlib() -> Any:
    """``libX11.so.6`` with prototypes and the non-fatal error handler installed; ``None`` if missing."""
    global _error_handler
    with _lib_lock:
        if "X11" in _libs:
            return _libs["X11"]
        lib = _find_lib("libX11.so.6", "X11")
        if lib is not None:
            for fn, (restype, argtypes) in _SIGNATURES.items():
                f = getattr(lib, fn, None)
                if f is not None:
                    f.restype, f.argtypes = restype, argtypes
            lib.XInitThreads()  # the clipboard owner runs its own Display* in a thread
            _error_handler = _ERROR_HANDLER_TYPE(_on_x_error)
            lib.XSetErrorHandler(ctypes.cast(_error_handler, ctypes.c_void_p))
        _libs["X11"] = lib
        return lib


def load_xrandr() -> Any:
    """``libXrandr.so.2`` (optional, for per-monitor geometry); ``None`` if missing."""
    with _lib_lock:
        if "Xrandr" not in _libs:
            lib = _find_lib("libXrandr.so.2", "Xrandr")
            if lib is not None and hasattr(lib, "XRRGetMonitors"):
                lib.XRRGetMonitors.restype = ctypes.POINTER(XRRMonitorInfo)
                lib.XRRGetMonitors.argtypes = [
                    ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.POINTER(ctypes.c_int)
                ]
                lib.XRRFreeMonitors.restype = None
                lib.XRRFreeMonitors.argtypes = [ctypes.POINTER(XRRMonitorInfo)]
            else:
                lib = None
            _libs["Xrandr"] = lib
        return _libs["Xrandr"]


def destroy_ximage(lib, image) -> None:
    """``XDestroyImage`` is a macro in Xlib: use the exported function if any, else ``f.destroy_image``."""
    fn = getattr(lib, "XDestroyImage", None)
    if fn is not None:
        fn.restype, fn.argtypes = ctypes.c_int, [ctypes.POINTER(XImage)]
        fn(image)
    else:
        image.contents.f.destroy_image(ctypes.cast(image, ctypes.c_void_p))


_xauth_lock = threading.Lock()


def open_display(lib, display: str | None = None, xauthority: str | None = None) -> int:
    """``XOpenDisplay`` honouring ``DISPLAY``; an explicit ``xauthority`` is applied only around the call."""
    name = display.encode() if display else None
    if not xauthority:
        return lib.XOpenDisplay(name) or 0
    with _xauth_lock:
        old = os.environ.get("XAUTHORITY")
        os.environ["XAUTHORITY"] = xauthority
        try:
            return lib.XOpenDisplay(name) or 0
        finally:
            if old is None:
                os.environ.pop("XAUTHORITY", None)
            else:
                os.environ["XAUTHORITY"] = old


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class X11Error(RuntimeError):
    pass


class X11Client:
    """One lazily opened ``Display*`` per instance. Not thread-safe: use it from one thread."""

    def __init__(self, display: str | None = None, xauthority: str | None = None) -> None:
        self.display = display
        self.xauthority = xauthority
        self.lib = None
        self.dpy = 0
        self._atoms: dict[str, int] = {}

    # -- connection --------------------------------------------------------
    @property
    def display_name(self) -> str:
        return self.display or os.environ.get("DISPLAY", "")

    def _open(self) -> int:
        if self.dpy:
            return self.dpy
        lib = load_xlib()
        if lib is None:
            raise X11Error("libX11.so.6 not found")
        if not self.display_name:
            raise X11Error("DISPLAY is not set")
        dpy = open_display(lib, self.display, self.xauthority)
        if not dpy:
            raise X11Error(f"cannot open X display {self.display_name!r} (check DISPLAY/XAUTHORITY)")
        self.lib, self.dpy = lib, dpy
        return dpy

    def close(self) -> None:
        if self.dpy and self.lib is not None:
            self.lib.XCloseDisplay(self.dpy)
        self.dpy = 0
        self._atoms.clear()

    def __del__(self) -> None:  # pragma: no cover - interpreter shutdown order is not deterministic
        try:
            self.close()
        except Exception:
            pass

    def is_available(self) -> tuple[bool, str]:
        try:
            self._open()
            w, h = self.screen_size()
        except X11Error as e:
            return False, str(e)
        return True, f"connected to {self.display_name} ({w}x{h})"

    # -- primitives --------------------------------------------------------
    @property
    def root(self) -> int:
        dpy = self._open()  # sets self.lib
        return self.lib.XDefaultRootWindow(dpy)

    def atom(self, name: str) -> int:
        if name not in self._atoms:
            dpy = self._open()
            self._atoms[name] = self.lib.XInternAtom(dpy, name.encode(), 0)
        return self._atoms[name]

    def atom_name(self, atom: int) -> str:
        if not atom:
            return ""
        dpy = self._open()
        ptr = self.lib.XGetAtomName(dpy, atom)
        if not ptr:
            return ""
        try:
            return ctypes.string_at(ptr).decode("utf-8", errors="replace")
        finally:
            self.lib.XFree(ptr)

    def get_property(self, window: int, name: str, req_type: int = AnyPropertyType) -> tuple[int, Any] | None:
        """``(format, value)``: format 8 -> ``bytes``, 16/32 -> ``list[int]``; ``None`` if unset or on error."""
        dpy = self._open()
        actual_type, actual_format = ctypes.c_ulong(), ctypes.c_int()
        nitems, after, data = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p()
        status = self.lib.XGetWindowProperty(
            dpy, window, self.atom(name), 0, 1 << 20, 0, req_type,
            ctypes.byref(actual_type), ctypes.byref(actual_format), ctypes.byref(nitems),
            ctypes.byref(after), ctypes.byref(data),
        )
        if status != Success or not data.value:
            return None
        try:
            if not actual_type.value:
                return None
            n, fmt = nitems.value, actual_format.value
            if fmt == 8:
                return 8, ctypes.string_at(data.value, n)
            ctype = ctypes.c_ushort if fmt == 16 else ctypes.c_ulong  # format 32 is a C long array
            return fmt, list((ctype * n).from_address(data.value))
        finally:
            self.lib.XFree(data)

    def _cardinals(self, window: int, name: str) -> list[int]:
        got = self.get_property(window, name)
        return got[1] if got and got[0] == 32 else []

    def _cardinal(self, window: int, name: str) -> int | None:
        values = self._cardinals(window, name)
        return int(values[0]) if values else None

    def _text(self, window: int, name: str) -> str:
        got = self.get_property(window, name)
        if not got or got[0] != 8:
            return ""
        raw = got[1]
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1")

    def _send_client_message(self, window: int, message: str, data: list[int]) -> None:
        ev = XEvent()
        ev.xclient.type = ClientMessage
        ev.xclient.send_event = 1
        ev.xclient.window = window
        ev.xclient.message_type = self.atom(message)
        ev.xclient.format = 32
        for i, v in enumerate(data[:5]):
            ev.xclient.data.l[i] = v if v < 1 << 63 else v - (1 << 64)
        self.lib.XSendEvent(
            self._open(), self.root, 0, SubstructureRedirectMask | SubstructureNotifyMask, ctypes.byref(ev)
        )

    # -- reads -------------------------------------------------------------
    def wm_name(self) -> str | None:
        """Name of the EWMH window manager (``Xfwm4``, ``Mutter (Muffin)``, ``Marco``, ``i3``...)."""
        check = self._cardinal(self.root, "_NET_SUPPORTING_WM_CHECK")
        if not check:
            return None
        if self._cardinal(check, "_NET_SUPPORTING_WM_CHECK") not in (None, check):
            return None  # stale property left by a dead WM
        return self._text(check, "_NET_WM_NAME") or self._text(check, "WM_NAME") or None

    def screen_size(self) -> tuple[int, int]:
        dpy = self._open()
        scr = self.lib.XDefaultScreen(dpy)
        return int(self.lib.XDisplayWidth(dpy, scr)), int(self.lib.XDisplayHeight(dpy, scr))

    def monitors(self) -> list[dict]:
        """Active monitors (RandR 1.5 ``XRRGetMonitors``); one screen-sized monitor as fallback."""
        dpy = self._open()
        xrandr = load_xrandr()
        if xrandr is not None:
            count = ctypes.c_int()
            mons = xrandr.XRRGetMonitors(dpy, self.root, 1, ctypes.byref(count))
            if mons:
                try:
                    out = [
                        {
                            "name": self.atom_name(m.name) or f"monitor-{i}",
                            "x": m.x, "y": m.y, "width": m.width, "height": m.height,
                            "primary": bool(m.primary),
                        }
                        for i, m in enumerate(mons[: count.value])
                        if m.width > 0 and m.height > 0
                    ]
                finally:
                    xrandr.XRRFreeMonitors(mons)
                if out:
                    return out
        w, h = self.screen_size()
        return [{"name": "screen", "x": 0, "y": 0, "width": w, "height": h, "primary": True}]

    def desktop_names(self) -> list[str]:
        got = self.get_property(self.root, "_NET_DESKTOP_NAMES")
        return parse_desktop_names(got[1]) if got and got[0] == 8 else []

    def _current_desktop(self) -> int:
        return self._cardinal(self.root, "_NET_CURRENT_DESKTOP") or 0

    def current_workspace(self) -> str:
        return desktop_label(self._current_desktop(), self.desktop_names())

    def active_window_id(self) -> str | None:
        xid = self._cardinal(self.root, "_NET_ACTIVE_WINDOW")
        return format_xid(xid) if xid else None

    def _window_types(self, xid: int) -> set[str]:
        return {self.atom_name(a) for a in self._cardinals(xid, "_NET_WM_WINDOW_TYPE")}

    def frame_extents(self, window_id: str) -> tuple[int, ...] | None:
        """``_NET_FRAME_EXTENTS`` (left, right, top, bottom) of a window; ``None`` if unset or unreadable."""
        try:
            values = self._cardinals(parse_xid(window_id), "_NET_FRAME_EXTENTS")
        except (ValueError, X11Error):
            return None
        return tuple(int(v) for v in values) if len(values) == 4 else None

    def gtk_frame_extents(self, window_id: str) -> tuple[int, ...] | None:
        """``_GTK_FRAME_EXTENTS`` (left, right, top, bottom): the client side shadow inside a CSD window."""
        try:
            values = self._cardinals(parse_xid(window_id), "_GTK_FRAME_EXTENTS")
        except (ValueError, X11Error):
            return None
        return tuple(int(v) for v in values) if len(values) == 4 else None

    def _geometry(self, xid: int) -> tuple[int, int, int, int, bool] | None:
        """``(root_x, root_y, w, h, viewable)``; ``None`` if the window is gone."""
        dpy = self._open()
        attrs = XWindowAttributes()
        if not self.lib.XGetWindowAttributes(dpy, xid, ctypes.byref(attrs)):
            return None
        rx, ry, child = ctypes.c_int(), ctypes.c_int(), ctypes.c_ulong()
        # real root position even under reparenting WMs (xfwm4, muffin, marco...)
        if not self.lib.XTranslateCoordinates(
            dpy, xid, attrs.root, 0, 0, ctypes.byref(rx), ctypes.byref(ry), ctypes.byref(child)
        ):
            return None
        return rx.value, ry.value, attrs.width, attrs.height, attrs.map_state == IsViewable

    def _window(self, xid: int, names: list[str], monitors: list[dict]) -> Window | None:
        if self._window_types(xid) & SKIP_WINDOW_TYPES:
            return None
        geo = self._geometry(xid)
        if geo is None:
            return None
        x, y, w, h, viewable = geo
        states = {self.atom_name(a) for a in self._cardinals(xid, "_NET_WM_STATE")}
        class_raw = self.get_property(xid, "WM_CLASS")
        parent = next(iter(self._cardinals(xid, "WM_TRANSIENT_FOR")), 0)
        return Window(
            id=format_xid(xid),
            pid=self._cardinal(xid, "_NET_WM_PID") or 0,
            app=parse_wm_class(class_raw[1]) if class_raw and class_raw[0] == 8 else "",
            title=self._text(xid, "_NET_WM_NAME") or self._text(xid, "WM_NAME"),
            workspace=desktop_label(self._cardinal(xid, "_NET_WM_DESKTOP"), names),
            on_screen=viewable and "_NET_WM_STATE_HIDDEN" not in states,
            rect=global_rect(x, y, w, h, monitors) if w > 0 and h > 0 else None,
            modal="_NET_WM_STATE_MODAL" in states,
            transient_for=format_xid(parent) if parent and parent != self.root else None,
        )

    def completion_popups(self, window_id: str) -> list[tuple[int, int, int, int]]:
        """Root ``(x, y, w, h)`` of the mapped popups of type COMBO (entry completion, list of a combo box) that
        a window has open. They are override-redirect, so no client list has them."""
        owner = parse_xid(window_id)
        return self._popup_rects(lambda xid: next(iter(self._cardinals(xid, "WM_TRANSIENT_FOR")), 0) == owner
                                 and "_NET_WM_WINDOW_TYPE_COMBO" in self._window_types(xid))

    def app_popups(self, pid: int) -> list[tuple[int, int, int, int]]:
        """Root ``(x, y, w, h)`` of every mapped popup (menu, popover, tooltip) of a process."""
        return self._popup_rects(lambda xid: next(iter(self._cardinals(xid, "_NET_WM_PID")), 0) == pid)

    def _popup_rects(self, wanted) -> list[tuple[int, int, int, int]]:
        dpy = self._open()
        root, parent, count = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_uint()
        children = c_ulong_p()
        if not self.lib.XQueryTree(dpy, self.root, ctypes.byref(root), ctypes.byref(parent), ctypes.byref(children),
                                   ctypes.byref(count)) or not children:
            return []
        xids = children[:count.value]
        self.lib.XFree(children)
        out = []
        for xid in xids:
            attrs = XWindowAttributes()
            if not (self.lib.XGetWindowAttributes(dpy, xid, ctypes.byref(attrs)) and attrs.override_redirect
                    and attrs.map_state == IsViewable):
                continue
            if wanted(xid) and (geo := self._geometry(xid)):
                out.append(geo[:4])
        return out

    def list_windows_stacking(self) -> list[Window]:
        """Managed windows bottom-to-top (``_NET_CLIENT_LIST_STACKING``, else ``_NET_CLIENT_LIST``)."""
        root = self.root
        xids = self._cardinals(root, "_NET_CLIENT_LIST_STACKING") or self._cardinals(root, "_NET_CLIENT_LIST")
        names, monitors = self.desktop_names(), self.monitors()
        out = []
        for xid in xids:
            win = self._window(int(xid), names, monitors)
            if win is not None:
                out.append(win)
        return out

    def list_windows(self) -> list[Window]:
        active = self.active_window_id()
        windows = self.list_windows_stacking()
        for w in windows:
            w.focused = w.id == active
        return windows

    def active_window(self) -> Window | None:
        active = self.active_window_id()
        if not active:
            return None
        win = self._window(parse_xid(active), self.desktop_names(), self.monitors())
        if win is not None:
            win.focused = True
        return win

    # -- actions -----------------------------------------------------------
    @staticmethod
    def _bad_id(action: str, window_id: str) -> ActionResult:
        return ActionResult(
            ok=False, action=action, code="window_not_found", message=f"{window_id!r} is not an X window id."
        )

    def focus_window(self, window_id: str) -> ActionResult:
        try:
            xid = parse_xid(window_id)
        except ValueError:
            return self._bad_id("focus_window", window_id)
        try:
            if self._geometry(xid) is None:
                return ActionResult(
                    ok=False, action="focus_window", code="window_not_found",
                    message=f"X window {window_id} does not exist.",
                )
            desktop = self._cardinal(xid, "_NET_WM_DESKTOP")
            if desktop is not None and desktop != STICKY_DESKTOP and desktop != self._current_desktop():
                self._send_client_message(self.root, "_NET_CURRENT_DESKTOP", [desktop, CurrentTime])
            self._send_client_message(xid, "_NET_ACTIVE_WINDOW", [2, CurrentTime, 0])  # 2 = pager
            self.lib.XMapRaised(self.dpy, xid)
            if self.wm_name() is None:  # no EWMH WM to honour _NET_ACTIVE_WINDOW
                self.lib.XSetInputFocus(self.dpy, xid, RevertToParent, CurrentTime)
            self.lib.XFlush(self.dpy)
        except X11Error as e:
            return ActionResult(ok=False, action="focus_window", code="focus_failed", message=str(e))
        return ActionResult(
            ok=True, action="focus_window", message=f"Focused {window_id}", data={"window": window_id}
        )

    def fit_window(self, window_id: str, timeout_s: float = 1.0) -> str:
        """Bring a window hanging off the screen back inside; returns the warning for the caller, or ``""``."""
        try:
            xid = parse_xid(window_id)
            geo = self._geometry(xid)
            if geo is None or not geo[4]:
                return ""
            ext = self._cardinals(xid, "_NET_FRAME_EXTENTS")
            left, right, top, bottom = ext if len(ext) == 4 else (0, 0, 0, 0)
            monitors = [(m["x"], m["y"], m["width"], m["height"]) for m in self.monitors()]

            def frame(g: tuple) -> tuple:
                return (g[0] - left, g[1] - top, g[2] + left + right, g[3] + top + bottom)

            if not geometry.off_screen(frame(geo), monitors):
                return ""
            area = monitors[geometry.best_monitor(frame(geo), monitors)]
            work = self._cardinals(self.root, "_NET_WORKAREA")
            i = 4 * self._current_desktop()
            if len(work) >= i + 4:  # leave the panels uncovered
                x, y = max(area[0], work[i]), max(area[1], work[i + 1])
                w = min(area[0] + area[2], work[i] + work[i + 2]) - x
                h = min(area[1] + area[3], work[i + 1] + work[i + 3]) - y
                if w > 0 and h > 0:
                    area = (x, y, w, h)
            fx, fy, fw, fh = geometry.fit_box(frame(geo), area)
            # gravity 10 (static: x,y are the client's), x/y/w/h present, source 2 = pager
            self._send_client_message(xid, "_NET_MOVERESIZE_WINDOW", [
                10 | 0xF << 8 | 2 << 12, int(fx + left), int(fy + top),
                int(fw - left - right), int(fh - top - bottom)])
            self.lib.XFlush(self.dpy)
            deadline = time.monotonic() + timeout_s
            while True:
                now = self._geometry(xid)
                if now is not None and not geometry.off_screen(frame(now), monitors):
                    return geometry.MOVED
                if time.monotonic() >= deadline:
                    return geometry.STUCK
                time.sleep(0.02)
        except (ValueError, X11Error):
            return ""

    def move_window(self, window_id: str, workspace: str, follow: bool = False) -> ActionResult:
        try:
            xid = parse_xid(window_id)
        except ValueError:
            return self._bad_id("move_window", window_id)
        try:
            names = self.desktop_names()
            idx = resolve_workspace_index(workspace, names)
            count = self._cardinal(self.root, "_NET_NUMBER_OF_DESKTOPS")
            if idx != STICKY_DESKTOP and count is not None and idx >= count:
                return ActionResult(
                    ok=False, action="move_window", code="invalid_workspace",
                    message=f"Workspace {workspace!r} does not exist ({count} desktops).",
                )
            if self._geometry(xid) is None:
                return ActionResult(
                    ok=False, action="move_window", code="window_not_found",
                    message=f"X window {window_id} does not exist.",
                )
            self._send_client_message(xid, "_NET_WM_DESKTOP", [idx, 2])
            if follow and idx != STICKY_DESKTOP:
                self._send_client_message(self.root, "_NET_CURRENT_DESKTOP", [idx, CurrentTime])
                self._send_client_message(xid, "_NET_ACTIVE_WINDOW", [2, CurrentTime, 0])
            self.lib.XFlush(self.dpy)
        except ValueError as e:
            return ActionResult(ok=False, action="move_window", code="invalid_workspace", message=str(e))
        except X11Error as e:
            return ActionResult(ok=False, action="move_window", code="move_failed", message=str(e))
        label = desktop_label(idx, names)
        return ActionResult(
            ok=True, action="move_window", message=f"Moved {window_id} to workspace {label}",
            data={"window": window_id, "workspace": label},
        )

    def toggle_maximize(self, window_id: str) -> ActionResult:
        """EWMH ``_NET_WM_STATE`` toggle of MAXIMIZED_VERT+HORZ (xfwm4, muffin, marco, openbox, kwin-x11...)."""
        try:
            xid = parse_xid(window_id)
        except ValueError:
            return self._bad_id("toggle_maximize", window_id)
        try:
            if self._geometry(xid) is None:
                return ActionResult(
                    ok=False, action="toggle_maximize", code="window_not_found",
                    message=f"X window {window_id} does not exist.",
                )
            if self.wm_name() is None:
                return ActionResult(
                    ok=False, action="toggle_maximize", code="not_supported",
                    message="No EWMH window manager to honour _NET_WM_STATE.",
                )
            before = {self.atom_name(a) for a in self._cardinals(xid, "_NET_WM_STATE")}
            maximized = {"_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ"} <= before
            self._send_client_message(xid, "_NET_WM_STATE", [
                NET_WM_STATE_TOGGLE, self.atom("_NET_WM_STATE_MAXIMIZED_VERT"),
                self.atom("_NET_WM_STATE_MAXIMIZED_HORZ"), 2, 0])  # 2 = pager/tool source
            self.lib.XFlush(self.dpy)
        except X11Error as e:
            return ActionResult(ok=False, action="toggle_maximize", code="maximize_failed", message=str(e))
        state = "restored" if maximized else "maximized"
        return ActionResult(ok=True, action="toggle_maximize", message=f"Toggled maximize on {window_id} ({state})",
                            data={"window": window_id, "maximized": not maximized})

    # -- capture -----------------------------------------------------------
    def grab_region_png(self, x: int, y: int, w: int, h: int) -> bytes:
        """PNG of a root-window region (clipped to the screen), entirely in memory."""
        dpy = self._open()
        sw, sh = self.screen_size()
        region = clip_region(x, y, w, h, sw, sh)
        if region is None:
            raise X11Error(f"region {x},{y} {w}x{h} is outside the {sw}x{sh} screen")
        rx, ry, rw, rh = region
        image = self.lib.XGetImage(dpy, self.root, rx, ry, rw, rh, ALL_PLANES, ZPixmap)
        if not image:
            raise X11Error(f"XGetImage failed for {rx},{ry} {rw}x{rh}")
        try:
            img = image.contents
            raw = ctypes.string_at(img.data, img.bytes_per_line * img.height)
            rgb = ximage_to_rgb(
                raw, img.width, img.height, img.bits_per_pixel, img.bytes_per_line,
                img.red_mask, img.green_mask, img.blue_mask, img.byte_order,
            )
        finally:
            destroy_ximage(self.lib, image)
        return encode_rgb_png(rw, rh, rgb)
