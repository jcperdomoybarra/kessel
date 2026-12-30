"""Safe input for the Omarchy driver: AT-SPI2 actions first, real keystrokes/``wl-copy`` only in foreground.

Keystrokes go through the driver's :class:`WlVirtualKeyboard`; ``wtype`` is the fallback when there is none or
the text has characters outside the keyboard layout.

Every keyboard or clipboard fallback requires ``delivery_mode == "foreground"`` (except ``fill`` on a Chromium
field of the active window) and, when it targets a field, verified focus (AT-SPI ``FOCUSED`` + Hyprland active PID +
same window title).
"""

from __future__ import annotations

import re
import subprocess
import time

from ...core.types import ActionResult, Element
from ..linux_common.atspi_actions import (  # noqa: F401  (re-exports: the old public names)
    ATSPI_ERRORS,
    EDITABLE_ROLE_NAMES,
    STATE_FOCUSED,
    GLib,
    do_action as _do_action,
    element_ref as _ref,
    get_prop as _get_prop,
    grab_atspi_focus,
    has_atspi_focus,
    is_editable,
    is_writable_web_field,
    norm_text as _norm,
    press_atspi,
    read_element_text,
    shows_written,
    top_window_name,
    try_set_text_contents,
    variant as _variant,
)
from .atspi import A, same_title

PASTE_POLL = 0.35    # seconds to wait for the pasted text to show up in the field
PASTE_GRACE = 0.12   # extra wait before restoring the clipboard when the paste was not seen
CLEAR_FIELD = ["-M", "ctrl", "-k", "a", "-m", "ctrl", "-k", "BackSpace"]
PASTE = ["-M", "ctrl", "-k", "v", "-m", "ctrl"]
UTF8_TEXT = "text/plain;charset=utf-8"
WL_COPY_TIMEOUT = 2.0  # wl-copy forks a server; give the fork time on a loaded desktop

# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

MODIFIERS = {
    "ctrl": "ctrl", "control": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "super": "logo", "meta": "logo", "win": "logo", "cmd": "logo", "logo": "logo",
}

SPECIAL_KEYS = {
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
}

_FKEY = re.compile(r"^f([1-9]|1[0-9]|2[0-4])$")
_KEYSYM = re.compile(r"^[A-Za-z0-9_]+$")


def _keysym(token: str) -> str:
    low = token.casefold()
    if low in SPECIAL_KEYS:
        return SPECIAL_KEYS[low]
    if _FKEY.match(low):
        return low.upper()
    if len(token) == 1 and token.isprintable() and not token.isspace():
        return token
    if _KEYSYM.match(token):  # raw XKB keysym such as XF86AudioPlay
        return token
    raise ValueError(f"unknown key {token!r}")


def combo_to_wtype_args(combo: str) -> list[str]:
    """``"ctrl+shift+s"`` -> ``["-M", "ctrl", "-M", "shift", "-k", "s", "-m", "shift", "-m", "ctrl"]``."""
    if not isinstance(combo, str) or not combo.strip():
        raise ValueError("empty key combo")
    tokens = [t.strip() for t in combo.strip().split("+")]
    if any(not t for t in tokens):
        raise ValueError(f"malformed key combo {combo!r}")
    *mods, key = tokens
    held: list[str] = []
    for m in mods:
        name = MODIFIERS.get(m.casefold())
        if name is None:
            raise ValueError(f"unknown modifier {m!r} in {combo!r}")
        if name in held:
            raise ValueError(f"repeated modifier {m!r} in {combo!r}")
        held.append(name)
    if key.casefold() in MODIFIERS:
        raise ValueError(f"key combo {combo!r} has no non-modifier key")
    args: list[str] = []
    for m in held:
        args += ["-M", m]
    args += ["-k", _keysym(key)]
    for m in reversed(held):
        args += ["-m", m]
    return args


def _foreground_required(action: str, delivery_mode: str, what: str) -> ActionResult:
    return ActionResult(
        ok=False, action=action, code="foreground_required", delivery_mode=delivery_mode,
        message=f"{what} sends real keystrokes; retry with delivery_mode='foreground'.",
    )


