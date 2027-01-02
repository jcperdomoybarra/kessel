"""MTP (Multi-Step Speculative Execution) for ``kessel_run(steps=[...])``.

The LLM sends a declarative program of a few steps in ONE turn; :class:`MtpRunner` executes it locally
at native speed, verifies every step (OCR / accessibility read-back, visual settle) and stops at the
first failure, returning what the screen really shows so the LLM can correct from there.

Stdlib + ``kessel.core`` + ``kessel.adapters.mcp.launch`` only. OCR/visual waits (``perception``) and the
per-app memory (``engram``) are injected objects or dicts of callables; both are optional and every
call into them is best-effort, so the runner works (degraded) without them and never imports drivers.

Contracts match ``kessel.perception`` (pass the module itself) and ``kessel.core.engram.EngramStore``
without importing them; all coordinates are capture-relative logical pixels (global = origin + pixel):

* ``perception.ocr_png(png) -> (lines, engine_name)`` (or ``ocr(png) -> lines``); a line is an
  ``OcrLine``/dict with ``text`` and ``x, y, w, h`` (or ``cx, cy``).
* ``perception.find_text_matches(lines, query) -> [line]`` gets the raw OCR lines and returns every
  equally good hit (``find_text_match -> line | None`` also works; default ``kessel.core.textmatch``).
* ``perception.wait_visual_ready(grab_png, *, timeout_s, stable_ms) -> (png, {"ready": bool})``
* ``perception.wait_visual_settled(grab_png, *, baseline_png, require_change, stable_ms, timeout_s)
  -> (png, {"settled": bool})`` — ``grab_png()`` returns fresh PNG bytes or None.
* ``engram.should_skip_structured(app)``, ``engram.record_inspect(app, *, structured_count, latency_ms,
  used_ocr)``, ``engram.lookup_anchor(app, key)``, ``engram.remember_anchor(app, key, *, anchor_text,
  rel_x, rel_y, win_w, win_h)``, ``engram.invalidate_anchor(app, key)``, ``engram.hints_for_app(app)``.

Step indices in the result are 0-based; ``completed`` counts the steps that succeeded.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import inspect
import itertools
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from kessel.adapters.mcp import launch as launch_mod
from kessel.adapters.mcp.compact import format_element, format_legend, format_ocr_line
from kessel.adapters.mcp.launch import (find_secret_prompt, is_secret_prompt, normalize_app_key, opened_since,
                                        prompt_note, prompt_only_message, resolve_launch_command, spawn_detached,
                                        windows_alias_match)
from kessel.core import cdp as cdp_mod
from kessel.core import textmatch
from kessel.core.engine import APP_UNRESPONSIVE, KesselEngine
from kessel.core.safety import StaleElementError, confirmation_token, is_answer, judged_by_screen
from kessel.core.textmatch import normalize_text
from kessel.core.types import ActionResult, Element, Rect, Snapshot, Window

MAX_STEPS = 20
NARROW_WINDOW_MAX_WIDTH = 1000  # tiled windows narrower than this get one temporary maximize retry
MAXIMIZE_SETTLE_S = 0.35
# Drivers with ``reports_modal`` only (X11, Hyprland, Windows): a dialog is mapped / unmapped some ms after the click or key.
MODAL_SETTLE_S = 0.2  # upper bound while the driver says a window may still be on its way
MODAL_POLL_S = 0.02  # short poll interval, and the fallback grace where the driver cannot report pending windows
INPUT_OPS = frozenset({"click_text", "click_xy", "type", "keys", "press", "fill", "scroll"})
DIALOG_TRIGGER_OPS = frozenset({"click_text", "click_xy", "keys", "press"})  # plus any submit
RETURN_IMAGE_MODES = ("on_failure", "always", "never")
BUTTON_LABEL_WORDS = 6  # a longer run of words is running prose, not a button label
WORD_GAP = 0.8  # x word height: words further apart are separate controls (menu-bar items)
BORDER = re.compile(r"[|¦\[\]{}()]+")  # a button's border as OCR reads it: it never joins two labels
FILE_NAME = re.compile(r"\s*\S+\.[^\W_]{1,5}\s*")  # 'borrar.txt': clicking it selects a file, it deletes nothing
EDITABLE_TARGET_ROLES = ("entry", "text", "password text", "textbox", "searchbox", "spinbutton", "spin button")
# Their AT-SPI action is not a click (a cell expands or activates): click_text clicks them where they are.
POINTER_ROLES = ("table cell", "tree item", "icon", "desktop icon", "row header")
_COMMAND_ROLES = frozenset({"button", "check box", "radio button", "menu item", "menu", "link"})
# A structured read this thin on a large window also gets OCR (same window area as ADR-02).
POOR_READ_MAX_CONTROLS = 3
LARGE_WINDOW_PX = 400_000
# ``auto`` also OCRs a large area of the window that no listed control explains (icon view, page, result).
GAP_MIN_SHARE = 0.15  # of the window
GAP_MIN_SIDE = 80
GAP_CELL = 8
BIG_CONTROL_SHARE = 0.10  # a control this large explains its area only if the read carries its content
GAP_REGIONS = 3  # blank areas looked past before giving up
WAIT_OCR_EVERY_S = 1.0  # wait_text: how soon, and how often at most, a miss is checked by OCR
WAIT_OCR_EVERY_CDP_S = 5.0  # the same where CDP reads the page: OCR only adds canvas / image text
# An in-window "unsaved changes" prompt (Qt Quick, Electron, GTK sheets) is no separate window: its buttons are read.
CLOSE_PROMPT_ROLES = ("dialog", "alert", "alertdialog", "alert dialog", "message dialog")
CLOSE_PROMPT_DESTRUCTIVE = frozenset({
    "save", "discard", "don't save", "do not save", "close without saving", "quit", "guardar", "descartar",
    "no guardar", "cerrar sin guardar"})
CLOSE_PROMPT_SAFE = frozenset({"cancel", "keep editing", "cancelar", "seguir editando", "exit", "salir"})


def _offers_discard(labels: list[str]) -> bool:
    """Before a close was even asked for, only a discard-type button proves an unsaved-changes prompt:
    a settings window's plain Save/Cancel pair must still close."""
    keys = {re.sub(r"[_&…]|\.{3}", "", label.replace("’", "'")).strip().lower() for label in labels}
    return bool(keys & (CLOSE_PROMPT_DESTRUCTIVE - {"save", "guardar", "quit"}))


def _close_prompt_buttons(elements: list[Element]) -> list[str]:
    """Labels of an in-window close confirmation (a save/discard/quit action plus another), else ``[]``."""
    known = CLOSE_PROMPT_DESTRUCTIVE | CLOSE_PROMPT_SAFE
    has_dialog = any(e.role.lower() in CLOSE_PROMPT_ROLES for e in elements)
    found: dict[str, str] = {}
    for e in elements:
        if e.role == "label" or not (has_dialog or "button" in e.role.lower()):
            continue
        key = re.sub(r"[_&…]|\.{3}", "", (e.label or "").replace("’", "'")).strip().lower()
        if key in known:
            found.setdefault(key, e.label.strip())
    if len(found) >= 2 and found.keys() & CLOSE_PROMPT_DESTRUCTIVE:
        return list(found.values())
    return []


_REQ = object()
_NUM = (int, float)
_WIN = (str, int)

# op -> {arg: (types, default)}; _REQ marks required arguments, None marks optional ones.
OPS: dict[str, dict[str, tuple[Any, Any]]] = {
    "launch": {"app": (str, _REQ), "args": (list, None), "reuse_existing": (bool, True), "focus": (bool, True),
               "wait_ready": (bool, True), "wait_seconds": (_NUM, 12.0), "settle_ms": (int, 800)},
    "open_url": {"url": (str, _REQ), "cdp": (bool, True), "wait_ready": (bool, True), "timeout_s": (_NUM, 12.0)},
    "focus": {"window": (_WIN, _REQ)},
    "maximize": {"window": (_WIN, None), "restore": (bool, False)},
    "close": {"window": (_WIN, None), "wait_s": (_NUM, 3.0)},
    # mode "text": the on-screen headings/paragraphs of a web page, no controls, OCR or PNG
    "read_screen": {"window": (_WIN, None), "mode": (str, "auto"), "include_image": (bool, False),
                    "max_elements": (int, 200)},
    "click_text": {"match": (str, _REQ), "window": (_WIN, None), "delivery_mode": (str, "foreground"),
                   "remember_as": (str, None), "confirmed": (bool, False), "confirmation_token": (str, None), "button": (str, "left"),
                   "click_count": (int, 1), "nth": (int, None)},
    "click_xy": {"x": (_NUM, _REQ), "y": (_NUM, _REQ), "button": (str, "left"), "click_count": (int, 1),
                 "coord_space": (str, "relative"), "delivery_mode": (str, "foreground"), "window": (_WIN, None)},
    "press": {"index": (int, _REQ), "token": (str, None), "snapshot_id": (str, None),
              "confirmed": (bool, False), "confirmation_token": (str, None), "delivery_mode": (str, "background")},
    "fill": {"index": (int, _REQ), "text": (str, _REQ), "token": (str, None), "snapshot_id": (str, None),
             "submit": (bool, False), "confirmed": (bool, False), "confirmation_token": (str, None),
             "delivery_mode": (str, "background")},
    "type": {"text": (str, _REQ), "submit": (bool, False), "clear": (bool, False),
             "confirmed": (bool, False), "confirmation_token": (str, None), "delivery_mode": (str, "foreground"),
             "window": (_WIN, None)},
    "keys": {"combo": (str, _REQ), "confirmed": (bool, False), "confirmation_token": (str, None), "delivery_mode": (str, "foreground"),
             "window": (_WIN, None)},
    "scroll": {"direction": (str, _REQ), "amount": (int, 3), "x": (_NUM, None), "y": (_NUM, None),
               "coord_space": (str, "relative"), "delivery_mode": (str, "foreground"), "window": (_WIN, None)},
    "wait_ready": {"timeout_s": (_NUM, 15.0), "stable_ms": (int, 800), "window": (_WIN, None)},
    "wait_settled": {"timeout_s": (_NUM, 25.0), "stable_ms": (int, 600), "require_change": (bool, None),
                     "window": (_WIN, None)},
    "assert_text": {"contains": (str, _REQ), "refresh": (bool, True)},
    "wait_text": {"contains": (str, None), "until_gone": (str, None), "timeout_s": (_NUM, 15.0),
                  "poll_ms": (int, 400), "mode": (str, "auto"), "window": (_WIN, None)},
    "wait_window": {"app": (str, None), "title": (str, None), "timeout_s": (_NUM, 10.0), "focus": (bool, True)},
}
for _spec in OPS.values():  # any step may be declared optional: a recoverable failure is skipped
    _spec["optional"] = (bool, False)
ENUMS = {
    "mode": ("auto", "structured", "ocr", "vision", "text"),
    "delivery_mode": ("background", "foreground"),
    "button": ("left", "right", "middle"),
    "coord_space": ("relative", "global"),
    "direction": ("up", "down", "left", "right"),
}
NON_EMPTY = {"launch": "app", "open_url": "url", "focus": "window", "click_text": "match", "keys": "combo",
             "assert_text": "contains"}
# Codes that always halt the batch, even with stop_on_error=False.
HALTING_CODES = frozenset({"app_unresponsive", "confirmation_required", "password_prompt_open",
                           "target_changed"})
# Failures an ``optional`` step may skip: the thing was simply not there / did not happen. Safety blocks never are.
SKIPPABLE_CODES = frozenset({"text_not_found", "not_found", "wait_text_timeout", "wait_window_timeout",
                             "window_timeout", "ambiguous_match", "assertion_failed", "window_not_found"})


class Perception(Protocol):
    def ocr_png(self, png_bytes: bytes) -> tuple[list[Any], str]: ...
    def find_text_match(self, lines: list[Any], query: str) -> Any: ...
    def wait_visual_ready(self, grab_png: Callable[[], bytes | None], *, stable_ms: int,
                          timeout_s: float) -> tuple[bytes | None, dict[str, Any]]: ...
    def wait_visual_settled(self, grab_png: Callable[[], bytes | None], *, baseline_png: bytes | None,
                            require_change: bool, stable_ms: int, timeout_s: float,
                            before_png: bytes | None = None) -> tuple[bytes | None, dict[str, Any]]: ...


class Engram(Protocol):
    def should_skip_structured(self, app: str) -> bool: ...
    def record_inspect(self, app: str, *, structured_count: int, latency_ms: float = 0.0,
                       used_ocr: bool = False) -> Any: ...
    def lookup_anchor(self, app: str, target_key: str) -> Any: ...
    def remember_anchor(self, app: str, target_key: str, *, anchor_text: str, rel_x: float, rel_y: float,
                        win_w: int, win_h: int) -> Any: ...
    def invalidate_anchor(self, app: str, target_key: str) -> Any: ...
    def hints_for_app(self, app: str) -> dict[str, Any]: ...


