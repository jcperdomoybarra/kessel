"""MPRIS media control through ``busctl --user`` (same behaviour on every Python)."""

from __future__ import annotations

import re
import subprocess
import time
from typing import Any

from ...core.types import ActionResult, MediaState

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
OBJ_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"

_COMMANDS = {
    "play": "Play",
    "pause": "Pause",
    "play_pause": "PlayPause",
    "toggle": "PlayPause",
    "next": "Next",
    "previous": "Previous",
}

# ---------------------------------------------------------------------------
# Pure parsers
# ---------------------------------------------------------------------------

_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|\S+')
_INT_SIGS = set("ybnqiuxt")


def parse_busctl_players(output: str) -> list[str]:
    """Bus names of MPRIS players from ``busctl --user list`` output."""
    names: list[str] = []
    for line in output.splitlines():
        parts = line.split()
        if parts and parts[0].startswith(MPRIS_PREFIX) and parts[0] not in names:
            names.append(parts[0])
    return names


def _unquote(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == tok[-1] == '"':
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t"}.get(m.group(1), m.group(1)), tok[1:-1])
    return tok


def _parse_value(sig: str, toks: list[str], pos: int) -> tuple[Any, int]:
    if sig in ("s", "o", "g"):
        return _unquote(toks[pos]), pos + 1
    if sig == "b":
        return toks[pos] == "true", pos + 1
    if sig in _INT_SIGS:
        return int(toks[pos]), pos + 1
    if sig == "d":
        return float(toks[pos]), pos + 1
    if sig == "as":
        n = int(toks[pos])
        return [_unquote(t) for t in toks[pos + 1: pos + 1 + n]], pos + 1 + n
    if sig == "a{sv}":
        n, pos, out = int(toks[pos]), pos + 1, {}
        for _ in range(n):
            key = _unquote(toks[pos])
            inner = toks[pos + 1]
            out[key], pos = _parse_value(inner, toks, pos + 2)
        return out, pos
    raise ValueError(f"unsupported busctl type {sig!r}")


def parse_busctl_property(output: str) -> Any:
    """Value of a ``busctl get-property`` line (``s "Playing"``, ``x 42``, ``a{sv} 2 ...``).

    Returns ``None`` when the output is empty or has an unsupported type.
    """
    toks = _TOKEN.findall(output.strip())
    if len(toks) < 2:
        return None
    try:
        return _parse_value(toks[0], toks, 1)[0]
    except (ValueError, IndexError):
        return None


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class MprisClient:
    def __init__(self, timeout: float = 2.0) -> None:
        self.timeout = timeout

    def _busctl(self, *args: str) -> str | None:
        try:
            r = subprocess.run(
                ["busctl", "--user", *args], capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=self.timeout
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout if r.returncode == 0 else None

    def list_players(self) -> list[str]:
        out = self._busctl("--no-legend", "list")
        return parse_busctl_players(out) if out else []

    def _get(self, player: str, prop: str) -> Any:
        out = self._busctl("get-property", player, OBJ_PATH, PLAYER_IFACE, prop)
        return parse_busctl_property(out) if out else None

    def _state(self, player: str) -> MediaState | None:
        status = self._get(player, "PlaybackStatus")
        if not isinstance(status, str):
            return None
        pos = self._get(player, "Position")
        meta = self._get(player, "Metadata")
        title = meta.get("xesam:title", "") if isinstance(meta, dict) else ""
        return MediaState(
            player=player,
            status=status,
            position_us=pos if isinstance(pos, int) else 0,
            title=title if isinstance(title, str) else "",
        )

    def status(self) -> list[MediaState]:
        states = (self._state(p) for p in self.list_players())
        return [s for s in states if s is not None]

    def _resolve(self, player: str | None) -> str | None:
        players = self.list_players()
        if player:
            if player in players:
                return player
            low = player.casefold()
            return next((p for p in players if low in p.casefold()), None)
        states = [s for s in (self._state(p) for p in players) if s]
        playing = next((s.player for s in states if s.status == "Playing"), None)
        return playing or (states[0].player if states else None)

    def control(self, action: str, player: str | None = None) -> ActionResult:
        key = (action or "").strip().lower()
        method = _COMMANDS.get(key)
        if method is None:
            return ActionResult(
                ok=False, action="media_control", code="invalid_action",
                message=f"Unknown media action '{action}'. Use: {', '.join(_COMMANDS)}.",
            )
        target = self._resolve(player)
        if target is None:
            return ActionResult(
                ok=False, action="media_control", code="no_player",
                message=f"No MPRIS player found{f' matching {player!r}' if player else ''}.",
            )
        before = self._state(target)
        if self._busctl("call", target, OBJ_PATH, PLAYER_IFACE, method) is None:
            return ActionResult(
                ok=False, action="media_control", code="media_failed",
                message=f"{method} failed on {target}.", data={"player": target},
            )

        wanted: set[str] | None = None
        if key == "pause":
            wanted = {"Paused", "Stopped"}
        elif key == "play":
            wanted = {"Playing"}
        elif key in ("play_pause", "toggle") and before is not None:
            wanted = {"Paused", "Stopped"} if before.status == "Playing" else {"Playing"}

        after = before
        end = time.monotonic() + 0.5
        while True:
            after = self._state(target)
            if wanted is not None and after is not None and after.status in wanted:
                break
            if wanted is None and key in ("next", "previous") and after and before and (
                after.title != before.title
            ):
                break
            if time.monotonic() >= end:
                break
            time.sleep(0.05)

        verified: bool | None = None
        if wanted is not None:
            verified = after is not None and after.status in wanted
        elif key in ("next", "previous") and after and before and after.title != before.title:
            verified = True
        data = {"player": target, "status": after.status if after else None, "title": after.title if after else ""}
        if verified is False:
            return ActionResult(
                ok=False, action="media_control", code="not_verified", verified=False,
                message=f"{method} sent to {target} but status is {data['status']}.", data=data,
            )
        return ActionResult(
            ok=True, action="media_control", verified=verified,
            message=f"{method} sent to {target}.", data=data,
        )
