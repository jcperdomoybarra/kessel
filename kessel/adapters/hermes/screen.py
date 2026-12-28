"""Which screen the Kessel child may use when this Hermes is set to ``KESSEL_DISPLAY_TARGET: bot``.

Stdlib only. The setting is the one of Hermes' Kessel MCP server, so both ways in (``kessel_*`` tools and
``computer_use``) obey it: the Bot Screen or nothing, never the human's desktop as a fallback.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable
from typing import Any

SCREEN_KEYS = ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE")
NO_BUS = "unix:path=/dev/null/kessel-no-session-bus"  # without an address GLib falls back to the human's login bus
BOT_OFF = ("The Bot Screen is off and Kessel is set to use only that screen, so nothing was done and the user's "
           "desktop was not touched. Start the Bot Screen and retry.")


def hermes_config() -> dict[str, Any]:
    try:
        return importlib.import_module("hermes_cli.config").load_config() or {}
    except Exception:
        return {}


def bot_only() -> bool:
    """``KESSEL_DISPLAY_TARGET=bot`` in this process or in ``mcp_servers.kessel.env`` of Hermes' config."""
    value: Any = os.environ.get("KESSEL_DISPLAY_TARGET")
    if not value:
        value = hermes_config()
        for key in ("mcp_servers", "kessel", "env", "KESSEL_DISPLAY_TARGET"):
            value = value.get(key) if isinstance(value, dict) else None
    return str(value or "").strip().lower() == "bot"


def target(env: dict[str, str], apply_bot: Callable[[dict[str, str]], dict[str, str]]) -> dict[str, str]:
    """``env`` pointed at the Bot Screen by ``apply_bot``; under ``bot`` it raises instead of keeping the host's."""
    if not bot_only():
        return apply_bot(env)
    env = apply_bot({k: v for k, v in env.items() if k not in SCREEN_KEYS})
    if not env.get("DISPLAY"):
        raise RuntimeError(BOT_OFF)
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", NO_BUS)
    return env
