"""Generic X11 driver (XFCE, Cinnamon, MATE, GNOME/KDE on X11, i3, Openbox, Hermes Bot Screen):
EWMH windows via ``libX11`` + AT-SPI2 controls + MPRIS media + ``XGetImage``/XTest visual fallback."""

from .driver import X11AtspiDriver

__all__ = ["X11AtspiDriver"]