# ---------------------------------------------------------------------------
# Processes (single choke point, patched in tests)
# ---------------------------------------------------------------------------


def _run(
    args: list[str], *, input_text: str | None = None, timeout: float = 2.0, capture: bool = False,
    new_session: bool = False,
) -> tuple[int | None, str]:
    """``(returncode, stdout)``; ``(None, "")`` if the tool is missing or timed out. Never raises.

    Output is discarded unless ``capture``: ``wl-copy`` forks a server that keeps pipes open.
    ``new_session`` detaches that server from our process group so it outlives us.
    """
    try:
        r = subprocess.run(
            args,
            input=input_text.encode() if input_text is not None else None,
            stdin=None if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            start_new_session=new_session,
        )
    except (OSError, subprocess.SubprocessError):
        return None, ""
    out = r.stdout.decode("utf-8", errors="replace") if capture and r.stdout else ""
    return r.returncode, out


def _wtype(args: list[str], timeout: float = 3.0) -> bool:
    return _run(["wtype", *args], timeout=timeout)[0] == 0


def _keystrokes(args: list[str], keyboard=None, timeout: float = 3.0) -> str:
    """Send ``wtype``-style args; returns the path that delivered them, ``""`` on failure."""
    if keyboard is not None:
        try:
            return "virtual_keyboard" if keyboard.run(args) else ""
        except OSError:  # KeyboardUnavailable: nothing was sent yet
            pass
    return "wtype" if _wtype(args, timeout=timeout) else ""


def _wl_copy(text: str) -> bool:
    return _run(["wl-copy", "--"], input_text=text, timeout=WL_COPY_TIMEOUT, new_session=True)[0] == 0


