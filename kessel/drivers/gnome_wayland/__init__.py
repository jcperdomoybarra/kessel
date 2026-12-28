"""GNOME (Mutter, Wayland) driver: AT-SPI2 windows (+ optional window-calls) + uinput + MPRIS."""

from .driver import GnomeWaylandDriver

__all__ = ["GnomeWaylandDriver"]
