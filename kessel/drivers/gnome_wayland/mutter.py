"""GNOME Shell/Mutter client. Works with zero setup (AT-SPI2 windows) and upgrades itself when the
optional ``window-calls`` extension (``org.gnome.Shell.Extensions.Windows``) is present on D-Bus.

Everything goes through ``busctl --user`` (injectable runner), so there is no daemon, no ``gi`` and
no mandatory extension. Pure parsers are importable anywhere.
"""

from __future__ import annotations

import json
from typing import Callable

from ...core.types import ActionResult, Rect, Window
from ..linux_common.atspi import parse_atspi_id
from ..linux_common.atspi_actions import grab_atspi_focus
from ..linux_common.wayland_input import run

SHELL_SERVICE = "org.gnome.Shell"
WINDOWS_PATH = "/org/gnome/Shell/Extensions/Windows"
WINDOWS_IFACE = "org.gnome.Shell.Extensions.Windows"
DISPLAY_SERVICE = "org.gnome.Mutter.DisplayConfig"
DISPLAY_PATH = "/org/gnome/Mutter/DisplayConfig"
DEFAULT_DESKTOP = (0.0, 0.0, 1920.0, 1080.0)
EXTENSION_HINT = (
    "needs the optional GNOME extension 'window-calls' (org.gnome.Shell.Extensions.Windows); "
    "install it from extensions.gnome.org to enable it"
)

CommandRunner = Callable[[list[str], float], "tuple[int | None, str]"]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_window_calls_list(raw_json: str) -> list[Window]:
    """``window-calls`` ``List`` JSON -> windows (malformed input/entries are skipped).

    Entry: ``{id, pid, wm_class, title, workspace, focus, in_current_workspace, x, y, width, height}``.
    ``workspace`` is 0-based in the extension; Kessel labels workspaces 1-based like the other drivers.
    """
    try:
        data = json.loads(raw_json)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    out: list[Window] = []
    for item in data:
        if not isinstance(item, dict) or item.get("id") in (None, ""):
            continue
        w, h = _num(item.get("width")), _num(item.get("height"))
        rect = None
        if w > 0 and h > 0:
            x, y = _num(item.get("x")), _num(item.get("y"))
            rect = Rect(x, y, w, h, "", (x, y, w, h))
        ws = item.get("workspace")
        out.append(
            Window(
                id=str(item["id"]), pid=int(_num(item.get("pid"))), app=str(item.get("wm_class") or ""),
                title=str(item.get("title") or ""),
                workspace=str(int(_num(ws)) + 1) if isinstance(ws, (int, float)) and ws >= 0 else "",
                focused=bool(item.get("focus")), on_screen=bool(item.get("in_current_workspace", True)),
                rect=rect,
            )
        )
    return out


def _plain(value):
    """Unwrap ``busctl --json`` variants (``{"type": "b", "data": true}``)."""
    while isinstance(value, dict) and "data" in value and "type" in value:
        value = value["data"]
    return value


def _logical_size(mode: dict, scale: float, transform: int) -> tuple[float, float] | None:
    w, h = _num(mode.get("w")), _num(mode.get("h"))
    if w <= 0 or h <= 0 or scale <= 0:
        return None
    if transform % 2:  # 90/270 degree rotations (and their flipped variants)
        w, h = h, w
    return w / scale, h / scale


def parse_mutter_monitors(outputs) -> tuple[float, float, float, float]:
    """Desktop bounding box ``(origin_x, origin_y, width, height)`` in logical px.

    ``outputs`` is either a list of ``{x, y, width, height}`` logical monitors, or the (JSON-decoded)
    return of ``org.gnome.Mutter.DisplayConfig.GetCurrentState``:
    ``(serial, monitors, logical_monitors, properties)``. Anything unusable -> ``(0, 0, 1920, 1080)``.
    """
    rects: list[tuple[float, float, float, float]] = []
    try:
        outputs = _plain(outputs)
        if isinstance(outputs, (list, tuple)) and outputs and all(isinstance(o, dict) for o in outputs):
            for o in outputs:
                w, h = _num(o.get("width")), _num(o.get("height"))
                if w > 0 and h > 0:
                    rects.append((_num(o.get("x")), _num(o.get("y")), w, h))
        elif isinstance(outputs, (list, tuple)) and len(outputs) >= 3:
            sizes: dict[str, dict] = {}
            for mon in _plain(outputs[1]) or []:
                spec, modes = _plain(mon[0]), _plain(mon[1])
                chosen = None
                for mode in modes or []:
                    mode = _plain(mode)  # (id, w, h, refresh, preferred_scale, scales, props)
                    props = _plain(mode[6]) if len(mode) > 6 and isinstance(_plain(mode[6]), dict) else {}
                    entry = {"w": _plain(mode[1]), "h": _plain(mode[2])}
                    if _plain(props.get("is-current")) or _plain(props.get("current")):
                        chosen = entry
                        break
                    chosen = chosen or entry
                if chosen:
                    sizes[str(_plain(spec[0]))] = chosen
            for lm in _plain(outputs[2]) or []:
                lm = _plain(lm)  # (x, y, scale, transform, primary, monitors, props)
                specs = _plain(lm[5]) or []
                mode = sizes.get(str(_plain(_plain(specs[0])[0]))) if specs else None
                size = _logical_size(mode, _num(_plain(lm[2]), 1.0), int(_num(_plain(lm[3])))) if mode else None
                if size:
                    rects.append((_num(_plain(lm[0])), _num(_plain(lm[1])), size[0], size[1]))
    except (TypeError, ValueError, IndexError, KeyError, AttributeError):
        rects = []
    if not rects:
        return DEFAULT_DESKTOP
    x0, y0 = min(r[0] for r in rects), min(r[1] for r in rects)
    x1, y1 = max(r[0] + r[2] for r in rects), max(r[1] + r[3] for r in rects)
    return (x0, y0, x1 - x0, y1 - y0)


