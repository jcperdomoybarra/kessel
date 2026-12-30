"""Ephemeral ``/dev/uinput`` devices: relative pointer, absolute pointer and keyboard.

Every device exists only inside a ``with`` block and is destroyed on exit (or on any setup error),
so no daemon or resident virtual device is ever left behind. Pure Python, importable without ``gi``/``PIL``.
"""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no fcntl (uinput is Linux-only)
    fcntl = None  # type: ignore[assignment]
import os
import struct
import time
from typing import Any

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567
UI_SET_PROPBIT = 0x4004556E
UI_DEV_SETUP = 0x405C5503
UI_ABS_SETUP = 0x401C5504
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502

BUS_VIRTUAL = 0x06
EV_SYN, SYN_REPORT, EV_KEY, EV_REL, EV_ABS = 0x00, 0x00, 0x01, 0x02, 0x03
REL_X, REL_Y, REL_HWHEEL, REL_WHEEL = 0x00, 0x01, 0x06, 0x08
ABS_X, ABS_Y = 0x00, 0x01
ABS_MAX = 65535
INPUT_PROP_DIRECT = 0x01
BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
BUTTONS = {"left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE}
# direction -> (axis, sign); a positive REL_WHEEL scrolls up, a positive REL_HWHEEL right
SCROLL_AXES = {
    "up": (REL_WHEEL, 1), "down": (REL_WHEEL, -1),
    "right": (REL_HWHEEL, 1), "left": (REL_HWHEEL, -1),
}
CLICK_GAP = 0.03


def pack_uinput_setup(name: bytes = b"kessel-pointer") -> bytes:
    """``struct uinput_setup`` (92 bytes): id{bustype,vendor,product,version}, name[80], ff_effects_max."""
    return struct.pack("<HHHH80sI", BUS_VIRTUAL, 0x1234, 0x5678, 1, name, 0)


def pack_uinput_abs_setup(code: int, minimum: int = 0, maximum: int = ABS_MAX) -> bytes:
    """``struct uinput_abs_setup`` (28 bytes): code, pad, input_absinfo{value,min,max,fuzz,flat,res}."""
    return struct.pack("<HHiiiiii", code, 0, 0, minimum, maximum, 0, 0, 0)


def pack_input_event(ev_type: int, code: int, value: int, now: float | None = None) -> bytes:
    """64-bit ``struct input_event`` (24 bytes)."""
    now = time.time() if now is None else now
    sec = int(now)
    return struct.pack("llHHi", sec, int((now - sec) * 1_000_000), ev_type, code, value)


class _UinputDevice:
    """Create/destroy lifecycle shared by every virtual device; subclasses declare capabilities."""

    device_name = b"kessel-device"

    def __init__(self, device_path: str = "/dev/uinput", setup_delay: float = 0.12) -> None:
        self.device_path = device_path
        self.setup_delay = setup_delay
        self.fd: int | None = None
        self._created = False

    def _configure(self, fd: int) -> None:
        raise NotImplementedError

    def __enter__(self):
        try:
            self.fd = os.open(self.device_path, os.O_WRONLY | os.O_NONBLOCK)
            self._configure(self.fd)
            fcntl.ioctl(self.fd, UI_DEV_SETUP, pack_uinput_setup(self.device_name))
            fcntl.ioctl(self.fd, UI_DEV_CREATE)
            self._created = True
            time.sleep(self.setup_delay)  # let libinput/the compositor pick the device up
        except BaseException:
            self._teardown()
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        self._teardown()

    def _teardown(self) -> None:
        fd, self.fd = self.fd, None
        if fd is None:
            return
        try:
            if self._created:
                fcntl.ioctl(fd, UI_DEV_DESTROY)
        except OSError:
            pass
        finally:
            self._created = False
            try:
                os.close(fd)
            except OSError:
                pass

    def _emit(self, ev_type: int, code: int, value: int) -> None:
        if self.fd is None:
            raise OSError("uinput device is not open")
        os.write(self.fd, pack_input_event(ev_type, code, value))

    def _sync(self) -> None:
        self._emit(EV_SYN, SYN_REPORT, 0)


class UinputPointer(_UinputDevice):
    """Virtual relative pointer that exists only inside a ``with`` block; always destroyed on exit."""

    device_name = b"kessel-pointer"

    def _configure(self, fd: int) -> None:
        for ev, codes, ioc in (
            (EV_KEY, (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE), UI_SET_KEYBIT),
            (EV_REL, (REL_X, REL_Y, REL_WHEEL, REL_HWHEEL), UI_SET_RELBIT),
        ):
            fcntl.ioctl(fd, UI_SET_EVBIT, ev)
            for code in codes:
                fcntl.ioctl(fd, ioc, code)

    def nudge(self) -> None:
        """Emit a 1 px back-and-forth motion so Wayland compositors deliver pointer enter/hover."""
        self._emit(EV_REL, REL_X, 1)
        self._sync()
        time.sleep(0.01)
        self._emit(EV_REL, REL_X, -1)
        self._sync()
        time.sleep(0.02)

    def click(self, button: str = "left", count: int = 1) -> None:
        code = BUTTONS[button]
        for _ in range(max(1, count)):
            self._emit(EV_KEY, code, 1)
            self._sync()
            time.sleep(CLICK_GAP)
            self._emit(EV_KEY, code, 0)
            self._sync()
            time.sleep(CLICK_GAP)

    def scroll(self, direction: str, amount: int = 3) -> None:
        axis, sign = SCROLL_AXES[direction]
        for _ in range(max(1, amount)):
            self._emit(EV_REL, axis, sign)
            self._sync()
            time.sleep(CLICK_GAP / 2)


class UinputAbsPointer(UinputPointer):
    """Absolute pointer (0..65535 on both axes): positions the cursor on any compositor, no plugin needed."""

    device_name = b"kessel-abs-pointer"

    def _configure(self, fd: int) -> None:
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        for code in (BTN_LEFT, BTN_RIGHT, BTN_MIDDLE):
            fcntl.ioctl(fd, UI_SET_KEYBIT, code)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_REL)  # wheel only: the cursor is positioned by the abs axes
        for code in (REL_WHEEL, REL_HWHEEL):
            fcntl.ioctl(fd, UI_SET_RELBIT, code)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_ABS)
        for code in (ABS_X, ABS_Y):
            fcntl.ioctl(fd, UI_SET_ABSBIT, code)
        fcntl.ioctl(fd, UI_SET_PROPBIT, INPUT_PROP_DIRECT)
        for code in (ABS_X, ABS_Y):
            fcntl.ioctl(fd, UI_ABS_SETUP, pack_uinput_abs_setup(code, 0, ABS_MAX))

    @staticmethod
    def scale_abs(value: float, origin: float, size: float) -> int:
        """Desktop coordinate -> 0..ABS_MAX, clamped."""
        return max(0, min(ABS_MAX, int(round((value - origin) / size * ABS_MAX))))

    def move_abs(
        self, x: float, y: float, desktop_w: float, desktop_h: float,
        origin_x: float = 0.0, origin_y: float = 0.0,
    ) -> None:
        """Put the cursor at global ``(x, y)`` on a desktop of ``desktop_w x desktop_h`` starting at the origin."""
        if desktop_w <= 0 or desktop_h <= 0:
            raise ValueError(f"invalid desktop size {desktop_w}x{desktop_h}")
        self._emit(EV_ABS, ABS_X, self.scale_abs(x, origin_x, desktop_w))
        self._emit(EV_ABS, ABS_Y, self.scale_abs(y, origin_y, desktop_h))
        self._sync()


