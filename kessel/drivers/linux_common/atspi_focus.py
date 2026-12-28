"""What has the keyboard in a window, and which shortcut selects all there. Read-only AT-SPI questions asked
right before typing; ``atspi`` is an :class:`~.atspi.AtspiClient` or a test fake."""

from __future__ import annotations

import time

from ...core.types import Window
from .atspi import BUDGET, GLIB_ERRORS, WIDE_NODE, A, _left_ms, should_walk_carefully

try:  # pure helpers must stay importable where gi is missing (e.g. the 3.11 venv)
    from gi.repository import GLib
except (ImportError, ValueError):
    GLib = None

ERRORS = (RuntimeError, OSError, *GLIB_ERRORS)
LIBREOFFICE = ("libreoffice", "soffice")
ROLE_ALERT, ROLE_DIALOG, ROLE_FILE_CHOOSER, ROLE_MENU_BAR, ROLE_TABLE = 2, 16, 19, 34, 55
STATE_EDITABLE, STATE_FOCUSED, STATE_MULTI_LINE, STATE_SHOWING, STATE_SINGLE_LINE = 7, 12, 17, 25, 26
STATE_IS_DEFAULT = 39
BUTTON_ROLES = frozenset({43, 88, 129})  # push button, link, button
TEXT_ROLES = frozenset({29, 116})  # label, static text
# menus, bars, combo boxes, lists, tables and trees: many nodes, never where a dialog's buttons or question are
NO_DIALOG_BUTTONS = frozenset({11, 31, 33, 34, 41, 54, 55, 63, 65, 66, 98})
SELECT_ALL_NAMES = ("select all", "seleccionar todo")
# Focused controls that take no text. A list or table may search as one types, hence only a warning. Anything
# else (canvas, terminal, web document, panel...) may well be writable and is not judged.
NO_TEXT_ROLES = {
    7: "check box", 8: "check menu item", 11: "combo box", 31: "list", 32: "list item", 33: "menu",
    35: "menu item", 37: "tab", 43: "button", 44: "radio button", 45: "radio menu item", 51: "slider",
    55: "table", 56: "table cell", 62: "toggle button", 66: "tree table", 88: "link", 91: "tree item", 129: "button",
}
MAX_NODES = 1500
CHROME_ROLES = frozenset({33, 34, 41, 54, 63})  # menus and bars: hundreds of nodes, never where a text is


def _has(bits: int, state: int) -> bool:
    return bool(bits >> state & 1)


def _children(atspi, objs: list, end: float) -> list:
    got = atspi.many([(o, A + "Accessible", "GetChildren", None) for o in objs], ms=_left_ms(end))
    return [tuple(c) for kids in got if kids for c in kids[0]]


def _menu_bar(atspi, obj, end: float):
    """The window's own menu bar, a few levels down (GTK fillers sit above it); wide nodes are not opened."""
    level = [obj]
    for _ in range(6):
        counts = atspi.many([(o, *atspi.prop("ChildCount")) for o in level], ms=_left_ms(end))
        level = _children(atspi, [o for o, n in zip(level, counts) if n and 0 < n[0] <= WIDE_NODE], end)
        roles = atspi.many([(o, A + "Accessible", "GetRole", None) for o in level], ms=_left_ms(end))
        if bar := next((o for o, r in zip(level, roles) if r and r[0] == ROLE_MENU_BAR), None):
            return bar
    return None


def _select_all_binding(atspi, bar, end: float) -> str | None:
    """``"ctrl+e"`` from the accelerator of the Select All item (``mnemonic;path;<Control>e``)."""
    items = _children(atspi, _children(atspi, [bar], end), end)
    names = atspi.many([(o, *atspi.prop("Name")) for o in items], ms=_left_ms(end))
    for item, name in zip(items, names):
        if not (name and str(name[0]).strip().casefold() in SELECT_ALL_NAMES):
            continue
        got = atspi.call(item, A + "Action", "GetKeyBinding", GLib.Variant("(i)", (0,)) if GLib else 0, ms=1000)
        accel = str(got[0]).split(";")[-1]
        keys = [k for k in accel.replace(">", "<").split("<") if k]
        if not keys or "<" not in accel:
            return None
        mods = [{"control": "ctrl", "primary": "ctrl"}.get(m.casefold(), m.casefold()) for m in keys[:-1]]
        return "+".join([*mods, keys[-1].lower()])
    return None


