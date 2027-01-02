"""``kessel serve-mcp``: one :class:`KesselEngine` per MCP session, JSON-RPC 2.0 NDJSON on stdin/stdout.

Stdlib + ``kessel.core`` only (no ``mcp``/``pydantic``/``gi`` in the harness' interpreter). Tools are
``kessel_*``; an action the engine refuses (``stale_element``, ``confirmation_required``,
``foreground_required``...) is a normal ``tools/call`` result with ``isError: true``, while bad
arguments are JSON-RPC ``-32602``. Element bounds, PNG pixels and ``kessel_click_xy``/``kessel_scroll``
coordinates share one space: logical pixels relative to the last capture (global = origin + pixel).
The process exits when stdin closes or after ``--idle-timeout`` idle seconds, so an idle harness
holds 0 MB.
"""

from __future__ import annotations

import base64
import importlib
import json
import os
import re
import socket
import stat
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, MutableMapping, TextIO

from kessel import __version__
from kessel.adapters.mcp.annotate import ANNOTATE_TOOL_DEF, is_annotate_available, send_annotate
from kessel.adapters.mcp import launch as launch_mod
from kessel.adapters.mcp.launch import (APP_ENV_PREFIX, find_secret_prompt, is_secret_prompt, normalize_app_key,
                                        opened_since, prompt_note, prompt_only_message, resolve_launch_command,
                                        spawn_detached, windows_alias_match)
from kessel.adapters.mcp.compact import format_element, format_legend
from kessel.adapters.mcp.runner import MtpRunner, OPS as MTP_OPS, RETURN_IMAGE_MODES
from kessel.cli.stdio_server import _lines, configure_utf8_stdio, load_driver
from kessel.core.cdp import ENV_PINNED
from kessel.core.engram import EngramStore
from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard, confirmation_token
from kessel.core.types import ActionResult, Element, Snapshot, Window

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
INSTRUCTIONS = (
    "Structured-first desktop automation via native accessibility (AT-SPI2) with local OCR, visual "
    "settle sensors, Engram UI memory, and MTP speculative batch execution. For any multi-step or "
    "opaque-app task, prefer kessel_run(steps=[...]) to execute launch(wait_ready) + read_screen(ocr) "
    "+ click_text + type(submit) + wait_settled + read_screen in 1-2 turns with zero PNG overhead. "
    "Use kessel_launch to open/reuse apps (never search .desktop files or run shell launchers) or "
    "kessel_windows/kessel_inspect for open windows. Prefer kessel_press/kessel_fill in background mode "
    "when controls exist. On opaque apps (0 controls), use delivery_mode='foreground' with "
    "capture-relative logical pixels (0..W, 0..H) — never add window offsets."
)
HYBRID_NOTE = "hybrid_ui: most AT-SPI controls lack labels; visual screenshot attached"
EDITABLE_ROLES = ("entry", "text", "password text")
DEFAULT_CAPTURE_WAIT_MS = 250
CLICK_TO_TYPE_SETTLE_S = 0.08
HINTS = {
    "confirmation_required": "Ask the user for confirmation and retry with confirmed=true.",
    "foreground_required": ("Retry with delivery_mode='foreground' to allow real keyboard/pointer input "
                            "or focus changes."),
    "stale_element": "Call kessel_inspect again to obtain fresh element indices and tokens.",
    "out_of_bounds": "Use image-relative logical pixels inside (0..W, 0..H); Kessel adds the window offset.",
}

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = (
    -32700, -32600, -32601, -32602, -32603)

# -- tool catalogue -----------------------------------------------------------

_WINDOW = {"type": "string",
           "description": "Window id, PID (as string), app name or title substring (default: the focused window)."}
_DELIVERY = {"type": "string", "enum": ["background", "foreground"], "default": "background",
             "description": ("background never steals focus or moves the pointer; foreground allows "
                             "real keystrokes, pointer moves and focus changes.")}
_COORD_SPACE = {"type": "string", "enum": ["relative", "global"], "default": "relative",
                "description": ("relative: logical pixels of the last kessel_inspect/kessel_capture image "
                                "(0..W, 0..H — Kessel adds window offset automatically); "
                                "global: desktop logical pixels.")}
_CAPTURE_AFTER = {"type": "boolean", "default": False,
                  "description": "Attach a fresh window screenshot after the action succeeds (saves a round-trip)."}
_WAIT_MS = {"type": "integer", "minimum": 0, "maximum": 10000, "default": DEFAULT_CAPTURE_WAIT_MS,
            "description": "Milliseconds to wait before taking the capture_after screenshot (default 250)."}
_INDEX = {"type": "integer", "minimum": 0, "description": "Element index from kessel_inspect."}
_TOKEN = {"type": "string", "description": "Element token from kessel_inspect (rejects stale indices)."}
_SNAPSHOT_ID = {"type": "string", "description": "snapshot_id from kessel_inspect (default: the latest)."}
_CONFIRMED = {"type": "boolean", "default": False,
              "description": "The user explicitly confirmed a risky action (post, send, delete, buy...)."}
_CONFIRMATION_TOKEN = {"type": "string",
                       "description": ("confirmation_token from the confirmation_required block; with confirmed=true "
                                       "it aborts with target_changed if the window/target changed meanwhile.")}


