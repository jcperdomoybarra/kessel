"""``KESSEL_DISPLAY_TARGET=bot``: every tool call runs on the Hermes Bot Screen, or not at all.

This process never opens a display, a D-Bus connection or a driver. It checks the Bot Screen before each
call and hands the call to a child ``serve-mcp`` pinned to that one screen, because what a process touched
first cannot be undone in it: GLib keeps the first session bus (and falls back to ``$XDG_RUNTIME_DIR/bus``,
the human's, when none is given) and libX11 ends the process when its X server goes away. A child is
replaced when its screen stops or comes back as a new one, so the order of start does not matter.

The human's desktop is reached only by a call that says ``screen="user"``, in a child of its own.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from kessel.adapters.mcp import server as mcp
from kessel.core.cdp import ENV_PINNED
from kessel.core.engine import KesselEngine

BOT, USER = "bot", "user"
APP_DIR_KEYS = ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")
NO_BUS = "unix:path=/dev/null/kessel-no-session-bus"  # GLib must fail here, never fall back to the login bus
STOP_GRACE_S = 1.5
SCREEN_PROPERTY = {
    "type": "string", "enum": [BOT, USER], "default": BOT,
    "description": ("bot: the agent's own Bot Screen (default). user: the human's real desktop; pass it only "
                    "when the user explicitly asked you to act on their own desktop, and on every such call."),
}
BOT_OFF = ("The Bot Screen is off, so nothing was done and the user's desktop was not touched. Start the Bot "
           "Screen and retry; Kessel finds it by itself. Do not switch to screen='user' unless the user "
           "asked for their own desktop.")


class _NoDriver:
    name = "none"


class _Child:
    """One ``serve-mcp`` process pinned to one screen."""

    def __init__(self, argv: list[str], key: tuple[str, ...]) -> None:
        self.key = key
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                     encoding="utf-8", errors="replace")

    def alive(self) -> bool:
        return self.proc.poll() is None

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        """The child's JSON-RPC response, or None if it died: the call may or may not have happened."""
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}}
        try:
            self.proc.stdin.write(json.dumps(request) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            return json.loads(line) if line.strip() else None
        except (OSError, ValueError):
            return None

    def stop(self, grace: float = STOP_GRACE_S) -> None:
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            self.proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()


class ScreenRouter(mcp.McpServer):
    def __init__(self, *, child_args: list[str] | None = None, child_cmd: list[str] | None = None,
                 allowed_tools: Any = None, read_bot: Callable[[], dict[str, str]] | None = None,
                 touch_bot: Callable[[], None] | None = None, own_display: str = "") -> None:
        super().__init__(KesselEngine(_NoDriver()), allowed_tools=allowed_tools)
        self._cmd = child_cmd or [sys.executable, "-m", "kessel.cli.main", "serve-mcp", *(child_args or [])]
        self._read_bot = read_bot or (lambda: mcp.bot_desktop_env(keys=mcp.BOT_DESKTOP_KEYS + APP_DIR_KEYS))
        self._touch_bot = touch_bot or mcp.touch_bot_desktop
        self._own_display = own_display
        self._children: dict[str, _Child] = {}
        self.tool_definitions = copy.deepcopy(self.tool_definitions)
        for tool in self.tool_definitions:
            tool["inputSchema"]["properties"]["screen"] = dict(SCREEN_PROPERTY)

    # -- children ---------------------------------------------------------------

    def _bot_argv(self, pub: dict[str, str]) -> list[str]:
        env = {k: pub[k] for k in ("DISPLAY", "XAUTHORITY") if pub.get(k)}
        env["DBUS_SESSION_BUS_ADDRESS"] = pub.get("DBUS_SESSION_BUS_ADDRESS") or NO_BUS
        env["XDG_SESSION_TYPE"] = "x11"
        env[ENV_PINNED] = pub["DISPLAY"]
        # Apps opened there use the Bot Screen's own profile: a single-instance app (Chrome) that found the
        # human's profile in use would open its window on the human's desktop. Kessel keeps the user's dirs.
        env.update({mcp.APP_ENV_PREFIX + k: pub[k] for k in APP_DIR_KEYS if pub.get(k)})
        drop = ["WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "KESSEL_DRIVER"]
        if not pub.get("XAUTHORITY"):
            drop.append("XAUTHORITY")
        return self._env_argv(drop, env)

    def _user_argv(self) -> list[str]:
        drop = [ENV_PINNED]
        if mcp.is_bot_display(self._own_display):  # started from the Bot Screen: do not mistake it for the seat
            drop += ["DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS"]
        return self._env_argv(drop, {"KESSEL_DISPLAY_TARGET": "host"})

    def _env_argv(self, drop: list[str], env: dict[str, str]) -> list[str]:
        return ["env", *(arg for k in drop for arg in ("-u", k)), *(f"{k}={v}" for k, v in env.items()), *self._cmd]

    def _drop(self, screen: str) -> None:
        if child := self._children.pop(screen, None):
            child.stop()

    def _child(self, screen: str, key: tuple[str, ...], argv: list[str]) -> _Child:
        child = self._children.get(screen)
        if child is None or child.key != key or not child.alive():
            self._drop(screen)
            child = self._children[screen] = _Child(argv, key)
        return child

    def close(self) -> None:
        for screen in list(self._children):
            self._drop(screen)

    # -- calls ------------------------------------------------------------------

    def _tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name, arguments = params.get("name"), params.get("arguments")
        if not isinstance(name, str) or name not in self.tools:
            raise mcp.RpcError(mcp.INVALID_PARAMS, f"Unknown tool {name!r}.")
        if not isinstance(arguments, (dict, type(None))):
            raise mcp.RpcError(mcp.INVALID_PARAMS, f"{name}: arguments must be an object.")
        arguments = dict(arguments or {})
        screen = arguments.pop("screen", None) or BOT
        if screen not in (BOT, USER):
            raise mcp.RpcError(mcp.INVALID_PARAMS, f"{name}: screen must be one of {[BOT, USER]}, not {screen!r}.")
        action = name.removeprefix("kessel_")
        if screen == BOT:
            pub = self._read_bot()
            if not pub.get("DISPLAY"):
                self._drop(BOT)
                return mcp._refuse(action, "bot_screen_off", BOT_OFF)
            self._touch_bot()
            key = tuple(pub.get(k, "") for k in mcp.BOT_DESKTOP_KEYS)
            child = self._child(BOT, key, self._bot_argv(pub))
        else:
            child = self._child(USER, (), self._user_argv())
        response = child.call(name, arguments)
        if response is None:
            self._drop(screen)
            return mcp._refuse(action, "screen_lost", (
                f"The {'Bot Screen' if screen == BOT else 'desktop'} session ended during this call, so its "
                "outcome is unknown. Nothing was retried: look at the screen again before repeating it."))
        if error := response.get("error"):
            raise mcp.RpcError(int(error.get("code", mcp.INTERNAL_ERROR)), str(error.get("message", "")))
        return response["result"]
