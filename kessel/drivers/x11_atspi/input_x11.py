"""Safe X11 input: AT-SPI2 actions first, ``libXtst`` keys/pointer and an ephemeral clipboard only in foreground.

Every keyboard or pointer fallback requires ``delivery_mode == "foreground"`` and, when it targets a
field, verified focus (AT-SPI ``FOCUSED`` + EWMH active window of the same PID + same title).
Unicode or multi-line text is pasted through ``CLIPBOARD`` (served by ``xclip``/``xsel`` if present,
else by a short-lived ``libX11`` owner thread) and the previous clipboard text is put back afterwards.
The owner thread keeps answering until the application stops asking: Chromium asks again after it has
the text, and a paste whose later requests go unanswered is lost.
Importable without an X server, ``gi`` or ``PIL``.
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import os
import re
import select
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator

from ...core.types import ActionResult, Element
from ..linux_common.atspi import same_title
from ..linux_common.atspi_actions import (
    ATSPI_ERRORS,
    do_action,
    element_ref,
    grab_atspi_focus,
    has_atspi_focus,
    norm_text,
    read_element_text,
    top_window_name,
    is_writable_web_field,
    try_set_text_contents,
)
from .x11 import (
    XA_ATOM,
    CurrentTime,
    X11Client,
    X11Error,
    XEvent,
    _find_lib,
    load_xlib,
    open_display,
)

PASTE_POLL = 0.35     # seconds to wait for the pasted text to show up in the field
PASTE_GRACE = 0.12    # extra wait before restoring the clipboard when the paste was not seen
SERVE_WAIT = 5.0      # max wait for the read after Ctrl+V: an app still working through earlier keys is late
PASTE_QUIET = 0.15    # s without requests, once the text was read, before the previous clipboard goes back
PASTE_LIMIT = 1.0     # s after that, at most, even if the application never stops asking
CLIENT_SHIFT = 21     # X window ids: the bits above these name the client that made them (server default)
SAVE_TIMEOUT = 0.35   # max wait for the current CLIPBOARD owner to answer
CLICK_GAP = 0.02
TOOL_TIMEOUT = 1.5

# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

X11_MODIFIERS = {
    "ctrl": "Control_L", "control": "Control_L",
    "shift": "Shift_L",
    "alt": "Alt_L", "option": "Alt_L",
    "super": "Super_L", "meta": "Super_L", "win": "Super_L", "cmd": "Super_L", "logo": "Super_L",
}

X11_SPECIAL_KEYS = {
    "return": "Return", "enter": "Return",
    "escape": "Escape", "esc": "Escape",
    "tab": "Tab",
    "backspace": "BackSpace",
    "space": "space",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right",
    "delete": "Delete", "del": "Delete",
    "insert": "Insert",
    "home": "Home", "end": "End",
    "pageup": "Prior", "pgup": "Prior", "prior": "Prior",
    "pagedown": "Next", "pgdn": "Next", "next": "Next",
    "plus": "plus", "minus": "minus",
    "menu": "Menu", "print": "Print",
    **{f"f{i}": f"F{i}" for i in range(1, 25)},
}

BUTTONS = {"left": 1, "middle": 2, "right": 3}
SCROLL_BUTTONS = {"up": 4, "down": 5, "left": 6, "right": 7}

_KEYSYM = re.compile(r"^[A-Za-z0-9_]+$")


def _main_keysym(token: str, combo: str) -> str:
    low = token.casefold()
    if low in X11_SPECIAL_KEYS:
        return X11_SPECIAL_KEYS[low]
    if len(token) == 1 and token.isprintable() and not token.isspace():
        return token
    if _KEYSYM.match(token):  # raw keysym name such as XF86AudioPlay or KP_Enter
        return token
    raise ValueError(f"unknown key {token!r} in {combo!r}")


def parse_x11_combo(combo: str) -> tuple[list[str], str]:
    """``"ctrl+shift+s"`` -> ``(["Control_L", "Shift_L"], "s")``; ``ValueError`` when malformed."""
    if not isinstance(combo, str) or not combo.strip():
        raise ValueError("empty key combo")
    tokens = [t.strip() for t in combo.strip().split("+")]
    if any(not t for t in tokens):
        raise ValueError(f"malformed key combo {combo!r}")
    *mods, key = tokens
    held: list[str] = []
    for m in mods:
        name = X11_MODIFIERS.get(m.casefold())
        if name is None:
            raise ValueError(f"unknown modifier {m!r} in {combo!r}")
        if name in held:
            raise ValueError(f"repeated modifier {m!r} in {combo!r}")
        held.append(name)
    if key.casefold() in X11_MODIFIERS:
        raise ValueError(f"key combo {combo!r} has no non-modifier key")
    return held, _main_keysym(key, combo)


def needs_clipboard_paste(text: str) -> bool:
    """Newlines (would act as Enter) or anything outside printable ASCII: paste instead of typing."""
    return any(c in "\r\n" or not (" " <= c <= "~") for c in str(text))


def _fail(action: str, code: str, message: str, delivery_mode: str, **extra) -> ActionResult:
    return ActionResult(ok=False, action=action, code=code, message=message, delivery_mode=delivery_mode, **extra)


def _foreground_required(action: str, delivery_mode: str, what: str) -> ActionResult:
    return _fail(
        action, "foreground_required",
        f"{what} sends real input events; retry with delivery_mode='foreground'.", delivery_mode,
    )


# ---------------------------------------------------------------------------
# XTest
# ---------------------------------------------------------------------------


def load_xtst():
    """``libXtst.so.6`` with prototypes; ``None`` if missing."""
    lib = _find_lib("libXtst.so.6", "Xtst")
    if lib is None:
        return None
    ip = ctypes.POINTER(ctypes.c_int)
    lib.XTestQueryExtension.restype = ctypes.c_int
    lib.XTestQueryExtension.argtypes = [ctypes.c_void_p, ip, ip, ip, ip]
    lib.XTestFakeMotionEvent.restype = ctypes.c_int
    lib.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
    lib.XTestFakeButtonEvent.restype = ctypes.c_int
    lib.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    lib.XTestFakeKeyEvent.restype = ctypes.c_int
    lib.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    return lib


# keysym level inside a keycode's XGetKeyboardMapping row -> extra modifiers to hold
_LEVEL_MODS = {0: (), 1: ("Shift_L",), 4: ("ISO_Level3_Shift",), 5: ("Shift_L", "ISO_Level3_Shift")}


class XTestClient:
    """Fake input through the XTEST extension, on the X11 client's ``Display*``.

    Keys are looked up in the server's live keymap (``XGetKeyboardMapping``), so typing works on a
    ``us`` Bot Screen and on an ``es`` desktop alike (Shift and AltGr levels included).
    """

    def __init__(self, x11: X11Client | None = None) -> None:
        self.x11 = x11 or X11Client()
        self.lib = None
        self._keymap: dict[int, tuple[int, tuple[str, ...]]] | None = None

    def _dpy(self) -> int:
        dpy = self.x11._open()
        if self.lib is None:
            self.lib = load_xtst()
            if self.lib is None:
                raise X11Error("libXtst.so.6 not found")
        return dpy

    def is_available(self) -> tuple[bool, str]:
        try:
            dpy = self._dpy()
        except X11Error as e:
            return False, str(e)
        ev, err, major, minor = (ctypes.c_int() for _ in range(4))
        if not self.lib.XTestQueryExtension(
            dpy, ctypes.byref(ev), ctypes.byref(err), ctypes.byref(major), ctypes.byref(minor)
        ):
            return False, "XTEST extension not available on this X server"
        return True, f"XTEST {major.value}.{minor.value}"

    def _flush(self) -> None:
        self.x11.lib.XFlush(self.x11.dpy)

    # -- pointer -----------------------------------------------------------
    def move_pointer(self, x: float, y: float) -> None:
        dpy = self._dpy()
        self.lib.XTestFakeMotionEvent(dpy, -1, int(round(x)), int(round(y)), 0)
        self._flush()

    def _button(self, number: int, count: int = 1) -> None:
        dpy = self._dpy()
        for i in range(max(1, int(count))):
            if i:
                time.sleep(CLICK_GAP)
            self.lib.XTestFakeButtonEvent(dpy, number, 1, 0)
            self.lib.XTestFakeButtonEvent(dpy, number, 0, 0)
            self._flush()

    def click_button(self, button: str, count: int = 1) -> None:
        if button not in BUTTONS:
            raise ValueError(f"unknown button {button!r}")
        self._button(BUTTONS[button], count)

    def scroll(self, direction: str, amount: int = 3) -> None:
        if direction not in SCROLL_BUTTONS:
            raise ValueError(f"unknown scroll direction {direction!r}")
        self._button(SCROLL_BUTTONS[direction], amount)

    # -- keyboard ----------------------------------------------------------
    def keymap(self) -> dict[int, tuple[int, tuple[str, ...]]]:
        """keysym -> ``(keycode, modifiers)`` at the lowest level that produces it."""
        if self._keymap is not None:
            return self._keymap
        dpy, lib = self._dpy(), self.x11.lib
        lo, hi = ctypes.c_int(), ctypes.c_int()
        lib.XDisplayKeycodes(dpy, ctypes.byref(lo), ctypes.byref(hi))
        count, per = hi.value - lo.value + 1, ctypes.c_int()
        syms = lib.XGetKeyboardMapping(dpy, lo.value, count, ctypes.byref(per))
        out: dict[int, tuple[int, tuple[str, ...]]] = {}
        if syms:
            try:
                for level in sorted(_LEVEL_MODS):
                    if level >= per.value:
                        continue
                    for k in range(count):
                        sym = syms[k * per.value + level]
                        if sym and sym not in out:
                            out[sym] = (lo.value + k, _LEVEL_MODS[level])
            finally:
                lib.XFree(syms)
        self._keymap = out
        return out

    def _keysym(self, name: str) -> int:
        if len(name) == 1 and " " <= name <= "~":
            return ord(name)  # Latin-1 keysyms equal the code point
        sym = self.x11.lib.XStringToKeysym(name.encode())
        if not sym:
            raise ValueError(f"unknown keysym {name!r}")
        return sym

    def _resolve(self, name: str) -> tuple[int, tuple[str, ...]]:
        sym = self._keysym(name)
        hit = self.keymap().get(sym)
        if hit is None and len(name) == 1 and name.isalpha():  # "A" for a combo: same key as "a"
            hit = self.keymap().get(self._keysym(name.lower()))
            hit = (hit[0], ("Shift_L",)) if hit else None
        if hit is None:
            code = self.x11.lib.XKeysymToKeycode(self.x11.dpy, sym)
            if not code:
                raise ValueError(f"key {name!r} is not in the current X keymap")
            hit = (code, ())
        return hit

    def _key(self, code: int, down: bool) -> None:
        self.lib.XTestFakeKeyEvent(self.x11.dpy, code, 1 if down else 0, 0)

    def _tap(self, code: int, mods: list[int]) -> None:
        for m in mods:
            self._key(m, True)
        self._key(code, True)
        self._key(code, False)
        for m in reversed(mods):
            self._key(m, False)
        self._flush()

    def _plan(self, mod_names: list[str], key: str) -> tuple[int, list[int]]:
        code, level_mods = self._resolve(key)
        names = list(mod_names) + [m for m in level_mods if m not in mod_names]
        return code, [self._resolve(n)[0] for n in names]

    def send_combo(self, combo: str) -> None:
        mods, key = parse_x11_combo(combo)
        self._dpy()
        code, mod_codes = self._plan(mods, key)
        self._tap(code, mod_codes)

    def type_ascii(self, text: str) -> None:
        """Type printable ASCII; ``ValueError`` before sending anything if a char is not typeable."""
        if any(not (" " <= c <= "~") for c in text):
            raise ValueError("type_ascii only types printable ASCII")
        self._dpy()
        plan = [self._plan([], c) for c in text]
        for code, mods in plan:
            self._tap(code, mods)


# ---------------------------------------------------------------------------
# Ephemeral CLIPBOARD
# ---------------------------------------------------------------------------

TEXT_TARGETS = ("UTF8_STRING", "text/plain;charset=utf-8", "STRING", "TEXT", "text/plain")
SelectionClear, SelectionRequest, SelectionNotify = 29, 30, 31
PropModeReplace, PropModeAppend = 0, 2
PropertyNotify, PropertyNewValue, PropertyChangeMask = 28, 0, 1 << 22
RICH_TIMEOUT = 3.0  # s without progress while saving images/files
CHUNK = 192 * 1024  # bytes per XChangeProperty: under the request limit of any server
_META_TARGETS = ("TARGETS", "TIMESTAMP", "MULTIPLE", "SAVE_TARGETS", "DELETE")
_UNIT = {8: 1, 16: ctypes.sizeof(ctypes.c_short), 32: ctypes.sizeof(ctypes.c_long)}  # Xlib's client-side sizes

#: A clipboard that is more than text: ``{target: (type name, format, bytes)}``.
Rich = dict


class _XPropertyEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("serial", ctypes.c_ulong), ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p), ("window", ctypes.c_ulong), ("atom", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("state", ctypes.c_int)]


def wanted_targets(names: list[str]) -> list[str]:
    """Targets worth saving, or ``[]`` when the clipboard is just text (the text path handles that).

    With a PNG on offer the other image formats are conversions of it, often huge: they are left out.
    """
    if not any("/" in n and not n.startswith("text/plain") for n in names):
        return []
    png = "image/png" in names
    return [n for n in names if n not in _META_TARGETS
            and not (png and n != "image/png" and n.startswith("image/"))]


def _atom_name(lib, dpy, atom: int) -> str:
    ptr = lib.XGetAtomName(dpy, atom)
    if not ptr:
        return ""
    try:
        return ctypes.string_at(ptr).decode("latin-1")
    finally:
        lib.XFree(ptr)


def _take_property(lib, dpy, win, prop) -> tuple[int, int, bytes] | None:
    """Read and delete a property: ``(type atom, format, bytes)``."""
    actual_type, actual_format = ctypes.c_ulong(), ctypes.c_int()
    nitems, after, data = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p()
    status = lib.XGetWindowProperty(
        dpy, win, prop, 0, 1 << 28, 1, 0, ctypes.byref(actual_type), ctypes.byref(actual_format),
        ctypes.byref(nitems), ctypes.byref(after), ctypes.byref(data),
    )
    if status != 0 or not actual_type.value:
        return None
    try:
        size = nitems.value * _UNIT.get(actual_format.value, 1)
        raw = ctypes.string_at(data.value, size) if data.value and size else b""
    finally:
        if data.value:
            lib.XFree(data)
    return actual_type.value, actual_format.value, raw


def _next_event(lib, dpy, ev, deadline: float) -> bool:
    while not lib.XPending(dpy):
        if time.monotonic() >= deadline:
            return False
        select.select([lib.XConnectionNumber(dpy)], [], [], 0.02)
    lib.XNextEvent(dpy, ctypes.byref(ev))
    return True


def _convert(lib, dpy, win, clipboard, target, prop) -> tuple[int, int, bytes] | None:
    """One target of the clipboard, following ``INCR`` transfers (anything over ~256 KB)."""
    ev = XEvent()
    lib.XConvertSelection(dpy, clipboard, target, prop, win, CurrentTime)
    lib.XFlush(dpy)
    deadline = time.monotonic() + RICH_TIMEOUT
    while True:
        if not _next_event(lib, dpy, ev, deadline):
            return None
        if ev.type == SelectionNotify and ev.xselection.requestor == win and ev.xselection.target == target:
            break
    if not ev.xselection.property:
        return None
    got = _take_property(lib, dpy, win, prop)
    if got is None or got[0] != lib.XInternAtom(dpy, b"INCR", 0):
        return got
    chunks: list[bytes] = []
    kind = fmt = 0
    deadline = time.monotonic() + RICH_TIMEOUT
    while _next_event(lib, dpy, ev, deadline):
        if ev.type != PropertyNotify:
            continue
        change = ctypes.cast(ctypes.byref(ev), ctypes.POINTER(_XPropertyEvent)).contents
        if change.atom != prop or change.state != PropertyNewValue:
            continue
        part = _take_property(lib, dpy, win, prop)
        if part is None:
            continue  # notice for a chunk already taken
        if not part[2]:
            return kind, fmt, b"".join(chunks)
        kind, fmt = part[0], part[1]
        chunks.append(part[2])
        deadline = time.monotonic() + RICH_TIMEOUT
    return None


class _SelectionOwner(threading.Thread):
    """Owns ``CLIPBOARD`` on its own ``Display*`` and answers ``SelectionRequest`` until stopped or replaced."""

    def __init__(self, lib, display: str | None, xauthority: str | None, text: str | Rich) -> None:
        super().__init__(name="kessel-x11-clipboard", daemon=True)
        self.lib, self.display, self.xauthority, self.text = lib, display, xauthority, text
        self.ready = threading.Event()
        self.served = threading.Event()  # the focused application got the data
        self.ok = False
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._hand_back, self._due = None, 0.0

    def hand_back(self, restore) -> None:
        """Keep answering and, once requests stop for ``PASTE_QUIET``, call ``restore`` from this thread."""
        with self._lock:
            self._hand_back, self._due = restore, time.monotonic() + PASTE_LIMIT

    def take_back(self) -> bool:
        """Cancel :meth:`hand_back`; ``False`` if it already ran or someone else copied."""
        with self._lock:
            pending, self._hand_back = self._hand_back, None
        return pending is not None

    def stop(self, timeout: float = 1.0) -> None:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout)

    def run(self) -> None:
        lib = self.lib
        dpy = open_display(lib, self.display, self.xauthority)
        if not dpy:
            self.ready.set()
            return
        win = 0
        try:
            def atom(name: str) -> int:
                return lib.XInternAtom(dpy, name.encode(), 0)

            clipboard, targets = atom("CLIPBOARD"), atom("TARGETS")
            rich = self.text if isinstance(self.text, dict) else {}
            rich_atoms = {atom(n): n for n in rich}
            text_atoms = {} if rich else {atom(n): n for n in TEXT_TARGETS}
            offered = [*rich_atoms, *text_atoms]
            utf8, string = atom("UTF8_STRING"), atom("STRING")
            win = lib.XCreateSimpleWindow(dpy, lib.XDefaultRootWindow(dpy), 0, 0, 1, 1, 0, 0, 0)
            lib.XSetSelectionOwner(dpy, clipboard, win, CurrentTime)
            self.ok = lib.XGetSelectionOwner(dpy, clipboard) == win
            focus, revert = ctypes.c_ulong(), ctypes.c_int()
            lib.XGetInputFocus(dpy, ctypes.byref(focus), ctypes.byref(revert))
            client = focus.value >> CLIENT_SHIFT  # 0 (no focus, or the root window): any reader counts
            self.ready.set()
            if not self.ok:
                return
            fd, ev = lib.XConnectionNumber(dpy), XEvent()
            last = 0.0
            while True:
                if not lib.XPending(dpy):
                    if self._stop_event.is_set():
                        return  # only with nothing queued: a request already sent gets its answer
                    now = time.monotonic()
                    if self._hand_back and (now - last >= PASTE_QUIET or now >= self._due):
                        with self._lock:
                            restore, self._hand_back = self._hand_back, None
                            if restore:
                                restore()
                                lib.XSync(dpy, 0)  # queue what was sent here before the clipboard moved
                                self._stop_event.set()
                        continue
                    select.select([fd], [], [], 0.02)
                    continue
                lib.XNextEvent(dpy, ctypes.byref(ev))
                if ev.type == SelectionClear:
                    with self._lock:
                        self._hand_back = None  # someone else copied: it is their clipboard now
                    return
                if ev.type != SelectionRequest:
                    continue
                req = ev.xselectionrequest
                prop = req.property or req.target  # obsolete clients pass None
                theirs = not client or req.requestor >> CLIENT_SHIFT == client  # not a clipboard manager
                if theirs:
                    last = time.monotonic()
                if req.target == targets:
                    supported = (ctypes.c_ulong * (len(offered) + 1))(targets, *offered)
                    lib.XChangeProperty(dpy, req.requestor, prop, XA_ATOM, 32, PropModeReplace,
                                        supported, len(supported))
                elif req.target in rich_atoms:
                    kind_name, fmt, data = rich[rich_atoms[req.target]]
                    unit, kind = _UNIT.get(fmt, 1), atom(kind_name)
                    for at in range(0, max(len(data), 1), CHUNK):  # appending needs no INCR handshake
                        chunk = data[at:at + CHUNK]
                        lib.XChangeProperty(dpy, req.requestor, prop, kind, fmt,
                                            PropModeAppend if at else PropModeReplace, chunk, len(chunk) // unit)
                    if theirs:
                        self.served.set()
                elif req.target in text_atoms:
                    if req.target == string:
                        data, kind = self.text.encode("latin-1", "replace"), string
                    else:  # UTF8_STRING / TEXT answer as UTF8_STRING; mime targets as themselves
                        data = self.text.encode()
                        kind = utf8 if text_atoms[req.target] in ("UTF8_STRING", "TEXT") else req.target
                    lib.XChangeProperty(dpy, req.requestor, prop, kind, 8, PropModeReplace, data, len(data))
                    if theirs:
                        self.served.set()
                else:
                    prop = 0  # refuse unknown targets
                notify = XEvent()
                notify.xselection.type = SelectionNotify
                notify.xselection.send_event = 1
                notify.xselection.requestor = req.requestor
                notify.xselection.selection = req.selection
                notify.xselection.target = req.target
                notify.xselection.property = prop
                notify.xselection.time = req.time
                lib.XSendEvent(dpy, req.requestor, 0, 0, ctypes.byref(notify))
                lib.XFlush(dpy)
        finally:
            self.ready.set()
            if win:
                lib.XDestroyWindow(dpy, win)
            lib.XCloseDisplay(dpy)


class _Serving:
    """Handle yielded by :meth:`X11Clipboard.serve`."""

    def __init__(self, ok: bool, owner: _SelectionOwner | None = None) -> None:
        self.ok = ok
        self.owner = owner

    def wait_served(self, timeout: float | None = None) -> bool:
        """Wait until the app fetched the text (libX11 owner); a short grace with xclip/xsel."""
        timeout = SERVE_WAIT if timeout is None else timeout
        if self.owner is None:
            time.sleep(min(timeout, PASTE_GRACE))
            return self.ok
        return self.owner.served.wait(timeout)


class X11Clipboard:
    """Text ``CLIPBOARD`` access: ``xclip``/``xsel`` when installed, else pure ``libX11``."""

    def __init__(self, display: str | None = None, xauthority: str | None = None, which=shutil.which) -> None:
        self.display = display
        self.xauthority = xauthority
        self.which = which
        self._keeper: _SelectionOwner | None = None  # owner holding restored text until someone copies
        self._served: _SelectionOwner | None = None  # owner of the paste in progress, once it was read
        self._pending: tuple[_SelectionOwner, str | Rich | None] | None = None  # restore not done yet
        self._at_exit = False

    # -- external tools (optional) ----------------------------------------
    def _tool(self) -> str | None:
        return next((t for t in ("xclip", "xsel") if self.which(t)), None)

    def _env(self) -> dict | None:
        if not (self.display or self.xauthority):
            return None
        env = dict(os.environ)
        if self.display:
            env["DISPLAY"] = self.display
        if self.xauthority:
            env["XAUTHORITY"] = self.xauthority
        return env

    def _run(self, args: list[str], input_text: str | None = None, capture: bool = False) -> tuple[int | None, str]:
        try:
            r = subprocess.run(
                args,
                input=input_text.encode() if input_text is not None else None,
                stdin=None if input_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=TOOL_TIMEOUT, env=self._env(),
                start_new_session=not capture,  # xclip/xsel fork a server that must outlive us
            )
        except (OSError, subprocess.SubprocessError):
            return None, ""
        out = r.stdout.decode(errors="replace") if capture and r.stdout else ""
        return r.returncode, out

    def _tool_set(self, tool: str, text: str) -> bool:
        args = ["xclip", "-selection", "clipboard", "-i"] if tool == "xclip" else ["xsel", "-ib"]
        return self._run(args, input_text=text)[0] == 0

    # -- libX11 ------------------------------------------------------------
    def _lib(self):
        return load_xlib()

    def _x11_read(self) -> str | None:
        lib = self._lib()
        if lib is None:
            return None
        dpy = open_display(lib, self.display, self.xauthority)
        if not dpy:
            return None
        win = 0
        try:
            clipboard = lib.XInternAtom(dpy, b"CLIPBOARD", 0)
            if not lib.XGetSelectionOwner(dpy, clipboard):
                return None
            prop = lib.XInternAtom(dpy, b"KESSEL_CLIPBOARD", 0)
            win = lib.XCreateSimpleWindow(dpy, lib.XDefaultRootWindow(dpy), 0, 0, 1, 1, 0, 0, 0)
            end = time.monotonic() + SAVE_TIMEOUT
            fd, ev = lib.XConnectionNumber(dpy), XEvent()
            for target in (b"UTF8_STRING", b"STRING"):
                target_atom = lib.XInternAtom(dpy, target, 0)
                lib.XConvertSelection(dpy, clipboard, target_atom, prop, win, CurrentTime)
                lib.XFlush(dpy)
                answer = None
                while answer is None and time.monotonic() < end:
                    if not lib.XPending(dpy):
                        select.select([fd], [], [], 0.02)
                        continue
                    lib.XNextEvent(dpy, ctypes.byref(ev))
                    if ev.type == SelectionNotify and ev.xselection.requestor == win:
                        answer = ev.xselection.property
                if answer is None:
                    return None  # owner did not answer in time
                if not answer:
                    continue  # target refused: try the next one
                text = self._read_prop(lib, dpy, win, prop, target == b"UTF8_STRING")
                if text is not None:
                    return text
            return None
        finally:
            if win:
                lib.XDestroyWindow(dpy, win)
            lib.XCloseDisplay(dpy)

    @staticmethod
    def _read_prop(lib, dpy, win, prop, utf8: bool) -> str | None:
        actual_type, actual_format = ctypes.c_ulong(), ctypes.c_int()
        nitems, after, data = ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p()
        status = lib.XGetWindowProperty(
            dpy, win, prop, 0, 1 << 24, 1, 0, ctypes.byref(actual_type), ctypes.byref(actual_format),
            ctypes.byref(nitems), ctypes.byref(after), ctypes.byref(data),
        )
        if status != 0 or not data.value:
            return None
        try:
            if actual_format.value != 8 or actual_type.value == lib.XInternAtom(dpy, b"INCR", 0):
                return None  # INCR (huge selections) is not supported: treat as unreadable
            raw = ctypes.string_at(data.value, nitems.value)
        finally:
            lib.XFree(data)
        return raw.decode("utf-8" if utf8 else "latin-1", errors="replace")

    def _x11_read_rich(self) -> Rich | None:
        """Every target of a clipboard that holds more than text; ``None`` for text, empty or unreadable."""
        lib = self._lib()
        if lib is None:
            return None
        dpy = open_display(lib, self.display, self.xauthority)
        if not dpy:
            return None
        win = 0
        try:
            clipboard = lib.XInternAtom(dpy, b"CLIPBOARD", 0)
            if not lib.XGetSelectionOwner(dpy, clipboard):
                return None
            prop = lib.XInternAtom(dpy, b"KESSEL_CLIPBOARD", 0)
            win = lib.XCreateSimpleWindow(dpy, lib.XDefaultRootWindow(dpy), 0, 0, 1, 1, 0, 0, 0)
            lib.XSelectInput(dpy, win, PropertyChangeMask)
            listed = _convert(lib, dpy, win, clipboard, lib.XInternAtom(dpy, b"TARGETS", 0), prop)
            if listed is None or listed[1] != 32:
                return None
            atoms = (ctypes.c_ulong * (len(listed[2]) // _UNIT[32])).from_buffer_copy(listed[2])
            names = {_atom_name(lib, dpy, a): a for a in atoms}
            out: Rich = {}
            for name in wanted_targets(list(names)):
                got = _convert(lib, dpy, win, clipboard, names[name], prop)
                if got is not None:
                    out[name] = (_atom_name(lib, dpy, got[0]), got[1], got[2])
            return out or None
        finally:
            if win:
                lib.XDestroyWindow(dpy, win)
            lib.XCloseDisplay(dpy)

    def _start_owner(self, text: str | Rich) -> _SelectionOwner | None:
        lib = self._lib()
        if lib is None:
            return None
        owner = _SelectionOwner(lib, self.display, self.xauthority, text)
        owner.start()
        owner.ready.wait(1.0)
        if not owner.ok:
            owner.stop()
            return None
        return owner

    def _drop_keeper(self) -> None:
        if self._keeper is not None:
            self._keeper.stop()
            self._keeper = None

    # -- public API --------------------------------------------------------
    def save(self) -> str | Rich | None:
        """The clipboard: its text, or every target when it holds more (images, files, HTML).

        ``None`` when empty or unreadable.
        """
        pending, self._pending = self._pending, None
        if pending and pending[0].take_back():
            return pending[1]  # still owed since the last paste; what is there now is our own text
        try:
            if rich := self._x11_read_rich():
                return rich
        except (OSError, ValueError):
            pass
        tool = self._tool()
        if tool:
            args = ["xclip", "-o", "-selection", "clipboard"] if tool == "xclip" else ["xsel", "-ob"]
            rc, out = self._run(args, capture=True)
            return out if rc == 0 else None
        try:
            return self._x11_read()
        except (OSError, ValueError):
            return None

    @contextlib.contextmanager
    def serve(self, text: str) -> Iterator[_Serving]:
        """Own ``CLIPBOARD`` with ``text`` for the duration of the block (Ctrl+V goes inside it)."""
        self._drop_keeper()
        tool = self._tool()
        if tool:
            yield _Serving(self._tool_set(tool, text))
            return
        owner = self._start_owner(text)
        try:
            yield _Serving(owner is not None, owner)
        finally:
            if owner is not None:
                if owner.served.is_set():
                    self._served = owner  # still being read: restore() lets it finish
                else:
                    owner.stop()

    def restore(self, prev: str | Rich | None) -> None:
        """Put ``prev`` back; after a paste that was read, as soon as the application stops asking."""
        owner, self._served = self._served, None
        if owner is None or not owner.is_alive():
            self._put_back(prev)
            return
        if not self._at_exit:
            self._at_exit = True
            atexit.register(self.finish)
        self._pending = (owner, prev)
        owner.hand_back(lambda: self._put_back(prev))

    def finish(self) -> None:
        """Wait for a restore still pending after a paste."""
        if self._pending:
            self._pending[0].join(1.0)

    def _put_back(self, prev: str | Rich | None) -> None:
        """Put ``prev`` back; with nothing restorable, make sure our text does not linger."""
        tool = self._tool()
        if tool and not isinstance(prev, dict):  # xclip/xsel can only offer one target
            if prev is None:
                if tool == "xsel":
                    self._run(["xsel", "-cb"])
                else:
                    self._clear()
            elif not self._tool_set(tool, prev):
                time.sleep(0.05)
                self._tool_set(tool, prev)
            return
        self._drop_keeper()
        if prev is None:
            self._clear()
        else:  # held by an owner thread until another client copies (SelectionClear)
            self._keeper = self._start_owner(prev)

    def _clear(self) -> None:
        lib = self._lib()
        if lib is None:
            return
        dpy = open_display(lib, self.display, self.xauthority)
        if not dpy:
            return
        try:
            lib.XSetSelectionOwner(dpy, lib.XInternAtom(dpy, b"CLIPBOARD", 0), 0, CurrentTime)
            lib.XFlush(dpy)
        finally:
            lib.XCloseDisplay(dpy)


@contextlib.contextmanager
def _swapped_clipboard(clipboard, text: str) -> Iterator[_Serving]:
    """Save the clipboard, serve ``text`` inside the block, always restore the previous text."""
    prev = clipboard.save()
    try:
        with clipboard.serve(text) as serving:
            yield serving
    finally:
        clipboard.restore(prev)


# ---------------------------------------------------------------------------
# Pointer and raw keyboard actions
# ---------------------------------------------------------------------------


def click_xy_x11(
    xtest, x: float, y: float, *, button: str = "left", click_count: int = 1, delivery_mode: str = "foreground"
) -> ActionResult:
    """Click at global root ``(x, y)``: ``XTestFakeMotionEvent`` + button press/release."""
    if delivery_mode != "foreground":
        return _foreground_required("click_xy", delivery_mode, "click_xy")
    if button not in BUTTONS:
        return _fail("click_xy", "invalid_button", f"Unknown button '{button}'.", delivery_mode)
    try:
        xtest.move_pointer(x, y)
        xtest.click_button(button, click_count)
    except (X11Error, OSError) as e:
        return _fail("click_xy", "xtest_unavailable", f"XTEST input failed: {e}", delivery_mode)
    return ActionResult(
        ok=True, action="click_xy", message=f"Clicked {button} x{click_count} at {x:g},{y:g}",
        path="xtest", delivery_mode="foreground", effect="unverifiable",
        data={"x": x, "y": y, "button": button, "click_count": click_count},
    )


def scroll_x11(
    xtest, direction: str, amount: int = 3, *, x: float | None = None, y: float | None = None,
    delivery_mode: str = "foreground",
) -> ActionResult:
    """Wheel buttons 4-7 (optionally after moving the pointer to ``(x, y)``)."""
    if delivery_mode != "foreground":
        return _foreground_required("scroll", delivery_mode, "scroll")
    if direction not in SCROLL_BUTTONS:
        return _fail(
            "scroll", "invalid_direction",
            f"Direction must be one of up, down, left, right (got '{direction}').", delivery_mode,
        )
    try:
        if x is not None and y is not None:
            xtest.move_pointer(x, y)
        xtest.scroll(direction, amount)
    except (X11Error, OSError) as e:
        return _fail("scroll", "xtest_unavailable", f"XTEST input failed: {e}", delivery_mode)
    return ActionResult(
        ok=True, action="scroll", message=f"Scrolled {direction} x{amount}",
        path="xtest", delivery_mode="foreground", effect="unverifiable",
        data={"direction": direction, "amount": amount, "x": x, "y": y},
    )


def send_keys_x11(xtest, combo: str, *, delivery_mode: str = "foreground") -> ActionResult:
    if delivery_mode != "foreground":
        return _foreground_required("keys", delivery_mode, "keys")
    try:
        parse_x11_combo(combo)
    except ValueError as e:
        return _fail("keys", "invalid_combo", str(e), "foreground")
    try:
        xtest.send_combo(combo)
    except ValueError as e:  # key missing from the live keymap
        return _fail("keys", "invalid_combo", str(e), "foreground", path="xtest")
    except (X11Error, OSError) as e:
        return _fail("keys", "keys_failed", f"XTEST failed to send {combo!r}: {e}", "foreground", path="xtest")
    return ActionResult(
        ok=True, action="keys", path="xtest", delivery_mode="foreground", effect="unverifiable",
        message=f"Sent {combo!r}.", data={"combo": combo},
    )


def _paste(xtest, clipboard, text: str) -> str:
    """Ctrl+V ``text`` through the ephemeral clipboard: ``""`` once the application read it, else why not."""
    with _swapped_clipboard(clipboard, text) as serving:
        if not serving.ok:
            return "Could not take the X11 clipboard to paste the text."
        xtest.send_combo("ctrl+v")
        if serving.wait_served():
            return ""
        return ("Ctrl+V was sent but the focused application did not read the clipboard, so the text was not "
                "typed (a terminal pastes with ctrl+shift+v). If it was only busy, it may paste the previous "
                "clipboard there: read the window before retrying.")


def type_raw_x11(xtest, clipboard, text: str, *, delivery_mode: str = "foreground") -> ActionResult:
    """Type ``text`` where the keyboard focus is: XTest for plain ASCII, clipboard paste otherwise."""
    if delivery_mode != "foreground":
        return _foreground_required("type_text", delivery_mode, "type_text")
    text = str(text)
    if not text:
        return ActionResult(ok=True, action="type_text", delivery_mode="foreground", message="Nothing to type.")
    path = "xtest_paste"
    try:
        if not needs_clipboard_paste(text):
            try:
                xtest.type_ascii(text)
                path = "xtest"
            except ValueError:  # a character missing from the keymap: paste it instead
                pass
        problem = "" if path == "xtest" else _paste(xtest, clipboard, text)
    except (X11Error, OSError) as e:
        return _fail("type_text", "type_failed", f"XTEST typing failed: {e}", "foreground", path=path)
    if problem:
        return _fail("type_text", "type_failed", problem, "foreground", path=path)
    return ActionResult(
        ok=True, action="type_text", path=path, delivery_mode="foreground", effect="unverifiable",
        message=f"Typed {len(text)} characters.",
    )


# ---------------------------------------------------------------------------
# Focus verification and fill
# ---------------------------------------------------------------------------


def has_focus_x11(atspi, obj: tuple[str, str], x11) -> bool:
    """Would keystrokes land here? Field FOCUSED, its process owns the EWMH active window, same title."""
    if not has_atspi_focus(atspi, obj):
        return False
    try:
        active = x11.active_window()
        pid = atspi.pid_of(obj[0])
        if active is None or pid is None or not active.pid or active.pid != pid:
            return False
        return same_title(top_window_name(atspi, obj), active.title or "")
    except (*ATSPI_ERRORS, X11Error):
        return False


def _chromium_field_in_front(atspi, x11, obj: tuple[str, str], window_id: str | None) -> bool:
    """A writable field of a Chromium page (which has no EditableText) whose window is the active one: focusing it
    and typing changes nothing about which window the user is in."""
    try:
        active = x11.active_window()
        if not (window_id and active and active.id == window_id and active.pid == atspi.pid_of(obj[0])
                and is_writable_web_field(atspi, obj)):
            return False
        return same_title(top_window_name(atspi, obj), active.title or "")
    except (*ATSPI_ERRORS, X11Error):
        return False


def take_focus_x11(atspi, obj: tuple[str, str], x11, window_id: str | None = None, wait: float = 0.25) -> bool:
    """Activate the X11 window, then ``Component.GrabFocus``; polls until focus is verified."""
    if window_id:
        x11.focus_window(window_id)
    grab_atspi_focus(atspi, obj)
    end = time.perf_counter() + wait
    while not (got := has_focus_x11(atspi, obj, x11)) and time.perf_counter() < end:
        time.sleep(0.01)
    return got


def _submit(atspi, x11, xtest, obj, window_id, path: str, got: str) -> ActionResult | None:
    """Enter on a field with verified focus; ``None`` on success, else the failure result."""
    if not (has_focus_x11(atspi, obj, x11) or take_focus_x11(atspi, obj, x11, window_id)):
        return ActionResult(
            ok=False, action="fill", code="focus_failed", verified=True, effect="confirmed",
            path=path, delivery_mode="foreground", readback=got,
            message="Text was written but Enter was not sent: the field lost verified focus.",
        )
    try:
        xtest.send_combo("Return")
    except (X11Error, OSError, ValueError) as e:
        return ActionResult(
            ok=False, action="fill", code="submit_failed", verified=True, effect="confirmed",
            path=path, delivery_mode="foreground", readback=got,
            message=f"Text was written but XTEST could not send Enter: {e}",
        )
    return None


def fill_x11(
    atspi,
    x11,
    xtest,
    clipboard,
    element: Element,
    text: str,
    *,
    submit: bool = False,
    delivery_mode: str = "background",
    window_id: str | None = None,
) -> ActionResult:
    obj = element_ref(element)
    if obj is None:
        return _fail("fill", "action_failed", "Element has no AT-SPI reference.", delivery_mode)
    text = str(text)

    # 1) EditableText: fully in the background, no focus needed.
    set_ok = try_set_text_contents(atspi, obj, text)
    got = read_element_text(atspi, obj) if set_ok else ""
    if set_ok and norm_text(got) == norm_text(text):
        if not submit:
            return ActionResult(
                ok=True, action="fill", verified=True, effect="confirmed",
                path="atspi_editable_text", delivery_mode="background", readback=got,
                message=f"Filled '{element.label}' via EditableText.",
            )
        if delivery_mode != "foreground":
            return ActionResult(
                ok=False, action="fill", code="foreground_required", verified=True,
                effect="confirmed", path="atspi_editable_text", delivery_mode=delivery_mode,
                readback=got,
                message="Text was written in the background, but sending Enter requires "
                "delivery_mode='foreground'.",
            )
        err = _submit(atspi, x11, xtest, obj, window_id, "atspi_editable_text", got)
        return err or ActionResult(
            ok=True, action="fill", verified=True, effect="confirmed",
            path="atspi_editable_text", delivery_mode="foreground", readback=got,
            message=f"Filled '{element.label}' via EditableText and sent Enter.",
        )

    # 2) Keyboard fallback: never without verified focus. In background only where it takes the focus from nobody.
    focused_already = False
    if delivery_mode != "foreground":
        focused_already = not submit and _chromium_field_in_front(atspi, x11, obj, window_id)
        if not focused_already:
            return _fail(
                "fill", "foreground_required",
                "Widget does not support background EditableText; retry with delivery_mode='foreground'.",
                delivery_mode,
            )
        window_id = None  # it is the active window: nothing is activated
    if not take_focus_x11(atspi, obj, x11, window_id):
        with contextlib.suppress(*ATSPI_ERRORS):
            do_action(atspi, obj)
        if not take_focus_x11(atspi, obj, x11, window_id):
            return _fail("fill", "focus_failed", "Target field did not gain verified focus; no keys sent.",
                         "foreground")

    path = "xtest_paste" if needs_clipboard_paste(text) else "xtest"
    ok, got, typed = False, "", False
    try:
        xtest.send_combo("ctrl+a")
        xtest.send_combo("BackSpace")
        if not text:
            typed = True
        elif path == "xtest":
            try:
                xtest.type_ascii(text)
                typed = True
            except ValueError:  # a character missing from the keymap: paste instead
                path = "xtest_paste"
        if not typed and text:
            with _swapped_clipboard(clipboard, text) as serving:
                if serving.ok:
                    xtest.send_combo("ctrl+v")
                    typed = True
                    serving.wait_served()
                    ok, got = _poll_readback(atspi, obj, text)
                    if not ok:
                        time.sleep(PASTE_GRACE)  # let a late Ctrl+V consume our text, not the restored one
        else:
            ok, got = _poll_readback(atspi, obj, text)
    except (X11Error, OSError, ValueError) as e:
        return _fail("fill", "paste_failed", f"XTEST input failed: {e}", "foreground",
                     path=path, verified=False, effect="suspected_noop")

    if not typed:
        return ActionResult(
            ok=False, action="fill", code="paste_failed", verified=False, effect="suspected_noop",
            path=path, delivery_mode="foreground", readback=got,
            message="Could not take the X11 clipboard; the field was not written.",
        )
    if ok and submit:
        err = _submit(atspi, x11, xtest, obj, window_id, path, got)
        if err:
            return err
    how = "pasting" if path == "xtest_paste" else "typing"
    if focused_already:
        how += " (its window already had the focus)"
    return ActionResult(
        ok=ok, action="fill", verified=ok, effect="confirmed" if ok else "suspected_noop",
        path=path, delivery_mode="foreground", readback=got,
        code=None if ok else "not_verified",
        message=(
            f"Filled '{element.label}' by {how}{' and sent Enter' if submit else ''}."
            if ok else "Keys were sent but the field does not show the text."
        ),
    )


def _poll_readback(atspi, obj, text: str) -> tuple[bool, str]:
    want, got = norm_text(text), ""
    end = time.perf_counter() + PASTE_POLL
    while True:
        got = read_element_text(atspi, obj)
        seen = norm_text(got)
        if (want in seen) if want else not seen:  # a web field may reflow spaces
            return True, got
        if time.perf_counter() >= end:
            return False, got
        time.sleep(0.015)