def _tool(name: str, description: str, properties: dict[str, Any] | None = None,
          required: tuple[str, ...] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object",
                              "properties": properties or {}, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return {"name": name, "description": description, "inputSchema": schema}


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    _tool("kessel_doctor",
          ("Diagnostics only: desktop environment, active driver and risk mode. Call it ONLY after a Kessel "
           "tool failed; never as a first step (start with kessel_run).")),
    _tool("kessel_windows",
          ("List every open desktop window on all workspaces (focused first): id, app, title. Use it to find a "
           "window id for kessel_run's window argument; not needed before the first kessel_run.")),
    _tool("kessel_run",
          ("USE THIS FIRST for ANY visible desktop / GUI / real-browser request: open, use or close apps "
           "(calculator, editor, notes, file manager, slicers, Electron/Qt/GTK apps), click, type, fill forms, "
           "read what is on screen, or browse real web pages in the user's visible browser. Do NOT fall back "
           "to bash (pkill, xdotool, scripts) or headless browsers for these. "
           "Runs 1..20 flat steps ({'op':..., args at top level}) locally with OCR, settle waits, UI memory "
           "and RiskGuard, stopping at the first failure. Start on turn 1 with launch (apps, optional args) "
           "or open_url (web); no kessel_windows/kessel_doctor first. Maximize a tiled/narrow window with "
           "{'op':'maximize'} (or window=<id/app>; restore=true to un-maximize) instead of hyprctl. "
           "Close what you opened with "
           "{'op':'close'} (closes the pinned window, or window=<id/app>; a Save/Discard prompt is returned "
           "for you to answer); never pkill. "
           "PNGs are attached automatically ONLY when a step fails (0 image tokens on success); read_screen "
           "already returns structured controls + local OCR text with coordinates. To inspect non-text visuals "
           "(colors, layout, 3D preview) add {'op': 'read_screen', 'include_image': true}."),
          {"steps": {"type": "array",
                     "description": ("Ordered list of flat step objects. Examples: "
                                     "{'op':'launch','app':'orca-slicer','args':['/path/a.stl'],'wait_ready':true}, "
                                     "{'op':'open_url','url':'https://example.com'}, "
                                     "{'op':'focus','window':'orca-slicer'}, "
                                     "{'op':'maximize','window':'orca-slicer'}, "
                                     "{'op':'click_text','match':'Slice plate'}, "
                                     "{'op':'click_xy','x':548,'y':53}, "
                                     "{'op':'type','text':'hola','submit':true}, "
                                     "{'op':'keys','combo':'ctrl+r'}, "
                                     "{'op':'wait_settled'}, "
                                     "{'op':'type','text':'new','clear':true}, "
                                     "{'op':'wait_text','contains':'Done','timeout_s':30}, "
                                     "{'op':'wait_window','title':'Save As'}, "
                                     "{'op':'close'}, "
                                     "{'op':'read_screen'} (structured controls + local OCR text with coords, 0 PNG tokens)."),
                     "items": {"type": "object",
                               "properties": {
                                   "op": {"type": "string", "enum": sorted(MTP_OPS)},
                                   "app": {"type": "string", "description": "For launch: app name/.desktop/binary."},
                                   "args": {"type": "array", "items": {"type": "string"},
                                            "description": "For launch: CLI args/file paths to open."},
                                   "url": {"type": "string", "description": "For open_url: http(s) URL to open."},
                                   "cdp": {"type": "boolean", "description": "For open_url: use CDP when enabled (default true)."},
                                   "window": {"type": "string", "description": "Window id, app class, or title."},
                                   "restore": {"type": "boolean", "description": "For maximize: restore to tiled instead of maximizing."},
                                   "match": {"type": "string", "description": "For click_text: visible button/label text."},
                                   "nth": {"type": "integer", "minimum": 1,
                                           "description": "For click_text: pick the nth candidate after ambiguous_match."},
                                   "x": {"type": "number", "description": "Capture-relative X pixel."},
                                   "y": {"type": "number", "description": "Capture-relative Y pixel."},
                                   "text": {"type": "string", "description": "For type/fill: text to enter."},
                                   "combo": {"type": "string", "description": "For keys: shortcut like 'ctrl+r'."},
                                   "submit": {"type": "boolean", "description": "For type/fill: press Enter after."},
                                   "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                                   "amount": {"type": "integer"},
                                   "index": {"type": "integer", "description": "For press/fill: AT-SPI2 element index."},
                                   "token": {"type": "string"},
                                   "snapshot_id": {"type": "string"},
                                   "mode": {"type": "string", "enum": ["auto", "structured", "ocr", "vision", "text"],
                                            "description": ("For read_screen: 'text' returns only the on-screen "
                                                            "headings/paragraphs of a web page (to read or copy "
                                                            "article text; no OCR or PNG).")},
                                   "wait_ready": {"type": "boolean"},
                                   "reuse_existing": {"type": "boolean"},
                                   "stable_ms": {"type": "integer"},
                                   "timeout_s": {"type": "number"},
                                   "require_change": {"type": "boolean"},
                                   "contains": {"type": "string", "description": "For assert_text/wait_text."},
                                   "until_gone": {"type": "string", "description": "For wait_text: wait until this text disappears."},
                                   "poll_ms": {"type": "integer", "description": "For wait_text: poll interval in ms."},
                                   "title": {"type": "string", "description": "For wait_window: title substring."},
                                   "clear": {"type": "boolean", "description": "For type: select all + delete first."},
                                   "remember_as": {"type": "string", "description": "For click_text: Engram anchor key."},
                                   "confirmed": {"type": "boolean"},
                                   "confirmation_token": _CONFIRMATION_TOKEN,
                                   "optional": {"type": "boolean",
                                                "description": ("Skip this step (ok, skipped=true) instead of stopping the "
                                                                "batch if it is not found / times out. Never skips a "
                                                                "RiskGuard block. Default false.")},
                                   "fallback": {"type": "object",
                                                "description": ("Single alternative step object (same args, no nested "
                                                                "fallback) to run locally if this step fails "
                                                                "recoverably. Never runs after confirmation_required, "
                                                                "password_prompt_open, target_changed or "
                                                                "app_unresponsive; a RiskGuard block applies to it too. "
                                                                "On success the step is ok with used_fallback=true and "
                                                                "primary_error/fallback_from.")},
                                   "delivery_mode": {"type": "string", "enum": ["background", "foreground"]},
                                   "include_image": {"type": "boolean",
                                                     "description": "Attach a PNG for this read_screen only (default false). Set true ONLY to inspect non-text visuals (colors, layout, 3D preview) that text/OCR cannot show: {'op': 'read_screen', 'include_image': true}."},
                               },
                               "required": ["op"]}},
           "window": _WINDOW,
           "stop_on_error": {"type": "boolean", "default": True,
                             "description": "Stop at the first failed step/assertion (default true)."},
           "maximize_temporarily": {"type": "boolean", "default": False,
                                    "description": "Temporarily maximize narrow tiled windows once for the entire batch and restore automatically on exit."}},
          ("steps",)),
    _tool("kessel_launch",
          ("Open (or reuse) any desktop application by name/.desktop/executable (optionally passing CLI "
           "args/file paths), wait for its window, and immediately inspect/screenshot it in one round-trip."),
          {"app": {"type": "string",
                   "description": "App name, .desktop id or executable (e.g. 't3code', 'brave', 'orca-slicer')."},
           "args": {"type": "array", "items": {"type": "string"},
                    "description": "Optional CLI arguments or file paths to pass (e.g. ['/path/model.stl'])."},
           "reuse_existing": {"type": "boolean",
                              "description": "Reuse an already-open matching window (default true, or false when args are passed)."},
           "focus": {"type": "boolean", "default": True, "description": "Focus the window once ready."},
           "wait_seconds": {"type": "number", "minimum": 0, "maximum": 30, "default": 10.0,
                            "description": "Maximum seconds to wait for a newly launched window to appear."},
           "settle_ms": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 800,
                         "description": "Milliseconds for a new window to finish painting before inspect."},
           "inspect_after": {"type": "boolean", "default": True,
                             "description": "Run kessel_inspect (with visual fallback) in the same call."}},
          ("app",)),
    _tool("kessel_focus", "Focus a window (changes what the user sees).",
          {"window": _WINDOW}, ("window",)),
    _tool("kessel_move", "Move a window to another workspace.",
          {"window": _WINDOW, "workspace": {"type": "string"},
           "follow": {"type": "boolean", "default": False, "description": "Follow the window there."}},
          ("window", "workspace")),
    _tool("kessel_inspect",
          ("List the accessible controls of a window with indices, tokens and capture-relative rects. "
           "Opaque or hybrid apps also get a screenshot."),
          {"window": _WINDOW,
           "seen_only": {"type": "boolean", "default": True, "description": "Only controls on screen."},
           "max_elements": {"type": "integer", "minimum": 1, "default": 200},
           "fallback_visual": {"type": "boolean", "default": True,
                               "description": "Attach a screenshot when controls are missing or unlabeled."},
           "include_image": {"type": "boolean", "default": False, "description": "Always attach a screenshot."}}),
    _tool("kessel_capture", "Screenshot of a window (PNG, capture-relative logical pixels).",
          {"window": _WINDOW,
           "annotate_som": {"type": "boolean", "default": False, "description": "Draw numbered control labels."}}),
    _tool("kessel_press", "Activate a control from kessel_inspect (button, link, checkbox...).",
          {"index": _INDEX, "token": _TOKEN, "snapshot_id": _SNAPSHOT_ID, "confirmed": _CONFIRMED,
           "confirmation_token": _CONFIRMATION_TOKEN, "delivery_mode": _DELIVERY, "capture_after": _CAPTURE_AFTER, "wait_ms": _WAIT_MS},
          ("index",)),
    _tool("kessel_fill", "Write text into a field from kessel_inspect, verified by read-back.",
          {"index": _INDEX, "text": {"type": "string"}, "token": _TOKEN, "snapshot_id": _SNAPSHOT_ID,
           "submit": {"type": "boolean", "default": False, "description": "Press Enter after writing."},
           "confirmed": _CONFIRMED, "confirmation_token": _CONFIRMATION_TOKEN, "delivery_mode": _DELIVERY,
           "capture_after": _CAPTURE_AFTER, "wait_ms": _WAIT_MS},
          ("index", "text")),
    _tool("kessel_keys", "Send a key combo such as 'ctrl+l' (real keystrokes: foreground only).",
          {"combo": {"type": "string"}, "window": _WINDOW, "confirmed": _CONFIRMED,
           "confirmation_token": _CONFIRMATION_TOKEN, "delivery_mode": _DELIVERY,
           "capture_after": _CAPTURE_AFTER, "wait_ms": _WAIT_MS}, ("combo",)),
    _tool("kessel_type", "Type text as real keystrokes into the focused control (foreground only).",
          {"text": {"type": "string"},
           "submit": {"type": "boolean", "default": False, "description": "Press Enter after typing."},
           "window": _WINDOW, "confirmed": _CONFIRMED, "confirmation_token": _CONFIRMATION_TOKEN,
           "delivery_mode": _DELIVERY, "capture_after": _CAPTURE_AFTER, "wait_ms": _WAIT_MS}, ("text",)),
    _tool("kessel_click_xy",
          ("Click at a point (foreground only). Optionally type text, press Enter (submit=true), and/or "
           "return a fresh screenshot (capture_after=true) in one round-trip."),
          {"x": {"type": "number"}, "y": {"type": "number"},
           "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
           "click_count": {"type": "integer", "minimum": 1, "default": 1},
           "text": {"type": "string", "description": "Optional text to type right after clicking."},
           "submit": {"type": "boolean", "default": False, "description": "Press Enter after clicking/typing."},
           "coord_space": _COORD_SPACE, "window": _WINDOW, "confirmed": _CONFIRMED, "delivery_mode": _DELIVERY,
           "capture_after": _CAPTURE_AFTER, "wait_ms": _WAIT_MS},
          ("x", "y")),
    _tool("kessel_scroll", "Mouse-wheel scroll, optionally at a point (foreground only).",
          {"direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
           "amount": {"type": "integer", "minimum": 1, "default": 3},
           "x": {"type": "number"}, "y": {"type": "number"},
           "coord_space": _COORD_SPACE, "window": _WINDOW, "delivery_mode": _DELIVERY,
           "capture_after": _CAPTURE_AFTER, "wait_ms": _WAIT_MS},
          ("direction",)),
    _tool("kessel_media",
          ("Pause, play, toggle, skip or read the status of audio/video playing on the desktop (MPRIS: Spotify, "
           "browsers, mpv, VLC...). Use this instead of playerctl/dbus in bash or opening the player's UI."),
          {"action": {"type": "string", "enum": ["status", "play", "pause", "toggle", "next", "previous"],
                      "default": "status"},
           "player": {"type": "string", "description": "Player name substring."}}),
]
_SCHEMAS = {t["name"]: t["inputSchema"] for t in TOOL_DEFINITIONS}
# Legacy, deliberately unadvertised: callers that still pass kessel_run's return_image keep working (the
# schema shown to models omits it so they never reach for 'always' on routine calls).
_SCHEMAS["kessel_run"] = {**_SCHEMAS["kessel_run"], "properties": {
    **_SCHEMAS["kessel_run"]["properties"],
    "return_image": {"type": "string", "enum": list(RETURN_IMAGE_MODES), "default": "on_failure"}}}
