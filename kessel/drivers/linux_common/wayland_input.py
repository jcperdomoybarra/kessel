"""Input and capture plumbing shared by the compositor-agnostic Wayland drivers (KWin, Mutter).

Everything here is built on ephemeral ``/dev/uinput`` devices (created and destroyed inside ``with``),
AT-SPI2 and, only for Unicode/multiline text, ``wl-copy`` + ``Ctrl+V`` with clipboard save/restore.
Device factories and process runners are injectable so the logic is unit-testable without a compositor.
Importable without ``gi`` and without ``PIL`` (cropping/resizing need Pillow and degrade gracefully).
"""

from __future__ import annotations

import base64
import io
import shutil
import subprocess
import time
from typing import Callable

from ...core.types import ActionResult, Element, Snapshot, Window
from .atspi import same_title
from .atspi_actions import (
    ATSPI_ERRORS,
    do_action,
    element_ref,
    grab_atspi_focus,
    has_atspi_focus,
    norm_text,
    read_element_text,
    shows_written,
    top_window_name,
    try_set_text_contents,
)
from .som import Image, annotate_som_png, png_size, resize_png
from .uinput import BUTTONS, SCROLL_AXES, UinputAbsPointer, UinputKeyboard, parse_uinput_combo

PASTE_POLL = 0.35    # seconds to wait for typed/pasted text to show up in the field
PASTE_GRACE = 0.12   # extra wait before restoring the clipboard when the paste was not seen
WL_COPY_TIMEOUT = 2.0
UTF8_TEXT = "text/plain;charset=utf-8"

ActiveCheck = Callable[[tuple[str, str]], "bool | None"]  # window-level check; None = cannot tell


class CaptureError(RuntimeError):
    """The desktop capture tool is missing or failed."""


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def fail(action: str, code: str, message: str, delivery_mode: str = "foreground") -> ActionResult:
    return ActionResult(ok=False, action=action, code=code, message=message, delivery_mode=delivery_mode)


def foreground_required(action: str, delivery_mode: str, what: str) -> ActionResult:
    return fail(
        action, "foreground_required",
        f"{what} sends real input events; retry with delivery_mode='foreground'.", delivery_mode,
    )


def _uinput_unavailable(action: str, error: OSError, delivery_mode: str) -> ActionResult:
    return fail(
        action, "uinput_unavailable",
        f"/dev/uinput is not accessible ({error}); add your user to the 'input' group or a udev rule.",
        delivery_mode,
    )


# ---------------------------------------------------------------------------
# Processes and clipboard (single choke point, patched in tests)
# ---------------------------------------------------------------------------


def run(
    args: list[str], *, input_text: str | None = None, timeout: float = 2.0, capture: bool = False,
    new_session: bool = False,
) -> tuple[int | None, str]:
    """``(returncode, stdout)``; ``(None, "")`` if the tool is missing or timed out. Never raises."""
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
    return r.returncode, (r.stdout.decode("utf-8", errors="replace") if capture and r.stdout else "")


def run_binary(args: list[str], *, timeout: float = 8.0) -> bytes | None:
    """Raw stdout of a successful command (e.g. a PNG); ``None`` if it is missing, failed or timed out."""
    try:
        r = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 and r.stdout else None


def have_wl_copy() -> bool:
    return shutil.which("wl-copy") is not None


def wl_copy(text: str) -> bool:
    return run(["wl-copy", "--"], input_text=text, timeout=WL_COPY_TIMEOUT, new_session=True)[0] == 0


def save_clipboard() -> str | None:
    """Current clipboard text, or ``None`` when it is empty, not text, or unreadable."""
    rc, types = run(["wl-paste", "--list-types"], timeout=1.0, capture=True)
    if rc != 0 or "text/plain" not in types:
        return None
    if UTF8_TEXT in types.split():
        rc, text = run(["wl-paste", "--type", UTF8_TEXT, "--no-newline"], timeout=1.5, capture=True)
        if rc == 0:
            return text
    rc, text = run(["wl-paste", "--no-newline"], timeout=1.5, capture=True)
    return text if rc == 0 else None