# ---------------------------------------------------------------------------
# Keyboard (US layout evdev key codes)
# ---------------------------------------------------------------------------

KEY_MODIFIERS = {
    "ctrl": 29, "control": 29,
    "shift": 42,
    "alt": 56,
    "super": 125, "meta": 125, "win": 125, "cmd": 125, "logo": 125,
}
KEY_SHIFT = KEY_MODIFIERS["shift"]
KEY_ENTER, KEY_TAB, KEY_SPACE = 28, 15, 57

_KEYS: dict[str, int] = {
    "escape": 1, "esc": 1, "minus": 12, "equal": 13, "backspace": 14, "tab": 15,
    "return": 28, "enter": 28, "space": 57, "capslock": 58,
    "print": 99, "home": 102, "up": 103, "pageup": 104, "pgup": 104, "prior": 104,
    "left": 105, "right": 106, "end": 107, "down": 108,
    "pagedown": 109, "pgdn": 109, "next": 109, "insert": 110, "delete": 111, "del": 111, "menu": 127,
}
for _i, _c in enumerate("1234567890", start=2):
    _KEYS[_c] = _i
for _row, _start in (("qwertyuiop", 16), ("asdfghjkl", 30), ("zxcvbnm", 44)):
    for _i, _c in enumerate(_row, start=_start):
        _KEYS[_c] = _i
