"""Wayland ``zwp_virtual_keyboard_v1`` client typing with the user's real XKB layout (stdlib + libxkbcommon).

``wtype`` uploads a throwaway keymap on every call and puts its keys on keycodes 1, 2, 3... GTK3 receives the
right keysyms but its key bindings (Home, BackSpace, Ctrl+A) never fire, and each keymap switch stalls the input
method long enough for the client to auto-repeat a letter. Here every call presses the keys a person would press
(same keycodes, one constant keymap). Characters the layout lacks go on spare keys: the usual accented letters
and marks always, anything else (emoji...) in a keymap made for that one text.

Known limit: Chromium cuts keysyms above U+FFFF to 16 bits, so an emoji typed into it arrives as another
character; ``input_wl.type_raw`` therefore pastes any text holding one instead of typing it.

Raises :class:`KeyboardUnavailable` before anything is sent, so callers can fall back to ``wtype``.
"""

from __future__ import annotations

import ctypes
import os
import re
import socket
import struct
import time
from collections.abc import Callable
from typing import Any

from .wlr_pointer import WL_DISPLAY_ID, WlrVirtualPointer, wayland_socket_path, wl_msg, wl_string

VK_INTERFACE = "zwp_virtual_keyboard_manager_v1"
KEYMAP_TEXT_V1 = 1
EVDEV_OFFSET = 8  # XKB keycode = evdev keycode + 8
MOD_NAMES = {"shift": b"Shift", "ctrl": b"Control", "alt": b"Mod1", "logo": b"Mod4", "altgr": b"Mod5"}
# Keys that carry extra characters, 4 each: Japanese/Korean ones first, then keys few keyboards have. All are in
# Chromium's key table (it drops any other keycode). Never F13-F24: compositor shortcuts (push-to-talk, menus)
# are bound to those and would fire while typing.
SPARE_KEYS = ("KATA", "HIRA", "HENK", "HKTG", "MUHE", "HNGL", "HJCV",
              "AGAI", "FRNT", "HELP", "FIND", "OPEN", "I217")
# What most layouts only reach through dead keys (or not at all); a character with a real key keeps it.
EXTRA_CHARS = "áÁéÉíÍóÓúÚüÜàÀèÈòÒïÏ“”‘’–—…×^~`´"
Stroke = tuple[int, int]  # (evdev keycode, depressed modifier mask)


class KeyboardUnavailable(OSError):
    """No virtual keyboard, no layout, or a character the layout cannot type; nothing was sent."""


class _RuleNames(ctypes.Structure):
    _fields_ = [(n, ctypes.c_char_p) for n in ("rules", "model", "layout", "variant", "options")]


_xkb: Any = None


def _load_xkb() -> Any:
    global _xkb
    if _xkb is None:
        try:
            lib = ctypes.CDLL("libxkbcommon.so.0")
        except OSError as e:
            raise KeyboardUnavailable(f"libxkbcommon not found: {e}") from e
        p, u32, i32 = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
        for name, res, args in (
            ("xkb_context_new", p, [i32]),
            ("xkb_context_unref", None, [p]),
            ("xkb_context_set_log_level", None, [p, i32]),
            ("xkb_keymap_new_from_names", p, [p, ctypes.POINTER(_RuleNames), i32]),
            ("xkb_keymap_new_from_string", p, [p, ctypes.c_char_p, i32, i32]),
            ("xkb_keymap_get_as_string", p, [p, i32]),
            ("xkb_keymap_unref", None, [p]),
            ("xkb_keymap_min_keycode", u32, [p]),
            ("xkb_keymap_max_keycode", u32, [p]),
            ("xkb_keymap_num_layouts_for_key", u32, [p, u32]),
            ("xkb_keymap_num_levels_for_key", u32, [p, u32, u32]),
            ("xkb_keymap_key_get_syms_by_level", i32, [p, u32, u32, u32, ctypes.POINTER(ctypes.POINTER(u32))]),
            ("xkb_keymap_key_get_mods_for_level", ctypes.c_size_t,
             [p, u32, u32, u32, ctypes.POINTER(u32), ctypes.c_size_t]),
            ("xkb_keymap_mod_get_index", u32, [p, ctypes.c_char_p]),
            ("xkb_keysym_from_name", u32, [ctypes.c_char_p, i32]),
            ("xkb_keysym_to_utf32", u32, [u32]),
        ):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = res, args
        lib.free = ctypes.CDLL(None).free
        lib.free.restype, lib.free.argtypes = None, [p]
        _xkb = lib
    return _xkb


