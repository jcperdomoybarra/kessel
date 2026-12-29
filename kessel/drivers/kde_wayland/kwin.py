"""KWin 6 client: ephemeral scripting over D-Bus (``org.kde.KWin /Scripting``) + ``kscreen-doctor -j``.

No daemon and no resident script: each call writes a tiny JS file, ``loadScript`` + ``start`` it, reads
the single result line it prints (tagged with a per-call token), and always ``unloadScript``s it and
deletes the file in ``finally``. Pure helpers (parsers and script builders) are importable anywhere.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import time
import uuid
from typing import Callable

from ...core.types import ActionResult, Rect, Window
from ..linux_common.wayland_input import run

KWIN_SERVICE = "org.kde.KWin"
SCRIPTING_PATH = "/Scripting"
SCRIPTING_IFACE = "org.kde.kwin.Scripting"
MARKER = "KESSEL_KWIN"
SCRIPT_TIMEOUT = 3.0
DEFAULT_DESKTOP = (1920, 1080)

CommandRunner = Callable[[list[str], float], "tuple[int | None, str]"]
ScriptRunner = Callable[[str, str], str]  # (script source, token) -> JSON payload printed by the script


class KWinError(RuntimeError):
    """KWin is unreachable or refused the script."""


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_kwin_windows(raw_json: str) -> list[Window]:
    """JSON from the list script -> windows. Malformed input/entries are skipped, never raised.

    Entry: ``{id, pid, resourceClass, caption, desktop, active, minimized, x, y, width, height}`` plus an
    optional ``onCurrentDesktop``. ``desktop`` is the 1-based virtual desktop number; ``<= 0`` means all.
    """
    try:
        data = json.loads(raw_json)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[Window] = []
    for item in data:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        w, h = _num(item.get("width")), _num(item.get("height"))
        rect = None
        if w > 0 and h > 0:
            x, y = _num(item.get("x")), _num(item.get("y"))
            rect = Rect(x, y, w, h, "", (x, y, w, h))
        desktop = int(_num(item.get("desktop"), -1))
        minimized = bool(item.get("minimized"))
        out.append(
            Window(
                id=str(item["id"]), pid=int(_num(item.get("pid"))), app=str(item.get("resourceClass") or ""),
                title=str(item.get("caption") or ""), workspace="all" if desktop <= 0 else str(desktop),
                focused=bool(item.get("active")),
                on_screen=not minimized and bool(item.get("onCurrentDesktop", True)), rect=rect,
            )
        )
    return out


def desktop_bounds_from_windows(
    windows: list[Window], fallback: tuple[float, float] = DEFAULT_DESKTOP
) -> tuple[float, float, float, float]:
    """Best-effort ``(origin_x, origin_y, width, height)`` when no monitor layout is known.

    The box is the ``fallback`` size at the origin, grown to contain every window geometry (so a second
    monitor to the right/left/above still maps onto the uinput absolute range).
    """
    x0, y0, x1, y1 = 0.0, 0.0, float(fallback[0]), float(fallback[1])
    for win in windows:
        grect = win.rect.global_rect if win.rect else None
        if not grect:
            continue
        x0, y0 = min(x0, grect[0]), min(y0, grect[1])
        x1, y1 = max(x1, grect[0] + grect[2]), max(y1, grect[1] + grect[3])
    return (x0, y0, x1 - x0, y1 - y0)


def parse_kscreen_outputs(raw_json: str) -> list[dict]:
    """``kscreen-doctor -j`` -> enabled outputs as ``{name, x, y, width, height, scale, primary}``.

    ``width``/``height`` are *logical* (mode size / scale, swapped for 90/270 degree rotations) and
    ``x``/``y`` are the logical position, i.e. the coordinates windows are placed in.
    """
    try:
        data = json.loads(raw_json)
    except (TypeError, ValueError):
        return []
    outputs = data.get("outputs") if isinstance(data, dict) else None
    if not isinstance(outputs, list):
        return []
    result: list[dict] = []
    for out in outputs:
        if not isinstance(out, dict) or not out.get("enabled", True):
            continue
        size = out.get("size")
        if not isinstance(size, dict):  # older kscreen: derive from the current mode
            mode = next(
                (m for m in out.get("modes") or [] if isinstance(m, dict) and m.get("id") == out.get("currentModeId")),
                None,
            )
            size = mode.get("size") if isinstance(mode, dict) else None
        if not isinstance(size, dict):
            continue
        w, h = _num(size.get("width")), _num(size.get("height"))
        scale = _num(out.get("scale"), 1.0) or 1.0
        if int(_num(out.get("rotation"), 1)) in (2, 8):  # left / right
            w, h = h, w
        w, h = w / scale, h / scale
        if w <= 0 or h <= 0:
            continue
        pos = out.get("pos") if isinstance(out.get("pos"), dict) else {}
        result.append(
            {
                "name": str(out.get("name") or ""), "x": _num(pos.get("x")), "y": _num(pos.get("y")),
                "width": w, "height": h, "scale": scale, "primary": bool(out.get("primary")),
            }
        )
    return result


def box_from_outputs(outputs: list[dict]) -> tuple[float, float, float, float] | None:
    """Bounding box ``(origin_x, origin_y, width, height)`` of the monitors; ``None`` if there are none."""
    if not outputs:
        return None
    x0 = min(o["x"] for o in outputs)
    y0 = min(o["y"] for o in outputs)
    x1 = max(o["x"] + o["width"] for o in outputs)
    y1 = max(o["y"] + o["height"] for o in outputs)
    return (x0, y0, x1 - x0, y1 - y0)


def _js(value) -> str:
    """A value as a JS literal. ``json.dumps`` (ASCII-only) escapes quotes, backslashes and U+2028/9."""
    return json.dumps(value)


_FIND = (
    "var target = null, all = workspace.windowList();\n"
    "for (var i = 0; i < all.length; i++) { if (String(all[i].internalId) === WID) { target = all[i]; break; } }\n"
)


def _wrap(token: str, body: str) -> str:
    return (
        "(function () {\n"
        f"var TOKEN = {_js(token)}, out;\n"
        "try {\n"
        f"{body}"
        "} catch (e) { out = {ok: false, error: String(e)}; }\n"
        f'print("{MARKER}:" + TOKEN + ":" + JSON.stringify(out));\n'
        "})();\n"
    )


def build_list_script(token: str = "") -> str:
    """JS that prints the JSON window list (see :func:`parse_kwin_windows`)."""
    body = (
        "var list = [], all = workspace.windowList(), act = workspace.activeWindow, cur = workspace.currentDesktop;\n"
        "for (var i = 0; i < all.length; i++) {\n"
        "  var w = all[i];\n"
        "  if (!(w.normalWindow || w.dialog)) continue;\n"
        "  var g = w.frameGeometry, ds = w.desktops || [];\n"
        "  list.push({id: String(w.internalId), pid: w.pid, resourceClass: String(w.resourceClass),\n"
        "    caption: String(w.caption), desktop: ds.length ? ds[0].x11DesktopNumber : -1,\n"
        "    onCurrentDesktop: ds.length === 0 || ds.indexOf(cur) >= 0, active: act !== null && w === act,\n"
        "    minimized: !!w.minimized, x: g.x, y: g.y, width: g.width, height: g.height});\n"
        "}\n"
        "out = list;\n"
    )
    return _wrap(token, body)


def build_focus_script(window_id: str, token: str = "") -> str:
    """JS that activates the window (switching desktop / restoring it from minimized if needed)."""
    body = (
        f"var WID = {_js(str(window_id))};\n{_FIND}"
        "if (!target) { out = {ok: false, error: 'not_found'}; } else {\n"
        "  if (target.minimized) target.minimized = false;\n"
        "  var ds = target.desktops || [];\n"
        "  if (ds.length && ds.indexOf(workspace.currentDesktop) < 0) workspace.currentDesktop = ds[0];\n"
        "  workspace.activeWindow = target;\n"
        "  out = {ok: true};\n"
        "}\n"
    )
    return _wrap(token, body)


def build_close_script(window_id: str, token: str = "") -> str:
    """JS that asks KWin to close the window (like its close button)."""
    body = (
        f"var WID = {_js(str(window_id))};\n{_FIND}"
        "if (!target) { out = {ok: false, error: 'not_found'}; } else {\n"
        "  target.closeWindow(); out = {ok: true};\n"
        "}\n"
    )
    return _wrap(token, body)


def build_move_script(window_id: str, workspace: str, follow: bool = False, token: str = "") -> str:
    """JS that moves the window to a virtual desktop (1-based number, name, or ``all``)."""
    body = (
        f"var WID = {_js(str(window_id))}, WS = String({_js(str(workspace))}).trim(), FOLLOW = {_js(bool(follow))};\n"
        f"{_FIND}"
        "if (!target) { out = {ok: false, error: 'not_found'}; } else {\n"
        "  var ds = workspace.desktops, dest = null, n = parseInt(WS, 10);\n"
        "  if (WS.toLowerCase() === 'all') { target.desktops = []; out = {ok: true}; }\n"
        "  else {\n"
        "    if (String(n) === WS && n >= 1 && n <= ds.length) dest = ds[n - 1];\n"
        "    else for (var j = 0; j < ds.length; j++) { if (String(ds[j].name).toLowerCase() === WS.toLowerCase()) dest = ds[j]; }\n"
        "    if (!dest) { out = {ok: false, error: 'no_such_desktop'}; }\n"
        "    else { target.desktops = [dest]; if (FOLLOW) workspace.currentDesktop = dest; out = {ok: true}; }\n"
        "  }\n"
        "}\n"
    )
    return _wrap(token, body)


def parse_busctl_int(output: str) -> int | None:
    """``"i 5"`` -> ``5``."""
    m = re.match(r"\s*[iu]\s+(-?\d+)", output or "")
    return int(m.group(1)) if m else None


def extract_marker_payload(text: str, token: str) -> str | None:
    """Last ``KESSEL_KWIN:<token>:<payload>`` line in a log excerpt (KWin prefixes prints with ``js:``)."""
    found = None
    prefix = f"{MARKER}:{token}:"
    for line in text.splitlines():
        pos = line.find(prefix)
        if pos >= 0:
            found = line[pos + len(prefix):].strip()
    return found


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


def _default_command(args: list[str], timeout: float) -> tuple[int | None, str]:
    return run(args, timeout=timeout, capture=True)


class KWinClient:
    def __init__(
        self,
        runner: CommandRunner | None = None,
        script_runner: ScriptRunner | None = None,
        timeout: float = SCRIPT_TIMEOUT,
    ) -> None:
        self._cmd = runner or _default_command
        self._script_runner = script_runner or self._exec_script
        self.timeout = timeout

    # -- transport ---------------------------------------------------------
    def _busctl(self, *args: str) -> tuple[int | None, str]:
        return self._cmd(["busctl", "--user", *args], 2.0)

    def _exec_script(self, source: str, token: str) -> str:
        """Load, start and (always) unload an ephemeral script; return what it printed for ``token``."""
        fd, path = tempfile.mkstemp(prefix="kessel-kwin-", suffix=".js")
        name, loaded = f"kessel_{token}", False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(source)
            rc, out = self._busctl(
                "call", KWIN_SERVICE, SCRIPTING_PATH, SCRIPTING_IFACE, "loadScript", "ss", path, name
            )
            script_id = parse_busctl_int(out) if rc == 0 else None
            if script_id is None or script_id < 0:
                raise KWinError("KWin refused to load the script (is KWin 6 running?)")
            loaded = True
            rc, _ = self._busctl("call", KWIN_SERVICE, SCRIPTING_PATH, SCRIPTING_IFACE, "start")
            if rc != 0:
                raise KWinError("KWin could not start the script")
            end = time.monotonic() + self.timeout
            while True:
                rc, log = self._cmd(
                    ["journalctl", "--user", "-o", "cat", "--since=-30s", "-n", "400", "_COMM=kwin_wayland"], 2.0
                )
                payload = extract_marker_payload(log, token) if rc == 0 else None
                if payload is not None:
                    return payload
                if time.monotonic() >= end:
                    raise KWinError("the KWin script produced no result (journal not readable?)")
                time.sleep(0.08)
        finally:
            if loaded:
                self._busctl("call", KWIN_SERVICE, SCRIPTING_PATH, SCRIPTING_IFACE, "unloadScript", "s", name)
            with contextlib.suppress(OSError):
                os.unlink(path)

    def _run(self, build: Callable[[str], str]) -> str:
        token = uuid.uuid4().hex[:12]
        try:
            return self._script_runner(build(token), token)
        except KWinError:
            raise
        except (OSError, ValueError) as e:
            raise KWinError(str(e)) from e

    # -- queries -----------------------------------------------------------
    def is_available(self) -> tuple[bool, str]:
        rc, _ = self._busctl("status", KWIN_SERVICE)
        if rc == 0:
            return True, f"{KWIN_SERVICE} reachable on the session bus"
        return False, f"{KWIN_SERVICE} is not on the session bus (KDE Plasma/KWin is not running?)"

    def list_windows(self) -> list[Window]:
        return parse_kwin_windows(self._run(build_list_script))

    def active_window(self) -> Window | None:
        return next((w for w in self.list_windows() if w.focused), None)

    def _action(self, action: str, code: str, window_id: str, build: Callable[[str], str], done: str) -> ActionResult:
        try:
            raw = self._run(build)
            data = json.loads(raw)
        except KWinError as e:
            return ActionResult(ok=False, action=action, code=code, message=str(e))
        except ValueError:
            return ActionResult(ok=False, action=action, code=code, message=f"Unreadable KWin reply: {raw!r}")
        if isinstance(data, dict) and data.get("ok"):
            return ActionResult(ok=True, action=action, message=done, path="kwin_script", effect="unverifiable")
        reason = data.get("error") if isinstance(data, dict) else None
        if reason == "not_found":
            return ActionResult(
                ok=False, action=action, code="window_not_found", message=f"No KWin window with id {window_id}."
            )
        return ActionResult(
            ok=False, action=action, code=code, message=f"KWin could not {action.replace('_', ' ')}: {reason or data}"
        )

    def focus_window(self, window_id: str) -> ActionResult:
        return self._action(
            "focus_window", "focus_failed", window_id,
            lambda t: build_focus_script(window_id, t), f"Focused {window_id}",
        )

    def close_window(self, window_id: str) -> ActionResult:
        return self._action(
            "close_window", "close_failed", window_id,
            lambda t: build_close_script(window_id, t), f"Closed {window_id}",
        )

    def move_window(self, window_id: str, workspace: str, follow: bool = False) -> ActionResult:
        return self._action(
            "move_window", "move_failed", window_id,
            lambda t: build_move_script(window_id, workspace, follow, t),
            f"Moved {window_id} to workspace {workspace}",
        )

    def desktop_box(self) -> tuple[float, float, float, float]:
        """``(origin_x, origin_y, width, height)`` of the virtual desktop in logical px (multi-monitor aware)."""
        rc, out = self._cmd(["kscreen-doctor", "-j"], 3.0)
        if rc == 0:
            box = box_from_outputs(parse_kscreen_outputs(out))
            if box:
                return box
        try:
            return desktop_bounds_from_windows(self.list_windows())
        except KWinError:
            return (0.0, 0.0, float(DEFAULT_DESKTOP[0]), float(DEFAULT_DESKTOP[1]))