for _i in range(1, 11):
    _KEYS[f"f{_i}"] = 58 + _i
_KEYS["f11"], _KEYS["f12"] = 87, 88
for _i in range(13, 25):
    _KEYS[f"f{_i}"] = 183 + _i - 13

# printable ASCII -> (key code, needs shift)
_PUNCT = {
    "-": 12, "=": 13, "[": 26, "]": 27, ";": 39, "'": 40, "`": 41, "\\": 43, ",": 51, ".": 52, "/": 53,
}
_SHIFTED = {
    "_": "-", "+": "=", "{": "[", "}": "]", ":": ";", '"': "'", "~": "`", "|": "\\", "<": ",", ">": ".",
    "?": "/", "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
}
ASCII_KEYS: dict[str, tuple[int, bool]] = {" ": (KEY_SPACE, False), "\n": (KEY_ENTER, False), "\t": (KEY_TAB, False)}
for _c in "1234567890" + "qwertyuiopasdfghjklzxcvbnm":
    ASCII_KEYS[_c] = (_KEYS[_c], False)
    if _c.isalpha():
        ASCII_KEYS[_c.upper()] = (_KEYS[_c], True)
for _c, _code in _PUNCT.items():
    ASCII_KEYS[_c] = (_code, False)
for _c, _base in _SHIFTED.items():
    ASCII_KEYS[_c] = (ASCII_KEYS[_base][0], True)

ALL_KEY_CODES = tuple(sorted({*_KEYS.values(), *KEY_MODIFIERS.values(), *(c for c, _ in ASCII_KEYS.values())}))


def _key_code(token: str, combo: str) -> int:
    low = token.casefold()
    if low in _KEYS:
        return _KEYS[low]
    if len(token) == 1 and token in _PUNCT:
        return _PUNCT[token]
    if len(token) == 1 and token in _SHIFTED:
        raise ValueError(f"key {token!r} in {combo!r} needs Shift: write it as shift+{_SHIFTED[token]}")
    raise ValueError(f"unknown key {token!r} in {combo!r}")


def parse_uinput_combo(combo: str) -> tuple[list[int], int]:
    """``"ctrl+shift+s"`` -> ``([KEY_LEFTCTRL, KEY_LEFTSHIFT], KEY_S)``; ``ValueError`` on malformed combos."""
    if not isinstance(combo, str) or not combo.strip():
        raise ValueError("empty key combo")
    tokens = [t.strip() for t in combo.strip().split("+")]
    if any(not t for t in tokens):
        raise ValueError(f"malformed key combo {combo!r}")
    *mods, key = tokens
    held: list[int] = []
    for m in mods:
        code = KEY_MODIFIERS.get(m.casefold())
        if code is None:
            raise ValueError(f"unknown modifier {m!r} in {combo!r}")
        if code in held:
            raise ValueError(f"repeated modifier {m!r} in {combo!r}")
        held.append(code)
    if key.casefold() in KEY_MODIFIERS:
        raise ValueError(f"key combo {combo!r} has no non-modifier key")
    return held, _key_code(key, combo)


class UinputKeyboard(_UinputDevice):
    """Virtual US-layout keyboard for compositors without ``wtype`` (KWin, Mutter); ephemeral like the pointer."""

    device_name = b"kessel-keyboard"

    def _configure(self, fd: int) -> None:
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        for code in ALL_KEY_CODES:
            fcntl.ioctl(fd, UI_SET_KEYBIT, code)

    def _tap(self, key: int, mods: list[int]) -> None:
        for m in mods:
            self._emit(EV_KEY, m, 1)
        self._emit(EV_KEY, key, 1)
        self._sync()
        time.sleep(CLICK_GAP / 2)
        self._emit(EV_KEY, key, 0)
        for m in reversed(mods):
            self._emit(EV_KEY, m, 0)
        self._sync()
        time.sleep(CLICK_GAP / 2)

    def send_combo(self, combo: str) -> None:
        mods, key = parse_uinput_combo(combo)
        self._tap(key, mods)

    def type_ascii(self, text: str) -> None:
        """Type printable ASCII (plus ``\\n``/``\\t``); anything else raises before a single key is sent."""
        keys = []
        for ch in text:
            if ch not in ASCII_KEYS:
                raise ValueError(f"cannot type {ch!r}: only printable ASCII is supported")
            keys.append(ASCII_KEYS[ch])
        for code, shifted in keys:
            self._tap(code, [KEY_SHIFT] if shifted else [])