class StepError(Exception):
    """A step failed cleanly; ``code`` is machine-readable (``text_not_found``, ``assertion_failed``...)."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


# -- pure helpers ------------------------------------------------------------------


def _hook(obj: Any, *names: str) -> Callable[..., Any] | None:
    """First callable ``obj.name`` / ``obj[name]`` (a module, object or dict); None if missing."""
    if obj is None:
        return None
    for name in names:
        fn = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if callable(fn):
            return fn
    return None


def _wait_outcome(res: Any, flag: str) -> tuple[bool, bytes | None, dict[str, Any]]:
    """``(png, {flag: bool, ...})`` from kessel.perception, or plain bytes/bool from simpler callables."""
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
        png, info = res
        return bool(info.get(flag, png is not None)), png if isinstance(png, (bytes, bytearray)) else None, info
    if isinstance(res, (bytes, bytearray)):
        return True, bytes(res), {}
    return bool(res), None, {}


def default_find_text_matches(lines: list[dict[str, Any]], match: str) -> list[dict[str, Any]]:
    """Every equally good hit for ``match`` among normalized OCR line dicts (more than one = ambiguous)."""
    out = []
    for hit in textmatch.best_hits([str(ln.get("text", "")).split() for ln in lines], match):
        line = lines[hit.line]
        words = str(line.get("text", "")).split()
        if hit.first == 0 and hit.last >= len(words) - 1:
            out.append(line)
            continue
        box = (line["x"], line["y"], line["w"], line["h"]) if "w" in line else None
        boxes = [w[1:] for w in line.get("words") or ()]
        span = textmatch.span_box(line["text"], box, boxes if len(boxes) == len(words) else None,
                                  hit.first, hit.last)
        part = {**line, "text": " ".join(words[hit.first:hit.last + 1])}
        part.pop("words", None)
        if span is not None:
            part.update(x=span[0], y=span[1], w=span[2], h=span[3],
                        cx=span[0] + span[2] / 2, cy=span[1] + span[3] / 2)
        out.append(part)
    return out


def default_find_text_match(lines: list[dict[str, Any]], match: str) -> dict[str, Any] | None:
    """The single best hit, or None when there is none or several tie."""
    hits = default_find_text_matches(lines, match)
    return hits[0] if len(hits) == 1 else None


def _same_control(a: Element, b: Element) -> bool:
    """One control listed twice (same label, same place), e.g. a link wrapping a button."""
    ra, rb = a.rect, b.rect
    if ra is None or rb is None or normalize_text(a.label) != normalize_text(b.label):
        return False
    return abs((ra.x + ra.w / 2) - (rb.x + rb.w / 2)) < 2 and abs((ra.y + ra.h / 2) - (rb.y + rb.h / 2)) < 2


def _control_labels(lines: list[dict[str, Any]], hit: dict[str, Any]) -> list[str]:
    """Label(s) the OCR ``hit`` belongs to: the run of closely spaced words around it in its line (the whole
    line without word boxes). Nothing for a run longer than a button label."""
    cx, cy, half = hit["cx"], hit["cy"], hit.get("w", 0) / 2 + 1
    out = []
    for line in lines:
        if "w" in line:
            if not (line["x"] - 1 <= cx <= line["x"] + line["w"] + 1 and line["y"] - 1 <= cy <= line["y"] + line["h"] + 1):
                continue
        elif abs(line["cx"] - cx) > 1 or abs(line["cy"] - cy) > 1:
            continue
        words = line.get("words")  # (text, x, y, w, h)
        inside = [i for i, w in enumerate(words or ()) if cx - half <= w[1] + w[3] / 2 <= cx + half]
        if inside:
            def joined(a, b):
                if BORDER.fullmatch(a[0]) or BORDER.fullmatch(b[0]):
                    return False
                return b[1] - (a[1] + a[3]) <= WORD_GAP * max(a[4], b[4])

            first, last = inside[0], inside[-1]
            while first > 0 and joined(words[first - 1], words[first]):
                first -= 1
            while last + 1 < len(words) and joined(words[last], words[last + 1]):
                last += 1
            runs = [[w[0] for w in words[first:last + 1]]]
        else:
            text, found = line["text"].split(), set(hit.get("text", "").split())
            parts = [list(p) for edge, p in itertools.groupby(text, lambda w: bool(BORDER.fullmatch(w))) if not edge]
            runs = [p for p in parts if found & set(p)] or [text]
        out.extend(" ".join(run) for run in runs if len(run) <= BUTTON_LABEL_WORDS)
    return out


def _is_editable_target(el: Element) -> bool:
    """A field one clicks to write in: its label names what goes there, it is not an action."""
    return (el.attributes.get("editable") is True or el.role in EDITABLE_TARGET_ROLES
            or (el.role == "combobox" and el.attributes.get("tag") in ("input", "textarea")))


def _field(line: Any, name: str, default: Any = None) -> Any:
    return line.get(name, default) if isinstance(line, dict) else getattr(line, name, default)


def normalize_ocr_line(line: Any) -> dict[str, Any] | None:
    """Accept dicts/objects with ``text`` + ``x,y,w,h`` or ``cx,cy`` (or ``bbox``); add centre coords."""
    text = str(_field(line, "text", "") or "").strip()
    if not text:
        return None
    x, y, w, h = (_field(line, k) for k in ("x", "y", "w", "h"))
    if x is None and (bbox := _field(line, "bbox")):
        x, y, w, h = bbox
    cx, cy = _field(line, "cx"), _field(line, "cy")
    if cx is None and x is not None:
        cx, cy = float(x) + float(w or 0) / 2, float(y) + float(h or 0) / 2
    if cx is None:
        return None
    out = {"text": text, "cx": float(cx), "cy": float(cy)}
    if x is not None:
        out.update(x=float(x), y=float(y), w=float(w or 0), h=float(h or 0))
    conf = _field(line, "conf")
    if conf is not None:
        out["conf"] = conf
    if words := _field(line, "words"):
        out["words"] = words
    return out


def _capture_origin(snap: Snapshot) -> tuple[float, float] | None:
    """Global top-left of a capture: ``origin=X,Y`` in the driver note, else the window rect."""
    if m := re.search(r"\borigin=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)", snap.note or ""):
        return float(m.group(1)), float(m.group(2))
    g = snap.window.rect.global_rect if snap.window and snap.window.rect else None
    return (float(g[0]), float(g[1])) if g else None


def _snap_size(snap: Snapshot) -> tuple[int, int]:
    rect = snap.window.rect if snap.window else None
    return int(snap.width or (rect.w if rect else 0)), int(snap.height or (rect.h if rect else 0))


def _poor_read(snap: Snapshot) -> bool:
    """A large window that AT-SPI barely describes: a few controls, or nearly all of them unlabeled.
    Menu-bar headers and static labels do not count as controls. Never for a DOM (CDP) read or a window of
    unknown size."""
    width, height = _snap_size(snap)
    if snap.mode == "cdp" or width * height < LARGE_WINDOW_PX:
        return False
    content = [e for e in snap.elements if e.role not in ("menu", "label")]
    if len(content) <= POOR_READ_MAX_CONTROLS:
        return True
    return sum(bool((e.label or e.value).strip()) for e in content) / len(content) < 0.25


# Browser chrome (tabs, toolbar, address bar) lives at the top of a browser window; a structured read that
# only has these controls says nothing about the web page itself.
BROWSER_CHROME_ROLES = frozenset({"tab", "tab list", "tool bar", "menu bar", "title bar", "window", "menu"})
BROWSER_CHROME_GENERIC_ROLES = frozenset({
    "button", "push button", "entry", "text", "combo box", "toggle button", "check box", "label", "panel",
    "group", "image", "icon", "separator", "menu item", "split button", "custom",
})
BROWSER_WEB_ROLES = frozenset({"link", "paragraph", "heading", "document text", "article"})
BROWSER_CHROME_TOP_PX = 160
BROWSER_CHROME_TOP_SHARE = 0.22
BROWSER_APP_TOKENS = ("chromium", "brave", "chrome", "vivaldi", "edge", "electron")


def _is_browser_chrome_control(element: Element, snap: Snapshot) -> bool:
    role = (element.role or "").strip().lower()
    if role == "document text":
        return True  # a bare document container carries no readable controls; page_texts has its text
    if role in BROWSER_WEB_ROLES:
        return False
    if role in BROWSER_CHROME_ROLES:
        return True
    if role not in BROWSER_CHROME_GENERIC_ROLES:
        return False
    g = element.rect.global_rect if element.rect else None
    wr = snap.window.rect if snap.window is not None else None
    if g is not None and wr is not None:
        win_y, win_h = wr.global_rect[1], wr.global_rect[3]
        height = max(win_h, snap.height or 0.0)
        top = win_y + max(BROWSER_CHROME_TOP_PX, BROWSER_CHROME_TOP_SHARE * height)
        return g[1] + g[3] / 2 <= top
    return True


def _browser_chrome_only(snap: Snapshot) -> bool:
    """True when a structured read only found browser chrome (toolbar/tabs), not the web page content."""
    if snap.mode == "cdp":
        return False
    return all(_is_browser_chrome_control(e, snap) for e in snap.elements)


def _largest_free(grid: list[list[bool]]) -> tuple[int, int, int, int] | None:
    """``(col, row, cols, rows)`` of the largest rectangle of False cells (histogram and stack)."""
    best, area, heights = None, 0, [0] * len(grid[0])
    for r, row in enumerate(grid):
        heights = [0 if used else n + 1 for n, used in zip(heights, row)]
        stack: list[tuple[int, int]] = []  # (first column, height), heights increasing
        for c, n in enumerate([*heights, 0]):
            start = c
            while stack and stack[-1][1] >= n:
                start, tall = stack.pop()
                if tall * (c - start) > area:
                    best, area = (start, r - tall + 1, c - start, tall), tall * (c - start)
            stack.append((start, n))
    return best


def _control_boxes(snap: Snapshot, origin: tuple[float, float]) -> tuple[list[tuple], list[tuple]]:
    """Capture-relative ``(x, y, w, h)`` of the controls that explain what they cover, and of the bare ones: big
    and without a value (icon view, scroll pane, empty text area), which explain nothing."""
    width, height = _snap_size(snap)
    told, bare = [], []
    for e in snap.elements:
        if g := e.rect.global_rect if e.rect else None:
            box = (int(g[0] - origin[0]), int(g[1] - origin[1]), int(g[2]), int(g[3]))
            big = g[2] * g[3] >= BIG_CONTROL_SHARE * width * height
            (bare if big and not e.value.strip() else told).append(box)
    return told, bare


def _unexplained_areas(size: tuple[int, int], covered: list[tuple]) -> list[tuple[int, int, int, int]]:
    """Large ``(x, y, w, h)`` areas of a window of ``size`` outside every ``covered`` box, largest first."""
    width, height = size
    cols, rows = width // GAP_CELL, height // GAP_CELL
    if not cols or not rows:
        return []
    grid = [[False] * cols for _ in range(rows)]

    def fill(x: float, y: float, w: float, h: float) -> None:
        c0, c1 = max(0, int(x // GAP_CELL)), min(cols, int(-(-(x + w) // GAP_CELL)))
        for row in grid[max(0, int(y // GAP_CELL)):max(0, int(-(-(y + h) // GAP_CELL)))]:
            row[c0:c1] = [True] * max(0, c1 - c0)

    for box in covered:
        fill(*box)
    out: list[tuple[int, int, int, int]] = []
    while len(out) < GAP_REGIONS and (free := _largest_free(grid)):
        x, y, w, h = (v * GAP_CELL for v in free)
        if w < GAP_MIN_SIDE or h < GAP_MIN_SIDE or w * h < GAP_MIN_SHARE * width * height:
            break
        out.append((x, y, w, h))
        fill(x, y, w, h)
    return out


def _window_score(win: Window) -> tuple[int, int, float]:
    """Higher score = more likely a real main window than an ephemeral untitled splash."""
    has_title = 1 if (win.title or "").strip() else 0
    on_screen = 1 if win.on_screen else 0
    area = (win.rect.w * win.rect.h) if win.rect else 0.0
    return (has_title, on_screen, area)


def _match_app_window(windows: list[Window], query: str, *, allow_title_substring: bool = False) -> Window | None:
    """Same policy as ``kessel_launch``: app class/id first, never a window that merely mentions it."""
    q_low, q_norm = (query or "").strip().casefold(), normalize_app_key(query)
    if not q_norm:
        return None
    if launch_mod._is_windows():
        if launch_mod._alias_group(query):
            preds = [
                lambda w: w.app.casefold() == q_low,
                lambda w: normalize_app_key(w.app) == q_norm,
                lambda w: windows_alias_match(query, w.app) or windows_alias_match(query, w.title),
            ]
        else:
            preds = [lambda w: w.app.casefold() == q_low, lambda w: normalize_app_key(w.app) == q_norm,
                     lambda w: q_norm in normalize_app_key(w.app), lambda w: normalize_app_key(w.title) == q_norm]
            if allow_title_substring:
                preds.append(lambda w: q_norm in normalize_app_key(w.title))
        for pred in preds:
            matches = [w for w in windows if pred(w)]
            if matches:
                return next((w for w in matches if w.on_screen), matches[0])
        return None
    preds = [lambda w: w.app.casefold() == q_low, lambda w: normalize_app_key(w.app) == q_norm,
             lambda w: q_norm in normalize_app_key(w.app), lambda w: normalize_app_key(w.title) == q_norm]
    if allow_title_substring:
        preds.append(lambda w: q_norm in normalize_app_key(w.title))
    for pred in preds:
        for w in windows:
            if pred(w):
                return w
    return None


def _decode_png(image_b64: str | None) -> bytes | None:
    if not image_b64:
        return None
    try:
        return base64.b64decode(image_b64, validate=False)
    except (binascii.Error, ValueError):
        return image_b64.encode()


_TYPE_NAMES = {str: "string", int: "integer", float: "number", bool: "boolean", list: "array"}


def _type_name(types: Any) -> str:
    return "|".join(_TYPE_NAMES[t] for t in (types if isinstance(types, tuple) else (types,)))


def _validate_step(step: Any, where: str, *, allow_fallback: bool = True) -> dict[str, Any]:
    """Validate one flat step (and, when allowed, its single fallback step). Raises ValueError."""
    if not isinstance(step, dict):
        raise ValueError(f"{where}: must be an object with an 'op', not {type(step).__name__}.")
    op = step.get("op")
    if op not in OPS:
        raise ValueError(f"{where}: unknown op {op!r}; valid ops: {sorted(OPS)}.")
    spec = OPS[op]
    args = {k: v for k, v in step.items() if k not in ("op", "fallback") and v is not None}
    if isinstance(args.get(op), dict):
        nested = args.pop(op)
        for nk, nv in nested.items():
            if nv is not None and nk not in args:
                args[nk] = nv
    if op == "keys" and "keys" in args and "combo" not in args:
        args["combo"] = args.pop("keys")
    if op == "focus" and "window" not in args:
        for alias in ("app", "target"):
            if alias in args:
                args["window"] = args.pop(alias)
                break
    explicit_keys = set(args)
    if unknown := sorted(set(args) - set(spec)):
        raise ValueError(f"{where} ({op}): unknown argument(s) {unknown}.")
    for key, (types, default) in spec.items():
        if key not in args:
            if key == "optional":  # absent == False; keeps validated steps byte-identical for old programs
                continue
            if default is _REQ:
                raise ValueError(f"{where} ({op}): missing required argument '{key}'.")
            args[key] = default
            continue
        value = args[key]
        if isinstance(value, bool) and bool not in (types if isinstance(types, tuple) else (types,)):
            raise ValueError(f"{where} ({op}): {key} must be {_type_name(types)}, not {value!r}.")
        if types is int and isinstance(value, float) and value.is_integer():
            args[key] = value = int(value)
        if not isinstance(value, types):
            raise ValueError(f"{where} ({op}): {key} must be {_type_name(types)}, not {value!r}.")
        if key in ENUMS and value not in ENUMS[key]:
            raise ValueError(f"{where} ({op}): {key} must be one of {list(ENUMS[key])}, not {value!r}.")
    if op == "launch" and args["args"] is not None:
        if not all(isinstance(x, str) for x in args["args"]):
            raise ValueError(f"{where} (launch): args must be a list of strings.")
        if args["args"] and "reuse_existing" not in explicit_keys:
            args["reuse_existing"] = False
    if op == "click_text" and args["nth"] is not None and args["nth"] < 1:
        raise ValueError(f"{where} (click_text): nth starts at 1.")
    if op == "scroll" and (args["x"] is None) != (args["y"] is None):
        raise ValueError(f"{where} (scroll): x and y must be given together, or neither.")
    if op == "wait_text" and not any(isinstance(args[k], str) and args[k].strip()
                                     for k in ("contains", "until_gone")):
        raise ValueError(f"{where} (wait_text): give a non-empty 'contains' and/or 'until_gone'.")
    if op == "wait_window" and not any(isinstance(args[k], str) and args[k].strip()
                                       for k in ("app", "title")):
        raise ValueError(f"{where} (wait_window): give a non-empty 'app' and/or 'title'.")
    if (key := NON_EMPTY.get(op)) and not str(args[key]).strip():
        raise ValueError(f"{where} ({op}): {key} must not be empty.")
    validated = {"op": op, **args}
    fallback = step.get("fallback")
    if fallback is not None:
        if not allow_fallback:
            raise ValueError(f"{where} ({op}): fallback cannot itself have a 'fallback' (only one alternative step is allowed).")
        if not isinstance(fallback, dict):
            raise ValueError(f"{where} ({op}): fallback must be a single step object with an 'op', "
                             f"not {type(fallback).__name__}.")
        validated["fallback"] = _validate_step(fallback, f"{where} ({op}) fallback", allow_fallback=False)
    return validated


def validate_steps(steps: Any) -> list[dict[str, Any]]:
    """Strict program validation; returns the steps with defaults filled in. Raises ValueError."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("steps must be a non-empty list of step objects.")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"Too many steps ({len(steps)}); the maximum per batch is {MAX_STEPS}.")
    return [_validate_step(step, f"step {i}") for i, step in enumerate(steps)]


def _settle_follows(program: list[dict[str, Any]], i: int) -> bool:
    """Is step ``i`` the last input before a ``wait_settled`` that needs to know what it changed?"""
    for step in program[i + 1:]:
        if step["op"] == "wait_settled":
            return step["require_change"] is not False
        if step["op"] in INPUT_OPS or step["op"] in ("launch", "open_url"):
            return False
    return False


def _read_follows(program: list[dict[str, Any]], i: int) -> bool:
    """Is the screen read after step ``i`` with no wait or further input in between?"""
    for step in program[i + 1:]:
        if step["op"] in ("read_screen", "assert_text"):
            return True
        if step["op"] in INPUT_OPS or step["op"].startswith("wait") or step["op"] in ("launch", "open_url", "focus"):
            return False
    return False


def _read_mode_after(program: list[dict[str, Any]], i: int) -> str | None:
    """Read mode of the step right after ``i`` when it is a read; ``None`` otherwise."""
    if i + 1 >= len(program):
        return None
    nxt = program[i + 1]
    if nxt["op"] == "read_screen":
        return nxt.get("mode", "auto")
    if nxt["op"] == "assert_text":
        return "auto" if nxt.get("refresh", True) else None
    return None


# Past this, the structured read is long enough to OCR, meanwhile, the area the last read of the window needed
READ_AHEAD_MIN_MS = 60


class _OcrAhead:
    """OCR of one area of a capture, run beside the structured read. ``part`` is what ``content_crop`` cut: its
    text is used only if the read ends up asking for that very crop."""

    def __init__(self, crop: Callable, ocr: Callable, png: bytes, area: tuple) -> None:
        self.png, self.part, self.raw = png, None, None

        def work() -> None:
            try:
                if part := crop(png, area):
                    res = ocr(part[0])
                    self.part, self.raw = part, list((res[0] if isinstance(res, tuple) else res) or [])
            except Exception:  # the read does its own OCR then
                pass

        self._thread = threading.Thread(target=work, daemon=True)
        self._thread.start()

    def lines_of(self, part: tuple) -> list | None:
        self._thread.join()
        return self.raw if part == self.part else None


# -- batch state -------------------------------------------------------------------


FRESH_FRAME_MAX_S = 3.0  # how long a settled frame may stand in for a new capture
TYPED_SMALL_SETTLE_S = 1.0  # a typed text change is the result once still for the hold (caret blink is shorter)
OCR_SUMMARY_LINES = 40  # OCR lines echoed by a wait_text that matched via OCR


