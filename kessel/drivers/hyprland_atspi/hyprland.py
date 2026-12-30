"""Hyprland access: UNIX socket (fallback ``hyprctl``) plus pure geometry helpers."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from typing import Any

from ...core import geometry
from ...core.types import ActionResult, Rect, Window

# ---------------------------------------------------------------------------
# Pure helpers (no I/O)
# ---------------------------------------------------------------------------


def monitor_logical_box(mon: dict) -> tuple[float, float, float, float]:
    """(x, y, w, h) of a monitor in logical space, honouring fractional scale and rotation."""
    scale = float(mon.get("scale") or 1.0)
    if scale <= 0:
        scale = 1.0
    w, h = float(mon.get("width") or 0), float(mon.get("height") or 0)
    if int(mon.get("transform") or 0) in (1, 3, 5, 7):
        w, h = h, w
    return float(mon.get("x") or 0), float(mon.get("y") or 0), w / scale, h / scale


def pick_monitor(cx, cy, monitors, fallback_id=None, fallback_name=None):
    """Monitor containing the logical point (cx, cy); falls back by name, id, focus, first."""
    if not monitors:
        return None
    for m in monitors:
        mx, my, mw, mh = monitor_logical_box(m)
        if mx <= cx < mx + mw and my <= cy < my + mh:
            return m
    if fallback_name:
        hit = next((m for m in monitors if m.get("name") == fallback_name), None)
        if hit:
            return hit
    if fallback_id is not None:
        hit = next((m for m in monitors if m.get("id") == fallback_id), None)
        if hit:
            return hit
    return next((m for m in monitors if m.get("focused")), monitors[0])


def global_to_monitor(gx, gy, gw, gh, monitors, monitor=None, fallback_id=None) -> Rect:
    """Global logical rectangle -> monitor-local :class:`Rect` (keeps the global rect too)."""
    glob = (round(gx, 1), round(gy, 1), round(gw, 1), round(gh, 1))
    mon = None
    if monitor:
        mon = next((m for m in monitors if m.get("name") == monitor), None)
    if mon is None:
        mon = pick_monitor(
            gx + gw / 2.0, gy + gh / 2.0, monitors, fallback_id=fallback_id, fallback_name=monitor
        )
    if not mon:
        return Rect(glob[0], glob[1], glob[2], glob[3], monitor or "", glob)
    mx, my, _, _ = monitor_logical_box(mon)
    return Rect(
        round(gx - mx, 1), round(gy - my, 1), glob[2], glob[3], str(mon.get("name", "")), glob
    )


def window_rect(hypr_win: dict, monitors: list[dict]) -> Rect | None:
    at = hypr_win.get("at") or [0, 0]
    size = hypr_win.get("size") or [0, 0]
    if size[0] <= 0 or size[1] <= 0:
        return None
    return global_to_monitor(
        float(at[0]), float(at[1]), float(size[0]), float(size[1]),
        monitors, fallback_id=hypr_win.get("monitor"),
    )


def map_atspi_rect(ctrl_ext, win_ext, hypr_win, monitors) -> Rect | None:
    """AT-SPI window-relative extents -> :class:`Rect`.

    Rescales by Hyprland size / AT-SPI window size to compensate Chromium/Brave's internal
    scale on fractional-scale Wayland outputs.
    """
    if not ctrl_ext or not hypr_win:
        return None
    cx, cy, cw, ch = (float(v) for v in ctrl_ext)
    if cw <= 0 or ch <= 0:
        return None
    at = hypr_win.get("at") or [0, 0]
    size = hypr_win.get("size") or [0, 0]
    hx, hy, hw, hh = float(at[0]), float(at[1]), float(size[0]), float(size[1])
    wx, wy, sx, sy = 0.0, 0.0, 1.0, 1.0
    if win_ext and len(win_ext) == 4:
        wx, wy, ww, wh = (float(v) for v in win_ext)
        if ww > 0 and wh > 0 and hw > 0 and hh > 0:
            rx, ry = hw / ww, hh / wh
            if 0.25 <= rx <= 4.0 and 0.25 <= ry <= 4.0:
                sx, sy = rx, ry
    return global_to_monitor(
        hx + (cx - wx) * sx, hy + (cy - wy) * sy, cw * sx, ch * sy,
        monitors, fallback_id=hypr_win.get("monitor"),
    )


def parse_hypr_windows(
    clients: list[dict], monitors: list[dict], active_addr: str = ""
) -> list[Window]:
    """Hyprland clients (all workspaces, incl. special) -> :class:`Window` list."""
    out: list[Window] = []
    for c in clients:
        addr = str(c.get("address") or "")
        if not addr:
            continue
        ws = c.get("workspace") or {}
        out.append(
            Window(
                id=addr,
                pid=int(c.get("pid") or 0),
                app=str(c.get("class") or ""),
                title=str(c.get("title") or ""),
                workspace=str(ws.get("name", ws.get("id", ""))),
                focused=bool(active_addr) and addr == active_addr,
                on_screen=bool(c.get("mapped", True)) and not c.get("hidden", False),
                rect=window_rect(c, monitors),
            )
        )
    return out


def _lua_workspace(workspace: str | int) -> str:
    """Lua literal for a workspace: bare integer for numbers, quoted string otherwise."""
    text = str(workspace).strip()
    try:
        return str(int(text))
    except ValueError:
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'


def _lua_address(window_id: str) -> str:
    safe = str(window_id).replace("\\", "\\\\").replace('"', '\\"')
    return f'"address:{safe}"'


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class HyprlandError(RuntimeError):
    pass


class HyprlandClient:
    def __init__(self, signature: str | None = None, timeout: float = 1.0) -> None:
        self.signature = (
            signature if signature is not None else os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        )
        self.timeout = timeout

    @property
    def socket_path(self) -> str:
        return f"/run/user/{os.getuid()}/hypr/{self.signature}/.socket.sock"

    # -- transport ---------------------------------------------------------
    def _socket_request(self, command: str) -> str:
        if not self.signature:
            raise HyprlandError("HYPRLAND_INSTANCE_SIGNATURE is not set")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.timeout)
                s.connect(self.socket_path)
                s.sendall(command.encode())
                chunks = []
                while chunk := s.recv(65536):
                    chunks.append(chunk)
        except OSError as e:
            raise HyprlandError(f"Hyprland socket error: {e}") from e
        return b"".join(chunks).decode("utf-8", errors="replace")

    def _hyprctl(self, args: list[str], as_json: bool) -> str:
        cmd = ["hyprctl", *(["-j"] if as_json else []), *args]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=max(self.timeout, 2.0))
        except (OSError, subprocess.SubprocessError) as e:
            raise HyprlandError(f"hyprctl failed: {e}") from e
        if r.returncode != 0:
            raise HyprlandError(r.stderr.strip() or f"hyprctl exited {r.returncode}")
        return r.stdout

    def _query(self, what: str) -> Any:
        try:
            raw = self._socket_request(f"j/{what}")
        except HyprlandError:
            raw = self._hyprctl([what], as_json=True)
        try:
            return json.loads(raw or "null")
        except ValueError as e:
            raise HyprlandError(f"invalid JSON from Hyprland ({what}): {e}") from e

    def _dispatch(self, expr: str) -> str:
        """Send a dispatcher; returns Hyprland's reply (``ok`` on success)."""
        try:
            reply = self._socket_request(f"dispatch {expr}").strip()
        except HyprlandError:
            reply = self._hyprctl(["dispatch", expr], as_json=False).strip()
        if reply and reply.lower() != "ok":
            raise HyprlandError(reply)
        return reply

    # -- reads -------------------------------------------------------------
    def is_available(self) -> bool:
        try:
            return isinstance(self._query("version"), dict)
        except HyprlandError:
            return False

    def monitors(self) -> list[dict]:
        data = self._query("monitors")
        return data if isinstance(data, list) else []

    def clients(self) -> list[dict]:
        data = self._query("clients")
        return data if isinstance(data, list) else []

    def active_window(self) -> dict:
        try:
            data = self._query("activewindow")
        except HyprlandError:
            return {}
        return data if isinstance(data, dict) else {}

    def keyboard_layout(self) -> dict:
        """XKB names + active layout index of the main keyboard, for :class:`WlVirtualKeyboard`; ``{}`` if unknown."""
        try:
            data = self._query("devices")
        except HyprlandError:
            return {}
        boards = [k for k in (data.get("keyboards") or [] if isinstance(data, dict) else []) if k.get("layout")]
        k = next((k for k in boards if k.get("main")), None) or next(iter(boards), None)
        if k is None:
            return {}
        return {**{n: str(k.get(n) or "") for n in ("layout", "variant", "options", "model", "rules")},
                "group": int(k.get("active_layout_index") or 0)}

    def list_windows(self) -> list[Window]:
        active = str(self.active_window().get("address") or "")
        return parse_hypr_windows(self.clients(), self.monitors(), active)

    # -- actions -----------------------------------------------------------
    def _result(self, action: str, expr: str, code: str, **data: Any) -> ActionResult:
        try:
            self._dispatch(expr)
        except HyprlandError as e:
            return ActionResult(ok=False, action=action, code=code, message=str(e))
        return ActionResult(ok=True, action=action, data=data)

    def move_window(self, window_id: str, workspace: str, follow: bool = False) -> ActionResult:
        expr = (
            "hl.dsp.window.move({workspace=%s, window=%s, follow=%s})"
            % (_lua_workspace(workspace), _lua_address(window_id), "true" if follow else "false")
        )
        res = self._result("move_window", expr, "move_failed", window=window_id, workspace=workspace)
        if res.ok:
            res.message = f"Moved {window_id} to workspace {workspace}"
        return res

    def fit_window(self, window_id: str, timeout_s: float = 1.0) -> str:
        """Move a floating window back inside its screen (a tiled one is only reported); ``""`` if it fits."""
        try:
            win = next((c for c in self.clients() if c.get("address") == window_id), None)
            if not win or win.get("fullscreen") or not win.get("size"):
                return ""
            boxes, areas = [], []
            for m in self.monitors():
                scale = float(m.get("scale") or 1.0)
                w, h = m["width"] / scale, m["height"] / scale
                if int(m.get("transform") or 0) % 2:
                    w, h = h, w
                left, top, right, bottom = m.get("reserved") or (0, 0, 0, 0)
                boxes.append((m["x"], m["y"], w, h))
                areas.append((m["x"] + left, m["y"] + top, w - left - right, h - top - bottom))

            def box(c: dict) -> tuple:
                return (*c["at"], *c["size"])

            old = box(win)
            if not geometry.off_screen(old, boxes):
                return ""
            if not win.get("floating"):
                return geometry.TILED
            x, y, w, h = (round(v) for v in geometry.fit_box(old, areas[geometry.best_monitor(old, boxes)]))
            addr = _lua_address(window_id)
            if (w, h) != (round(old[2]), round(old[3])):
                self._dispatch("hl.dsp.window.resize({x=%d, y=%d, window=%s})" % (w, h, addr))
            self._dispatch("hl.dsp.window.move({x=%d, y=%d, window=%s})" % (x, y, addr))
            deadline = time.monotonic() + timeout_s
            while True:
                now = next((c for c in self.clients() if c.get("address") == window_id), None)
                if now is not None and not geometry.off_screen(box(now), boxes):
                    return geometry.MOVED
                if time.monotonic() >= deadline:
                    return geometry.STUCK
                time.sleep(0.02)
        except (HyprlandError, KeyError, ValueError):
            return geometry.STUCK

    def focus_window(self, window_id: str) -> ActionResult:
        res = self._result(
            "focus_window", "hl.dsp.focus({window=%s})" % _lua_address(window_id),
            "focus_failed", window=window_id,
        )
        if res.ok:
            res.message = f"Focused {window_id}"
        return res

    def toggle_maximize(self, window_id: str) -> ActionResult:
        """Focus ``window_id`` then toggle Hyprland's maximize (fullscreen mode 1, bars/gaps kept)."""
        focused = self.focus_window(window_id)
        if not focused.ok:
            return focused
        try:
            try:
                self._dispatch("hl.dsp.window.fullscreen({mode=1})")
            except HyprlandError:
                self._dispatch("fullscreen 1")
        except HyprlandError as e:
            return ActionResult(ok=False, action="toggle_maximize", code="maximize_failed", message=str(e))
        return ActionResult(ok=True, action="toggle_maximize", message=f"Toggled maximize on {window_id}",
                            data={"window": window_id})

    def focus_workspace(self, workspace: str) -> ActionResult:
        return self._result(
            "focus_workspace", "hl.dsp.focus({workspace=%s})" % _lua_workspace(workspace),
            "focus_failed", workspace=workspace,
        )

    def close_window(self, window_id: str) -> ActionResult:
        res = self._result(
            "close_window", "hl.dsp.window.close({window=%s})" % _lua_address(window_id),
            "close_failed", window=window_id,
        )
        if res.ok:
            return res
        return self._result("close_window", f"closewindow address:{window_id}", "close_failed", window=window_id)

    def move_cursor(self, gx: float, gy: float) -> bool:
        ix, iy = int(round(gx)), int(round(gy))
        for expr in (f"hl.dsp.cursor.move({{x={ix}, y={iy}}})", f"movecursor {ix} {iy}"):
            try:
                self._dispatch(expr)
                return True
            except HyprlandError:
                continue
        return False