def _focused_by_walk(atspi, obj, end: float) -> list[tuple[int, int]]:
    """``[(role_id, state bits)]`` of the focused objects under ``obj``. Level by level, never into a hidden or
    wide node: LibreOffice hangs when asked for the children (or the matches) of a Calc sheet."""
    frontier, visited, found = [obj], 1, []
    while frontier and visited < MAX_NODES and time.perf_counter() < end:
        got = atspi.many(
            [c for o in frontier for c in ((o, *atspi.prop("ChildCount")), (o, A + "Accessible", "GetRole", None),
                                           (o, A + "Accessible", "GetState", None))], ms=_left_ms(end))
        open_ = []
        for i, o in enumerate(frontier):
            n, role, state = got[3 * i: 3 * i + 3]
            if not (n and role and state):
                continue
            bits = state[0][0]
            if o != obj and _has(bits, STATE_FOCUSED):
                found.append((role[0], bits))
            if (o == obj or _has(bits, STATE_SHOWING)) and 0 < n[0] <= WIDE_NODE and role[0] not in CHROME_ROLES:
                open_.append(o)
        frontier = _children(atspi, open_, end)[:MAX_NODES - visited]
        visited += len(frontier)
    return found


def select_all_keys(atspi, window: Window) -> tuple[str | None, str]:
    """``(combo, "")`` that selects all where the keyboard is, or ``(None, why it cannot be known)``.

    Only LibreOffice needs asking: its document windows take their shortcuts from the UI language (in Spanish
    Ctrl+A is "Open" and Ctrl+E selects all), while its GTK fields and dialogs keep Ctrl+A.
    """
    if not window.app.casefold().startswith(LIBREOFFICE) or window.modal or window.transient_for:
        return "ctrl+a", ""
    unreadable = ("LibreOffice's menus cannot be read over accessibility, so its select-all shortcut is unknown "
                  "(it depends on the UI language); enable toolkit-accessibility and restart LibreOffice")
    end = time.perf_counter() + BUDGET
    try:
        obj = atspi.find_window(window)
        if obj is None:
            return None, unreadable
        if (bar := _menu_bar(atspi, obj, end)) is None:
            role = atspi.call(obj, A + "Accessible", "GetRole", ms=1000)[0]
            return ("ctrl+a", "") if role in (ROLE_ALERT, ROLE_DIALOG, ROLE_FILE_CHOOSER) else (None, unreadable)
        if (combo := _select_all_binding(atspi, bar, end)) is None:
            return None, "no 'Select All' shortcut was found in its menus"
        if combo == "ctrl+a":
            return combo, ""
        focused = _focused_by_walk(atspi, obj, time.perf_counter() + BUDGET)
    except ERRORS as e:
        return None, f"{unreadable} ({e})"
    editable = [(role, bits) for role, bits in focused if _has(bits, STATE_EDITABLE)]
    if any(role != ROLE_TABLE and _has(bits, STATE_MULTI_LINE) for role, bits in editable):
        return combo, ""  # the document itself
    if any(role == ROLE_TABLE for role, _ in focused):
        return None, ("the focus is on the spreadsheet grid, where select-all would take every cell and clearing "
                      "would empty the sheet (typing over a cell replaces it)")
    if any(_has(bits, STATE_SINGLE_LINE) for _, bits in editable):
        return "ctrl+a", ""
    return None, (f"the focus is not in a text that accessibility shows (find bar, formula line...), where "
                  f"select-all may be ctrl+a or {combo}")