@dataclass
class RunContext:
    """Per-batch state: the pinned window (by id, immune to title changes) and the last screen read."""

    window_id: str | None = None
    app: str | None = None
    window: Window | None = None
    origin: tuple[float, float] | None = None
    size: tuple[int, int] | None = None
    last_snapshot: Snapshot | None = None
    last_ocr_lines: list[dict[str, Any]] = field(default_factory=list)
    last_ocr_raw: list[Any] = field(default_factory=list)  # as returned by perception (OcrLine...)
    ocr_from_poor_read: bool = False  # those lines came along with a structured read
    ocr_partial: bool = False  # they cover only the area without controls: not enough to click by
    ocr_fresh: bool = False  # OCR of the whole window was part of the last read
    last_png_bytes: bytes | None = None
    ocr_cache: dict[tuple[bytes, str | None], tuple[list[Any], str | None]] = field(default_factory=dict)  # frame hash -> OCR
    ocr_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)  # guards ocr_cache/ocr_inflight
    fresh_png: bytes | None = None  # settled frame a wait ended on: a read right after may use it, not re-shoot
    fresh_at: float = 0.0
    ocr_inflight: dict[tuple[bytes, str | None], threading.Thread] = field(default_factory=dict)  # speculative OCR
    before_png: bytes | None = None  # the screen right before the last input, what wait_settled compares with
    before_window: str | None = None
    settle_next: bool = False  # the current input step is followed by a wait_settled
    read_follows: bool = False  # the current input step is followed by a read
    last_input_op: str | None = None  # last mutating UI step in this batch (e.g. type: expected small change)
    next_read_mode: str | None = None  # read mode right after wait_settled (None: no read / unknown)
    unread_input: tuple[str, bytes] | None = None  # (window, screen before a key) until the app repaints
    last_image_b64: str | None = None
    last_image_mime: str | None = None
    screen_text: str = ""
    snapshot_fresh: bool = False  # last_snapshot describes the screen as it is now (no action since it)
    _screen_dirty: bool = True  # an action may have changed the screen since the last read
    had_action: bool = False  # at least one mutating UI step ran in this batch
    settled_after: str | None = None  # launch/wait_text already left the screen settled; any input/change clears
    launch_before_ids: set[str] = field(default_factory=set)
    image_needed: bool = False  # last read had no usable text (or include_image=True)
    remembered: list[str] = field(default_factory=list)
    invalidated: list[str] = field(default_factory=list)
    last_click_text: dict[str, Any] | None = None  # args of the last successful visual click_text
    auto_maximized_window_id: str | None = None  # window we maximized and must restore
    maximize_temporarily: bool = False  # proactively maximize a narrow tiled window once per batch
    maximize_attempted: bool = False  # this click_text already tried the narrow-window maximize retry
    click_had_structure: bool = False  # the failed click_text search had a structured/CDP snapshot to trust
    cdp_target_id: str | None = None  # CDP tab the last open_url drove (window titles lag while it loads)
    input_since_bind: bool = False  # input went to the pinned window: a dialog / new window may be coming
    dialog_pending: bool = False  # the last input may still be opening or closing a dialog

    @property
    def screen_dirty(self) -> bool:
        return self._screen_dirty

    @screen_dirty.setter
    def screen_dirty(self, value: bool) -> None:
        self._screen_dirty = value
        if value:  # any action/change invalidates the cached structured snapshot
            self.snapshot_fresh = False