def restore_clipboard(prev: str | None) -> None:
    """Put ``prev`` back (one retry); with nothing restorable, clear what we pasted."""
    if prev is None:
        run(["wl-copy", "--clear"], timeout=WL_COPY_TIMEOUT, new_session=True)
    elif not wl_copy(prev):
        time.sleep(0.05)
        wl_copy(prev)


def needs_paste(text: str) -> bool:
    """Text a US-layout uinput keyboard cannot type faithfully: non-ASCII or multiline (Enter!)."""
    return any(ord(c) > 126 or (ord(c) < 32 and c != "\t") for c in text)


def paste_text(kb, text: str) -> bool:
    """``wl-copy`` + ``Ctrl+V`` with clipboard save/restore. ``False`` if ``wl-copy`` failed."""
    prev = save_clipboard()
    try:
        if not wl_copy(text):
            return False
        time.sleep(0.03)
        kb.send_combo("ctrl+v")
        time.sleep(PASTE_GRACE)  # let the app consume our text before the clipboard is restored
        return True
    finally:
        restore_clipboard(prev)


# ---------------------------------------------------------------------------
# Keyboard actions
# ---------------------------------------------------------------------------


def send_keys(keyboard_factory, combo: str, *, delivery_mode: str) -> ActionResult:
    if delivery_mode != "foreground":
        return foreground_required("keys", delivery_mode, "keys")
    try:
        parse_uinput_combo(combo)
    except ValueError as e:
        return fail("keys", "invalid_combo", str(e))
    try:
        with (keyboard_factory or UinputKeyboard)() as kb:
            kb.send_combo(combo)
    except OSError as e:
        return _uinput_unavailable("keys", e, delivery_mode)
    return ActionResult(
        ok=True, action="keys", path="uinput", delivery_mode="foreground", effect="unverifiable",
        message=f"Sent {combo!r}.", data={"combo": combo},
    )


def type_raw(keyboard_factory, text: str, *, delivery_mode: str) -> ActionResult:
    if delivery_mode != "foreground":
        return foreground_required("type_text", delivery_mode, "type_text")
    text = str(text)
    if not text:
        return ActionResult(ok=True, action="type_text", delivery_mode="foreground", message="Nothing to type.")
    pasted = needs_paste(text) and have_wl_copy()
    if needs_paste(text) and not pasted and any(ord(c) > 126 for c in text):
        return fail(
            "type_text", "type_failed",
            "Text has non-ASCII characters and wl-copy is not installed; only printable ASCII can be typed.",
        )
    try:
        with (keyboard_factory or UinputKeyboard)() as kb:
            if pasted:
                if not paste_text(kb, text):
                    return fail("type_text", "type_failed", "wl-copy failed; nothing was typed.")
            else:
                kb.type_ascii(text)
    except ValueError as e:
        return fail("type_text", "type_failed", str(e))
    except OSError as e:
        return _uinput_unavailable("type_text", e, delivery_mode)
    return ActionResult(
        ok=True, action="type_text", path="wl_paste" if pasted else "uinput", delivery_mode="foreground",
        effect="unverifiable", message=f"Typed {len(text)} characters.",
    )


# ---------------------------------------------------------------------------
# Pointer actions (absolute positioning on the whole desktop)
# ---------------------------------------------------------------------------


def _pointer_action(
    action: str, pointer_factory, box: tuple[float, float, float, float], x: float | None, y: float | None,
    use,
) -> ActionResult | None:
    try:
        with (pointer_factory or UinputAbsPointer)() as pointer:
            if x is not None and y is not None:
                ox, oy, w, h = box
                pointer.move_abs(x, y, w, h, ox, oy)
                time.sleep(0.05)  # let the compositor deliver the motion before the button/wheel
            use(pointer)
    except ValueError as e:
        return fail(action, "invalid_desktop", str(e))
    except OSError as e:
        return _uinput_unavailable(action, e, "foreground")
    return None