def _state_rule(state: int):
    """Collection match rule: every object in ``state``."""
    words = [0, 0]
    words[state // 32] = 1 << state % 32
    return GLib.Variant("((aiia{ss}iaiiasib)uib)", ((words, 1, {}, 1, [0] * 5, 1, [], 1, False), 1, 0, True))


def read_dialog(atspi, window: Window) -> tuple[list[tuple[str, bool, bool]], bool, list[str]] | None:
    """``([(label, focused, default) of each button], something has the focus, texts)`` of a dialog, None if it
    cannot be read. Asked only when a key or an answer is about to act on a dialog."""
    end = time.perf_counter() + BUDGET
    buttons, texts, focused = [], [], False
    try:
        obj = atspi.find_window(window)
        if obj is None:
            return None
        frontier, visited, named = [obj], 1, []  # named: (role, focused, default, object) of buttons and texts
        while frontier and visited < MAX_NODES and time.perf_counter() < end:
            got = atspi.many([c for o in frontier for c in (
                (o, *atspi.prop("ChildCount")), (o, A + "Accessible", "GetRole", None),
                (o, A + "Accessible", "GetState", None))], ms=_left_ms(end))
            open_ = []
            for i, o in enumerate(frontier):
                n, role, state = got[3 * i: 3 * i + 3]
                if not (role and state):
                    continue
                bits, high = state[0][0], state[0][1]
                if o != obj and not _has(bits, STATE_SHOWING):
                    continue
                has = o != obj and _has(bits, STATE_FOCUSED)
                focused = focused or has
                if role[0] in BUTTON_ROLES or role[0] in TEXT_ROLES:
                    named.append((role[0], has, _has(high, STATE_IS_DEFAULT - 32), o))
                if n and 0 < n[0] <= WIDE_NODE and role[0] not in NO_DIALOG_BUTTONS:
                    open_.append(o)
            frontier = _children(atspi, open_, end)[:MAX_NODES - visited]
            visited += len(frontier)
        got = atspi.many([*((o, *atspi.prop("Name")) for *_, o in named), (obj, *atspi.prop("Description"))],
                         ms=_left_ms(end))
        for (role, has, default, _), name in zip(named, got):
            label = str(name[0] or "").strip() if name else ""
            if role in BUTTON_ROLES:
                buttons.append((label, has, default))
            elif label:
                texts.append(label)
        if got[-1] and got[-1][0]:
            texts.append(str(got[-1][0]))
    except Exception:  # the caller decides what an unreadable dialog means
        return None
    return buttons, focused, texts


def non_text_focus(atspi, window: Window) -> tuple[str, str] | None:
    """``(role, name)`` of the focused control of ``window`` when it positively takes no text, else None (it
    does, or nothing says so). One Collection query; LibreOffice and GTK4 / Qt are left unjudged."""
    try:
        obj = atspi.find_window(window)
        if obj is None or should_walk_carefully(atspi.app_name(obj), atspi.heavy):
            return None
        rule = _state_rule(STATE_FOCUSED) if GLib else None
        found = [tuple(o) for o in atspi.call(obj, A + "Collection", "GetMatches", rule, ms=300)[0]]
        got = atspi.many([c for o in found for c in ((o, A + "Accessible", "GetRole", None),
                                                     (o, A + "Accessible", "GetState", None))], ms=300)
        replies = list(zip(found, got[::2], got[1::2]))
        if any(state and _has(state[0][0], STATE_EDITABLE) for _, _, state in replies):
            return None
        for o, role, _ in replies:
            if role and role[0] in NO_TEXT_ROLES:
                name = atspi.call(o, *atspi.prop("Name"), ms=300)[0]
                return NO_TEXT_ROLES[role[0]], str(name).strip()[:60]
    except Exception:  # advisory: never a reason to not type
        return None
    return None