def _busctl_json(output: str):
    """``busctl --json=short`` reply -> its ``data`` list, or ``None``."""
    try:
        data = json.loads(output)
    except (TypeError, ValueError):
        return None
    return data.get("data") if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


def _default_command(args: list[str], timeout: float) -> tuple[int | None, str]:
    return run(args, timeout=timeout, capture=True)


class MutterClient:
    def __init__(self, runner: CommandRunner | None = None) -> None:
        self._cmd = runner or _default_command
        self._has_window_calls: bool | None = None

    def _busctl(self, *args: str, timeout: float = 2.0) -> tuple[int | None, str]:
        return self._cmd(["busctl", "--user", *args], timeout)

    def _windows_call(self, method: str, *args: str) -> tuple[int | None, str]:
        sig = ["".join(a[0] for a in args)] if args else []
        return self._busctl(
            "--json=short", "call", SHELL_SERVICE, WINDOWS_PATH, WINDOWS_IFACE, method, *sig,
            *(a[1] for a in args),
        )

    def has_window_calls(self) -> bool:
        """Is ``org.gnome.Shell.Extensions.Windows`` on D-Bus? Probed once per instance."""
        if self._has_window_calls is None:
            rc, out = self._busctl("introspect", SHELL_SERVICE, WINDOWS_PATH)
            self._has_window_calls = rc == 0 and WINDOWS_IFACE in out
        return self._has_window_calls

    def list_windows(self, atspi) -> list[Window]:
        """Every window via ``window-calls`` if installed, else the AT-SPI2 top-levels (zero setup)."""
        if self.has_window_calls():
            rc, out = self._windows_call("List")
            data = _busctl_json(out) if rc == 0 else None
            if isinstance(data, list) and data and isinstance(data[0], str):
                return parse_window_calls_list(data[0])
        return atspi.list_accessible_windows()

    def focus_window(self, window_id: str, atspi) -> ActionResult:
        ref = parse_atspi_id(window_id)
        if self.has_window_calls() and ref is None and str(window_id).isdigit():
            rc, _ = self._windows_call("Activate", ("u", str(int(window_id))))
            if rc == 0:
                return ActionResult(
                    ok=True, action="focus_window", path="window_calls", effect="unverifiable",
                    message=f"Focused {window_id}",
                )
            return ActionResult(
                ok=False, action="focus_window", code="focus_failed", message=f"window-calls could not activate {window_id}."
            )
        if ref is not None:
            if grab_atspi_focus(atspi, ref):
                return ActionResult(
                    ok=True, action="focus_window", path="atspi_grab_focus", effect="unverifiable",
                    message=f"Requested focus for {window_id} via AT-SPI2 (Mutter may refuse to raise it).",
                )
            return ActionResult(
                ok=False, action="focus_window", code="focus_failed",
                message=f"{window_id} refused Component.GrabFocus.",
            )
        return ActionResult(
            ok=False, action="focus_window", code="extension_required",
            message=f"Focusing window {window_id} {EXTENSION_HINT}.",
        )

    def close_window(self, window_id: str) -> ActionResult:
        if not self.has_window_calls():
            return ActionResult(
                ok=False, action="close_window", code="extension_required",
                message=f"Closing windows {EXTENSION_HINT}.",
            )
        if not str(window_id).isdigit():
            return ActionResult(
                ok=False, action="close_window", code="close_failed",
                message="window-calls needs a numeric window id.",
            )
        rc, _ = self._windows_call("Close", ("u", str(int(window_id))))
        if rc != 0:
            return ActionResult(
                ok=False, action="close_window", code="close_failed",
                message=f"window-calls could not close {window_id}.",
            )
        return ActionResult(
            ok=True, action="close_window", path="window_calls", effect="unverifiable",
            message=f"Closed {window_id}",
        )

    def move_window(self, window_id: str, workspace: str, follow: bool = False) -> ActionResult:
        if not self.has_window_calls():
            return ActionResult(
                ok=False, action="move_window", code="extension_required",
                message=f"Moving windows between workspaces {EXTENSION_HINT}.",
            )
        ws = str(workspace).strip()
        if not str(window_id).isdigit() or not ws.isdigit() or int(ws) < 1:
            return ActionResult(
                ok=False, action="move_window", code="move_failed",
                message="window-calls needs a numeric window id and a 1-based workspace number.",
            )
        rc, _ = self._windows_call("MoveToWorkspace", ("u", str(int(window_id))), ("u", str(int(ws) - 1)))
        if rc != 0:
            return ActionResult(
                ok=False, action="move_window", code="move_failed",
                message=f"window-calls could not move {window_id} to workspace {workspace}.",
            )
        note = " (follow is not supported by window-calls)" if follow else ""
        return ActionResult(
            ok=True, action="move_window", path="window_calls", effect="unverifiable",
            message=f"Moved {window_id} to workspace {workspace}{note}",
        )

    def desktop_box(self) -> tuple[float, float, float, float]:
        rc, out = self._busctl(
            "--json=short", "call", DISPLAY_SERVICE, DISPLAY_PATH, DISPLAY_SERVICE, "GetCurrentState", timeout=3.0
        )
        data = _busctl_json(out) if rc == 0 else None
        return parse_mutter_monitors(data) if data else DEFAULT_DESKTOP
