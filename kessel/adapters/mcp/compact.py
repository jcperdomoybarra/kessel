"""Compact, lossless text formatting for structured reads and OCR lines.

The LLM-facing screen text is on the hot token budget: every repeated key, space or
verbose role name costs tokens on every snapshot.  This module keeps the output
human/LLM-readable while encoding the same information in a dense positional form.

Element line (one per control)::

    [index] role|label|value|x,y wxh|token|flags

* ``role`` is a short code whose original name is given once in the header legend
  (``roles: btn=button ...``); unknown roles are written verbatim.
* ``rect`` is capture-relative ``x,y wxh`` (or ``-``); coords keep ``%g`` precision.
* ``token`` is the element token, displayed as a 3-char URL-safe base64 prefix (18 bits
  instead of the 16 hex chars); the store accepts the prefix or the full token.
* ``flags`` is optional: compact ``editable``/state codes whose names are in the header legend.
"""

from __future__ import annotations

import base64
from typing import Any, Iterable

# Short, unambiguous role names.  Anything not listed stays verbatim.
ROLE_ABBREV: dict[str, str] = {
    "push button": "pbtn",
    "toggle button": "tbtn",
    "button": "btn",
    "checkbox": "chk",
    "check box": "chk",
    "radio button": "rad",
    "entry": "ent",
    "text": "txt",
    "password text": "pw",
    "textbox": "tb",
    "searchbox": "sb",
    "combo box": "cb",
    "combobox": "cbo",
    "link": "lnk",
    "menu item": "mi",
    "menu": "mnu",
    "menu bar": "mbar",
    "table cell": "tc",
    "column header": "chdr",
    "row header": "rh",
    "label": "lbl",
    "list item": "li",
    "tree item": "ti",
    "scroll pane": "pane",
    "panel": "pnl",
    "dialog": "dlg",
    "page tab": "ptab",
    "tab": "tab",
    "slider": "sld",
    "spin button": "spin",
    "progress bar": "pbar",
    "status bar": "sbar",
    "tool bar": "tbar",
    "paragraph": "para",
    "heading": "hd",
    "section": "sec",
    "image": "img",
    "icon": "ico",
    "separator": "sep",
    "frame": "frm",
    "filler": "fill",
}
EDITABLE_ROLES = frozenset({"entry", "text", "password text"})

# Compact state/flag names; the header legend expands the ones used in a snapshot.
FLAG_ABBREV: dict[str, str] = {
    "editable": "ed",
    "disabled": "dis",
    "checked": "chk",
    "focused": "foc",
    "selected": "sel",
    "pressed": "prs",
    "expanded": "exp",
    "collapsed": "col",
    "required": "req",
    "invalid": "inv",
    "readonly": "ro",
    "read-only": "ro",
}


def abbreviate_role(role: str) -> str:
    return ROLE_ABBREV.get(role, role)


def abbreviate_flag(flag: str) -> str:
    return FLAG_ABBREV.get(flag, flag)


TOKEN_DISPLAY_LEN = 3


def full_display_token(token: str) -> str:
    """URL-safe base64 of a 16-hex token (11 chars); non-hex custom tokens stay verbatim."""
    raw = str(token or "")
    if len(raw) == 16 and all(c in "0123456789abcdef" for c in raw):
        return base64.urlsafe_b64encode(bytes.fromhex(raw)).decode("ascii").rstrip("=")
    return raw


def display_token(token: str, length: int = TOKEN_DISPLAY_LEN) -> str:
    """Short opaque token sent to the LLM; ``SnapshotStore`` accepts it or the full token."""
    full = full_display_token(token)
    if full == token:
        return full
    return full[:length]


def format_rect(rect: Any, ox: float = 0.0, oy: float = 0.0) -> str:
    if rect is None:
        return "-"
    g = getattr(rect, "global_rect", None)
    if not g:
        return "-"
    return f"{g[0] - ox:g},{g[1] - oy:g} {g[2]:g}x{g[3]:g}"


def _element_flags(element: Any, *, include_editable: bool = True) -> list[str]:
    attrs = getattr(element, "attributes", {}) or {}
    flags: list[str] = []
    editable = bool(attrs.get("editable")) or getattr(element, "role", "") in EDITABLE_ROLES
    if include_editable and editable:
        flags.append("editable")
    for state in attrs.get("states") or ():
        state = str(state)
        if state and state not in flags:
            flags.append(state)
    return flags


def format_element(element: Any, ox: float = 0.0, oy: float = 0.0, *,
                   include_editable: bool = True) -> str:
    """One compact element line: ``[i] role|label|value|rect|token[|flags]``."""
    flags = _element_flags(element, include_editable=include_editable)
    line = (
        f"[{element.index}] {abbreviate_role(element.role)}"
        f"|{element.label or ''}|{element.value or ''}"
        f"|{format_rect(element.rect, ox, oy)}|{display_token(element.token)}"
    )
    if flags:
        line += "|" + ",".join(abbreviate_flag(flag) for flag in flags)
    return line


def roles_legend(elements: Iterable[Any]) -> str:
    """Header legend for the role abbreviations actually present in this snapshot."""
    seen: dict[str, list[str]] = {}
    for element in elements:
        role = getattr(element, "role", "")
        short = abbreviate_role(role)
        if short != role:
            names = seen.setdefault(short, [])
            if role not in names:
                names.append(role)
    if not seen:
        return ""
    return ",".join(f"{short}={'/'.join(names)}" for short, names in sorted(seen.items()))


def flags_legend(elements: Iterable[Any]) -> str:
    """Header legend for the flag abbreviations actually present in this snapshot."""
    seen: dict[str, list[str]] = {}
    for element in elements:
        for flag in _element_flags(element):
            short = abbreviate_flag(flag)
            if short != flag:
                names = seen.setdefault(short, [])
                if flag not in names:
                    names.append(flag)
    if not seen:
        return ""
    return ",".join(f"{short}={'/'.join(names)}" for short, names in sorted(seen.items()))


def format_legend(elements: Iterable[Any]) -> str:
    """One-line format description (+ role/flag legends when abbreviations are used)."""
    elements = list(elements)
    line = "fmt: [i] role|label|value|x,y wxh|token|flags"
    if legend := roles_legend(elements):
        line += f"; roles: {legend}"
    if legend := flags_legend(elements):
        line += f"; flags: {legend}"
    return line


def format_ocr_line(line: dict[str, Any]) -> str:
    text = str(line.get("text", "")).replace("\n", " ").strip()
    return f"{text}@{float(line.get('cx', 0)):g},{float(line.get('cy', 0)):g}"
