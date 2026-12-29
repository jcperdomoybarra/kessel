"""AT-SPI2 action helpers that do not depend on any compositor (no window manager or input tool here).

``atspi`` is any object with ``call(obj, iface, method, args=None, ms=...)`` and ``pid_of`` (an
:class:`~.atspi.AtspiClient` or a test fake). Importable without ``gi``.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

from ...core.types import ActionResult, Element
from .atspi import GLIB_ERRORS, ROLE_APPLICATION, ROOT, A

try:  # pure helpers must stay importable where gi is missing (e.g. the 3.11 venv)
    from gi.repository import GLib
except (ImportError, ValueError):
    GLib = None

ATSPI_ERRORS = (RuntimeError, OSError, *GLIB_ERRORS)
STATE_FOCUSED = 1 << 12
GTK4_CLICK_S = 0.27  # a GTK4 button shows itself pressed for 250 ms before it acts
HELD_MAX_S = 0.25
STATE_PRESSED = 1 << 20
STATE_EDITABLE = 1 << 7
STATE_ENABLED = 1 << 8
STATE_SENSITIVE = 1 << 24  # dropped on a greyed-out control; ENABLED goes with it, but GTK4 never sets that one
IO_TIMED_OUT = 24  # G_IO_ERROR_TIMED_OUT: a D-Bus call that got no reply in time
EDITABLE_ROLE_NAMES = ("entry", "text", "password text", "combo box", "spin button")
# GtkCellAccessible lists "expand or contract" first: these are pressed by action name, never by position
CELL_ROLE_NAMES = ("table cell", "tree item", "row header")
CELL_PRESS_ACTIONS = ("click", "press", "activate", "open", "jump")
INVISIBLE = dict.fromkeys(map(ord, "\u200b\ufeff\ufffc"))  # rich web editors keep these around the text


def norm_text(text: str) -> str:
    return " ".join(str(text).split())


def shows_written(got: str, text: str, before: str) -> bool:
    """Does the field show ``text`` in place of ``before``? A web field may reflow spaces or add to the text, but
    what it held must be gone: lost keys, or a lost clear, leave it there."""
    seen, want, old = (norm_text(str(t).translate(INVISIBLE)) for t in (got, text, before))
    if not want:
        return not seen
    return seen == want or (want in seen and (not old or old not in seen))


def variant(sig: str, value: Any) -> Any:
    return GLib.Variant(sig, value) if GLib is not None else value


def get_prop(atspi, obj, name: str, iface: str = A + "Accessible") -> Any:
    return atspi.call(
        obj, "org.freedesktop.DBus.Properties", "Get", variant("(ss)", (iface, name)), ms=1000
    )[0]


def read_element_text(atspi, obj: tuple[str, str]) -> str:
    """Text of an editable control (``Text.GetText``), falling back to its accessible name."""
    try:
        count = int(get_prop(atspi, obj, "CharacterCount", A + "Text") or 0)
        if count <= 0:
            return ""
        return str(atspi.call(obj, A + "Text", "GetText", variant("(ii)", (0, count)), ms=1000)[0])
    except ATSPI_ERRORS:
        try:
            return str(get_prop(atspi, obj, "Name") or "")
        except ATSPI_ERRORS:
            return ""


def top_window_name(atspi, obj: tuple[str, str]) -> str:
    """Title of the AT-SPI window containing ``obj`` (the node right under the application)."""
    name, o = "", obj
    for _ in range(60):
        if atspi.call(o, A + "Accessible", "GetRole", ms=1000)[0] == ROLE_APPLICATION:
            return name
        name = str(get_prop(atspi, o, "Name") or "")
        parent = tuple(get_prop(atspi, o, "Parent") or ())
        if len(parent) != 2 or parent[1].endswith("/null"):
            return name
        o = parent
    return name


def do_action(atspi, obj, index: int = 0) -> bool:
    return bool(atspi.call(obj, A + "Action", "DoAction", variant("(i)", (index,)), ms=2000)[0])


def cell_press_index(atspi, obj: tuple[str, str]) -> int | None:
    """Index of the action that presses a cell, or None: a wrong action must not pass for a click."""
    count = int(get_prop(atspi, obj, "NActions", A + "Action") or 0)
    names = [str(atspi.call(obj, A + "Action", "GetName", variant("(i)", (i,)), ms=1000)[0]).casefold()
             for i in range(min(count, 8))]
    return next((names.index(n) for n in CELL_PRESS_ACTIONS if n in names), None)


def grab_atspi_focus(atspi, obj: tuple[str, str]) -> bool:
    """``Component.GrabFocus``; ``False`` if the widget does not implement it or the call failed."""
    try:
        atspi.call(obj, A + "Component", "GrabFocus", ms=1000)
    except ATSPI_ERRORS:
        return False
    return True


def has_atspi_focus(atspi, obj: tuple[str, str]) -> bool:
    """Is the control's AT-SPI state ``FOCUSED``? (Window-level checks are the compositor's business.)"""
    try:
        state = atspi.call(obj, A + "Accessible", "GetState", ms=1000)[0]
    except ATSPI_ERRORS:
        return False
    return bool(state and state[0] & STATE_FOCUSED)


def usable_state(atspi, obj: tuple[str, str], *, raise_timeout: bool = False) -> int | None:
    """The ENABLED and SENSITIVE bits, 0 on a greyed-out control; None if the state is unreadable or empty."""
    try:
        state = atspi.call(obj, A + "Accessible", "GetState", ms=1000)[0]
    except ATSPI_ERRORS as e:
        if raise_timeout and timed_out(e):
            raise
        return None
    return state[0] & (STATE_ENABLED | STATE_SENSITIVE) if state and any(state) else None


def is_writable_web_field(atspi, obj: tuple[str, str]) -> bool:
    """An editable, enabled field of a Chromium application."""
    state = atspi.call(obj, A + "Accessible", "GetState", ms=1000)[0]
    wanted = STATE_EDITABLE | STATE_SENSITIVE
    return (bool(state) and state[0] & wanted == wanted
            and str(get_prop(atspi, (obj[0], ROOT[1]), "ToolkitName", A + "Application")) == "Chromium")


def wait_released(atspi, obj: tuple[str, str]) -> None:
    """A Qt button stays PRESSED for 100 ms and acts on release. Capped: one with a menu stays down while it is open."""
    deadline = time.monotonic() + HELD_MAX_S
    with contextlib.suppress(*ATSPI_ERRORS):  # gone with its dialog, or the app is busy acting
        while (left := deadline - time.monotonic()) > 0:
            state = atspi.call(obj, A + "Accessible", "GetState", ms=max(1, int(left * 1000)))[0]
            if not (state and state[0] & STATE_PRESSED):
                return
            time.sleep(0.01)


def is_editable(element: Element) -> bool:
    return element.attributes.get("editable") is True or element.role in EDITABLE_ROLE_NAMES


def element_ref(element: Element) -> tuple[str, str] | None:
    ref = element.native_ref
    if isinstance(ref, (tuple, list)) and len(ref) == 2:
        return tuple(ref)
    return None


def try_set_text_contents(atspi, obj: tuple[str, str], text: str) -> bool:
    """``EditableText.SetTextContents``; ``False`` on refusal or any AT-SPI error."""
    try:
        return bool(atspi.call(obj, A + "EditableText", "SetTextContents", variant("(s)", (text,)), ms=2000)[0])
    except ATSPI_ERRORS:
        return False


def timed_out(e: BaseException) -> bool:
    return getattr(e, "domain", "") == "g-io-error-quark" and getattr(e, "code", None) == IO_TIMED_OUT


def unanswered_press(atspi, obj: tuple[str, str], element: Element) -> ActionResult:
    """``DoAction`` was sent and got no reply: a Qt action that opens a modal dialog returns only when that closes.
    An app that still answers is in such a loop and the press ran; calling it failed would get it pressed twice."""
    try:
        atspi.call(obj, A + "Accessible", "GetState", ms=1000)
    except ATSPI_ERRORS as e:  # any other error is an answer too: the control may be gone with its window
        if timed_out(e):
            return ActionResult(
                ok=False, action="press", code="no_reply", path="atspi_action", effect="unverifiable",
                message=f"The press on '{element.label}' was sent but the app stopped answering; it may still "
                "run: read the screen before pressing it again.",
            )
    return ActionResult(
        ok=True, action="press", path="atspi_action", delivery_mode="background", effect="unverifiable",
        data={"no_reply": True},
        message=f"Pressed '{element.label}'; no reply yet (usually a dialog it opened): do not press it again, "
        "read the screen.",
    )


def press_atspi(atspi, element: Element) -> ActionResult:
    obj = element_ref(element)
    if obj is None:
        return ActionResult(
            ok=False, action="press", code="action_failed", path="atspi_action",
            message="Element has no AT-SPI reference.",
        )
    # an item of a Qt combo box list, where the pointer cannot be aimed at it (Wayland): don't claim a pick
    if element.attributes.get("view"):
        return ActionResult(
            ok=False, action="press", code="highlight_only", path="atspi_action",
            message=f"'{element.label}': its action only highlights it, nothing was chosen; "
                    "use click_text, or the arrow keys and Return.",
        )
    try:
        usable = usable_state(atspi, obj, raise_timeout=True)
    except ATSPI_ERRORS:  # a frozen app: a press would only queue up and run later, after more timeouts
        return ActionResult(
            ok=False, action="press", code="action_failed", path="atspi_action",
            message=f"The app is not answering; '{element.label}' was not pressed. Retry in a moment.",
        )
    if usable is not None and not usable & STATE_SENSITIVE:
        return ActionResult(
            ok=False, action="press", code="element_disabled", path="atspi_action",
            message=f"'{element.label}' is disabled; nothing was pressed.",
        )
    if is_editable(element):  # DoAction alone often leaves a web field unfocused: type would land elsewhere
        with contextlib.suppress(*ATSPI_ERRORS):
            atspi.call(obj, A + "Component", "GrabFocus", ms=1000)
    index, sent = 0, False
    try:
        if element.role in CELL_ROLE_NAMES:
            index = cell_press_index(atspi, obj)
            if index is None:
                return ActionResult(
                    ok=False, action="press", code="action_failed", path="atspi_action",
                    message=f"'{element.label}' has no press action; use click_text or click_xy.",
                )
        sent = True
        done = do_action(atspi, obj, index)
        # only GTK4 says SENSITIVE without ENABLED; what comes next must find the button's effect
        if done and usable == STATE_SENSITIVE and element.role in ("button", "toggle button"):
            time.sleep(GTK4_CLICK_S)
        elif done and element.role == "button":
            wait_released(atspi, obj)
    except ATSPI_ERRORS as e:
        if sent and timed_out(e):
            return unanswered_press(atspi, obj, element)
        return ActionResult(
            ok=False, action="press", code="action_failed", path="atspi_action",
            message=f"DoAction({index}) failed on '{element.label}': {e}",
        )
    if not done:
        return ActionResult(
            ok=False, action="press", code="action_failed", path="atspi_action",
            message=f"'{element.label}' refused DoAction({index}).",
        )
    return ActionResult(
        ok=True, action="press", path="atspi_action", delivery_mode="background",
        effect="unverifiable", message=f"Pressed '{element.label}'.",
    )