def click_xy(
    pointer_factory, box_fn: Callable[[], tuple[float, float, float, float]], x: float, y: float, *,
    button: str = "left", click_count: int = 1, delivery_mode: str = "foreground",
) -> ActionResult:
    if delivery_mode != "foreground":
        return foreground_required("click_xy", delivery_mode, "click_xy")
    if button not in BUTTONS:
        return fail("click_xy", "invalid_button", f"Unknown button '{button}'.", delivery_mode)
    err = _pointer_action(
        "click_xy", pointer_factory, box_fn(), x, y, lambda p: p.click(button, click_count)
    )
    if err:
        return err
    return ActionResult(
        ok=True, action="click_xy", message=f"Clicked {button} x{click_count} at {x:g},{y:g}",
        path="uinput_abs", delivery_mode="foreground", effect="unverifiable",
        data={"x": x, "y": y, "button": button, "click_count": click_count},
    )


def scroll(
    pointer_factory, box_fn: Callable[[], tuple[float, float, float, float]], direction: str, amount: int = 3, *,
    x: float | None = None, y: float | None = None, delivery_mode: str = "foreground",
) -> ActionResult:
    if delivery_mode != "foreground":
        return foreground_required("scroll", delivery_mode, "scroll")
    if direction not in SCROLL_AXES:
        return fail(
            "scroll", "invalid_direction",
            f"Direction must be one of up, down, left, right (got '{direction}').", delivery_mode,
        )
    box = box_fn() if x is not None and y is not None else (0.0, 0.0, 1.0, 1.0)
    err = _pointer_action("scroll", pointer_factory, box, x, y, lambda p: p.scroll(direction, amount))
    if err:
        return err
    return ActionResult(
        ok=True, action="scroll", message=f"Scrolled {direction} x{amount}",
        path="uinput_abs", delivery_mode="foreground", effect="unverifiable",
        data={"direction": direction, "amount": amount, "x": x, "y": y},
    )


# ---------------------------------------------------------------------------
# fill: AT-SPI2 EditableText in background first, verified-focus keyboard in foreground
# ---------------------------------------------------------------------------


def has_focus(atspi, obj: tuple[str, str], active_check: ActiveCheck | None) -> bool:
    """Would keystrokes land here? AT-SPI ``FOCUSED`` and, when the compositor can tell, window active."""
    if not has_atspi_focus(atspi, obj):
        return False
    if active_check is None:
        return True
    try:
        return active_check(obj) is not False
    except ATSPI_ERRORS:
        return False


def take_focus(
    atspi, obj: tuple[str, str], focus_window: Callable[[str], object] | None,
    active_check: ActiveCheck | None, window_id: str | None = None, wait: float = 0.3,
) -> bool:
    """Raise the window (compositor), ``Component.GrabFocus`` the field, poll until focus is verified."""
    if window_id and focus_window is not None:
        focus_window(window_id)
    grab_atspi_focus(atspi, obj)
    end = time.perf_counter() + wait
    while not (got := has_focus(atspi, obj, active_check)) and time.perf_counter() < end:
        time.sleep(0.01)
    return got


def active_window_matches(atspi, obj: tuple[str, str], active: Window | None) -> bool | None:
    """Is ``active`` (the compositor's active window) the window that owns ``obj``? ``None``: unknown."""
    if active is None:
        return None
    pid = atspi.pid_of(obj[0])
    if pid is not None and active.pid and active.pid != pid:
        return False
    return same_title(top_window_name(atspi, obj), active.title)


def _submit(keyboard_factory, atspi, obj, focus_ok: Callable[[], bool], path: str, got: str) -> ActionResult | None:
    """Enter on a field with verified focus; ``None`` on success, else the failure result."""
    if not focus_ok():
        return ActionResult(
            ok=False, action="fill", code="focus_failed", verified=True, effect="confirmed",
            path=path, delivery_mode="foreground", readback=got,
            message="Text was written but Enter was not sent: the field lost verified focus.",
        )
    try:
        with (keyboard_factory or UinputKeyboard)() as kb:
            kb.send_combo("enter")
    except OSError as e:
        return ActionResult(
            ok=False, action="fill", code="submit_failed", verified=True, effect="confirmed",
            path=path, delivery_mode="foreground", readback=got,
            message=f"Text was written but Enter could not be sent ({e}).",
        )
    return None