# Optional tool: validated whenever called, but advertised only while the pizarra socket exists.
_SCHEMAS["kessel_annotate"] = ANNOTATE_TOOL_DEF["inputSchema"]


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _type_ok(value: Any, types: str | list[str]) -> bool:
    for name in [types] if isinstance(types, str) else types:
        if name == "string" and isinstance(value, str):
            return True
        if name == "boolean" and isinstance(value, bool):
            return True
        if name == "array" and isinstance(value, list):
            return True
        if isinstance(value, bool):  # bool is an int subclass: never a number
            continue
        if name == "integer" and (isinstance(value, int) or isinstance(value, float) and value.is_integer()):
            return True
        if name == "number" and isinstance(value, (int, float)):
            return True
    return False


def _validate(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Arguments checked against the tool's inputSchema, with defaults filled in; -32602 otherwise."""
    schema = _SCHEMAS[tool]
    props = schema["properties"]
    args = {k: v for k, v in arguments.items() if v is not None}  # null == omitted
    if unknown := sorted(set(args) - set(props)):
        raise RpcError(INVALID_PARAMS, f"{tool}: unknown argument(s) {unknown}.")
    if missing := [k for k in schema.get("required", ()) if k not in args]:
        raise RpcError(INVALID_PARAMS, f"{tool}: missing required argument(s) {missing}.")
    for key, spec in props.items():
        if key not in args:
            if "default" in spec:
                args[key] = spec["default"]
            continue
        value = args[key]
        expected = ["string", "integer"] if key == "window" else spec["type"]
        if not _type_ok(value, expected):
            raise RpcError(INVALID_PARAMS, f"{tool}: {key} must be {expected}, not {value!r}.")
        if spec["type"] == "array" and isinstance(spec.get("items"), dict) and spec["items"].get("type") == "string":
            if not all(isinstance(x, str) for x in value):
                raise RpcError(INVALID_PARAMS, f"{tool}: {key} elements must be strings.")
        if spec["type"] == "integer" and isinstance(value, float):
            args[key] = value = int(value)
        if "enum" in spec and value not in spec["enum"]:
            raise RpcError(INVALID_PARAMS, f"{tool}: {key} must be one of {spec['enum']}, not {value!r}.")
        if "minimum" in spec and value < spec["minimum"]:
            raise RpcError(INVALID_PARAMS, f"{tool}: {key} must be >= {spec['minimum']}.")
        if "maximum" in spec and value > spec["maximum"]:
            raise RpcError(INVALID_PARAMS, f"{tool}: {key} must be <= {spec['maximum']}.")
    return args


# -- output helpers -------------------------------------------------------------


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _content(blocks: list[dict[str, Any]], is_error: bool) -> dict[str, Any]:
    return {"content": blocks, "isError": is_error}


def _action(res: ActionResult) -> dict[str, Any]:
    body: dict[str, Any] = {"ok": res.ok, "action": res.action, "message": res.message}
    for key in ("code", "verified", "effect", "delivery_mode", "path", "readback", "data"):
        value = getattr(res, key)
        if value is not None and value != {}:
            body[key] = value
    if not res.ok and res.code in HINTS:
        body["hint"] = HINTS[res.code]
    return _content([_text(_compact(body))], not res.ok)


def _refuse(action: str, code: str, message: str, delivery_mode: str = "background") -> dict[str, Any]:
    return _action(ActionResult(False, action, message=message, code=code, delivery_mode=delivery_mode))


def needs_visual_supplement(elements: list[Element], width: int = 0, height: int = 0) -> bool:
    """Hybrid apps: <25 % of the AT-SPI controls labeled (OrcaSlicer), or a big window exposing a
    handful of controls (PrusaSlicer: its 3D canvas and icons are invisible to AT-SPI).
    Menu-bar headers do not count: they say nothing about the window below them."""
    elements = [e for e in elements if e.role not in ("menu", "label")]
    if not elements:
        return True
    labeled = sum(1 for e in elements if (e.label or "").strip())
    return labeled / len(elements) < 0.25 or (len(elements) <= 8 and width * height >= 400_000)


def _snap_size(snap: Snapshot) -> tuple[int, int]:
    rect = snap.window.rect if snap.window else None
    return int(snap.width or (rect.w if rect else 0)), int(snap.height or (rect.h if rect else 0))


def _capture_origin(snap: Snapshot) -> tuple[float, float] | None:
    """Global top-left of the snapshot's PNG: ``origin=X,Y`` in the note, else the window rect."""
    for part in (snap.note or "").split(";"):
        if (part := part.strip()).startswith("origin="):
            try:
                ox, oy = part[len("origin="):].split(",")
                return float(ox), float(oy)
            except ValueError:
                pass
        elif "origin=" in part:
            if m := re.search(r"\borigin=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)", part):
                return float(m.group(1)), float(m.group(2))
    g = snap.window.rect.global_rect if snap.window and snap.window.rect else None
    return (float(g[0]), float(g[1])) if g else None


def _sanitize_capture_note(note: str) -> str:
    """Hide internal ``origin=X,Y`` / ``global = origin + pixel`` markers from LLM-facing text."""
    if not note:
        return ""
    parts: list[str] = []
    for raw in note.split(";"):
        seg = re.sub(r"\s*\borigin=-?\d+(?:\.\d+)?,-?\d+(?:\.\d+)?\b", "", raw).strip()
        if not seg or seg.lower().startswith("global = origin"):
            continue
        parts.append(seg)
    return "; ".join(parts)


def _occluded_code(snap: Snapshot) -> str:
    return "window_occluded" if "window_occluded" in (snap.note or "") else "capture_failed"


def _window_score(win: Window) -> tuple[int, int, float]:
    has_title = 1 if (win.title or "").strip() else 0
    on_screen = 1 if win.on_screen else 0
    area = (win.rect.w * win.rect.h) if win.rect else 0.0
    return (has_title, on_screen, area)


def _match_app_window(windows: list[Window], query: str, *, allow_title_substring: bool = False) -> Window | None:
    """Match a window by its app class/id first; never confuse a chat/editor window whose title mentions the prompt."""
    q_low = (query or "").strip().casefold()
    q_norm = normalize_app_key(query)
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
            preds = [
                lambda w: w.app.casefold() == q_low,
                lambda w: normalize_app_key(w.app) == q_norm,
                lambda w: q_norm in normalize_app_key(w.app),
                lambda w: normalize_app_key(w.title) == q_norm,
            ]
            if allow_title_substring:
                preds.append(lambda w: q_norm in normalize_app_key(w.title))
        for pred in preds:
            matches = [w for w in windows if pred(w)]
            if matches:
                return next((w for w in matches if w.on_screen), matches[0])
        return None
    preds = [
        lambda w: w.app.casefold() == q_low,
        lambda w: normalize_app_key(w.app) == q_norm,
        lambda w: q_norm in normalize_app_key(w.app),
        lambda w: normalize_app_key(w.title) == q_norm,
    ]
    if allow_title_substring:
        preds.append(lambda w: q_norm in normalize_app_key(w.title))
    for pred in preds:
        for w in windows:
            if pred(w):
                return w
    return None


class McpServer:
    def __init__(
        self,
        engine: KesselEngine,
        *,
        sleep_fn: Callable[[float], None] = time.sleep,
        resolve_launch: Callable[..., tuple[list[str], dict[str, str], str]] = resolve_launch_command,
        spawn_fn: Callable[..., int] = spawn_detached,
        clock_fn: Callable[[], float] = time.monotonic,
        perception: Any = None,
        engram: Any = None,
        allowed_tools: set[str] | list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self.engine = engine
        self._sleep = sleep_fn
        self._resolve_launch = resolve_launch
        self._spawn = spawn_fn
        self._clock = clock_fn
        self.perception = perception
        self.engram = engram
        self._runner = MtpRunner(
            engine,
            perception=perception,
            engram=engram,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
            resolve_launch=resolve_launch,
            spawn_fn=spawn_fn,
        )
        self._last_capture_origin: tuple[float, float] | None = None
        self._last_capture_size: tuple[int, int] | None = None
        self._last_capture_window: str | None = None
        all_tools: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "kessel_doctor": self._doctor,
            "kessel_windows": self._windows,
            "kessel_run": self._run,
            "kessel_launch": self._launch,
            "kessel_focus": lambda a: _action(engine.focus_window(a["window"])),
            "kessel_move": lambda a: _action(engine.move_window(a["window"], a["workspace"], follow=a["follow"])),
            "kessel_inspect": self._inspect,
            "kessel_capture": self._capture,
            "kessel_press": self._press,
            "kessel_fill": self._fill,
            "kessel_keys": self._keys,
            "kessel_type": self._type,
            "kessel_click_xy": self._click_xy,
            "kessel_scroll": self._scroll,
            "kessel_media": self._media,
            "kessel_annotate": self._annotate,
        }
        if allowed_tools is not None:
            allow = {name.strip() for name in allowed_tools if name and name.strip()}
            self.tool_definitions = [t for t in TOOL_DEFINITIONS if t["name"] in allow]
            self.tools = {k: v for k, v in all_tools.items() if k in allow}
            self._annotate_enabled = "kessel_annotate" in allow
        else:
            self.tool_definitions = TOOL_DEFINITIONS
            self.tools = all_tools
            self._annotate_enabled = True
        self.methods: dict[str, Callable[[dict[str, Any]], Any]] = {
            "initialize": self._initialize,
            "ping": lambda p: {},
            "tools/list": self._tools_list,
            "tools/call": self._tools_call,
        }

    # -- MCP methods ------------------------------------------------------------

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        wanted = params.get("protocolVersion")
        version = wanted if wanted in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        return {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "kessel", "version": __version__}, "instructions": INSTRUCTIONS}

    def _tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._annotate_enabled and is_annotate_available():
            return {"tools": [*self.tool_definitions, ANNOTATE_TOOL_DEF]}
        return {"tools": self.tool_definitions}

    def _tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name, arguments = params.get("name"), params.get("arguments")
        if not isinstance(name, str) or name not in self.tools:
            raise RpcError(INVALID_PARAMS, f"Unknown tool {name!r}.")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise RpcError(INVALID_PARAMS, f"{name}: arguments must be an object.")
        return self.tools[name](_validate(name, arguments))

    # -- tools ------------------------------------------------------------------

    def _doctor(self, args: dict[str, Any]) -> dict[str, Any]:
        checks = self.engine.doctor()
        ok = all(c.ok for c in checks if c.required)
        body = {"ok": ok, "driver": self.engine.driver.name, "risk_mode": self.engine.risk_guard.mode,
                "checks": [c.to_dict() for c in checks]}
        return _content([_text(_compact(body))], not ok)

    def _windows(self, args: dict[str, Any]) -> dict[str, Any]:
        windows = sorted(self.engine.list_windows(), key=lambda w: not w.focused)
        return _content([_text(_compact([w.to_dict() for w in windows]))], False)

    def _run(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            report = self._runner.run(
                args["steps"],
                return_image=args.get("return_image", "on_failure"),
                stop_on_error=args["stop_on_error"],
                window=args.get("window"),
                maximize_temporarily=bool(args.get("maximize_temporarily", False)),
            )
        except ValueError as e:
            raise RpcError(INVALID_PARAMS, f"kessel_run: {e}") from e
        # Keep single-tool capture state synced with the last window/frame seen by the batch.
        ctx = self._runner.ctx
        if ctx.origin and ctx.size:
            self._last_capture_origin, self._last_capture_size = ctx.origin, ctx.size
        if ctx.window_id:
            self._last_capture_window = ctx.window_id
        img_b64 = report.pop("image_b64", None)
        img_mime = report.pop("image_mime", None)
        screen_text = report.pop("screen_text", "")
        text_parts = [_compact(report)]
        if screen_text:
            text_parts.append(screen_text)
        blocks = [_text("\n\n".join(text_parts))]
        if img_b64:
            blocks.append({"type": "image", "data": img_b64, "mimeType": img_mime or "image/png"})
        return _content(blocks, not report["ok"])

    def _launch(self, args: dict[str, Any]) -> dict[str, Any]:
        query = args["app"].strip()
        extra_args = list(args.get("args") or ())
        reuse_existing = args["reuse_existing"] if "reuse_existing" in args else not bool(extra_args)
        before = self.engine.list_windows()
        before_ids = {w.id for w in before}  # snapshot BEFORE spawning (drivers may return live lists)
        before_pids = {w.id: w.pid for w in before}
        reused = False
        pid: int | None = None
        source = ""
        win = (_match_app_window([w for w in before if not is_secret_prompt(w.app, query)], query)
               if reuse_existing else None)
        t0 = self._clock()
        if win is not None:
            reused = True
        else:
            try:
                argv, extra_env, source = (
                    self._resolve_launch(query, extra_args=extra_args) if extra_args
                    else self._resolve_launch(query)
                )
            except (ValueError, FileNotFoundError) as e:
                return _refuse("launch", "app_not_found", str(e), "foreground")
            try:
                pid = self._spawn(argv, extra_env=extra_env)
            except OSError as e:
                return _refuse("launch", "launch_failed", f"Failed to launch {source}: {e}", "foreground")
            deadline = t0 + float(args["wait_seconds"])
            while True:
                current = self.engine.list_windows()
                new_wins = [w for w in current if opened_since(before_pids, w.id, w.pid)]
                before_ids.difference_update(w.id for w in new_wins)
                new_wins = [w for w in new_wins if not is_secret_prompt(w.app, query)]
                win = (
                    _match_app_window(new_wins, query, allow_title_substring=True)
                    or next((w for w in new_wins if w.on_screen), None)
                    or (new_wins[0] if new_wins else None)
                )
                if win is not None:
                    break
                if self._clock() >= deadline:
                    if prompt := find_secret_prompt(current, query):
                        self.engine.secret_prompt = prompt.app
                        return _refuse(
                            "launch", "password_prompt_open",
                            prompt_only_message(prompt, source, pid, args["wait_seconds"]), "foreground")
                    return _refuse(
                        "launch", "launch_timeout",
                        f"Launched {source} (pid={pid}) but no window appeared within {args['wait_seconds']:g}s.",
                        "foreground",
                    )
                self._sleep(0.2)

            def _refresh_splash_win(cur_win: Window) -> Window:
                wins = list(self.engine.list_windows())
                alive = next((w for w in wins if w.id == cur_win.id), None)
                app_key = normalize_app_key(cur_win.app or "")
                eligible = [w for w in wins if w.id != cur_win.id and w.id not in before_ids
                            and not is_secret_prompt(w.app, query)]
                cands = [
                    w for w in eligible
                    if (cur_win.pid > 0 and w.pid == cur_win.pid)
                    or (app_key and normalize_app_key(w.app) == app_key)
                ]
                if not cands:
                    if m := _match_app_window(eligible, query, allow_title_substring=False):
                        cands = [m]
                if alive is None:
                    return max(cands, key=_window_score) if cands else cur_win
                if not (alive.title or "").strip() and (titled := [w for w in cands if (w.title or "").strip()]):
                    return max(titled, key=_window_score)
                return alive

            wait_ready_fn = getattr(self.perception, "wait_visual_ready", None) if self.perception else None
            if callable(wait_ready_fn) and args["settle_ms"] > 0:
                def _grab() -> bytes | None:
                    nonlocal win
                    win = _refresh_splash_win(win)
                    s = self.engine.capture_visual(win.id, annotate_som=False)
                    return base64.b64decode(s.image_b64) if s.image_b64 else None
                wait_ready_fn(_grab, stable_ms=args["settle_ms"], timeout_s=max(2.0, float(args["wait_seconds"])))
            elif args["settle_ms"] > 0:
                self._sleep(args["settle_ms"] / 1000.0)
            win = _refresh_splash_win(win)
            if self.engram is not None and win.app:
                try:
                    self.engram.record_boot_ms(win.app, max(0.0, (self._clock() - t0) * 1000.0))
                except Exception:
                    pass
        if args["focus"] and not win.focused:
            self.engine.focus_window(win.id)
        elapsed = round(max(0.0, self._clock() - t0), 2)
        summary = (f"reused existing window ({win.id})" if reused
                   else f"launched {source} (pid={pid}, ready in {elapsed}s, window={win.id})")
        if held := find_secret_prompt(before if reused else self.engine.list_windows(), query):
            self.engine.secret_prompt = held.app
        summary += prompt_note(held)
        if not args["inspect_after"]:
            body = {"ok": True, "action": "launch", "reused": reused, "source": source or None,
                    "pid": pid, "elapsed_s": elapsed, "window": win.to_dict(), "message": summary}
            return _content([_text(_compact(body))], False)
        insp = self._inspect({
            "window": win.id, "seen_only": True, "max_elements": 200,
            "fallback_visual": True, "include_image": False,
        })
        if insp["content"] and insp["content"][0].get("type") == "text":
            insp["content"][0]["text"] = f"launch: {summary}\n" + insp["content"][0]["text"]
        return insp

    def _window_id(self, action: str, query: Any) -> tuple[str | None, dict[str, Any] | None]:
        """Resolve an explicit query to a window id; never fall through to the focused window."""
        if query is None:
            return None, None
        window = self.engine.resolve_window(query)
        if window is None:
            return None, _refuse(action, "window_not_found", f"No window matches '{query}'.")
        return window.id, None

    def _remember_capture(self, snap: Snapshot) -> tuple[tuple[float, float] | None, tuple[int, int]]:
        """Origin/size for capture-relative coordinates; cleared when nothing was seen (no phantom origin)."""
        width, height = _snap_size(snap)
        origin = _capture_origin(snap)
        if (snap.elements or snap.image_b64) and origin and width > 0 and height > 0:
            self._last_capture_origin, self._last_capture_size = origin, (width, height)
            self._last_capture_window = snap.window.id if snap.window else None
        else:
            self._last_capture_origin = self._last_capture_size = self._last_capture_window = None
        return self._last_capture_origin, (width, height)

    def _describe(self, snap: Snapshot, origin: tuple[float, float] | None, size: tuple[int, int],
                  controls_read: bool = True) -> str:
        win = snap.window
        lines = [f"snapshot_id: {snap.snapshot_id} mode: {snap.mode} driver: {self.engine.driver.name}"]
        if win:
            lines.append(f"window: {win.app} — {win.title} ({win.id})")
        lines.append(f"size: {size[0]}x{size[1]}")
        if origin:
            lines.append(f"coords: image/window-relative logical pixels (0..{size[0]}, 0..{size[1]}); "
                         "Kessel adds offset (do NOT add it)")
        else:
            lines.append("coords: no capture origin; kessel_click_xy/kessel_scroll x,y are global logical pixels")
        if clean_note := _sanitize_capture_note(snap.note or ""):
            lines.append(f"note: {clean_note}")
        if snap.image_b64 and not snap.elements:
            why = ("opaque_ui: no accessible controls" if controls_read else
                   "screenshot only: controls were not read (kessel_inspect lists them)")
            lines.append(f"{why}; coordinate actions require delivery_mode='foreground' "
                         "(tip: combine text/submit/capture_after in one kessel_click_xy call)")
        if snap.truncated:
            lines.append(f"truncated: true ({snap.truncated_hint})" if snap.truncated_hint
                         else "truncated: true (raise max_elements)")
        else:
            lines.append("truncated: false")
        if snap.elements:
            lines.append(format_legend(snap.elements))
        ox, oy = origin or (0.0, 0.0)
        for e in snap.elements:
            lines.append(format_element(e, ox, oy))
        return "\n".join(lines)

    def _multimodal(self, snap: Snapshot, controls_read: bool = True) -> dict[str, Any]:
        origin, size = self._remember_capture(snap)
        blocks = [_text(self._describe(snap, origin, size, controls_read))]
        if snap.image_b64:
            blocks.append({"type": "image", "data": snap.image_b64, "mimeType": snap.image_mime or "image/png"})
        return _content(blocks, False)

    def _inspect(self, args: dict[str, Any]) -> dict[str, Any]:
        win_id, err = self._window_id("inspect", args.get("window"))
        if err:
            return err
        fallback = args["fallback_visual"]
        snap = self.engine.inspect(win_id, seen_only=args["seen_only"], max_elements=args["max_elements"],
                                   fallback_visual=fallback)
        hybrid = fallback and bool(snap.elements) and needs_visual_supplement(snap.elements, *_snap_size(snap))
        if hybrid or (args["include_image"] and not snap.image_b64):
            snap = self._supplement(snap, win_id, hybrid)
        if fallback and not snap.elements and not snap.image_b64:
            self._remember_capture(snap)  # clears: nothing was seen
            return _refuse("inspect", _occluded_code(snap),
                           f"No accessible controls and no screenshot could be taken: {snap.note or 'unknown reason'}")
        return self._multimodal(snap)

    def _supplement(self, snap: Snapshot, win_id: str | None, hybrid: bool) -> Snapshot:
        """Plain PNG (SoM pills would renumber the controls) merged into the structured snapshot,
        whose snapshot_id/elements/tokens stay the ones kessel_press/kessel_fill resolve against."""
        target = win_id or (snap.window.id if snap.window else None)
        try:
            shot = self.engine.capture_visual(target, annotate_som=False)
        except Exception as e:  # a failed supplement must not cost the structured controls
            shot = Snapshot("", snap.window, note=f"screenshot failed: {type(e).__name__}: {e}")
        finally:
            self.engine.snapshots.latest_snapshot_id = snap.snapshot_id  # press without snapshot_id
        if not shot.image_b64:
            return replace(snap, note="; ".join(filter(None, (snap.note, shot.note))))
        notes = (HYBRID_NOTE if hybrid else "", shot.note, snap.note)
        return replace(snap, image_b64=shot.image_b64, image_mime=shot.image_mime or "image/png",
                       width=shot.width, height=shot.height, note="; ".join(filter(None, notes)))

    def _capture(self, args: dict[str, Any]) -> dict[str, Any]:
        win_id, err = self._window_id("capture", args.get("window"))
        if err:
            return err
        snap = self.engine.capture_visual(win_id, annotate_som=args["annotate_som"])
        if not snap.image_b64:
            self._last_capture_origin = self._last_capture_size = self._last_capture_window = None
            return _refuse("capture", _occluded_code(snap), snap.note or "No image was captured.")
        return self._multimodal(snap, controls_read=args["annotate_som"])

    def _finish_action(self, res: ActionResult, args: dict[str, Any]) -> dict[str, Any]:
        """Return an action result, optionally attaching a fresh post-action screenshot in the same turn."""
        out = _action(res)
        if not res.ok or not args.get("capture_after"):
            return out
        wait_ms = int(args.get("wait_ms") or 0)
        if wait_ms > 0:
            self._sleep(wait_ms / 1000.0)
        prev_sid = self.engine.snapshots.latest_snapshot_id
        target = args.get("window")
        if target is None:
            target = self._last_capture_window
        try:
            snap = self.engine.capture_visual(target, annotate_som=False)
        except Exception as e:
            out["content"].append(_text(f"capture_after_failed: {type(e).__name__}: {e}"))
            return out
        finally:
            if prev_sid:
                self.engine.snapshots.latest_snapshot_id = prev_sid
        if not snap.image_b64:
            out["content"].append(_text(f"capture_after_failed: {_sanitize_capture_note(snap.note or 'no image')}"))
            return out
        origin, size = self._remember_capture(snap)
        out["content"].append(_text(self._describe(snap, origin, size, controls_read=False)))
        out["content"].append({"type": "image", "data": snap.image_b64, "mimeType": snap.image_mime or "image/png"})
        return out

    def _identity_token(self, op: str, args: dict[str, Any]) -> str:
        win = self.engine.resolve_window(args.get("window"))
        target = {"press": f"[{args.get('index')}]", "fill": f"[{args.get('index')}]",
                  "keys": args.get("combo")}.get(op) or ""
        return confirmation_token(win.id if win else None, win.title if win else "", f"{op}:{target}")

    def _confirmable(self, op: str, args: dict[str, Any], send: Callable[[], ActionResult]) -> ActionResult:
        """Run ``send``; echo a confirmation_token on a RiskGuard block, and honor one given back."""
        given = args.get("confirmation_token")
        if args.get("confirmed") and given and self._identity_token(op, args) != given:
            return ActionResult(False, op, code="target_changed", delivery_mode=args["delivery_mode"], message=(
                "The window or target changed since confirmation was requested; nothing was done. "
                "Read the screen and ask the user again."))
        res = send()
        if res.code == "confirmation_required":
            tok = self._identity_token(op, args)
            res = replace(res, message=f"{res.message} Retry with confirmed=true and confirmation_token='{tok}'.",
                          data={**res.data, "confirmation_token": tok})
        return res

    def _press(self, args: dict[str, Any]) -> dict[str, Any]:
        res = self._confirmable("press", args, lambda: self.engine.press(
            args["index"], token=args.get("token"), snapshot_id=args.get("snapshot_id"),
            confirmed=args["confirmed"], delivery_mode=args["delivery_mode"]))
        return self._finish_action(res, args)

    def _fill(self, args: dict[str, Any]) -> dict[str, Any]:
        res = self._confirmable("fill", args, lambda: self.engine.fill(
            args["index"], args["text"], token=args.get("token"), snapshot_id=args.get("snapshot_id"),
            submit=args["submit"], confirmed=args["confirmed"], delivery_mode=args["delivery_mode"]))
        return self._finish_action(res, args)

    def _focus_first(self, args: dict[str, Any]) -> ActionResult | None:
        """Strict: only foreground input may change focus; background leaves the window alone."""
        if args["delivery_mode"] != "foreground" or args.get("window") is None:
            return None
        res = self.engine.focus_window(args["window"])
        return None if res.ok else res

    def _raw_input(self, args: dict[str, Any], send: Callable[[], ActionResult],
                   op: str | None = None) -> dict[str, Any]:
        if err := self._focus_first(args):
            return _action(err)
        return self._finish_action(self._confirmable(op, args, send) if op else send(), args)

    def _keys(self, args: dict[str, Any]) -> dict[str, Any]:
        return self._raw_input(args, lambda: self.engine.keys(
            args["combo"], delivery_mode=args["delivery_mode"], confirmed=args["confirmed"]), "keys")

    def _type(self, args: dict[str, Any]) -> dict[str, Any]:
        def run() -> ActionResult:
            window = self.engine.resolve_window(args.get("window"))
            warning = self.engine.typing_warning(window) if args["delivery_mode"] == "foreground" else ""
            res = self.engine.type_text(args["text"], delivery_mode=args["delivery_mode"],
                                        submit=bool(args.get("submit")), confirmed=args["confirmed"], window=window)
            if not res.ok or not (args.get("submit") or warning):
                return res
            if args.get("submit"):
                sub = self.engine.keys("Return", delivery_mode=args["delivery_mode"],
                                       confirmed=args["confirmed"], window=window)
                if not sub.ok:
                    return replace(sub, message=f"The text was typed. {sub.message}")
                res = replace(res, message=f"{res.message} + Return".strip())
            return replace(res, message=f"{res.message.rstrip('.') if warning else res.message}{warning}")
        return self._raw_input(args, run, "type")

    def _point(self, action: str, x: float, y: float, coord_space: str,
               delivery_mode: str) -> tuple[tuple[float, float] | None, dict[str, Any] | None]:
        if coord_space == "relative" and self._last_capture_origin is not None:
            if self._last_capture_size is not None:
                w, h = self._last_capture_size
                if w > 0 and h > 0 and (x < 0 or y < 0 or x > w or y > h):
                    return None, _refuse(
                        action, "out_of_bounds",
                        f"Coordinates ({x:g}, {y:g}) are outside the captured image (0..{w}, 0..{h}). "
                        f"Pass image-relative pixels (0..{w}, 0..{h}); Kessel adds the window offset automatically.",
                        delivery_mode,
                    )
            ox, oy = self._last_capture_origin
            return (ox + x, oy + y), None
        return (x, y), None

    def _click_xy(self, args: dict[str, Any]) -> dict[str, Any]:
        if args["delivery_mode"] != "foreground":
            return _action(self.engine.click_xy(
                args["x"], args["y"], button=args["button"], click_count=args["click_count"],
                delivery_mode=args["delivery_mode"]))
        pt, err = self._point("click_xy", args["x"], args["y"], args["coord_space"], args["delivery_mode"])
        if err:
            return err
        gx, gy = pt

        def run() -> ActionResult:
            res = self.engine.click_xy(
                gx, gy, button=args["button"], click_count=args["click_count"],
                delivery_mode=args["delivery_mode"])
            if not res.ok:
                return res
            steps = [res.message] if res.message else []
            if (text := args.get("text")) is not None:
                self._sleep(CLICK_TO_TYPE_SETTLE_S)
                typed = self.engine.type_text(text, delivery_mode=args["delivery_mode"],
                                              submit=bool(args.get("submit")), confirmed=args["confirmed"])
                if not typed.ok:
                    return replace(typed, message=f"The click was made. {typed.message}")
                steps.append(typed.message or f"typed {len(text)} chars")
            if args.get("submit"):
                sub = self.engine.keys("Return", delivery_mode=args["delivery_mode"], confirmed=args["confirmed"])
                if not sub.ok:
                    return replace(sub, message=f"The click was made. {sub.message}")
                steps.append("Return")
            return replace(res, message=" -> ".join(steps))

        return self._raw_input(args, run)

    def _scroll(self, args: dict[str, Any]) -> dict[str, Any]:
        x, y = args.get("x"), args.get("y")
        if (x is None) != (y is None):
            raise RpcError(INVALID_PARAMS, "kessel_scroll: x and y must be given together, or neither.")
        if x is not None:
            if args["delivery_mode"] == "foreground":
                pt, err = self._point("scroll", x, y, args["coord_space"], args["delivery_mode"])
                if err:
                    return err
                x, y = pt
            else:
                # Let KesselEngine return foreground_required cleanly without focusing
                pass
        return self._raw_input(args, lambda: self.engine.scroll(
            args["direction"], args["amount"], x=x, y=y, delivery_mode=args["delivery_mode"]))

    def _media(self, args: dict[str, Any]) -> dict[str, Any]:
        if args["action"] != "status":
            return _action(self.engine.media_control(args["action"], args.get("player")))
        states = self.engine.media_status()
        if player := args.get("player"):
            states = [s for s in states if player.casefold() in s.player.casefold()]
        return _content([_text(_compact([s.to_dict() for s in states]))], False)

    def _annotate(self, args: dict[str, Any]) -> dict[str, Any]:
        if not is_annotate_available():
            message = "pizarra overlay socket is not active"
            return _content([_text(_compact({"ok": False, "error": message, "message": message}))], True)
        if args.get("action", "draw") == "draw" and (args.get("x") is None or args.get("y") is None):
            raise RpcError(INVALID_PARAMS, "kessel_annotate: x and y are required for action='draw'.")
        try:
            response = send_annotate(dict(args))
        except (OSError, ValueError) as e:
            message = f"pizarra overlay socket error: {e}"
            return _content([_text(_compact({"ok": False, "error": message, "message": message}))], True)
        is_error = isinstance(response, dict) and response.get("ok") is False
        return _content([_text(_compact(response))], is_error)

    # -- JSON-RPC 2.0 -------------------------------------------------------------

    def handle_line(self, line: str) -> dict[str, Any] | None:
        """One NDJSON message -> one response, or None for a notification."""
        try:
            request = json.loads(line)
        except json.JSONDecodeError as e:
            return _error(None, PARSE_ERROR, f"Parse error: {e}")
        if not isinstance(request, dict):
            return _error(None, INVALID_REQUEST, "A request must be a JSON object.")
        rid = request.get("id")
        if "id" in request and (isinstance(rid, bool) or not isinstance(rid, (str, int, type(None)))):
            return _error(None, INVALID_REQUEST, "id must be a string, an integer or null.")
        method, params = request.get("method"), request.get("params")
        if "jsonrpc" in request and request["jsonrpc"] != "2.0":
            return _error(rid, INVALID_REQUEST, "jsonrpc must be '2.0'.")
        if not isinstance(method, str):
            return _error(rid, INVALID_REQUEST, "method must be a string.")
        if "id" not in request:
            return None  # notifications (notifications/initialized, cancelled...) are never answered
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error(rid, INVALID_REQUEST, "params must be an object.")
        handler = self.methods.get(method)
        if handler is None:
            return _error(rid, METHOD_NOT_FOUND, f"Method not found: {method}")
        try:
            return {"jsonrpc": "2.0", "id": rid, "result": handler(params)}
        except RpcError as e:
            return _error(rid, e.code, str(e))
        except Exception as e:  # a driver bug must not kill the session
            return _error(rid, INTERNAL_ERROR, f"Internal error: {type(e).__name__}: {e}")

    def serve(self, stdin: TextIO, stdout: TextIO, idle_timeout: float | None = None) -> int:
        for line in _lines(stdin, idle_timeout):
            if not line.strip():
                continue
            response = self.handle_line(line)
            if response is None:
                continue
            try:
                stdout.write(_compact(response) + "\n")
                stdout.flush()
            except (BrokenPipeError, OSError):
                return 0
        return 0


def _error(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _is_socket(path: Path) -> bool:
    try:
        return stat.S_ISSOCK(path.stat().st_mode)
    except OSError:
        return False


DISPLAY_TARGETS = ("auto", "bot", "host")
X11_UNIX_DIR = Path("/tmp/.X11-unix")  # no-tmp: ok — X servers bind their sockets here by protocol
BOT_DESKTOP_KEYS = ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS")
BOT_DISPLAY_MIN = 20  # Hermes' Bot Desktop band (:20..:89); host seats live below it


def _proc_create_time(pid: int) -> float | None:
    """Epoch start time of ``pid`` from /proc (same formula as psutil), or None if it is gone."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        start_ticks = int(fields[19])  # field 22 of stat; [0] here is field 3 (state)
        btime = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                     if line.startswith("btime "))
        return btime + start_ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def is_bot_display(display: str) -> bool:
    m = re.fullmatch(r":(\d+)(?:\.\d+)?", (display or "").strip())
    return bool(m) and int(m.group(1)) >= BOT_DISPLAY_MIN


def _bot_desktop_dir(hermes_home: str | Path | None = None) -> Path:
    return Path(hermes_home or os.environ.get("HERMES_HOME") or Path.home() / ".hermes") / "bot-desktop"


def touch_bot_desktop() -> None:
    """Tell Hermes the Bot Screen is in use: it stops itself after a while without activity."""
    try:
        (_bot_desktop_dir() / "activity").touch()
    except OSError:
        pass


def _x_socket(display: str, x11_dir: Path) -> Path | None:
    m = re.fullmatch(r":(\d+)(?:\.\d+)?", (display or "").strip())
    return x11_dir / f"X{m.group(1)}" if m else None


def bot_desktop_env(hermes_home: str | Path | None = None, *, x11_dir: Path | None = None,
                    create_time: Callable[[int], float | None] = _proc_create_time,
                    keys: tuple[str, ...] = BOT_DESKTOP_KEYS) -> dict[str, str]:
    """DISPLAY/XAUTHORITY/DBUS of this profile's running Hermes Bot Screen, or ``{}``.

    Stdlib file reads mirroring ``bots.desktop.runtime.published_env``: ``launcher.pid`` must name a live
    process with the recorded start time (a recycled pid is not the launcher), the published display must
    have its X socket, and a sandbox-hosted screen (``sandbox.json``) is never reachable from the host.
    Only the three connection keys are taken by default: Kessel's own XDG dirs must stay the user's."""
    sd = _bot_desktop_dir(hermes_home)
    if (sd / "sandbox.json").exists():
        return {}
    try:
        pid_s, _, born_s = (sd / "launcher.pid").read_text().strip().partition(" ")
        pid, born = int(pid_s), float(born_s)
        raw = (sd / "env").read_text()
    except (OSError, ValueError):
        return {}
    actual = create_time(pid)
    if actual is None or abs(actual - born) > 1.0:
        return {}
    pub: dict[str, str] = {}
    for line in raw.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in keys and value.strip():
            pub[key.strip()] = value.strip()
    sock = _x_socket(pub.get("DISPLAY", ""), x11_dir or X11_UNIX_DIR)
    if sock is None or not _is_socket(sock):
        return {}
    return pub


def _host_x11_display(x11_dir: Path) -> str | None:
    """Lowest live X socket below the Bot Desktop band (the physical/login seat, normally ``:0``)."""
    nums = sorted(int(p.name[1:]) for p in x11_dir.glob("X[0-9]*")
                  if p.name[1:].isdigit() and int(p.name[1:]) < BOT_DISPLAY_MIN and _is_socket(p))
    return f":{nums[0]}" if nums else None


def _wayland_session(target: MutableMapping[str, str], runtime: Path) -> bool:
    if target.get("WAYLAND_DISPLAY") or target.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return True
    if (target.get("XDG_SESSION_TYPE") or "").lower() == "wayland":
        return True
    if (target.get("XDG_SESSION_TYPE") or "").lower() == "x11":
        return False
    hypr = runtime / "hypr"
    return any(_is_socket(p) for p in runtime.glob("wayland-[0-9]*") if not p.name.endswith(".lock")) or (
        hypr.is_dir() and any(_is_socket(d / ".socket.sock") for d in hypr.iterdir() if d.is_dir()))


def _apply_bot(target: MutableMapping[str, str], pub: dict[str, str], added: dict[str, str]) -> None:
    for key, value in pub.items():
        if target.get(key) != value:
            target[key] = added[key] = value
    if target.get("XDG_SESSION_TYPE") != "x11":
        target["XDG_SESSION_TYPE"] = added["XDG_SESSION_TYPE"] = "x11"
    for key in ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE"):
        target.pop(key, None)  # a leaked Wayland/Hyprland var would steer input at the human's seat


def hydrate_linux_session_env(env: MutableMapping[str, str] | None = None, *,
                              x11_dir: Path | None = None,
                              bot_env: Callable[[], dict[str, str]] | None = None) -> dict[str, str]:
    """Recover session env vars an MCP client (e.g. Hermes ``tools.mcp.client``) strips before spawning
    ``serve-mcp``. ``$KESSEL_DISPLAY_TARGET`` picks the screen:

    * ``auto`` (default): an explicit DISPLAY/Wayland session is kept as is; with no DISPLAY and no
      Wayland/Hyprland session, the running Hermes Bot Screen wins, else the host X11 seat (``:0``).
    * ``bot``: always the Bot Screen (overrides DISPLAY); if it is down nothing is pointed anywhere.
      ``serve`` does not rely on this: ``screens.ScreenRouter`` checks the screen on every call.
    * ``host``: never the Bot Screen (Wayland/Hyprland, else the host X11 seat).

    Never overwrites variables already present except under ``bot``, and never injects
    Wayland/Hyprland when the session targets X11.
    """
    target = os.environ if env is None else env
    added: dict[str, str] = {}
    if sys.platform != "linux":
        return added
    x11 = x11_dir or X11_UNIX_DIR
    read_bot = bot_env or (lambda: bot_desktop_env(target.get("HERMES_HOME") or None, x11_dir=x11))
    mode = (target.get("KESSEL_DISPLAY_TARGET") or "auto").strip().lower()
    if mode not in DISPLAY_TARGETS:
        mode = "auto"
    runtime_str = target.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    runtime = Path(runtime_str)
    has_runtime = runtime.is_dir()
    if has_runtime and not target.get("XDG_RUNTIME_DIR"):
        target["XDG_RUNTIME_DIR"] = added["XDG_RUNTIME_DIR"] = runtime_str
    if mode == "bot":
        if pub := read_bot():
            _apply_bot(target, pub, added)
        return added  # down: fail closed, never fall back to the host seat
    if (mode == "auto" and not target.get("DISPLAY")
            and not (has_runtime and _wayland_session(target, runtime)) and (pub := read_bot())):
        _apply_bot(target, pub, added)
        return added
    if not has_runtime:
        return added
    if not target.get("DBUS_SESSION_BUS_ADDRESS") and _is_socket(runtime / "bus"):
        val = f"unix:path={runtime / 'bus'}"
        target["DBUS_SESSION_BUS_ADDRESS"] = added["DBUS_SESSION_BUS_ADDRESS"] = val
    session_type = (target.get("XDG_SESSION_TYPE") or "").lower()
    if session_type == "x11" or (not session_type and not _wayland_session(target, runtime)):
        if not target.get("DISPLAY") and (display := _host_x11_display(x11)):
            target["DISPLAY"] = added["DISPLAY"] = display
            xauth = Path.home() / ".Xauthority"
            if not target.get("XAUTHORITY") and xauth.is_file():
                target["XAUTHORITY"] = added["XAUTHORITY"] = str(xauth)
        return added
    if not target.get("WAYLAND_DISPLAY"):
        wl_socks = sorted(
            (p for p in runtime.glob("wayland-[0-9]*") if not p.name.endswith(".lock") and _is_socket(p)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if wl_socks:
            target["WAYLAND_DISPLAY"] = added["WAYLAND_DISPLAY"] = wl_socks[0].name
    if not target.get("HYPRLAND_INSTANCE_SIGNATURE"):
        hypr_dir = runtime / "hypr"
        if hypr_dir.is_dir():
            candidates = sorted(
                (d for d in hypr_dir.iterdir() if d.is_dir() and _is_socket(d / ".socket.sock")),
                key=lambda d: (d / ".socket.sock").stat().st_mtime,
                reverse=True,
            )
            if candidates:
                target["HYPRLAND_INSTANCE_SIGNATURE"] = added["HYPRLAND_INSTANCE_SIGNATURE"] = candidates[0].name
    return added


def _load_perception() -> Any:
    try:
        return importlib.import_module("kessel.perception")
    except Exception:
        return None


def _bot_only() -> bool:
    return sys.platform == "linux" and (os.environ.get("KESSEL_DISPLAY_TARGET") or "").strip().lower() == "bot"


def _serve_bot_only(risk_mode: str, driver_spec: str | None, allowed_tools: Any, stdin: TextIO | None,
                    stdout: TextIO | None, idle_timeout: float | None) -> int:
    from kessel.adapters.mcp.screens import ScreenRouter  # imports this module

    child_args = ["--risk-mode", risk_mode, *(["--driver", driver_spec] if driver_spec else [])]
    if allowed_tools is not None:
        allowed_tools = list(allowed_tools)
        child_args += ["--tools", ",".join(allowed_tools)]
    router = ScreenRouter(child_args=child_args, allowed_tools=allowed_tools,
                          own_display=os.environ.get("DISPLAY") or "")
    try:
        return router.serve(stdin or sys.stdin, stdout or sys.stdout, idle_timeout)
    except (KeyboardInterrupt, BrokenPipeError):
        return 0
    finally:
        router.close()


def serve(
    *, engine: KesselEngine | None = None, risk_mode: str = "enforce", driver_spec: str | None = None,
    stdin: TextIO | None = None, stdout: TextIO | None = None, idle_timeout: float | None = None,
    perception: Any = None, engram: Any = None,
    allowed_tools: set[str] | list[str] | tuple[str, ...] | None = None,
) -> int:
    configure_utf8_stdio(stdin if stdin is not None else sys.stdin,
                         stdout if stdout is not None else sys.stdout)
    if stdout is None:
        configure_utf8_stdio(sys.stderr)
    pinned = bool(os.environ.get(ENV_PINNED))
    if engine is None and not pinned and _bot_only():
        return _serve_bot_only(risk_mode, driver_spec, allowed_tools, stdin, stdout, idle_timeout)
    if engine is None and not driver_spec and not pinned:
        hydrate_linux_session_env()
    engine = engine or KesselEngine(load_driver(driver_spec))
    engine.risk_guard = RiskGuard(risk_mode)
    if pinned:
        engine.cdp.screen_pids = lambda: {w.pid for w in engine.list_windows()}
    if perception is None and not driver_spec:
        perception = _load_perception()
    if engram is None and not driver_spec:
        engram = EngramStore()
    out = stdout if stdout is not None else sys.stdout
    if stdout is None:
        sys.stdout = sys.stderr  # stray prints from drivers/GTK must never corrupt the protocol
    try:
        return McpServer(
            engine, perception=perception, engram=engram, allowed_tools=allowed_tools
        ).serve(stdin if stdin is not None else sys.stdin, out, idle_timeout)
    except (KeyboardInterrupt, BrokenPipeError):
        return 0
    finally:
        if engram is not None:
            try:
                engram.close()
            except Exception:
                pass
        if stdout is None:
            sys.stdout = out