class MtpRunner:
    def __init__(
        self,
        engine: KesselEngine,
        *,
        perception: Perception | dict[str, Callable[..., Any]] | None = None,
        engram: Engram | dict[str, Callable[..., Any]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock_fn: Callable[[], float] = time.monotonic,
        resolve_launch: Callable[..., tuple[list[str], dict[str, str], str]] = resolve_launch_command,
        spawn_fn: Callable[..., int] = spawn_detached,
    ) -> None:
        self.engine = engine
        self.perception = perception
        self.engram = engram
        self._sleep = sleep_fn
        self._clock = clock_fn
        self._resolve_launch = resolve_launch
        self._spawn = spawn_fn
        self.ctx = RunContext()
        self._gap_areas: dict[str | None, tuple] = {}  # window -> area its last, slow, read had OCRed
        self._handlers: dict[str, Callable[[dict[str, Any]], str]] = {
            op: getattr(self, f"_op_{op}") for op in OPS
        }

    # -- public API ------------------------------------------------------------------

    def run(self, steps: list[dict[str, Any]], *, return_image: str = "on_failure",
            stop_on_error: bool = True, window: str | int | None = None,
            maximize_temporarily: bool = False) -> dict[str, Any]:
        if return_image not in RETURN_IMAGE_MODES:
            raise ValueError(f"return_image must be one of {list(RETURN_IMAGE_MODES)}, not {return_image!r}.")
        program = validate_steps(steps)
        self.ctx = RunContext(maximize_temporarily=maximize_temporarily)
        t0 = self._clock()
        results: list[dict[str, Any]] = []
        completed = 0
        failed_step: int | None = None
        error_code: str | None = None
        if window is not None:
            try:
                self._use_window(window)
            except StepError as e:
                results.append({"step": 0, "op": "focus", "ok": False, "code": e.code,
                                "message": str(e), "elapsed_ms": self._ms(t0)})
                failed_step, error_code = 0, e.code
        try:
            self._maybe_proactive_maximize()
            for i, step in enumerate(program):
                if failed_step is not None and stop_on_error:
                    break
                ts = self._clock()
                entry: dict[str, Any] = {"step": i, "op": step["op"], "ok": True, "code": None, "message": ""}
                try:
                    entry["message"] = self._execute_step(step, program, i)
                    completed += 1
                except StepError as e:
                    fallback = step.get("fallback")
                    if fallback is not None and e.code not in HALTING_CODES:
                        entry["used_fallback"] = True
                        entry["fallback_from"] = step["op"]
                        entry["primary_error"] = e.code
                        if str(e):
                            entry["primary_message"] = str(e)
                        try:
                            entry["message"] = self._execute_step(fallback, program, i)
                            completed += 1
                        except StepError as fe:
                            if step.get("optional") and fe.code in SKIPPABLE_CODES:
                                entry.update(skipped=True, skip_reason=fe.code,
                                             message=f"skipped (optional): {fe}")
                                if fe.details:
                                    entry["details"] = dict(fe.details)
                                completed += 1
                            else:
                                entry.update(ok=False, code=fe.code, message=str(fe))
                                if fe.details:
                                    entry["details"] = dict(fe.details)
                                if fe.code == "confirmation_required":
                                    self._add_confirmation_token(fallback, entry)
                        except Exception as fe:
                            entry.update(ok=False, code="internal_error", message=f"{type(fe).__name__}: {fe}")
                    elif step.get("optional") and e.code in SKIPPABLE_CODES:
                        entry.update(skipped=True, skip_reason=e.code, message=f"skipped (optional): {e}")
                        if e.details:
                            entry["details"] = dict(e.details)
                        completed += 1
                    else:
                        entry.update(ok=False, code=e.code, message=str(e))
                        if e.details:
                            entry["details"] = dict(e.details)
                        if e.code == "confirmation_required":
                            self._add_confirmation_token(step, entry)
                except Exception as e:  # a driver/perception bug stops the batch instead of killing the session
                    entry.update(ok=False, code="internal_error", message=f"{type(e).__name__}: {e}")
                entry["elapsed_ms"] = self._ms(ts)
                results.append(entry)
                if not entry["ok"]:
                    if failed_step is None:
                        failed_step, error_code = i, entry["code"]
                    if stop_on_error or entry["code"] in HALTING_CODES:
                        if entry["code"] not in ("text_not_found", "assertion_failed"):
                            self._refresh_failure_view()
                        break
            ok = failed_step is None
            self._mark_closed_read()
            image_b64, image_mime = self._final_image(return_image, ok)
        finally:
            self._restore_maximized()
        return {
            "ok": ok,
            "completed": completed,
            "total": len(program),
            "elapsed_ms": self._ms(t0),
            "window": self._window_dict(),
            "steps": results,
            "screen_text": self.ctx.screen_text,
            "image_b64": image_b64,
            "image_mime": image_mime,
            "engram_hints": self._engram_hints(),
            "failed_step": failed_step,
            "error_code": error_code,
        }

    def _execute_step(self, step: dict[str, Any], program: list[dict[str, Any]], i: int) -> str:
        """Run one step (primary or fallback) with the same context setup, confirmation and RiskGuard path."""
        if step["op"] in INPUT_OPS:
            self.ctx.settle_next = _settle_follows(program, i)
            self.ctx.read_follows = _read_follows(program, i)
            self.ctx.last_input_op = step["op"]
            self.ctx.settled_after = None  # a mutating input invalidates the earlier ready/settled state
        if step["op"] == "wait_settled":
            self.ctx.next_read_mode = _read_mode_after(program, i)
        if step["op"] not in ("read_screen", "assert_text"):
            self.ctx.unread_input = None
            if step["op"] != "wait_settled":  # an already-settled wait_settled keeps the frame it reuses
                self.ctx.fresh_png = None  # whatever this step does, the settled frame is no longer the screen
        self._verify_confirmation(step)
        message = self._handlers[step["op"]](step)
        if step["op"] in INPUT_OPS:
            self.ctx.input_since_bind = True
            self.ctx.dialog_pending = step["op"] in DIALOG_TRIGGER_OPS or bool(step.get("submit"))
        elif step["op"] in ("wait_ready", "wait_settled", "wait_window", "wait_text"):
            self.ctx.dialog_pending = False  # already waited
        return message

    # -- plumbing --------------------------------------------------------------------

    def _ms(self, since: float) -> int:
        return int(round(max(0.0, self._clock() - since) * 1000))

    def _engram_call(self, names: str | tuple[str, ...], *args: Any, **kwargs: Any) -> Any:
        fn = _hook(self.engram, *((names,) if isinstance(names, str) else names))
        if fn is None:
            return None
        try:
            return fn(*args, **kwargs)
        except Exception:  # memory is advisory: it must never break a batch
            return None

    def _engram_hints(self) -> dict[str, Any]:
        hints: dict[str, Any] = {}
        if self.ctx.app:
            extra = self._engram_call(("hints_for_app", "hints"), self.ctx.app)
            if isinstance(extra, dict):
                hints.update(extra)
            hints["app"] = self.ctx.app
            hints["skip_structured"] = bool(self._engram_call("should_skip_structured", self.ctx.app))
        if self.ctx.remembered:
            hints["remembered"] = list(self.ctx.remembered)
        if self.ctx.invalidated:
            hints["invalidated"] = list(self.ctx.invalidated)
        return hints

    def _window_dict(self) -> dict[str, Any] | None:
        if self.ctx.window_id is None:
            return None
        win = self.engine.resolve_window(self.ctx.window_id) or self.ctx.window
        return win.to_dict() if win else None

    def _final_image(self, mode: str, ok: bool) -> tuple[str | None, str | None]:
        if mode == "never":
            return None, None
        if mode == "always" or not ok or self.ctx.image_needed:
            if self.ctx.last_image_b64 is None and self.ctx.window_id is not None:
                try:
                    self._capture()
                except StepError:
                    pass
            if self.ctx.last_image_b64:
                return self.ctx.last_image_b64, self.ctx.last_image_mime or "image/png"
        return None, None

    def _mark_closed_read(self) -> None:
        """A dialog closed after it was read: do not hand its screen back as the current one."""
        read = re.match(r"window: .*\((\S+)\)\n", self.ctx.screen_text)
        if read and read[1] != self.ctx.window_id and not any(w.id == read[1] for w in self.engine.list_windows()):
            self.ctx.screen_text = f"(window {read[1]} closed after this read)\n{self.ctx.screen_text}"

    def _refresh_failure_view(self) -> None:
        """Best-effort fresh read so screen_text/image reflect the state at the failure."""
        if self.ctx.window_id is None:
            return
        try:
            self._read_visual(include_image=False)
        except Exception:
            pass

    # -- window binding --------------------------------------------------------------

    def _bind(self, win: Window) -> None:
        if win.id != self.ctx.window_id:
            self.ctx.origin = self.ctx.size = self.ctx.last_snapshot = None
            self.ctx.last_ocr_lines, self.ctx.last_ocr_raw = [], []
            self.ctx.last_png_bytes = self.ctx.last_image_b64 = None
            self.ctx.screen_dirty = True
            self.ctx.last_click_text = None
            self.ctx.input_since_bind = False
            self.ctx.settled_after = None  # another window is a different screen
        self.ctx.window_id, self.ctx.app, self.ctx.window = win.id, win.app, win

    def _fit_on_screen(self) -> str:
        """Put the bound window back inside the screen; the suffix for the step's message."""
        fit = getattr(self.engine, "fit_window", None)
        wid = self.ctx.window_id
        note = fit(wid) if callable(fit) and wid else ""
        if not note:
            return ""
        self.ctx.window = self.engine.resolve_window(wid) or self.ctx.window
        self.ctx.origin = self.ctx.size = None
        self.ctx.screen_dirty = True
        self.ctx.settled_after = None
        return f"; {note}"

    def _rebind_if_replaced(self, *, query: str | None = None,
                            exclude_ids: set[str] | None = None) -> Window | None:
        """Auto-rebind if an ephemeral splash window closed or spawned the real main window.

        Never rebinds to any window in ``exclude_ids`` (e.g. windows already open before ``launch``,
        such as the IDE/chat window whose title mentions the target app).
        """
        if self.ctx.window_id is None:
            return None
        excluded = exclude_ids if exclude_ids is not None else self.ctx.launch_before_ids
        wins = list(self.engine.list_windows())
        cur = next((w for w in wins if w.id == self.ctx.window_id), None)
        if cur is None and self._is_dialog(self.ctx.window):  # a closed dialog gives back to its parent
            if parent := next((w for w in wins if w.id == self.ctx.window.transient_for), None):
                self._bind(parent)
                return parent
        pid = self.ctx.window.pid if self.ctx.window and self.ctx.window.pid > 0 else None
        app_key = normalize_app_key(self.ctx.app or "")
        eligible = [w for w in wins if w.id != self.ctx.window_id and w.id not in excluded]
        candidates = [
            w for w in eligible
            if (pid is not None and w.pid == pid)
            or (app_key and normalize_app_key(w.app) == app_key)
        ]
        if not candidates and query:
            eligible = [w for w in eligible if not is_secret_prompt(w.app, query)]
            if matched := _match_app_window(eligible, query, allow_title_substring=False):
                candidates = [matched]
        if cur is None:
            if not candidates:
                return None
            best = max(candidates, key=_window_score)
            self._bind(best)
            return best
        self.ctx.window = cur
        if not (cur.title or "").strip() and candidates and not self._is_dialog(cur):  # not a splash
            titled = [w for w in candidates if (w.title or "").strip()]
            if titled:
                best = max(titled, key=_window_score)
                self._bind(best)
                return best
        return cur

    # -- modal dialogs (every helper is a no-op unless the driver reports modality) --

    def _is_dialog(self, win: Window | None) -> bool:
        return self.engine.is_dialog(win)

    def _windows_settled(self) -> Callable[[str], bool] | None:
        fn = getattr(self.engine.driver, "windows_settled", None)
        return fn if callable(fn) and self.ctx.window_id is not None else None

    def _settle_dialogs(self) -> None:
        """Give a dialog opened by the last input a moment to appear before the next step.

        Drivers that report whether windows are settled (Hyprland, X11, Windows) poll until the application
        has finished handling the input, bounded by MODAL_SETTLE_S, and stop as soon as it has. A driver with
        no such report (a duck-typed/legacy driver) only gets one short MODAL_POLL_S grace instead of a blind
        0.2 s pause on every click; the caller checks ``blocking_modal`` right after, so an immediately opened
        dialog is still caught before anything is sent.
        """
        if self.ctx.dialog_pending and self.engine.reports_modal:
            if (settled := self._windows_settled()) is None:
                self._sleep(MODAL_POLL_S)
            else:
                deadline = self._clock() + MODAL_SETTLE_S
                self._sleep(MODAL_POLL_S)
                while not settled(self.ctx.window_id) and self._clock() < deadline:
                    self._sleep(MODAL_POLL_S)
        self.ctx.dialog_pending = False

    def _require_unblocked(self, window_id: str | None) -> None:
        """Input to a window behind a modal dialog goes nowhere: fail before sending it."""
        if dlg := self.engine.blocking_modal(window_id):
            raise StepError("modal_dialog_open", (
                f"Modal dialog '{dlg.title or '(untitled)'}' ({dlg.id}) is open in front of window {window_id}; "
                f"nothing was sent. Use wait_window or window={dlg.id}."))

    def _require_element_unblocked(self, a: dict[str, Any]) -> None:
        self._settle_dialogs()
        if not self.engine.reports_modal:
            return
        try:
            snap, _ = self.engine.snapshots.resolve(a["index"], token=a["token"], snapshot_id=a["snapshot_id"])
        except StaleElementError:
            return  # press/fill report it
        if snap.window is not None:
            self._require_unblocked(snap.window.id)

    def _follow_modal(self) -> str:
        """read_screen/click_text without an explicit window act on the dialog in front of the pinned one."""
        blocked = self.ctx.window_id
        if (dlg := self.engine.blocking_modal(blocked)) is None:
            return ""
        self._bind(dlg)
        return f"; modal dialog {dlg.id} in front of {blocked}; now bound"

    def _use_window(self, query: Any) -> None:
        """Explicit ``window`` re-pins the batch; otherwise keep the pinned id (or adopt the focused one)."""
        if query is not None:
            win = self.engine.resolve_window(query)
            if win is None:
                raise StepError("window_not_found", f"No window matches '{query}'.")
            self._bind(win)
        elif self.ctx.window_id is None:
            if win := self.engine.resolve_window(None):
                self._bind(win)
        elif win := self.engine.resolve_window(self.ctx.window_id):
            self.ctx.window = win  # refresh title/rect, keep the id
        elif self._rebind_if_replaced() is None:
            raise StepError("window_not_found", f"Window {self.ctx.window_id} is gone.")

    def _ensure_focus(self) -> None:
        if self.ctx.window_id is None:
            return
        win = self.engine.resolve_window(self.ctx.window_id)
        if win is not None and not win.focused:
            self._check(self.engine.focus_window(win.id))

    def _focus_window(self, win: Window) -> str:
        """For steps that choose a window: where a modal dialog keeps the focus from it, the dialog gets it."""
        wid, seen = win.id, set()
        while (res := self.engine.focus_window(wid)).code == "modal_dialog_open" and wid not in seen:
            seen.add(wid)
            wid = res.data["dialog"]
        self._check(res)
        return f"; modal dialog {wid} in front of it took the focus" if seen else ""

    @staticmethod
    def _check(res: ActionResult) -> ActionResult:
        if not res.ok:
            raise StepError(res.code or "action_failed", res.message or f"{res.action} failed.")
        return res

    @staticmethod
    def _require_foreground(op: str, delivery_mode: str) -> None:
        if delivery_mode != "foreground":
            raise StepError("foreground_required",
                            f"{op} sends real pointer/keyboard input; use delivery_mode='foreground'.")

    def _select_all(self) -> None:
        """The application's select-all. Nothing more is sent if it opened a window of it instead: what
        follows would be typed there."""
        win = self.ctx.window
        combo, why = self.engine.select_all_keys(win) if win is not None else ("ctrl+a", "")
        if combo is None:
            raise StepError("select_all_unknown", f"Cannot clear, nothing was typed: {why}. Select the text "
                                                  "yourself (clicks or keys) and type without clear.")
        before = list(self.engine.list_windows())
        self._check(self.engine.keys(combo, delivery_mode="foreground"))
        if new := self._opened_in_front(before):
            raise StepError("dialog_opened", (
                f"{combo} did not select the text: window '{new.title or '(untitled)'}' ({new.id}) of the "
                "application took the front. Nothing was deleted or typed, and it was left open."))

    def _opened_in_front(self, before: list[Window]) -> Window | None:
        """A window of the pinned window's application that the last key brought up in front of it."""
        win = self.ctx.window
        if win is None or not self.engine.reports_modal:
            self._sleep(0.03)
            return None
        known = {w.id for w in before}
        focused = next((w.id for w in before if w.focused), None)
        settled = self._windows_settled()
        self.engine.wait_input_handled(win)
        deadline = self._clock() + MODAL_SETTLE_S
        self._sleep(MODAL_POLL_S)
        while True:
            for w in self.engine.list_windows():
                if w.id == win.id or not (w.transient_for == win.id or (win.pid > 0 and w.pid == win.pid)):
                    continue
                if (w.focused and w.id != focused) or (w.id not in known and (w.modal or w.transient_for == win.id)):
                    return w
            if self._clock() >= deadline or (settled is not None and settled(win.id)):
                return None
            self._sleep(MODAL_POLL_S)

    def _close_popup(self, x: float, y: float) -> str:
        """A completion popup (path in a GTK file dialog) takes the first click anywhere outside it and only
        closes. Close it with Escape, which leaves the dialog open, so the one click reaches its target. Returns
        the note for the step's message."""
        win = self.ctx.window
        if not self._is_dialog(win) or not (popups := self.engine.completion_popups(win)):
            return ""
        if any(px <= x < px + pw and py <= y < py + ph for px, py, pw, ph in popups):
            return ""  # the click is meant for the popup
        self._check(self.engine.keys("Escape", delivery_mode="foreground"))
        deadline = self._clock() + MODAL_SETTLE_S
        while (popups := self.engine.completion_popups(win)) and self._clock() < deadline:
            self._sleep(MODAL_POLL_S)
        self.ctx.last_png_bytes = None  # it showed the popup: no reference for wait_settled
        if popups:
            return ("; warning: a popup is still open over the window, so this click may only have closed it: "
                    "check the result before clicking again")
        return "; closed the completion popup first"

    # -- perception ------------------------------------------------------------------

    def _shoot(self, window_id: str | None) -> Snapshot:
        """Capture without touching the batch state. The structured snapshot stays 'latest'."""
        prev_sid = self.engine.snapshots.latest_snapshot_id
        try:
            return self.engine.capture_visual(window_id, annotate_som=False)
        finally:
            if prev_sid:
                self.engine.snapshots.latest_snapshot_id = prev_sid

    def _note_before(self) -> None:
        """Call right before sending input: keep the screen it acts on as the reference for wait_settled.

        The last capture is that screen. Without one (structured reads take none) shoot it now, but only if
        a wait_settled will use it: a capture taken later may already show the result.
        """
        ctx = self.ctx
        ctx.before_png, ctx.before_window = ctx.last_png_bytes, ctx.window_id
        if ctx.before_png is not None or not ctx.settle_next or self._cdp_snapshot_live() or self._cdp_active():
            return
        if ctx.window_id is None:  # press/fill by snapshot: wait_settled will adopt the focused window
            win = self.engine.resolve_window(None)
            ctx.before_window = win.id if win else None
        if ctx.before_window is not None:
            try:
                ctx.before_png = _decode_png(self._shoot(ctx.before_window).image_b64)
            except Exception:  # only a reference: never a reason to not send the input
                pass

    def _note_unread(self) -> None:
        """Before a key whose effect will be read: keep the screen it is sent to."""
        wid = self.ctx.window_id
        if (not self.ctx.read_follows or wid is None or _hook(self.perception, "wait_repaint") is None
                or self._cdp_snapshot_live() or self._cdp_active()):
            return
        try:
            if png := _decode_png(self._shoot(wid).image_b64):
                self.ctx.unread_input = (wid, png)
        except Exception:  # only a reference: never a reason to not send the input
            pass

    def _catch_up(self) -> str:
        """Do not read before the application repainted after the last key; a note if it never did."""
        pending, self.ctx.unread_input = self.ctx.unread_input, None
        if pending is None or pending[0] != self.ctx.window_id:
            return ""
        png, changed = _hook(self.perception, "wait_repaint")(self._capture_or_none, pending[1])
        return "" if changed or not png else "; screen unchanged since the key"

    def _capture(self) -> bytes:
        """Fresh PNG of the pinned window; updates origin/size."""
        snap = self._shoot(self.ctx.window_id)
        png = _decode_png(snap.image_b64)
        if not png:
            code = "window_occluded" if "window_occluded" in (snap.note or "") else "capture_failed"
            raise StepError(code, snap.note or "No image could be captured.")
        origin, size = _capture_origin(snap), _snap_size(snap)
        if origin is not None:
            self.ctx.origin = origin
        if size[0] > 0 and size[1] > 0:
            self.ctx.size = size
        self.ctx.last_png_bytes = png
        self.ctx.last_image_b64, self.ctx.last_image_mime = snap.image_b64, snap.image_mime or "image/png"
        return png

    def _capture_fresh(self) -> bytes:
        """The frame a wait just settled on while it is still the last capture (a read right after it needs no
        second shot), else a new capture."""
        ctx = self.ctx
        if (ctx.fresh_png is not None and ctx.fresh_png is ctx.last_png_bytes and ctx.size is not None
                and self._clock() - ctx.fresh_at <= FRESH_FRAME_MAX_S):
            return ctx.fresh_png
        return self._capture()

    def _mark_fresh(self, png: bytes | None) -> None:
        self.ctx.fresh_png, self.ctx.fresh_at = (png, self._clock()) if png else (None, 0.0)

    @staticmethod
    def _ocr_key(png: bytes, engine: str | None = None) -> tuple[bytes, str | None]:
        return hashlib.blake2b(png, digest_size=16).digest(), engine

    @staticmethod
    def _normalize_ocr(raw: list[Any]) -> tuple[list[Any], list[dict[str, Any]]]:
        """``(kept_raw, normalized)`` for raw OCR lines that can be located on screen."""
        pairs = [(line, n) for line in raw if (n := normalize_ocr_line(line))]
        return [line for line, _ in pairs], [n for _, n in pairs]

    def _cache_ocr(self, key: tuple[bytes, str | None], raw: list[Any], used: str | None) -> None:
        with self.ctx.ocr_lock:
            self.ctx.ocr_cache[key] = (list(raw), used)

    def _speculate_ocr(self, png: bytes) -> None:
        """OCR a settle candidate in the background. Cached under its own pixels' hash, so a frame that then
        changed can never be answered with this text. A new still candidate (e.g. the caret toggled) may
        start its own job while an older frame's job is still running (at most two at once)."""
        fn = _hook(self.perception, "ocr_png", "ocr")
        key = self._ocr_key(png)
        ctx = self.ctx
        with ctx.ocr_lock:
            for old in [k for k, t in ctx.ocr_inflight.items() if not t.is_alive()]:
                ctx.ocr_inflight.pop(old, None)
            if (fn is None or key in ctx.ocr_cache or key in ctx.ocr_inflight
                    or sum(t.is_alive() for t in ctx.ocr_inflight.values()) >= 2):
                return

        def work() -> None:
            try:
                res = fn(png)
                self._cache_ocr(key, list((res[0] if isinstance(res, tuple) else res) or []),
                                res[1] if isinstance(res, tuple) and len(res) > 1 else None)
            except Exception:  # the read does its own OCR then
                pass
            finally:
                with ctx.ocr_lock:
                    if ctx.ocr_inflight.get(key) is threading.current_thread():
                        ctx.ocr_inflight.pop(key, None)

        job = threading.Thread(target=work, daemon=True)
        with ctx.ocr_lock:
            if (key in ctx.ocr_cache or key in ctx.ocr_inflight
                    or sum(t.is_alive() for t in ctx.ocr_inflight.values()) >= 2):
                return
            ctx.ocr_inflight[key] = job
            job.start()

    @staticmethod
    def _supports_param(fn: Callable[..., Any], name: str) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())

    def _can_speculate(self, fn: Callable[..., Any]) -> bool:
        """Only where a read after the settle will OCR the whole window anyway: an explicit OCR read, or an
        automatic one whose last read was OCR (or a poor structured read). A wait_text that ended on a plain
        structured match leaves no ``last_ocr_raw``; the following OCR read still deserves a head start."""
        ctx = self.ctx
        if not self._has_ocr() or not self._supports_param(fn, "on_stable"):
            return False
        mode = ctx.next_read_mode
        if mode == "structured":
            return False
        explicit = mode in ("ocr", "vision")
        if not explicit:
            if ctx.ocr_partial:
                return False
            read_by_ocr = ctx.ocr_fresh or bool(ctx.last_ocr_raw)
            auto_poor = mode == "auto" and ctx.last_snapshot is not None and _poor_read(ctx.last_snapshot)
            if not (read_by_ocr or auto_poor):
                return False
        return True

    def _capture_or_none(self) -> bytes | None:
        try:
            return self._capture()
        except StepError:
            return None

    def _has_ocr(self) -> bool:
        return _hook(self.perception, "ocr_png", "ocr") is not None

    def _ocr_result(self, png: bytes, *, engine: str | None = None) -> tuple[list[Any], str | None] | None:
        """Raw OCR lines + engine name, from the batch cache or a fresh run; no batch state is touched."""
        fn = _hook(self.perception, "ocr_png", "ocr")
        if fn is None:
            return None
        key = self._ocr_key(png, engine)
        ctx = self.ctx
        while True:
            with ctx.ocr_lock:
                if key in ctx.ocr_cache:  # identical pixels: never OCR them twice in one batch
                    raw, used = ctx.ocr_cache[key]
                    return list(raw), used
                job = ctx.ocr_inflight.get(key)
            if job is None:
                break
            job.join()  # started during the settle: finish, not redo
            with ctx.ocr_lock:
                if ctx.ocr_inflight.get(key) is job and not job.is_alive():
                    ctx.ocr_inflight.pop(key, None)
        res = fn(png, engine=engine) if engine is not None else fn(png)
        raw = list((res[0] if isinstance(res, tuple) else res) or [])
        used = res[1] if isinstance(res, tuple) and len(res) > 1 else None
        with ctx.ocr_lock:
            cached = ctx.ocr_cache.get(key)
            if cached is None:
                ctx.ocr_cache[key] = (list(raw), used)
            else:
                raw, used = cached
        return list(raw), used

    def _ocr(self, png: bytes, *, engine: str | None = None) -> list[dict[str, Any]] | None:
        """Normalized OCR lines (raw ones kept for find_text_match), or None when no OCR is available."""
        fetched = self._ocr_result(png, engine=engine)
        if fetched is None:
            return None
        raw, _ = fetched
        kept, lines = self._normalize_ocr(raw)
        self.ctx.last_ocr_raw = kept
        return lines

    def _find(self, match: str) -> list[dict[str, Any]]:
        hits = self._ocr_hits(match)
        if is_answer(match):  # the 'Si' of a sentence is not the 'Sí' button
            hits = [h for h in hits if _control_labels(self.ctx.last_ocr_lines, h)]
        return hits

    def _ocr_hits(self, match: str) -> list[dict[str, Any]]:
        fn = _hook(self.perception, "find_text_matches")
        if fn is not None:
            return [n for hit in fn(self.ctx.last_ocr_raw, match) if (n := normalize_ocr_line(hit))]
        fn = _hook(self.perception, "find_text_match")
        if fn is None:
            return default_find_text_matches(self.ctx.last_ocr_lines, match)
        hit = fn(self.ctx.last_ocr_raw, match)
        n = normalize_ocr_line(hit) if hit is not None else None
        return [n] if n else []

    def _ocr_engine_used(self, png: bytes, engine: str | None = None) -> str | None:
        """Engine that actually produced a cached OCR result (``auto`` may have used another one)."""
        entry = None
        with self.ctx.ocr_lock:
            entry = self.ctx.ocr_cache.get(self._ocr_key(png, engine))
        return entry[1] if entry else None

    @staticmethod
    def _plain_word_query(query: str) -> bool:
        """A query of ordinary ASCII words (no digits, symbols or short unit tokens): the enlarged tesseract
        pass exists for tiny numbers/units and adds latency, not hits, when two reads already scanned well."""
        tokens = (query or "").strip().split()
        return (bool(tokens) and sum(len(t) for t in tokens) >= 3
                and all(t.isascii() and t.isalpha() for t in tokens))

    @staticmethod
    def _ocr_clearly_scanned(lines: list[Any]) -> bool:
        """Enough real text came back that an OCR miss is meaningful, not a blank/loading/failed read."""
        texts = [str(_field(ln, "text", "") or "").strip() for ln in lines]
        texts = [t for t in texts if t]
        if not texts:
            return False
        letters = sum(sum(c.isalnum() for c in t) for t in texts)
        return (len(texts) >= 2 and letters >= 8) or letters >= 16

    def _find_with_fallback(self, match: str) -> list[dict[str, Any]]:
        """Try current OCR lines first; on a miss, re-read once with neural RapidOCR and once with Tesseract on
        an enlarged image (best-effort; numbers and units gain most). Reads that do not miss never pay for it.

        The two fallback engines are independent, so when both are needed they run concurrently and their
        results are cached under their own keys; hits are always decided in priority order (rapidocr first).

        When the screen was already clearly read and ``match`` is plain ASCII words, the enlarged pass is
        skipped after RapidOCR: it is there for tiny numbers/units, not ordinary words. Sparse reads and
        queries with digits, symbols or very short tokens still run it, preserving full accuracy.
        """
        if hits := self._find(match):
            return hits
        png = self.ctx.last_png_bytes
        if not png:
            return []
        used = self._ocr_engine_used(png)
        engines = tuple(e for e in ("rapidocr", "tesseract_x2") if e != used)
        if not engines:
            return []

        def outcome_of(engine: str) -> tuple[list[Any], list[dict[str, Any]]] | None:
            try:
                fetched = self._ocr_result(png, engine=engine)
            except Exception:  # best-effort: a missing/broken engine never blocks the other one
                return None
            if fetched is None:
                return None
            return self._normalize_ocr(fetched[0])

        def hits_of(outcome: tuple[list[Any], list[dict[str, Any]]] | None) -> list[dict[str, Any]]:
            if outcome is None or not outcome[1]:
                return []
            self.ctx.last_ocr_raw, self.ctx.last_ocr_lines = outcome
            return self._find(match)

        if self._plain_word_query(match) and self._ocr_clearly_scanned(self.ctx.last_ocr_lines):
            if used == "rapidocr":
                return []  # RapidOCR already read this frame clearly and missed the plain words
            if "rapidocr" in engines:
                outcome = outcome_of("rapidocr")
                if hits := hits_of(outcome):
                    return hits
                if outcome is not None and outcome[1] and self._ocr_clearly_scanned(outcome[1]):
                    return []  # a second clear scan missed too: enlarged tesseract will not help words
                if "tesseract_x2" not in engines:
                    return []
                # RapidOCR unavailable/sparse: fall through to the enlarged last resort.
            if "tesseract_x2" in engines:
                return hits_of(outcome_of("tesseract_x2"))
            return []

        outcomes: dict[str, tuple[list[Any], list[dict[str, Any]]]] = {}
        outcomes_lock = threading.Lock()
        started = {engine: threading.Event() for engine in engines}

        def work(engine: str) -> None:
            started[engine].set()
            outcome = outcome_of(engine)
            if outcome is None:
                return
            with outcomes_lock:
                outcomes[engine] = outcome

        threads = []
        for engine in engines:
            thread = threading.Thread(target=work, args=(engine,), daemon=True)
            thread.start()
            started[engine].wait()  # launch in priority order; real engines then overlap
            threads.append(thread)
        for thread in threads:
            thread.join()
        for engine in engines:  # deterministic priority: rapidocr hit wins over tesseract_x2
            if hits := hits_of(outcomes.get(engine)):
                return hits
        return []

    def _choose(self, match: str, candidates: list[tuple[str, str, Any]], nth: int | None) -> Any:
        """The only candidate (or the ``nth``, 1-based) of ``[(text, rect, item)]``; never a guess."""
        if nth is None and len(candidates) == 1:
            return candidates[0][2]
        if nth is not None and 1 <= nth <= len(candidates):
            return candidates[nth - 1][2]
        listed = "; ".join(f"{i}) '{text}' at {rect}" for i, (text, rect, _) in enumerate(candidates[:10], 1))
        more = f" (+{len(candidates) - 10} more)" if len(candidates) > 10 else ""
        raise StepError("ambiguous_match", (
            f"'{match}' matches {len(candidates)} targets, nothing was clicked: {listed}{more}. "
            "Use a more specific 'match' or pass 'nth'."))

    def _header(self, source: str) -> str:
        win = self.ctx.window
        w, h = self.ctx.size or (0, 0)
        head = f"window: {win.app} — {win.title} ({win.id})" if win else "window: -"
        return f"{head}\nsource: {source} size: {w}x{h} coords: relative (0..{w}, 0..{h})"

    def _read_visual(self, *, include_image: bool) -> int:
        png = self._capture_fresh()
        self.ctx.last_ocr_raw = []
        lines = self._ocr(png)
        self.ctx.last_ocr_lines = lines or []
        self.ctx.ocr_from_poor_read = self.ctx.ocr_partial = False
        self.ctx.ocr_fresh = lines is not None
        self.ctx.screen_dirty = False
        if lines is None:
            self.ctx.screen_text = self._header("vision") + "\n(no local OCR available; see image)"
        else:
            body = [format_ocr_line(ln) for ln in lines]
            self.ctx.screen_text = "\n".join([self._header("ocr"), *body] if body else
                                             [self._header("ocr"), "(OCR found no text; see image)"])
        self.ctx.image_needed = include_image or not lines
        return len(lines or [])

    def _read_structured(self, max_elements: int) -> int:
        snap = self.engine.inspect(self.ctx.window_id, max_elements=max_elements, fallback_visual=False)
        if snap.window is not None:
            self.ctx.window = snap.window
        self.ctx.last_snapshot = snap
        self.ctx.snapshot_fresh = True
        origin, size = _capture_origin(snap), _snap_size(snap)
        if origin is not None:
            self.ctx.origin = origin
        if size[0] > 0 and size[1] > 0:
            self.ctx.size = size
        if self.ctx.screen_dirty or self.ctx.ocr_from_poor_read:  # older OCR lines no longer describe it
            self.ctx.last_ocr_lines, self.ctx.last_ocr_raw = [], []
            self.ctx.ocr_from_poor_read = self.ctx.ocr_partial = False
        self.ctx.ocr_fresh = False
        self.ctx.screen_text = self._structured_text(snap)
        self.ctx.screen_dirty = False
        self.ctx.image_needed = False
        return len(snap.elements)

    def _append_page_text(self, snap: Snapshot, texts: list[str]) -> None:
        head = f"page text ({len(texts)} blocks):"
        self.ctx.screen_text = "\n".join([self._structured_text(snap), head, *texts])

    def _structured_text(self, snap: Snapshot) -> str:
        ox, oy = self.ctx.origin or (0.0, 0.0)
        body = [format_element(e, ox, oy) for e in snap.elements]
        lines = [self._header(f"structured snapshot_id={snap.snapshot_id}")]
        if snap.elements:
            lines.append(format_legend(snap.elements))
        lines.extend(body)
        if snap.note and not snap.note.startswith("cdp:"):
            lines.append(f"note: {snap.note}")
        return "\n".join(lines)

    def _add_ocr(self, snap: Snapshot, why: str = "few accessible controls",
                 png: bytes | None = None) -> int | None:
        """Keep the controls of the read and append what OCR sees; None if that could not be done. ``png``: a
        frame just captured for this same check, so it is not shot again."""
        try:
            png = self._capture_fresh() if png is None else png
            lines = self._ocr(png)
        except Exception:  # the structured read stands on its own
            return None
        if lines is None:
            return None
        self.ctx.last_ocr_lines = lines
        self.ctx.ocr_from_poor_read = self.ctx.ocr_fresh = True
        self.ctx.ocr_partial = False
        self.ctx.image_needed = not lines
        self._append_ocr(snap, why, lines)
        return len(lines)

    def _append_ocr(self, snap: Snapshot, why: str, lines: list[dict[str, Any]]) -> None:
        head = f"ocr ({why}; use click_text):"
        body = [format_ocr_line(ln) for ln in lines]
        # re-rendered: the capture may have refined the origin the coordinates are relative to
        self.ctx.screen_text = "\n".join([self._structured_text(snap), head, *(body or ["(no text found)"])])

    def _read_ahead(self) -> tuple[_OcrAhead, tuple] | None:
        """Where the last read of this window was slow and needed OCR of an area: capture now and OCR that area
        while the controls are read. ``(job, what the capture said of the window)``."""
        area = self._gap_areas.pop(self.ctx.window_id, None)  # _add_gap_ocr puts it back if it still holds
        crop, ocr = _hook(self.perception, "content_crop"), _hook(self.perception, "ocr_png", "ocr")
        if area is None or crop is None or ocr is None or (png := self._capture_or_none()) is None:
            return None
        return _OcrAhead(crop, ocr, png, area), (self.ctx.origin, self.ctx.size)

    def _add_gap_ocr(self, snap: Snapshot, ahead: tuple[_OcrAhead, tuple] | None = None,
                     slow: bool = False) -> int | None:
        """OCR a large area that no control explains (file icons, a page, a result) and append it; None when
        there is no such area or it is blank. ``ahead``: from ``_read_ahead``; ``slow``: so was the read."""
        crop = _hook(self.perception, "content_crop")
        if crop is None or snap.mode == "cdp" or self.ctx.origin is None:
            return None
        size, (told, bare) = _snap_size(snap), _control_boxes(snap, self.ctx.origin)
        if not (areas := _unexplained_areas(size, told)):
            return None
        try:
            if ahead:
                job, (origin, shot) = ahead
                png, self.ctx.origin, self.ctx.size = job.png, origin, shot
            else:
                png = self._capture_fresh()
            if blank := [box for box in bare if crop(png, box) is None]:  # an empty text area is just empty
                areas = _unexplained_areas(size, [*told, *blank])
            area, part = next(((a, p) for a in areas if (p := crop(png, a))), (None, None))
            if part and slow:
                self._gap_areas[self.ctx.window_id] = area
            raw = ahead[0].lines_of(part) if ahead and part else None
            if raw is not None:
                lines = [n for line in raw if (n := normalize_ocr_line(line))]
            else:
                lines = self._ocr(part[0]) if part else None
        except Exception:  # the structured read stands on its own
            return None
        if not lines:
            return None
        dx, dy = part[1]
        for ln in lines:
            ln["cx"], ln["cy"] = ln["cx"] + dx, ln["cy"] + dy
            if "x" in ln:
                ln["x"], ln["y"] = ln["x"] + dx, ln["y"] + dy
            if "words" in ln:
                ln["words"] = [(w[0], w[1] + dx, w[2] + dy, *w[3:]) for w in ln["words"]]
        self.ctx.last_ocr_lines, self.ctx.last_ocr_raw = lines, []  # the raw ones are relative to the crop
        self.ctx.ocr_from_poor_read = self.ctx.ocr_partial = True
        self._append_ocr(snap, "area without readable controls", lines)
        return len(lines)

    def _read_ocr_too(self, png: bytes | None = None) -> bool:
        """Before saying a text is not there: add OCR of the window to a read that had none. True if it did.
        ``png``: a frame just captured for this check, reused instead of taking a second shot."""
        snap = self.ctx.last_snapshot
        if self.ctx.ocr_fresh or self.ctx.screen_dirty or snap is None or not self._has_ocr():
            return False
        return self._add_ocr(snap, "the controls alone do not tell", png) is not None

    def _cdp_active(self) -> bool:
        """CDP is enabled and the pinned window is a browser: its DOM beats OCR (engram must not skip it)."""
        cdp = getattr(self.engine, "cdp", None)
        win = self.ctx.window
        return bool(cdp is not None and win is not None and cdp.is_enabled() and cdp.is_browser_window(win))

    def _cdp_snapshot_live(self) -> bool:
        snap = self.ctx.last_snapshot
        return snap is not None and snap.mode == "cdp"

    def _cdp_page_texts(self) -> list[str] | None:
        """The pinned page's text through CDP, None where CDP cannot read it."""
        return self.engine.cdp.page_texts(self.ctx.window) if self._cdp_active() else None

    def _is_browser_window(self) -> bool:
        win = self.ctx.window
        if win is None:
            return False
        cdp = getattr(self.engine, "cdp", None)
        fn = getattr(cdp, "is_browser_window", None)
        if callable(fn):
            try:
                found = fn(win)
            except Exception:
                found = None
            if isinstance(found, bool):
                return found
        app = (win.app or "").casefold()
        return any(tok in app for tok in BROWSER_APP_TOKENS)

    def _page_texts(self) -> list[str]:
        """Page text from CDP when active, else from the driver's native web document (AT-SPI / UIA)."""
        win = self.ctx.window
        if win is None:
            return []
        try:
            return list(self.engine.page_texts(win) or [])
        except Exception:  # optional shortcut: a driver problem must not break a read
            return []

    def _show_page_text(self, texts: list[str], include_image: bool) -> None:
        win = self.ctx.window
        head = f"window: {win.app} — {win.title} ({win.id})\nsource: page text (on screen)"
        self.ctx.screen_text = "\n".join([head, *texts])
        if include_image:
            self._capture()
        self.ctx.image_needed = include_image

    def _read(self, mode: str, *, include_image: bool = False, max_elements: int = 200,
              fill_gaps: bool = False) -> str:
        if mode == "text":
            if self.ctx.window and (texts := self._page_texts()):
                self._show_page_text(texts, include_image)
                return f"text: {len(texts)} blocks"
            mode = "auto"  # not a web page, or nothing readable in it
        app = self.ctx.app or ""
        has_ocr = self._has_ocr()
        if (mode == "auto" and has_ocr and app and not self._cdp_active()
                and self._engram_call("should_skip_structured", app)):
            n = self._read_visual(include_image=include_image)
            return f"auto: engram skip_structured -> ocr ({n} lines)"
        if mode in ("auto", "structured"):
            ahead = self._read_ahead() if mode == "auto" and has_ocr and fill_gaps else None
            t0 = self._clock()
            n = self._read_structured(max_elements)
            slow = self._ms(t0) >= READ_AHEAD_MIN_MS
            if app:
                self._engram_call("record_inspect", app, structured_count=n, latency_ms=self._ms(t0),
                                  used_ocr=not n and mode == "auto" and has_ocr)
            snap = self.ctx.last_snapshot
            if n or mode == "structured":
                if (mode == "auto" and n and snap.mode != "cdp" and _browser_chrome_only(snap)
                        and (texts := self._page_texts())):
                    # Only the browser chrome was listed: surface the page text before OCR.
                    if include_image:
                        self._capture()
                        self.ctx.image_needed = True
                    self._append_page_text(snap, texts)
                    return f"auto: {n} browser chrome elements + page text ({len(texts)} blocks)"
                added = None
                if mode == "auto" and has_ocr:
                    if _poor_read(snap):
                        added = self._add_ocr(snap)
                    elif fill_gaps:
                        added = self._add_gap_ocr(snap, ahead, slow)
                if include_image:
                    if added is None:
                        self._capture()
                    self.ctx.image_needed = True
                source = "cdp" if snap.mode == "cdp" else "structured"
                note = f" ({snap.note})" if snap.note and not snap.note.startswith("cdp:") else ""
                return f"{source}: {n} elements" + ("" if added is None else f" + ocr ({added} lines)") + note
            if texts := self._page_texts():
                self._show_page_text(texts, include_image)
                return f"auto: 0 elements -> page text ({len(texts)} blocks)"
            n = self._read_visual(include_image=include_image)
            why = "0 accessible elements"
            if snap.note and not snap.note.startswith("no controls exposed"):
                why = f"accessible controls were not read ({snap.note})"
            return f"auto: {why} -> {'ocr' if has_ocr else 'vision'} ({n} lines)"
        n = self._read_visual(include_image=include_image or mode == "vision")
        return f"{mode}: {n} OCR lines" if has_ocr else f"{mode}: image captured (no local OCR)"

    def _screen_parts(self) -> list[str]:
        parts = [ln["text"] for ln in self.ctx.last_ocr_lines]
        if self.ctx.last_snapshot is not None:
            parts += [f"{e.label} {e.value}" for e in self.ctx.last_snapshot.elements]
        return parts

    def _screen_corpus(self) -> str:
        return normalize_text(" \n ".join(self._screen_parts()))

    def _on_screen(self, wanted: str) -> bool:
        """Is the normalized ``wanted`` text in the last OCR lines / accessible controls?"""
        parts = self._screen_parts()
        if textmatch.is_symbolic(wanted):  # symbols are dropped from running text: compare word by word
            return any(wanted == normalize_text(word) for part in parts for word in part.split())
        return wanted in self._screen_corpus()

    def _on_page(self, wanted: str) -> bool:
        """Is it in the accessible text of a web page, read now? OCR misreads and misses some of it."""
        texts = self.engine.page_texts(self.ctx.window) if self.ctx.window else []
        if textmatch.is_symbolic(wanted):
            return any(wanted == normalize_text(word) for text in texts for word in text.split())
        return bool(texts) and wanted in normalize_text(" \n ".join(texts))

    def _says(self, wanted: str) -> bool:
        return self._on_screen(wanted) or self._on_page(wanted)

    def _to_global(self, op: str, x: float, y: float, coord_space: str) -> tuple[float, float]:
        if coord_space == "global":
            return x, y
        if self.ctx.origin is None and self.ctx.window_id is not None:
            self._capture_or_none()
        if self.ctx.origin is None:
            return x, y  # nothing captured: same fallback as kessel_click_xy (global pixels)
        if self.ctx.size:
            w, h = self.ctx.size
            if x < 0 or y < 0 or x > w or y > h:
                raise StepError("out_of_bounds",
                                f"{op}: ({x:g}, {y:g}) is outside the captured window (0..{w}, 0..{h}); "
                                "pass capture-relative pixels, Kessel adds the window offset.")
        ox, oy = self.ctx.origin
        return ox + x, oy + y

    # -- ops -------------------------------------------------------------------------

    def _note_prompt(self, prompt: Window | None) -> Window | None:
        """Tell the engine to hold keystrokes while this password prompt is open."""
        if prompt is not None:
            self.engine.secret_prompt = prompt.app
        return prompt

    def _op_launch(self, a: dict[str, Any]) -> str:
        self.ctx.settled_after = None
        query = a["app"].strip()
        extra_args = list(a["args"] or ())
        before = list(self.engine.list_windows())
        before_ids = {w.id for w in before}  # taken before spawning: drivers may return a live list
        before_pids = {w.id: w.pid for w in before}
        self.ctx.launch_before_ids = set(before_ids)
        existing = _match_app_window([w for w in before if not is_secret_prompt(w.app, query)], query)
        win = existing if a["reuse_existing"] else None
        reused, source, pid = win is not None, "", None
        t0 = self._clock()
        if win is None:
            try:
                argv, extra_env, source = (
                    self._resolve_launch(query, extra_args=extra_args) if extra_args
                    else self._resolve_launch(query)
                )
            except (ValueError, FileNotFoundError) as e:
                raise StepError("app_not_found", str(e)) from None
            try:
                pid = self._spawn(argv, extra_env=extra_env)
            except OSError as e:
                raise StepError("launch_failed", f"Failed to launch {source}: {e}") from None
            wait_s = float(a["wait_seconds"])
            # Single-instance apps (e.g. slicers/editors) forward CLI file args to an existing window.
            single_inst_deadline = self._clock() + min(wait_s, 3.0) if (extra_args and existing) else None
            deadline = self._clock() + wait_s
            while True:
                current = list(self.engine.list_windows())
                new = [w for w in current if opened_since(before_pids, w.id, w.pid)]
                before_ids.difference_update(w.id for w in new)
                self.ctx.launch_before_ids.difference_update(w.id for w in new)
                new = [w for w in new if not is_secret_prompt(w.app, query)]
                win = (_match_app_window(new, query, allow_title_substring=True)
                       or next((w for w in new if w.on_screen), None) or (new[0] if new else None))
                if win is not None:
                    break
                now = self._clock()
                if single_inst_deadline is not None and now >= single_inst_deadline:
                    alive = next((w for w in current if w.id == existing.id), None)
                    if alive is not None:
                        win = alive
                        break
                if now >= deadline:
                    if prompt := self._note_prompt(find_secret_prompt(current, query)):
                        raise StepError("password_prompt_open",
                                        prompt_only_message(prompt, source, pid, a["wait_seconds"]))
                    raise StepError("launch_timeout", f"Launched {source} (pid={pid}) but no window "
                                                      f"appeared within {a['wait_seconds']:g}s.")
                self._sleep(0.2)
        self._bind(win)
        front = self._focus_window(win) if a["focus"] and not win.focused else ""
        ready, visually_ready = "", False
        if not reused and a["wait_ready"] and _hook(self.perception, "wait_visual_ready"):
            visually_ready = self._wait_ready(float(a["wait_seconds"]), a["settle_ms"], query=query)
            ready = "; visual ready" if visually_ready else "; not visually stable yet"
        elif not reused and a["settle_ms"] > 0:
            self._sleep(a["settle_ms"] / 1000.0)
        if not reused:
            if replaced := self._rebind_if_replaced(query=query, exclude_ids=before_ids):
                win = replaced
            if a["focus"] and not win.focused:
                front = self._focus_window(win)
            if win.app:
                self._engram_call("record_boot_ms", win.app, float(self._ms(t0)))
        what = f"reused window {win.id}" if reused else f"launched {source} (pid={pid}, window={win.id})"
        off = self._fit_on_screen()
        self._maybe_proactive_maximize()
        if visually_ready:
            self.ctx.settled_after = "launch"  # launch already waited for visual readiness
        note = prompt_note(self._note_prompt(find_secret_prompt(before if reused else self.engine.list_windows(), query)))
        return f"{what} app={win.app}{ready}{off}{front}{note}"

    def _op_open_url(self, a: dict[str, Any]) -> str:
        self.ctx.settled_after = None
        try:
            url = cdp_mod.validate_http_url(a["url"])
        except cdp_mod.CdpError as e:
            raise StepError("invalid_url", str(e)) from None
        cdp = getattr(self.engine, "cdp", None)
        if not (a["cdp"] and cdp is not None and cdp.is_enabled()):
            return self._op_launch({"app": self._fallback_browser(cdp), "args": [url], "reuse_existing": False,
                                    "focus": True,
                                    "wait_ready": a["wait_ready"], "wait_seconds": a["timeout_s"],
                                    "settle_ms": 800})
        timeout = float(a["timeout_s"])
        try:
            if cdp.is_foreign():
                raise StepError("browser_on_other_screen", (
                    "The CDP browser is open on another screen (the user's desktop?), so it was not touched. "
                    "Close it there first, or pass cdp=false to open the page in a normal browser window."))
            if cdp.list_targets():
                nav = cdp.navigate(url, wait_ready=a["wait_ready"], timeout=timeout)
                self.ctx.cdp_target_id = str(nav.get("target_id") or "") or None
            else:
                res = cdp_mod.launch_cdp_browser(url=url)
                if not res.get("ok"):
                    raise StepError("launch_failed", str(res.get("message") or res.get("code") or res))
                deadline = self._clock() + timeout
                while not (pages := cdp.list_targets()):
                    if self._clock() >= deadline:
                        raise StepError("launch_timeout", f"CDP browser opened no page within {timeout:g}s.")
                    self._sleep(0.1)
                self.ctx.cdp_target_id = str(pages[0].get("id") or "") or None
                if a["wait_ready"]:
                    cdp.wait_dom_settled(stable_ms=250, timeout_s=min(6.0, timeout))
        except cdp_mod.CdpError as e:
            raise StepError("cdp_error", str(e)) from None
        win = self._find_browser_window(cdp)
        if win is not None:
            self._bind(win)
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        off = self._fit_on_screen() if win is not None else ""
        self._maybe_proactive_maximize()  # open_url binds the batch's window like launch/focus do
        return f"opened {url} via cdp (window={self.ctx.window_id}){off}"

    @staticmethod
    def _fallback_browser(cdp: Any) -> str:
        """Executable for a non-CDP open_url: the configured CDP browser if installed, else the first of
        brave/chrome/chromium on PATH (e.g. a Chrome-only host), else ``brave`` (launch reports it)."""
        names: list[str] = []
        try:
            names.append(cdp._cfg().browser)  # noqa: SLF001 - same package, no network
        except Exception:
            pass
        for name in (*names, "brave", "chrome", "chromium"):
            if binary := cdp_mod.resolve_browser_binary(name):
                return os.path.basename(binary)
        return "brave"

    def _find_browser_window(self, cdp: Any) -> Window | None:
        wins = [w for w in self.engine.list_windows() if cdp.is_browser_window(w)]
        if not wins:
            return None
        targets = cdp.list_targets()
        for w in wins:
            if cdp.match_target(w, targets) is not None:
                return w
        return next((w for w in reversed(wins) if w.on_screen), wins[-1])

    def _cdp_settle_target(self) -> str | None:
        """Target id when the CDP-fast settle path applies to the pinned window, else None."""
        cdp = getattr(self.engine, "cdp", None)
        if cdp is None or not cdp.is_enabled():
            return None
        win = self.ctx.window
        live = self._cdp_snapshot_live()
        if not live and not (win is not None and cdp.is_browser_window(win)):
            return None
        targets = cdp.list_targets()
        if not targets:
            return None
        match = cdp.match_target(win, targets) if win is not None else None
        if match is None and live:
            attrs = self.ctx.last_snapshot.elements[0].attributes if self.ctx.last_snapshot.elements else {}
            wanted = attrs.get("cdp_target_id")
            match = next((t for t in targets if t.get("id") == wanted), None)
        if match is None and self.ctx.cdp_target_id:  # the tab open_url just drove (titles lag while loading)
            match = next((t for t in targets if t.get("id") == self.ctx.cdp_target_id), None)
        if match is None:
            pages = [t for t in targets if t.get("type", "page") == "page"]
            match = pages[0] if len(pages) == 1 else None  # one tab: unambiguous even mid-navigation
        return str(match["id"]) if match else None

    def _op_focus(self, a: dict[str, Any]) -> str:
        win = self.engine.resolve_window(a["window"])
        if win is None:
            raise StepError("window_not_found", f"No window matches '{a['window']}'.")
        front = self._focus_window(win)
        self._bind(win)
        off = self._fit_on_screen() + front
        self._maybe_proactive_maximize()
        return f"focused {win.app} ({win.id}){off}"

    def _op_maximize(self, a: dict[str, Any]) -> str:
        """Maximize (or with ``restore: true`` un-maximize) the pinned/requested window via the WM."""
        self._use_window(a["window"])
        wid = self.ctx.window_id
        if wid is None:
            raise StepError("window_not_found",
                            "No window to maximize: pin one with launch/focus or pass window.")
        engine_fn = getattr(self.engine, "toggle_maximize", None)
        driver_fn = getattr(getattr(self.engine, "driver", None), "toggle_maximize", None)
        if not callable(engine_fn) or not callable(driver_fn):
            raise StepError("not_supported", "Window maximize is not supported by this driver.")
        res = engine_fn(wid)
        if not res.ok:
            if res.code == "not_supported":
                raise StepError("not_supported", res.message or "Window maximize is not supported by this driver.")
            self._check(res)
        self._sleep(MAXIMIZE_SETTLE_S)
        win = self.engine.resolve_window(wid) or self.ctx.window
        self.ctx.window = win
        self.ctx.origin = self.ctx.size = None
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        self.ctx.settled_after = None
        rect = win.rect if win is not None else None
        dims = f"{int(rect.w)}x{int(rect.h)}" if rect is not None else "unknown dimensions"
        app = win.app if win is not None else self.ctx.app or "window"
        verb = "restored" if a["restore"] else "maximized"
        return f"{verb} {app} ({wid}): {dims}"

    def _op_close(self, a: dict[str, Any]) -> str:
        """Close the pinned (or ``window``) window through the window manager, like its close button."""
        query = a["window"] if a["window"] is not None else self.ctx.window_id
        if query is None:
            raise StepError("window_not_found", "No window to close: pin one with launch/focus or pass window.")
        win = self.engine.resolve_window(query)
        if win is None:
            raise StepError("window_not_found", f"No window matches '{query}'.")
        # An in-window close prompt already showing (e.g. Win11 Notepad's tab prompt) must be answered
        # before the window is asked to close: some apps close the whole window instead of the dialog.
        if self.engine.close_prompt_before_close and not self.engine.is_dialog(win):
            try:
                snap = self.engine.inspect(win.id, fallback_visual=False)
                labels = _close_prompt_buttons(snap.elements)
            except Exception:
                labels = []
            if labels and _offers_discard(labels):
                self._bind(win)
                self.ctx.last_snapshot = snap
                self.ctx.snapshot_fresh = True
                raise StepError("close_dialog_open", (
                    f"{win.app} ({win.id}) asks in its own window before closing: {', '.join(labels)}. "
                    "Answer it with click_text (Save/Discard is guarded by RiskGuard)."))
        self._check(self.engine.close_window(win.id))
        deadline = self._clock() + float(a["wait_s"])
        while True:
            if not any(w.id == win.id for w in self.engine.list_windows()):
                break
            if self._clock() >= deadline:
                dlg = self.engine.blocking_modal(win.id)
                if dlg is not None:
                    self._bind(dlg)
                    raise StepError("close_dialog_open", (
                        f"{win.app} ({win.id}) asked '{dlg.title or '(untitled)'}' ({dlg.id}) before closing; "
                        "now bound to it: answer it with click_text (Save/Discard is guarded by RiskGuard)."))
                try:
                    snap = self.engine.inspect(win.id, fallback_visual=False)
                    labels = _close_prompt_buttons(snap.elements)
                except Exception:
                    labels = []
                if labels:
                    self._bind(win)
                    self.ctx.last_snapshot = snap
                    self.ctx.snapshot_fresh = True
                    raise StepError("close_dialog_open", (
                        f"{win.app} ({win.id}) asks in its own window before closing: {', '.join(labels)}. "
                        "Answer it with click_text (Save/Discard is guarded by RiskGuard)."))
                raise StepError("window_still_open", f"{win.app} ({win.id}) did not close within {a['wait_s']}s.")
            self._sleep(0.1)
        if self.ctx.window_id == win.id:
            self.ctx.window_id = self.ctx.app = self.ctx.window = None
            self.ctx.origin = self.ctx.size = self.ctx.last_snapshot = None
            self.ctx.last_ocr_lines, self.ctx.last_ocr_raw = [], []
            self.ctx.last_png_bytes = self.ctx.last_image_b64 = None
            self.ctx.last_click_text = None
        if self.ctx.auto_maximized_window_id == win.id:
            self.ctx.auto_maximized_window_id = None
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        self.ctx.settled_after = None
        return f"closed {win.app} ({win.id})"

    def _op_read_screen(self, a: dict[str, Any]) -> str:
        self._settle_dialogs()
        self._use_window(a["window"])
        note = ""
        if a["window"] is None:
            note = self._follow_modal()
        elif dlg := self.engine.blocking_modal(self.ctx.window_id):
            note = (f"; warning: modal dialog '{dlg.title or '(untitled)'}' ({dlg.id}) is in front of this window: "
                    f"input to it fails, use window={dlg.id}")
        note += self._catch_up()
        return self._read(a["mode"], include_image=a["include_image"], max_elements=a["max_elements"],
                          fill_gaps=True) + note

    def _identity_token(self, step: dict[str, Any]) -> str:
        """Fingerprint of the live window + target a confirmation is about."""
        query = step.get("window")
        win = self.engine.resolve_window(query if query is not None else self.ctx.window_id)
        if win is None and query is None:
            win = self.ctx.window or self.engine.resolve_window(None)
        op = step["op"]
        target = {"click_text": step.get("match"), "keys": step.get("combo"),
                  "press": f"[{step.get('index')}]", "fill": f"[{step.get('index')}]"}.get(op) or ""
        return confirmation_token(win.id if win else None, win.title if win else "", f"{op}:{target}")

    def _add_confirmation_token(self, step: dict[str, Any], entry: dict[str, Any]) -> None:
        try:
            tok = self._identity_token(step)
        except Exception:  # the token is an aid: the block itself stands without it
            return
        entry["confirmation_token"] = tok
        entry["message"] += f" Retry with confirmed=true and confirmation_token='{tok}'."

    def _verify_confirmation(self, step: dict[str, Any]) -> None:
        """A confirmation given for one window/target must not authorize another (tab switched while asking)."""
        given = step.get("confirmation_token")
        if not (step.get("confirmed") and given):  # legacy callers: confirmed alone keeps working
            return
        if self._identity_token(step) != given:
            raise StepError("target_changed", (
                "The window or target changed since confirmation was requested; nothing was done. "
                "Read the screen and ask the user again."))

    def _risk_check(self, label: str, confirmed: bool, *, found: bool = False,
                    attributes: dict[str, Any] | None = None) -> None:
        """``found``: the label was read in the bound window, so where it sits counts too (see RiskGuard)."""
        if FILE_NAME.fullmatch(label):
            return
        el = Element(0, "button", label, attributes=dict(attributes or {}))
        win = self.ctx.window
        dialog = self._is_dialog(win) if found else None
        screen = [win.title if win else "", *self._screen_parts()] if found else []
        if dialog and not confirmed and is_answer(label):  # a structured read may lack the question
            screen += self.engine.dialog_texts(win)
        allowed, reason = self.engine.risk_guard.check(
            el, confirmed=confirmed, action="click_text", dialog=dialog, screen=screen)
        # a structured read lacks a web page's question; asked second, so that it can only add a refusal
        if allowed and found and not confirmed and win and judged_by_screen(label) and (
                page := self.engine.page_texts(win, thorough=True)):
            allowed, reason = self.engine.risk_guard.check(
                el, action="click_text", dialog=dialog, screen=[*screen, *page])
        if not allowed:
            raise StepError("confirmation_required", reason)

    def _risk_check_hit(self, hit: dict[str, Any], confirmed: bool) -> None:
        """What was FOUND must pass too: 'Elim' hits 'Eliminar', 'cuenta' the 'Eliminar cuenta' button."""
        for label in (*_control_labels(self.ctx.last_ocr_lines, hit), hit["text"]):
            self._risk_check(label, confirmed, found=True)

    def _choose_ocr(self, match: str, hits: list[dict[str, Any]], nth: int | None) -> dict[str, Any]:
        def where(h: dict[str, Any]) -> str:
            return f"{h['x']:g},{h['y']:g} {h['w']:g}x{h['h']:g}" if "w" in h else f"({h['cx']:g},{h['cy']:g})"

        return self._choose(match, [(h["text"], where(h), h) for h in hits], nth)

    def _structured_target(self, match: str, nth: int | None = None) -> Element | None:
        """The accessible control ``match`` names, None if there is none; raises when several tie."""
        snap = self.ctx.last_snapshot
        if snap is None or not snap.elements:
            return None
        ranked = [(r, e) for e in snap.elements if e.role != "label"
                  and (r := textmatch.rank_label(e.label, match)) is not None]
        # A row named from its text (a file dialog's places) wins only over cells and icons it matches better than
        rows = [(r, e) for r, e in ranked if e.attributes.get("row_text")]
        ranked = [(r, e) for r, e in ranked if not e.attributes.get("row_text")]
        # Cells and icons only when no other control matches, and only where the last read saw them: after an
        # action they may have scrolled away, so OCR looks again.
        ranked = [(r, e) for r, e in ranked if e.role not in POINTER_ROLES] or [
            (r, e) for r, e in ranked if not self.ctx.screen_dirty and self._pointer_point(e) is not None]
        if rows and (not ranked or min(r for r, _ in rows) < min(r for r, _ in ranked)):
            ranked = rows
        if not ranked:
            return None
        best = min(r for r, _ in ranked)
        tied: list[Element] = []
        for r, e in ranked:
            if r == best and not any(_same_control(e, other) for other in tied):
                tied.append(e)
        ox, oy = self.ctx.origin or (0.0, 0.0)

        def where(e: Element) -> str:
            g = e.rect.global_rect if e.rect else None
            return f"{g[0] - ox:g},{g[1] - oy:g} {g[2]:g}x{g[3]:g} [{e.index}]" if g else f"[{e.index}]"

        return self._choose(match, [(e.label, where(e), e) for e in tied], nth)

    def _pointer_point(self, el: Element) -> tuple[float, float] | None:
        """Global centre of an AT-SPI element, if it falls inside the window (or in an open combo box list)."""
        g = el.rect.global_rect if el.rect else None
        if g is None or el.attributes.get("backend") == "cdp":
            return None
        fx, fy = el.attributes.get("click_at") or (0.5, 0.5)
        if el.attributes.get("pointer_only") and not el.attributes.get("click_at"):
            return None
        x, y = g[0] + fx * g[2], g[1] + fy * g[3]
        if self.ctx.origin is not None and self.ctx.size is not None and not el.attributes.get("view"):
            (ox, oy), (w, h) = self.ctx.origin, self.ctx.size
            if not (ox <= x < ox + w and oy <= y < oy + h):
                return None
        return x, y

    def _click_element(self, el: Element, point: tuple[float, float], a: dict[str, Any]) -> str | None:
        """Real click on a cell / icon; None when it changed since the snapshot (OCR takes over)."""
        if not self._still_there(el):
            return None
        self._require_foreground("click_text", a["delivery_mode"])
        self._ensure_focus()
        popup = self._close_popup(*point)
        self._note_before()
        self._check(self.engine.click_xy(*point, button=a["button"], click_count=a["click_count"],
                                         delivery_mode="foreground", label=el.label))
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        return f"clicked [{el.index}] '{el.label}' (structured){popup}"

    def _still_there(self, el: Element) -> bool:
        """Is ``el`` unchanged? Raises for an app that does not answer: its window is frozen, so neither the
        control nor what OCR sees there may be clicked."""
        fresh, why = self.engine.driver.verify_element_fresh(el)
        if why == APP_UNRESPONSIVE:
            raise StepError("app_unresponsive", (
                f"The app is not answering; '{el.label}' was not clicked. Retry in a moment."))
        return fresh

    def _remember(self, key: str, hit: dict[str, Any]) -> None:
        if not self.ctx.size:
            return
        w, h = self.ctx.size
        self._engram_call("remember_anchor", self.ctx.app or "", key, anchor_text=hit["text"],
                          rel_x=hit["cx"], rel_y=hit["cy"], win_w=w, win_h=h)
        self.ctx.remembered.append(key)

    def _op_click_text(self, a: dict[str, Any]) -> str:
        self.ctx.last_click_text = None
        self.ctx.maximize_attempted = False
        self._settle_dialogs()
        self._use_window(a["window"])
        if a["window"] is None:
            note = self._follow_modal()
        else:
            self._require_unblocked(self.ctx.window_id)
            note = ""
        try:
            return self._click_text(a) + note
        except StepError as e:
            if e.code != "text_not_found" or not self._maximize_for_not_found():
                raise
        return self._click_text(a) + note  # once, on the wide layout; the window is restored by ``run``

    def _maximize_for_not_found(self) -> bool:
        """Narrow tiled window (responsive page / collapsed toolbar) that lacks the target: maximize it, let the
        layout reflow and re-read the controls (CDP DOM or AT-SPI2), so the caller can retry once.

        Only on ``text_not_found`` (never a ``confirmation_required`` block), never when already maximized.
        ``run`` restores the window in ``finally``; a maximize that did not grow the window is undone here.
        """
        ctx, wid = self.ctx, self.ctx.window_id
        win = ctx.window
        # Prefer compositor window width over ctx.size[0]: on CDP, snap.width is CSS viewport pixels which can
        # exceed NARROW_WINDOW_MAX_WIDTH on a 960px tiled window with browser zoom < 100% (e.g. 1060 CSS px).
        width = (int(win.rect.w) if (win and win.rect and win.rect.w)
                 else (ctx.size[0] if ctx.size else 0))
        if (ctx.maximize_attempted or ctx.auto_maximized_window_id is not None
                or not ctx.click_had_structure  # an OCR-only miss with no controls to reflow does not gain
                or wid is None or not 0 < width < NARROW_WINDOW_MAX_WIDTH
                or self.engine.blocking_modal(wid) is not None
                or not callable(getattr(self.engine, "toggle_maximize", None))):
            return False
        ctx.maximize_attempted = True  # even a no-growth try must not loop from the outer retry
        if not self.engine.toggle_maximize(wid).ok:
            return False
        self._sleep(MAXIMIZE_SETTLE_S)
        win = self.engine.resolve_window(wid)
        if int(win.rect.w if (win and win.rect) else 0) <= width + 50:
            self.engine.toggle_maximize(wid)
            return False
        ctx.auto_maximized_window_id = wid
        ctx.window = win
        ctx.origin = ctx.size = None
        ctx.screen_dirty = True
        try:
            self._read_structured(200)  # fresh controls / DOM at the wide layout (also resets origin and size)
        except Exception:  # OCR still gets the retry
            pass
        return True

    def _click_text(self, a: dict[str, Any]) -> str:
        if (self._cdp_snapshot_live() and self.ctx.screen_dirty) or (
                self._cdp_active() and not self._cdp_snapshot_live()):
            # keep web batches in CDP: a DOM read (~10 ms) beats OCR, which misses e.g. white-on-color buttons
            self._read_structured(200)
        if not self._cdp_snapshot_live():  # a CDP snapshot may deliver in the background
            self._require_foreground("click_text", a["delivery_mode"])
        match = a["match"]
        driver = getattr(self.engine, "driver", None)
        if (self.ctx.last_snapshot is None and getattr(driver, "controls_first", False)
                and (a["button"], a["click_count"]) == ("left", 1)):
            try:
                self._read_structured(200)
                target = self._structured_target(match, a["nth"])
            except Exception:  # read error or ambiguous target: the old path decides
                self.ctx.last_snapshot = None
            else:
                if not (target is not None and target.role in _COMMAND_ROLES
                        and not is_answer(target.label) and not judged_by_screen(target.label)):
                    self.ctx.last_snapshot = None
        self.ctx.click_had_structure = self.ctx.last_snapshot is not None or self._cdp_active()
        target = None
        if self.ctx.last_snapshot is not None:
            try:
                target = self._structured_target(match, a["nth"])
            except StepError:
                target = None
        if not (target is not None and self.engine.risk_guard.only_clears(target)):
            self._risk_check(match, a["confirmed"])  # before anything is clicked
        app = self.ctx.app or ""
        anchor_key = a["remember_as"] or match
        had_anchor = bool(app and self._engram_call(("lookup_anchor", "get_anchor"), app, anchor_key))

        if (el := self._structured_target(match, a["nth"])) is not None:
            # any role: engine.press only judges the classic actionable ones. A long label on another role is a
            # clickable card with running text, not a button.
            # A row only the pointer can click is judged whole: nothing else would.
            pointer = el.attributes.get("pointer_only")
            if not _is_editable_target(el) and (pointer or len(el.label.split()) <= BUTTON_LABEL_WORDS):
                self._risk_check(el.label, a["confirmed"], found=True, attributes=el.attributes)
            if pointer:  # it is verified to be where it was, so an earlier action does not matter
                point = self._pointer_point(el)
                if point and (done := self._click_element(el, point, a)):
                    return done
                if point is None:
                    self._still_there(el)
                self.ctx.screen_dirty = True  # moved, covered or out of view: only what is seen may be clicked
                return self._click_ocr(a, match, app, anchor_key, had_anchor)
            # press is a plain left click: a right or double click on a header / menu goes to the pointer too
            if el.role in POINTER_ROLES or (
                    el.role in ("menu", "column header") and (a["button"], a["click_count"]) != ("left", 1)):
                point = None if self.ctx.screen_dirty else self._pointer_point(el)
                if point and (done := self._click_element(el, point, a)):
                    return done
                if point is None:
                    self._still_there(el)
                self.ctx.screen_dirty = True  # it moved or vanished: look again
                return self._click_ocr(a, match, app, anchor_key, had_anchor)
            snap = self.ctx.last_snapshot
            is_cdp = el.attributes.get("backend") == "cdp"
            if not is_cdp:
                self._require_foreground("click_text", a["delivery_mode"])
            if a["delivery_mode"] == "foreground":
                self._ensure_focus()
            self._note_before()
            res = self.engine.press(el.index, token=el.token, snapshot_id=snap.snapshot_id,
                                    confirmed=a["confirmed"] or bool(FILE_NAME.fullmatch(el.label)),
                                    delivery_mode=a["delivery_mode"])
            if res.ok:
                self.ctx.screen_dirty = True
                self.ctx.had_action = True
                if is_cdp:
                    return f"pressed [{el.index}] {el.label!r} (cdp)"
                return f"pressed [{el.index}] '{el.label}' (structured){self._unanswered(res)}"
            if res.code not in ("stale_element", "highlight_only"):
                self._check(res)
            # stale structured snapshot: fall through to a fresh visual match

        if self._cdp_snapshot_live() and self._maximize_for_not_found():
            # narrow responsive page: the control is likely collapsed. Maximize + fresh DOM (~10 ms) before the
            # slow OCR fallback (or a foreground_required); already-maximized windows make this a no-op.
            return self._click_text(a)
        if a["delivery_mode"] != "foreground" and self._cdp_snapshot_live():
            raise StepError("foreground_required", (
                f"'{match}' is not in the page DOM (CDP). If it is drawn on a canvas/image, retry with "
                "delivery_mode='foreground' to search the screen with OCR; otherwise it is simply not there "
                "(dialog already closed, page changed)."))
        return self._click_ocr(a, match, app, anchor_key, had_anchor)

    def _click_ocr(self, a: dict[str, Any], match: str, app: str, anchor_key: str, had_anchor: bool) -> str:
        self._require_foreground("click_text", a["delivery_mode"])  # OCR clicks move the real pointer

        if (self.ctx.screen_dirty or self.ctx.ocr_partial
                or not (self.ctx.last_ocr_lines or self.ctx.ocr_fresh)):
            self._read_visual(include_image=False)
        hits = self._find_with_fallback(match)
        if not hits:
            if done := self._click_listed(a, match):
                return done
            if had_anchor:
                self._engram_call("invalidate_anchor", app, anchor_key)
                self.ctx.invalidated.append(anchor_key)
            self.ctx.image_needed = True
            ocr_note = "" if self._has_ocr() else " (no local OCR available)"
            snap = self.ctx.last_snapshot
            read_note = ""
            if snap is not None and snap.note and not snap.note.startswith("no controls exposed"):
                read_note = f"; controls: {snap.note}"
            raise StepError("text_not_found", f"'{match}' is not on screen{ocr_note}{read_note}; see screen_text.")
        if len(hits) > 1 and a["nth"] is None and (done := self._click_exact(a, match, hits)):
            return done
        hit = self._choose_ocr(match, hits, a["nth"])
        self._risk_check_hit(hit, a["confirmed"])
        gx, gy = self._to_global("click_text", hit["cx"], hit["cy"], "relative")
        self._ensure_focus()
        popup = self._close_popup(gx, gy)
        self._note_before()
        self._check(self.engine.click_xy(gx, gy, button=a["button"], click_count=a["click_count"],
                                         delivery_mode="foreground", label=hit["text"]))
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        self.ctx.last_click_text = dict(a)
        if a["remember_as"] or had_anchor:
            self._remember(anchor_key, hit)
        return f"clicked '{hit['text']}' at ({hit['cx']:g},{hit['cy']:g}) (ocr){popup}"

    def _click_listed(self, a: dict[str, Any], match: str) -> str | None:
        """OCR misses some texts (a pale placeholder): ask the controls, once, before saying it is not there.
        None when no control with a place in the window is named so."""
        seen = self.ctx.screen_text
        if not (self.ctx.snapshot_fresh and self.ctx.last_snapshot is not None):
            try:
                self._read_structured(200)
            except Exception:  # the OCR answer stands
                return None
        el = self._structured_target(match, a["nth"])
        point = self._pointer_point(el) if el else None
        done = self._activate(a, el, point) if point is not None else None
        if done is None:
            self.ctx.screen_text = seen
        return done

    def _click_exact(self, a: dict[str, Any], match: str, hits: list[dict[str, Any]]) -> str | None:
        """Several OCR hits: the one control labelled exactly ``match`` wins when it sits on one of them and every
        other hit is shown to be part of a longer label ('Guardar como' of 'Guardar como plantilla...').
        None, with nothing clicked, otherwise."""
        seen = self.ctx.screen_text
        if not (self.ctx.snapshot_fresh and self.ctx.last_snapshot is not None):
            read = (self.ctx.last_ocr_lines, self.ctx.last_ocr_raw, self.ctx.ocr_from_poor_read)
            try:
                self._read_structured(200)
            except Exception:  # the OCR answer stands
                return None
            # the read may drop the OCR lines, and the hit is still judged by what they say around it
            self.ctx.last_ocr_lines, self.ctx.last_ocr_raw, self.ctx.ocr_from_poor_read = read
        elements = self.ctx.last_snapshot.elements
        ranks = [textmatch.rank_label(e.label, match) for e in elements]
        exact: list[Element] = []
        for e, rank in zip(elements, ranks):
            if rank == textmatch.EXACT and not any(_same_control(e, other) for other in exact):
                exact.append(e)
        point = self._pointer_point(exact[0]) if len(exact) == 1 else None
        on = []  # the hits the exact control sits on
        for hit in hits if point is not None else ():
            gx, gy = self._to_global("click_text", hit["cx"], hit["cy"], "relative")
            here = [(e, rank) for e, rank in zip(elements, ranks) if e.rect and (g := e.rect.global_rect)
                    and g[0] <= gx < g[0] + g[2] and g[1] <= gy < g[1] + g[3]]
            if any(e is exact[0] for e, _ in here):
                on.append(hit)
            elif not any(rank not in (None, textmatch.EXACT) for _, rank in here):
                point = None  # unexplained: it may be the one meant
        done = None
        if point is not None and len(on) == 1:
            self._risk_check_hit(on[0], a["confirmed"])
            done = self._activate(a, exact[0], point)
        if done is None:
            self.ctx.screen_text = seen
        return done

    def _activate(self, a: dict[str, Any], el: Element, point: tuple[float, float]) -> str | None:
        """Act on a control just read, after the risk check; None when it changed meanwhile."""
        editable, pointer = _is_editable_target(el), el.attributes.get("pointer_only")
        if not editable and (pointer or len(el.label.split()) <= BUTTON_LABEL_WORDS):
            self._risk_check(el.label, a["confirmed"], found=True, attributes=el.attributes)
        # A field is clicked where it is: its AT-SPI action is Enter. So are cells and right / double clicks.
        if editable or pointer or el.role in POINTER_ROLES or (a["button"], a["click_count"]) != ("left", 1):
            return self._click_element(el, point, a)
        self._ensure_focus()
        self._note_before()
        res = self.engine.press(el.index, token=el.token, snapshot_id=self.ctx.last_snapshot.snapshot_id,
                                confirmed=a["confirmed"], delivery_mode=a["delivery_mode"])
        if res.code in ("stale_element", "highlight_only"):  # OCR looks, and clicks with the pointer
            return None
        self._check(res)
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        return f"pressed [{el.index}] '{el.label}' (structured){self._unanswered(res)}"

    @staticmethod
    def _unanswered(res: ActionResult) -> str:
        """The press got no reply (see ``press_atspi``): the step's message must say not to repeat it."""
        return "; no reply yet: do not press it again, read the screen" if res.data.get("no_reply") else ""

    def _op_click_xy(self, a: dict[str, Any]) -> str:
        self._require_foreground("click_xy", a["delivery_mode"])
        self.ctx.last_click_text = None
        self._settle_dialogs()
        self._use_window(a["window"])
        self._require_unblocked(self.ctx.window_id)
        gx, gy = self._to_global("click_xy", float(a["x"]), float(a["y"]), a["coord_space"])
        self._ensure_focus()
        self._note_before()
        self._check(self.engine.click_xy(gx, gy, button=a["button"], click_count=a["click_count"],
                                         delivery_mode=a["delivery_mode"]))
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        return f"clicked ({a['x']:g},{a['y']:g}) {a['coord_space']}"

    def _op_press(self, a: dict[str, Any]) -> str:
        self.ctx.last_click_text = None
        self._require_element_unblocked(a)
        self._note_before()
        res = self._check(self.engine.press(a["index"], token=a["token"], snapshot_id=a["snapshot_id"],
                                            confirmed=a["confirmed"], delivery_mode=a["delivery_mode"]))
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        return res.message or f"pressed [{a['index']}]"

    def _op_fill(self, a: dict[str, Any]) -> str:
        self.ctx.last_click_text = None
        self._require_element_unblocked(a)
        self._note_before()
        res = self._check(self.engine.fill(a["index"], a["text"], token=a["token"], snapshot_id=a["snapshot_id"],
                                           submit=a["submit"], confirmed=a["confirmed"],
                                           delivery_mode=a["delivery_mode"]))
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        return res.message or f"filled [{a['index']}] ({len(a['text'])} chars)"

    def _op_type(self, a: dict[str, Any]) -> str:
        self._require_foreground("type", a["delivery_mode"])
        self.ctx.last_click_text = None
        self._settle_dialogs()
        self._use_window(a["window"])
        self._require_unblocked(self.ctx.window_id)
        self._ensure_focus()
        self._note_before()
        win = self.ctx.window
        if a["clear"]:
            if not a["confirmed"]:  # refused before anything is erased
                if refused := self.engine.typing_gate(a["text"], win, "foreground", submit=a["submit"]):
                    self._check(refused)
            self._select_all()
            self._check(self.engine.keys("BackSpace", delivery_mode="foreground"))
            self._sleep(0.03)
        warning = self.engine.typing_warning(self.ctx.window)  # asked before Return can move the focus
        self._check(self.engine.type_text(a["text"], delivery_mode="foreground", submit=a["submit"],
                                          confirmed=a["confirmed"], window=win))
        if a["submit"]:
            res = self.engine.keys("Return", delivery_mode="foreground", confirmed=a["confirmed"], window=win)
            if res.code == "confirmation_required":
                res.message = f"The text was typed. {res.message}"
            self._check(res)
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        return (f"typed {len(a['text'])} chars" + (" (cleared first)" if a["clear"] else "")
                + (" + Return" if a["submit"] else "") + warning)

    def _op_keys(self, a: dict[str, Any]) -> str:
        self._require_foreground("keys", a["delivery_mode"])
        self.ctx.last_click_text = None
        self._settle_dialogs()
        self._use_window(a["window"])
        self._require_unblocked(self.ctx.window_id)
        self._ensure_focus()
        self._note_before()
        self._note_unread()
        self._check(self.engine.keys(a["combo"], delivery_mode="foreground", confirmed=a["confirmed"],
                                     window=self.ctx.window))
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        return f"keys {a['combo']}"

    def _op_scroll(self, a: dict[str, Any]) -> str:
        self._require_foreground("scroll", a["delivery_mode"])
        self.ctx.last_click_text = None
        self._settle_dialogs()
        self._use_window(a["window"])
        self._require_unblocked(self.ctx.window_id)
        x, y = a["x"], a["y"]
        if x is not None:
            x, y = self._to_global("scroll", float(x), float(y), a["coord_space"])
        self._ensure_focus()
        self._note_before()
        self._check(self.engine.scroll(a["direction"], a["amount"], x=x, y=y, delivery_mode="foreground"))
        self.ctx.screen_dirty = True
        self.ctx.had_action = True
        return f"scrolled {a['direction']} x{a['amount']}"

    def _wait_ready(self, timeout_s: float, stable_ms: int, *, query: str | None = None) -> bool:
        fn = _hook(self.perception, "wait_visual_ready")

        def grab() -> bytes | None:
            self._rebind_if_replaced(query=query)
            return self._capture_or_none()

        ok, png, _ = _wait_outcome(fn(grab, timeout_s=timeout_s, stable_ms=stable_ms), "ready")
        self._rebind_if_replaced(query=query)
        if png:
            self.ctx.last_png_bytes = png
        self.ctx.screen_dirty = True
        return ok

    def _op_wait_ready(self, a: dict[str, Any]) -> str:
        self._use_window(a["window"])
        if _hook(self.perception, "wait_visual_ready") is None:
            self._sleep(a["stable_ms"] / 1000.0)
            self.ctx.screen_dirty = True
            return f"no visual perception; waited {a['stable_ms']} ms"
        if not self._wait_ready(float(a["timeout_s"]), a["stable_ms"]):
            raise StepError("not_ready", f"Window did not become visually ready within {a['timeout_s']:g}s.")
        return "visually ready"

    def _op_wait_settled(self, a: dict[str, Any]) -> str:
        before = self.ctx.window
        if self._is_dialog(before):
            self._settle_dialogs()  # it may be closing: see that before taking it as the window to watch
        self._use_window(a["window"])
        if self.ctx.settled_after:  # launch/wait_text already waited and nothing mutated since
            return f"screen already settled after {self.ctx.settled_after}"
        dialog_closed = self._is_dialog(before) and self.ctx.window_id == before.transient_for
        if (tid := self._cdp_settle_target()) is not None:
            res = self.engine.cdp.wait_dom_settled(target_id=tid, stable_ms=min(int(a["stable_ms"]), 350),
                                                   timeout_s=float(a["timeout_s"]))
            if res.get("settled"):
                self.ctx.screen_dirty = True
                return "cdp dom settled"
        fn = _hook(self.perception, "wait_visual_settled")
        if fn is None:
            self._sleep(a["stable_ms"] / 1000.0)
            self.ctx.screen_dirty = True
            return f"no visual perception; waited {a['stable_ms']} ms"
        req_change = a["require_change"]
        if req_change is None:
            req_change = bool(self.ctx.had_action) and not dialog_closed  # closing was the change
        ref = self.ctx.before_png if self.ctx.before_window == self.ctx.window_id else None
        baseline = self.ctx.last_png_bytes or ref or self._capture()
        kw = {"before_png": ref} if ref is not None and ref != baseline else {}
        if self._can_speculate(fn):
            kw["on_stable"] = self._speculate_ocr
        if self.ctx.last_input_op == "type" and self._supports_param(fn, "small_change_limit_s"):
            kw["small_change_limit_s"] = TYPED_SMALL_SETTLE_S
        self.ctx.fresh_png = None  # a real settle wait replaces any older frame
        ok, png, info = _wait_outcome(fn(self._capture_or_none, baseline_png=baseline, require_change=req_change,
                                         stable_ms=a["stable_ms"], timeout_s=float(a["timeout_s"]), **kw), "settled")
        self.ctx.screen_dirty = True
        if png:
            self.ctx.last_png_bytes = png
            self.ctx.before_png, self.ctx.before_window = png, self.ctx.window_id  # a 2nd wait wants a new change
            if ok:
                self._mark_fresh(png)
        if not ok:
            if info.get("lost_window"):
                raise StepError("window_not_visible",
                                "Target window disappeared, was occluded, or moved off the active workspace while waiting.")
            if info.get("no_change"):
                if ref is None and a["require_change"] is None:
                    return ("screen stable; there is no capture from before the action, so a change "
                            "cannot be confirmed")
                if self._can_try_maximize_recovery() and (
                        msg := self._try_maximize_click_recovery(a, fn, req_change)):
                    return msg
                raise StepError("no_change_detected",
                                f"No visual change started within {info.get('elapsed_s', '?')}s after the previous "
                                "action (the click/key may not have taken effect, or the action already finished).")
            raise StepError("not_settled", f"Screen did not settle{' after a change' if req_change else ''} "
                                           f"within {a['timeout_s']:g}s.")
        if box := info.get("small_change"):
            return (f"screen settled; only a small change at {box[0]},{box[1]} {box[2]}x{box[3]} "
                    "(a hover highlight counts too: read the screen if the effect matters)")
        return "screen settled"

    def _can_try_maximize_recovery(self) -> bool:
        ctx = self.ctx
        return (ctx.last_click_text is not None and ctx.auto_maximized_window_id is None
                and ctx.window_id is not None and ctx.size is not None
                and ctx.size[0] < NARROW_WINDOW_MAX_WIDTH and self.engine.blocking_modal(ctx.window_id) is None
                and callable(getattr(self.engine, "toggle_maximize", None)))

    def _try_maximize_click_recovery(self, a: dict[str, Any], fn: Callable[..., Any],
                                     req_change: bool) -> str | None:
        """Narrow tiled window whose click had no visible effect: maximize, redo the click, settle.

        The window stays maximized on return (``run`` restores it in ``finally``); only a maximize that
        did not grow the window is undone right here.
        """
        wid, old_w, saved_click = self.ctx.window_id, self.ctx.size[0], self.ctx.last_click_text
        if not self.engine.toggle_maximize(wid).ok:
            return None
        self._sleep(MAXIMIZE_SETTLE_S)
        win = self.engine.resolve_window(wid)
        new_w = int(win.rect.w) if (win and win.rect) else 0
        if new_w <= old_w + 50:
            self.engine.toggle_maximize(wid)
            return None
        self.ctx.auto_maximized_window_id = wid
        self.ctx.window = win
        self.ctx.origin = self.ctx.size = None
        self.ctx.screen_dirty = True
        self.ctx.settled_after = None
        # Wait for compositor resize animation + app repaint to settle before running OCR.
        _wait_outcome(fn(self._capture_or_none, baseline_png=None, require_change=False,
                         stable_ms=350, timeout_s=2.5), "settled")
        self._read_visual(include_image=False)  # fresh OCR coords + maximized pre-click baseline
        try:
            hit = self._choose_ocr(saved_click["match"], self._find_with_fallback(saved_click["match"]),
                                   saved_click["nth"])
        except StepError:  # gone or ambiguous on the wider layout: keep the original failure
            return None
        self._risk_check_hit(hit, saved_click["confirmed"])
        gx, gy = self._to_global("click_text", hit["cx"], hit["cy"], "relative")
        self._ensure_focus()
        self._check(self.engine.click_xy(gx, gy, button=saved_click["button"],
                                         click_count=saved_click["click_count"], delivery_mode="foreground"))
        ok, png, _ = _wait_outcome(fn(self._capture_or_none, baseline_png=self.ctx.last_png_bytes,
                                      require_change=req_change, stable_ms=a["stable_ms"],
                                      timeout_s=float(a["timeout_s"])), "settled")
        if not ok:
            return None
        if png:
            self.ctx.last_png_bytes = png
        self.ctx.screen_dirty = True
        self.ctx.last_click_text = None
        return "screen settled (recovered via temporary maximize)"

    def _maybe_proactive_maximize(self) -> None:
        """``maximize_temporarily``: maximize a narrow tiled window once; ``run`` restores it in ``finally``."""
        ctx = self.ctx
        wid = ctx.window_id
        if (not ctx.maximize_temporarily or ctx.auto_maximized_window_id is not None or wid is None
                or not callable(getattr(self.engine, "toggle_maximize", None))):
            return
        win = ctx.window or self.engine.resolve_window(wid)
        old_w = int(win.rect.w) if (win and win.rect) else 0
        if not old_w or old_w >= NARROW_WINDOW_MAX_WIDTH:
            return
        if not self.engine.toggle_maximize(wid).ok:
            return
        self._sleep(MAXIMIZE_SETTLE_S)
        win = self.engine.resolve_window(wid)
        new_w = int(win.rect.w) if (win and win.rect) else 0
        if new_w <= old_w + 50:
            self.engine.toggle_maximize(wid)
            return
        ctx.auto_maximized_window_id = wid
        ctx.window = win
        ctx.origin = ctx.size = None
        ctx.screen_dirty = True
        ctx.settled_after = None
        if fn := _hook(self.perception, "wait_visual_settled"):
            _wait_outcome(fn(self._capture_or_none, baseline_png=None, require_change=False,
                             stable_ms=350, timeout_s=2.5), "settled")

    def _restore_maximized(self) -> None:
        """Best-effort: put an auto-maximized window back to its tiled size."""
        wid, self.ctx.auto_maximized_window_id = self.ctx.auto_maximized_window_id, None
        if wid is None:
            return
        try:
            self.engine.toggle_maximize(wid)
            self._sleep(MAXIMIZE_SETTLE_S)
        except Exception:
            pass

    def _op_assert_text(self, a: dict[str, Any]) -> str:
        self._settle_dialogs()
        if a["refresh"] or (not self.ctx.last_ocr_lines and self.ctx.last_snapshot is None):
            self._use_window(None)
            self._catch_up()
            # "structured" never drops to OCR by itself: the page text is asked first, OCR below if it lacks it
            self._read("auto" if self._cdp_page_texts() is None else "structured")
        wanted = normalize_text(a["contains"])
        if wanted and (self._says(wanted) or (self._read_ocr_too() and self._on_screen(wanted))):
            return f"found '{a['contains']}'"
        self.ctx.image_needed = True
        raise StepError("assertion_failed", f"'{a['contains']}' is not on screen; see screen_text.")

    def _op_wait_text(self, a: dict[str, Any]) -> str:
        self._settle_dialogs()
        self._use_window(a["window"])
        want = normalize_text(a["contains"] or "")
        gone = normalize_text(a["until_gone"] or "")
        deadline = self._clock() + float(a["timeout_s"])
        pause = max(0.05, a["poll_ms"] / 1000.0)
        mode = "auto" if a["mode"] == "text" else a["mode"]
        last_ocr, seen = self._clock(), None
        while True:
            dom = mode == "auto" and self._cdp_page_texts() is not None
            every = WAIT_OCR_EVERY_CDP_S if dom else WAIT_OCR_EVERY_S
            self._read("structured" if dom else mode)
            found = not want or self._says(want)
            absent = gone and not self._says(gone)
            unsure = ""
            # The controls do not show all there is: a text is missing, or gone, only if OCR agrees. A miss is
            # checked a while into the wait (in "structured" mode only before failing) and again only when
            # the window looks different; "gone" is always checked before it is said.
            due = self._clock() >= deadline or (mode != "structured" and self._clock() >= last_ocr + every)
            if not self.ctx.ocr_fresh and self._has_ocr() and ((found and absent) or (not found and due)):
                now = (found and absent) or self._clock() >= deadline
                shot = None if now else self._capture_or_none()
                if now or shot != seen:
                    last_ocr = self._clock()
                    if self._read_ocr_too(shot):
                        seen = self.ctx.last_png_bytes
                        found = not want or self._says(want)
                        absent = gone and not self._says(gone)
                    elif absent:
                        unsure = " (controls only: the window could not be read by OCR)"
            if found and (not gone or absent):
                done = " and ".join(p for p in (f"found '{a['contains']}'" if want else "",
                                                f"'{a['until_gone']}' gone{unsure}" if gone else "") if p)
                if self.ctx.ocr_fresh:
                    # OCR'd just now on this exact frame: an immediate read reuses both frame and OCR
                    self.ctx.screen_dirty = False
                    self.ctx.ocr_fresh = True
                    self._mark_fresh(self.ctx.last_png_bytes)
                    self.ctx.settled_after = "wait_text"
                return done + self._ocr_summary(want)
            if self._clock() >= deadline:
                break
            self._sleep(pause)
        self.ctx.image_needed = True
        pending = " and ".join(p for p in (f"'{a['contains']}' to appear" if want else "",
                                           f"'{a['until_gone']}' to disappear" if gone else "") if p)
        raise StepError("wait_text_timeout", f"Timed out after {a['timeout_s']:g}s waiting for {pending}; "
                                             "see screen_text.")

    def _ocr_summary(self, want: str) -> str:
        """The OCR text that settled a wait (same style as read_screen), so no second read is needed."""
        lines = self.ctx.last_ocr_lines
        if not (self.ctx.ocr_fresh and lines) or (want and not any(want in normalize_text(ln["text"]) for ln in lines)):
            return ""
        shown = lines[:OCR_SUMMARY_LINES]
        body = [format_ocr_line(ln) for ln in shown]
        more = [f"... {len(lines) - len(shown)} more (read_screen)"] if len(lines) > len(shown) else []
        return "\nocr_lines (%d):\n%s" % (len(lines), "\n".join(body + more))

    def _op_wait_window(self, a: dict[str, Any]) -> str:
        app, title = (a["app"] or "").strip(), (a["title"] or "").strip()
        app_key = normalize_app_key(app)

        def matches(w: Window) -> bool:
            if app and not (app_key in normalize_app_key(w.app) or app.casefold() in w.app.casefold()):
                return False
            return not title or title.casefold() in w.title.casefold()

        deadline = self._clock() + float(a["timeout_s"])
        gated, only_bound = self.engine.reports_modal, False
        # a driver that can tell no window is coming has the answer now: the bound one
        strict = gated and self._windows_settled() is None
        if gated and not strict:
            self._settle_dialogs()
        while True:
            found = [w for w in self.engine.list_windows() if matches(w)]
            pinned = self.ctx.window_id
            # input just went to the pinned window: it alone is not the answer, the dialog may still be coming
            only_bound = (strict and not title and self.ctx.input_since_bind and bool(found)
                          and all(w.id == pinned for w in found))
            if found and not only_bound:
                if gated:  # its dialog, then any dialog, another window, the focused, a visible one
                    win = min(found, key=lambda w: (pinned is None or w.transient_for != pinned,
                                                    not self._is_dialog(w), w.id == pinned,
                                                    not w.focused, not w.on_screen))
                else:
                    win = next((w for w in found if w.id != pinned), found[0])
                self._bind(win)
                front = self._focus_window(win) if a["focus"] and not win.focused else ""
                self._maybe_proactive_maximize()
                return f"window {win.id} app={win.app} title={win.title!r}{front}"
            if self._clock() >= deadline:
                if only_bound:
                    raise StepError("window_timeout", (
                        f"Only the already bound window {pinned} matches {app!r}: no dialog or new window "
                        f"appeared within {a['timeout_s']:g}s after the last input."))
                raise StepError("window_timeout", f"No window matching {app or title!r} appeared "
                                                  f"within {a['timeout_s']:g}s.")
            self._sleep(0.15)