def fill(
    atspi, element: Element, text: str, *, submit: bool = False, delivery_mode: str = "background",
    window_id: str | None = None, keyboard_factory=None,
    focus_window: Callable[[str], object] | None = None, active_check: ActiveCheck | None = None,
) -> ActionResult:
    obj = element_ref(element)
    if obj is None:
        return ActionResult(
            ok=False, action="fill", code="action_failed", delivery_mode=delivery_mode,
            message="Element has no AT-SPI reference.",
        )
    text = str(text)

    def focus_ok() -> bool:
        return has_focus(atspi, obj, active_check) or take_focus(
            atspi, obj, focus_window, active_check, window_id
        )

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
        err = _submit(keyboard_factory, atspi, obj, focus_ok, "atspi_editable_text", got)
        return err or ActionResult(
            ok=True, action="fill", verified=True, effect="confirmed",
            path="atspi_editable_text", delivery_mode="foreground", readback=got,
            message=f"Filled '{element.label}' via EditableText and sent Enter.",
        )

    # 2) Keyboard fallback: foreground only, never without verified focus.
    if delivery_mode != "foreground":
        return ActionResult(
            ok=False, action="fill", code="foreground_required", delivery_mode=delivery_mode,
            message="Widget does not support background EditableText; retry with "
            "delivery_mode='foreground'.",
        )
    if not focus_ok():
        try:
            do_action(atspi, obj)
        except ATSPI_ERRORS:
            pass
        if not focus_ok():
            return ActionResult(
                ok=False, action="fill", code="focus_failed", delivery_mode="foreground",
                message="Target field did not gain verified focus; no keys sent.",
            )

    paste = needs_paste(text) and have_wl_copy()
    if needs_paste(text) and not paste and (any(ord(c) > 126 for c in text) or "\n" in text or "\r" in text):
        return ActionResult(
            ok=False, action="fill", code="paste_failed", delivery_mode="foreground", effect="suspected_noop",
            message="Text is Unicode/multiline and wl-copy is not available; the field was not touched.",
        )
    path, typed, got, ok = ("wl_paste" if paste else "uinput"), False, "", False
    before = read_element_text(atspi, obj)
    try:
        with (keyboard_factory or UinputKeyboard)() as kb:
            kb.send_combo("ctrl+a")
            kb.send_combo("backspace")
            if text == "":
                typed = True
            elif paste:
                typed = paste_text(kb, text)
            else:
                kb.type_ascii(text)
                typed = True
    except ValueError as e:
        return ActionResult(
            ok=False, action="fill", code="paste_failed", delivery_mode="foreground", path=path,
            effect="suspected_noop", message=str(e),
        )
    except OSError as e:
        return ActionResult(
            ok=False, action="fill", code="uinput_unavailable", delivery_mode="foreground",
            message=f"/dev/uinput is not accessible ({e}); no keys sent.",
        )
    if typed:
        end = time.perf_counter() + PASTE_POLL
        while True:
            got = read_element_text(atspi, obj)
            if shows_written(got, text, before):  # the old text must be gone: lost clear/keys do not count
                ok = True
                break
            if time.perf_counter() >= end:
                break
            time.sleep(0.015)
    if not typed:
        return ActionResult(
            ok=False, action="fill", code="paste_failed", verified=False, effect="suspected_noop",
            path=path, delivery_mode="foreground", readback=got,
            message="wl-copy failed; the field was not written.",
        )
    if ok and submit:
        err = _submit(keyboard_factory, atspi, obj, focus_ok, path, got)
        if err:
            return err
    return ActionResult(
        ok=ok, action="fill", verified=ok, effect="confirmed" if ok else "suspected_noop",
        path=path, delivery_mode="foreground", readback=got, code=None if ok else "not_verified",
        message=(
            f"Filled '{element.label}' via {'paste' if paste else 'keyboard'}{' and sent Enter' if submit else ''}."
            if ok else "Keys were sent but the field does not show the text."
        ),
    )


