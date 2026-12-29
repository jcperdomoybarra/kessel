"""Platform drivers: name resolution, environment autodetection and a lazy factory."""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.driver import OSDriver

DRIVER_ALIASES: dict[str, str] = {
    "hyprland": "hyprland_atspi",
    "x11": "x11_atspi",
    "xfce": "x11_atspi",
    "cinnamon": "x11_atspi",
    "mate": "x11_atspi",
    "i3": "x11_atspi",
    "openbox": "x11_atspi",
    "kde": "kde_wayland",
    "plasma": "kde_wayland",
    "kwin": "kde_wayland",
    "gnome": "gnome_wayland",
    "mutter": "gnome_wayland",
}
KNOWN_DRIVERS = ("hyprland_atspi", "x11_atspi", "kde_wayland", "gnome_wayland")

# canonical name -> (module, class); imported lazily so a missing driver never breaks the others
_DRIVER_CLASSES: dict[str, tuple[str, str]] = {
    "hyprland_atspi": ("kessel.drivers.hyprland_atspi", "HyprlandAtspiDriver"),
    "x11_atspi": ("kessel.drivers.x11_atspi", "X11AtspiDriver"),
    "kde_wayland": ("kessel.drivers.kde_wayland", "KdeWaylandDriver"),
    "gnome_wayland": ("kessel.drivers.gnome_wayland", "GnomeWaylandDriver"),
}

if sys.platform == "win32":  # only selectable where it can run
    DRIVER_ALIASES.update(dict.fromkeys(("windows", "win32", "uia"), "windows_uia"))
    KNOWN_DRIVERS += ("windows_uia",)
    _DRIVER_CLASSES["windows_uia"] = ("kessel.drivers.windows_uia", "WindowsUiaDriver")

_KDE_TOKENS = {"kde", "plasma"}
_GNOME_TOKENS = {"gnome", "ubuntu", "pop", "zorin"}


def resolve_driver_name(name: str) -> str | None:
    """Canonical driver name for an alias or canonical name (case-insensitive); ``None`` if unknown."""
    key = (name or "").strip().lower()
    if key in KNOWN_DRIVERS:
        return key
    return DRIVER_ALIASES.get(key)


def _desktop_tokens(env: Mapping[str, str]) -> set[str]:
    tokens: set[str] = set()
    for var in ("XDG_CURRENT_DESKTOP", "DESKTOP_SESSION"):
        tokens.update(t for t in env.get(var, "").lower().split(":") if t)
    return tokens


def detect_driver_name(env: Mapping[str, str] | None = None) -> str:
    """Pick the driver for the current session from environment variables (``os.environ`` by default)."""
    env = os.environ if env is None else env
    forced = (env.get("KESSEL_DRIVER") or "").strip()
    if forced:
        name = resolve_driver_name(forced)
        if name is None:
            raise ValueError(
                f"Unknown KESSEL_DRIVER {forced!r}; use one of: "
                + ", ".join(sorted({*KNOWN_DRIVERS, *DRIVER_ALIASES}))
            )
        return name
    if sys.platform == "win32":  # an X server variable (WSLg, VcXsrv) does not make this an X11 desktop
        return "windows_uia"
    session = (env.get("XDG_SESSION_TYPE") or "").lower()
    if session == "x11":  # e.g. Hermes Bot Desktop: XDG_SESSION_TYPE=x11 and no WAYLAND_DISPLAY
        return "x11_atspi"
    if env.get("HYPRLAND_INSTANCE_SIGNATURE"):
        return "hyprland_atspi"
    if env.get("WAYLAND_DISPLAY") or session == "wayland":
        tokens = _desktop_tokens(env)
        if tokens & _KDE_TOKENS:
            return "kde_wayland"
        if tokens & _GNOME_TOKENS:
            return "gnome_wayland"
        if "hyprland" in tokens:
            return "hyprland_atspi"
        return "x11_atspi" if env.get("DISPLAY") else "hyprland_atspi"
    return "x11_atspi"  # DISPLAY set, or nothing to go on: X11 is the safest default


def make_driver(name: str | None = None, env: Mapping[str, str] | None = None) -> OSDriver:
    """Instantiate the driver ``name`` (alias or canonical) or the autodetected one."""
    if name:
        canonical = resolve_driver_name(name)
        if canonical is None:
            raise ValueError(f"Unknown driver {name!r}; known drivers: {', '.join(KNOWN_DRIVERS)}")
    else:
        canonical = detect_driver_name(env)
    module, cls = _DRIVER_CLASSES[canonical]
    try:
        mod = importlib.import_module(module)
    except ModuleNotFoundError as e:
        if e.name != module:
            raise
        raise ImportError(f"Driver {canonical!r} is not installed yet: expected module {module}") from e
    try:
        factory = getattr(mod, cls)
    except AttributeError as e:
        raise ImportError(f"Driver {canonical!r} is incomplete: {module} has no {cls}") from e
    return factory()