def _with_extra_chars(text: str, chars: str) -> str:
    """The keymap text with ``chars`` placed on :data:`SPARE_KEYS`."""
    start = text.find("xkb_symbols")
    end = text.find("\n};", start)
    names = [k for k in SPARE_KEYS if f"<{k}>" in text]
    if start < 0 or end < 0 or len(chars) > 4 * len(names):
        raise KeyboardUnavailable(f"no room for {len(chars)} extra characters on the keyboard layout")
    lines = []
    for i, name in zip(range(0, len(chars), 4), names):
        syms = [f"U{ord(c):04X}" for c in chars[i:i + 4]]
        syms += ["NoSymbol"] * (4 - len(syms))
        lines.append(f'\treplace key <{name}> {{ type= "FOUR_LEVEL", symbols[1]= [ {", ".join(syms)} ] }};')
    return text[:end] + "\n" + "\n".join(lines) + text[end:]


class Layout:
    """A compiled XKB layout: its keymap text and which key + modifiers produce each keysym."""

    def __init__(self, layout: str, variant: str = "", options: str = "", model: str = "", rules: str = "",
                 group: int = 0, extra: str = EXTRA_CHARS) -> None:
        xkb = _load_xkb()
        self.group = group
        ctx = xkb.xkb_context_new(0)
        if not ctx:
            raise KeyboardUnavailable("xkb_context_new failed")
        keymap = None
        try:
            xkb.xkb_context_set_log_level(ctx, 10)  # critical only
            names = _RuleNames(*(v.encode() or None for v in (rules, model, layout, variant, options)))
            keymap = xkb.xkb_keymap_new_from_names(ctx, ctypes.byref(names), 0)
            if not keymap:
                raise KeyboardUnavailable(f"cannot compile XKB layout {layout!r}")
            self._read(xkb, keymap)
            if missing := "".join(c for c in dict.fromkeys(extra) if ord(c) not in self.chars):
                text = _with_extra_chars(self.text, missing)
                xkb.xkb_keymap_unref(keymap)
                keymap = xkb.xkb_keymap_new_from_string(ctx, text.encode(), KEYMAP_TEXT_V1, 0)
                if not keymap:
                    raise KeyboardUnavailable(f"cannot extend XKB layout {layout!r}")
                self._read(xkb, keymap)
        finally:
            if keymap:
                xkb.xkb_keymap_unref(keymap)
            xkb.xkb_context_unref(ctx)

    def _read(self, xkb: Any, keymap: int) -> None:
        self.mods = {}
        for name, xkb_name in MOD_NAMES.items():
            idx = xkb.xkb_keymap_mod_get_index(keymap, xkb_name)
            self.mods[name] = 1 << idx if idx < 32 else 0
        self.strokes = self._index(xkb, keymap)
        self.text = self._as_text(xkb, keymap)

    @staticmethod
    def _as_text(xkb: Any, keymap: int) -> str:
        ptr = xkb.xkb_keymap_get_as_string(keymap, KEYMAP_TEXT_V1)
        if not ptr:
            raise KeyboardUnavailable("cannot serialize the XKB keymap")
        try:
            return ctypes.string_at(ptr).decode()
        finally:
            xkb.free(ptr)

    def _index(self, xkb: Any, keymap: int) -> dict[int, Stroke]:
        """keysym -> cheapest stroke (fewest modifiers, then lowest keycode); never one needing a lock."""
        usable = self.mods["shift"] | self.mods["altgr"]
        best: dict[int, tuple[int, int, int]] = {}
        syms, masks = ctypes.POINTER(ctypes.c_uint32)(), (ctypes.c_uint32 * 16)()
        for code in range(max(EVDEV_OFFSET + 1, xkb.xkb_keymap_min_keycode(keymap)),
                          min(255, xkb.xkb_keymap_max_keycode(keymap)) + 1):  # XWayland stops at 255
            groups = xkb.xkb_keymap_num_layouts_for_key(keymap, code)
            if not groups:
                continue
            group = self.group if self.group < groups else 0
            for level in range(xkb.xkb_keymap_num_levels_for_key(keymap, code, group)):
                if xkb.xkb_keymap_key_get_syms_by_level(keymap, code, group, level, ctypes.byref(syms)) != 1:
                    continue
                n = xkb.xkb_keymap_key_get_mods_for_level(keymap, code, group, level, masks, 16)
                fit = [m for m in masks[:n] if not m & ~usable]
                if fit:
                    mask = min(fit, key=int.bit_count)
                    cand = (mask.bit_count(), code, mask)
                    if syms[0] not in best or cand < best[syms[0]]:
                        best[syms[0]] = cand
        self.chars = {}
        for sym, cand in best.items():
            ch = xkb.xkb_keysym_to_utf32(sym)  # '…' has two keysyms: compare characters, not names
            if ch and not 0xFF80 <= sym <= 0xFFBD and (ch not in self.chars or cand < self.chars[ch]):  # no keypad
                self.chars[ch] = cand
        self.chars = {ch: (code - EVDEV_OFFSET, mask) for ch, (_, code, mask) in self.chars.items()}
        return {sym: (code - EVDEV_OFFSET, mask) for sym, (_, code, mask) in best.items()}

    def char_stroke(self, ch: str) -> Stroke:
        if ord(ch) not in self.chars:
            raise KeyboardUnavailable(f"{ch!r} is not on the keyboard layout")
        return self.chars[ord(ch)]

    def keysym_stroke(self, name: str) -> Stroke:
        if len(name) == 1:
            return self.char_stroke(name)
        sym = _load_xkb().xkb_keysym_from_name(name.encode(), 0)
        if sym not in self.strokes:
            raise KeyboardUnavailable(f"{name!r} is not on the keyboard layout")
        return self.strokes[sym]