def _wl_paste_bytes(mime: str) -> bytes | None:
    try:
        r = subprocess.run(["wl-paste", "--type", mime, "--no-newline"], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=3.0)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _wl_copy_bytes(mime: str, data: bytes) -> bool:
    try:
        r = subprocess.run(["wl-copy", "--type", mime], input=data, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=WL_COPY_TIMEOUT + 3.0, start_new_session=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def save_clipboard() -> str | tuple[str, bytes] | None:
    """The clipboard: its text, else ``(mime type, bytes)`` of an image or file list; ``None`` if empty.

    ``wl-copy`` can offer only one type, so text wins when there is any, then the image.
    """
    rc, types = _run(["wl-paste", "--list-types"], timeout=1.0, capture=True)
    if rc != 0:
        return None
    names = types.split()
    if "text/plain" not in types:
        mimes = [n for n in names if "/" in n]
        mime = next((m for m in ("image/png", *(n for n in mimes if n.startswith("image/")), *mimes)
                     if m in mimes), None)
        data = _wl_paste_bytes(mime) if mime else None
        return (mime, data) if data else None
    if UTF8_TEXT in names:
        rc, text = _run(["wl-paste", "--type", UTF8_TEXT, "--no-newline"], timeout=1.5, capture=True)
        if rc == 0:
            return text
    rc, text = _run(["wl-paste", "--no-newline"], timeout=1.5, capture=True)
    return text if rc == 0 else None


def restore_clipboard(prev: str | tuple[str, bytes] | None) -> None:
    """Put ``prev`` back (one retry); with nothing restorable, clear what we pasted so it does not linger."""
    if prev is None:
        _run(["wl-copy", "--clear"], timeout=WL_COPY_TIMEOUT, new_session=True)
    elif isinstance(prev, tuple):
        if not _wl_copy_bytes(*prev):
            time.sleep(0.05)
            _wl_copy_bytes(*prev)
    elif not _wl_copy(prev):
        time.sleep(0.05)
        _wl_copy(prev)


# ---------------------------------------------------------------------------
# AT-SPI helpers
# ---------------------------------------------------------------------------


def has_focus(atspi, obj: tuple[str, str], hypr) -> bool:
    """Would keystrokes land here? Field FOCUSED, its process active in Hyprland, same window."""
    if not has_atspi_focus(atspi, obj):
        return False
    try:
        active = hypr.active_window()
        pid = atspi.pid_of(obj[0])
        if not active or pid is None or active.get("pid") != pid:
            return False
        return same_title(top_window_name(atspi, obj), str(active.get("title") or ""))
    except ATSPI_ERRORS:
        return False


def _chromium_field_in_front(atspi, hypr, obj: tuple[str, str], window_id: str | None) -> bool:
    """A writable field of a Chromium page (which has no EditableText) whose window is the active one: focusing it
    and typing changes nothing about which window the user is in."""
    try:
        active = hypr.active_window()
        if not (window_id and active.get("address") == window_id and active.get("pid") == atspi.pid_of(obj[0])
                and is_writable_web_field(atspi, obj)):
            return False
        return same_title(top_window_name(atspi, obj), str(active.get("title") or ""))
    except ATSPI_ERRORS:  # HyprlandError is a RuntimeError
        return False


def take_focus(
    atspi, obj: tuple[str, str], hypr, window_id: str | None = None, wait: float = 0.25
) -> bool:
    """Focus the Hyprland window, then ``Component.GrabFocus``; polls until focus is verified."""
    if window_id:
        hypr.focus_window(window_id)
    grab_atspi_focus(atspi, obj)
    end = time.perf_counter() + wait
    while not (got := has_focus(atspi, obj, hypr)) and time.perf_counter() < end:
        time.sleep(0.01)
    return got


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _submit(atspi, hypr, obj, window_id, path: str, got: str, keyboard=None) -> ActionResult | None:
    """Enter on a field with verified focus; ``None`` on success, else the failure result."""
    if not (has_focus(atspi, obj, hypr) or take_focus(atspi, obj, hypr, window_id)):
        return ActionResult(
            ok=False, action="fill", code="focus_failed", verified=True, effect="confirmed",
            path=path, delivery_mode="foreground", readback=got,
            message="Text was written but Enter was not sent: the field lost verified focus.",
        )
    if not _keystrokes(["-k", "Return"], keyboard, timeout=2.0):
        return ActionResult(
            ok=False, action="fill", code="submit_failed", verified=True, effect="confirmed",
            path=path, delivery_mode="foreground", readback=got,
            message="Text was written but Enter could not be sent.",
        )
    return None


def fill_atspi(
    atspi,
    hypr,
    element: Element,
    text: str,
    *,
    submit: bool = False,
    delivery_mode: str = "background",
    window_id: str | None = None,
    keyboard=None,
) -> ActionResult:
    obj = _ref(element)
    if obj is None:
        return ActionResult(
            ok=False, action="fill", code="action_failed", delivery_mode=delivery_mode,
            message="Element has no AT-SPI reference.",
        )
    text = str(text)

    # 1) EditableText: fully in the background, no focus needed.
    set_ok = try_set_text_contents(atspi, obj, text)
    got = read_element_text(atspi, obj) if set_ok else ""
    if set_ok and _norm(got) == _norm(text):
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
        err = _submit(atspi, hypr, obj, window_id, "atspi_editable_text", got, keyboard)
        return err or ActionResult(
            ok=True, action="fill", verified=True, effect="confirmed",
            path="atspi_editable_text", delivery_mode="foreground", readback=got,
            message=f"Filled '{element.label}' via EditableText and sent Enter.",
        )

    # 2) Keyboard fallback: never without verified focus. In background only where it takes the focus from nobody.
    focused_already = False
    if delivery_mode != "foreground":
        focused_already = not submit and _chromium_field_in_front(atspi, hypr, obj, window_id)
        if not focused_already:
            return ActionResult(
                ok=False, action="fill", code="foreground_required", delivery_mode=delivery_mode,
                message="Widget does not support background EditableText; retry with "
                "delivery_mode='foreground'.",
            )
        window_id = None  # it is the active window: nothing is activated
    if not take_focus(atspi, obj, hypr, window_id):
        try:
            _do_action(atspi, obj)
        except ATSPI_ERRORS:
            pass
        if not take_focus(atspi, obj, hypr, window_id):
            return ActionResult(
                ok=False, action="fill", code="focus_failed", delivery_mode="foreground",
                message="Target field did not gain verified focus; no keys sent.",
            )

    before = read_element_text(atspi, obj)
    ok, got, typed = False, "", False
    prev, touched = None, False
    try:
        if text == "":
            typed = _keystrokes(CLEAR_FIELD, keyboard)
        else:
            prev = save_clipboard()
            touched = True
            if _wl_copy(text):
                typed = _keystrokes([*CLEAR_FIELD, "-d", "15", *PASTE], keyboard)
            elif "\n" not in text and "\r" not in text:  # typed newlines would act as Enter
                typed = _keystrokes(CLEAR_FIELD, keyboard) and _keystrokes(["--", text], keyboard)
        if typed:
            end = time.perf_counter() + PASTE_POLL
            while True:
                got = read_element_text(atspi, obj)
                if shows_written(got, text, before):
                    ok = True
                    break
                if time.perf_counter() >= end:
                    break
                time.sleep(0.015)
        if touched and not ok:
            time.sleep(PASTE_GRACE)  # let a late Ctrl+V consume our text, not the restored one
    finally:
        if touched:
            restore_clipboard(prev)

    if not typed:
        return ActionResult(
            ok=False, action="fill", code="paste_failed", verified=False, effect="suspected_noop",
            path="wtype_paste", delivery_mode="foreground", readback=got,
            message="wtype/wl-copy failed; the field was not written.",
        )
    if ok and submit:
        err = _submit(atspi, hypr, obj, window_id, "wtype_paste", got, keyboard)
        if err:
            return err
    how = "pasting"
    if focused_already:
        how += " (its window already had the focus)"
    return ActionResult(
        ok=ok, action="fill", verified=ok, effect="confirmed" if ok else "suspected_noop",
        path="wtype_paste", delivery_mode="foreground", readback=got,
        code=None if ok else "not_verified",
        message=(
            f"Filled '{element.label}' by {how}{' and sent Enter' if submit else ''}."
            if ok else "Keys were sent but the field does not show the text."
        ),
    )


def send_keys(combo: str, *, delivery_mode: str = "background", keyboard=None) -> ActionResult:
    if delivery_mode != "foreground":
        return _foreground_required("keys", delivery_mode, "keys")
    try:
        args = combo_to_wtype_args(combo)
    except ValueError as e:
        return ActionResult(
            ok=False, action="keys", code="invalid_combo", delivery_mode="foreground", message=str(e)
        )
    if not (path := _keystrokes(args, keyboard, timeout=2.0)):
        return ActionResult(
            ok=False, action="keys", code="keys_failed", path="wtype", delivery_mode="foreground",
            message=f"Failed to send {combo!r}.",
        )
    return ActionResult(
        ok=True, action="keys", path=path, delivery_mode="foreground", effect="unverifiable",
        message=f"Sent {combo!r}.", data={"combo": combo},
    )


def type_raw(text: str, *, delivery_mode: str = "background", keyboard=None) -> ActionResult:
    if delivery_mode != "foreground":
        return _foreground_required("type_text", delivery_mode, "type_text")
    text = str(text)
    if not text:
        return ActionResult(ok=True, action="type_text", delivery_mode="foreground", message="Nothing to type.")
    # Newlines would act as Enter, and Chromium cuts keysyms above U+FFFF to 16 bits (an emoji would arrive as
    # another character): both go in by paste.
    if not any(c in "\r\n" or ord(c) > 0xFFFF for c in text):
        path = sent = _keystrokes(["--", text], keyboard, timeout=5.0)
    else:
        path, prev = "wtype_paste", save_clipboard()
        try:
            sent = _wl_copy(text) and _keystrokes(PASTE, keyboard)
            time.sleep(PASTE_GRACE)
        finally:
            restore_clipboard(prev)
    if not sent:
        return ActionResult(
            ok=False, action="type_text", code="type_failed", path=path or "wtype", delivery_mode="foreground",
            message="wtype/wl-copy failed to type the text.",
        )
    return ActionResult(
        ok=True, action="type_text", path=path, delivery_mode="foreground", effect="unverifiable",
        message=f"Typed {len(text)} characters.",
    )