# ---------------------------------------------------------------------------
# Capture: whole-desktop PNG -> window crop at 1 PNG px = 1 logical px
# ---------------------------------------------------------------------------


def crop_png(png: bytes, left: int, top: int, right: int, bottom: int) -> bytes | None:
    """Crop with Pillow; ``None`` when Pillow is missing or the PNG is unreadable."""
    if Image is None:
        return None
    try:
        with Image.open(io.BytesIO(png)) as img:
            out = io.BytesIO()
            img.convert("RGBA").crop((left, top, right, bottom)).save(out, "PNG")
        return out.getvalue()
    except (OSError, ValueError):
        return None


def capture_snapshot(
    window: Window | None, box: tuple[float, float, float, float],
    capture_runner: Callable[[], bytes], elements: list[Element], annotate_som: bool,
) -> Snapshot:
    """Capture the desktop and crop it to ``window`` (clipped to ``box``), in logical coordinates."""

    def nothing(note: str) -> Snapshot:
        return Snapshot(snapshot_id="", window=window, mode="vision", note=note)

    bx, by, bw, bh = box
    region = (bx, by, bw, bh)
    if window is not None:
        if not window.on_screen:
            return nothing(
                f"Window {window.id} is minimized or on a workspace that is not visible; not capturing "
                "(kessel never changes your workspace or focus for a screenshot)."
            )
        grect = window.rect.global_rect if window.rect else None
        if grect:
            left, top = max(bx, grect[0]), max(by, grect[1])
            right, bottom = min(bx + bw, grect[0] + grect[2]), min(by + bh, grect[1] + grect[3])
            if right - left < 1 or bottom - top < 1:
                return nothing("Nothing to capture: the window is outside the desktop.")
            region = (left, top, right - left, bottom - top)
    try:
        png = capture_runner()
    except CaptureError as e:
        return nothing(f"Capture failed: {e}")
    phys = png_size(png)
    if phys is None:
        return nothing("Capture failed: the capture tool did not return a PNG.")

    ox, oy, w, h = (int(round(v)) for v in region)
    w, h = max(1, w), max(1, h)
    sx, sy = phys[0] / bw, phys[1] / bh  # physical px per logical px
    note: list[str] = []
    if (ox, oy, w, h) == (int(round(bx)), int(round(by)), int(round(bw)), int(round(bh))):
        out = resize_png(png, w, h)  # full desktop
    else:
        crop = crop_png(
            png, int(round((ox - bx) * sx)), int(round((oy - by) * sy)),
            int(round((ox - bx + w) * sx)), int(round((oy - by + h) * sy)),
        )
        if crop is None:  # no Pillow: hand back the whole desktop and say how to read it
            ox, oy, w, h = (int(round(v)) for v in box)
            out = png
            note.append("Pillow missing: full-desktop capture, not cropped to the window")
        else:
            out = resize_png(crop, w, h)
    got = png_size(out) or phys
    if got != (w, h):
        note.append(
            f"PNG is {got[0]}x{got[1]} physical px (not resized): "
            f"multiply image coordinates by {w / got[0]:.4f} before adding the origin"
        )
    use_som = bool(annotate_som and elements)
    if use_som:
        out = annotate_som_png(out, elements, ox, oy)
    note = [f"origin={ox},{oy}", f"size={w}x{h}", *note, "1 PNG px = 1 logical px; global = origin + pixel"]
    return Snapshot(
        snapshot_id="", window=window, elements=elements, width=w, height=h,
        mode="som" if use_som else "vision",
        image_b64=base64.b64encode(out).decode("ascii"), image_mime="image/png", note="; ".join(note),
    )