def _wanted_chars(args: list[str]) -> str:
    """Every character ``wtype`` args ask for: the text and single-character keys."""
    cut = args.index("--") if "--" in args else len(args)
    keys = [args[i + 1] for i in range(0, cut - 1, 2) if args[i] == "-k" and len(args[i + 1]) == 1]
    return "".join(dict.fromkeys("".join([*keys, *args[cut + 1:]])))


def plan_wtype_args(args: list[str], layout: Layout) -> list[tuple[str, Any]]:
    """``wtype`` arguments (``-M``/``-m`` mod, ``-k`` key, ``-d`` ms, ``--`` text) as ``("tap", stroke)`` /
    ``("sleep", seconds)`` steps."""
    out: list[tuple[str, Any]] = []
    held, i = 0, 0
    while i < len(args):
        opt = args[i]
        if opt == "--":
            out += [("tap", layout.char_stroke(ch)) for text in args[i + 1:] for ch in text]
            break
        value = args[i + 1]
        if opt in ("-M", "-m"):
            bit = layout.mods.get(value, 0)
            if not bit:
                raise KeyboardUnavailable(f"modifier {value!r} is not on the keyboard layout")
            held = held | bit if opt == "-M" else held & ~bit
        elif opt == "-k":
            code, mask = layout.keysym_stroke(value)
            out.append(("tap", (code, mask | held)))
        elif opt == "-d":
            out.append(("sleep", int(value) / 1000.0))
        else:
            raise KeyboardUnavailable(f"unsupported wtype option {opt!r}")
        i += 2
    return out


class WlVirtualKeyboard:
    """Virtual keyboard kept open between calls; reconnects by itself if the compositor dropped it.

    ``get_layout()`` returns the XKB names in use: ``layout`` plus optional ``variant``, ``options``, ``model``,
    ``rules`` and ``group`` (active layout index).
    """

    def __init__(self, get_layout: Callable[[], dict[str, Any]], *, socket_path: str | None = None,
                 timeout_s: float = 1.5, sleep_fn=time.sleep) -> None:
        self._get_layout, self._socket_path = get_layout, socket_path
        self._timeout_s, self._sleep = timeout_s, sleep_fn
        self._layouts: dict[tuple, Layout] = {}
        self._sock: socket.socket | None = None
        self._sent_text = ""
        self._t0 = time.monotonic()

    _ms, _alloc_id, _sync = WlrVirtualPointer._ms, WlrVirtualPointer._alloc_id, WlrVirtualPointer._sync

    def _layout(self, wanted: str) -> Layout:
        names = self._get_layout()
        if not names.get("layout"):
            raise KeyboardUnavailable("the compositor reports no keyboard layout")
        cache_id = tuple(sorted(names.items()))
        if cache_id not in self._layouts:
            self._layouts[cache_id] = Layout(**names)
        base = self._layouts[cache_id]
        if any(ord(c) not in base.chars for c in wanted):
            return Layout(**names, extra=wanted)
        return base

    def _open(self) -> None:
        path = self._socket_path or wayland_socket_path()
        if not path:
            raise KeyboardUnavailable("WAYLAND_DISPLAY is not set")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self._timeout_s)
        try:
            s.connect(path)
            self._sock, self._buf, self._next_id, self._sent_text = s, b"", 2, ""
            reg = self._alloc_id()
            s.sendall(wl_msg(WL_DISPLAY_ID, 1, struct.pack("<I", reg)))
            found: dict[str, int] = {}
            for oid, op, payload in self._sync():
                if oid == reg and op == 0 and len(payload) >= 8:
                    name, slen = struct.unpack_from("<II", payload, 0)
                    found.setdefault(payload[8:8 + max(0, slen - 1)].decode("utf-8", "replace"), name)
            if VK_INTERFACE not in found or "wl_seat" not in found:
                raise KeyboardUnavailable(f"Compositor does not expose {VK_INTERFACE}.")
            seat, mgr, self._kbd = self._alloc_id(), self._alloc_id(), self._alloc_id()
            bind = b"".join(
                wl_msg(reg, 0, struct.pack("<I", found[iface]) + wl_string(iface) + struct.pack("<II", 1, oid))
                for iface, oid in (("wl_seat", seat), (VK_INTERFACE, mgr)))
            s.sendall(bind + wl_msg(mgr, 0, struct.pack("<II", seat, self._kbd)))
            self._sync()
        except OSError as e:
            self._sock = None
            s.close()
            raise e if isinstance(e, KeyboardUnavailable) else KeyboardUnavailable(str(e)) from e

    def _upload(self, layout: Layout) -> None:
        if layout.text == self._sent_text:
            return
        raw = layout.text.encode() + b"\x00"
        fd = os.memfd_create("kessel-keymap", os.MFD_CLOEXEC)
        try:
            os.write(fd, raw)
            socket.send_fds(self._sock, [wl_msg(self._kbd, 0, struct.pack("<II", KEYMAP_TEXT_V1, len(raw)))], [fd])
            self._sync()
        finally:
            os.close(fd)
        self._sent_text = layout.text

    def close(self) -> None:
        s, self._sock = self._sock, None
        if s is not None:
            try:
                s.sendall(wl_msg(self._kbd, 3))
            except OSError:
                pass
            s.close()

    def run(self, args: list[str]) -> bool:
        """Do what ``wtype *args`` would. False if the connection broke midway (do not resend blindly)."""
        layout = self._layout(_wanted_chars(args))
        plan = plan_wtype_args(args, layout)
        if self._sock is not None:
            try:
                self._sync()
            except OSError:  # compositor restarted since the last call
                self.close()
        if self._sock is not None and layout.text != self._sent_text:
            self.close()  # an input method (fcitx5) keeps the old keymap until it sees another keyboard
        if self._sock is None:
            self._open()
        try:
            self._upload(layout)
        except OSError as e:
            self.close()
            raise KeyboardUnavailable(str(e)) from e
        try:
            for what, value in plan:
                if what == "sleep":
                    self._sleep(value)
                else:
                    self._tap(*value, layout.group)
            return True
        except OSError:
            self.close()  # destroying the keyboard also releases whatever it held
            return False

    def _tap(self, code: int, mask: int, group: int) -> None:
        def mods(m: int) -> bytes:
            return wl_msg(self._kbd, 2, struct.pack("<IIII", m, 0, 0, group))

        def press(state: int) -> bytes:
            return wl_msg(self._kbd, 1, struct.pack("<III", self._ms(), code, state))

        self._sock.sendall(mods(mask) + press(1) + press(0) + (mods(0) if mask else b""))
        self._sync()
