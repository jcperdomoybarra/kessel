"""Environment diagnostics for the Hyprland + AT-SPI2 driver. Read-only; never changes the system."""

from __future__ import annotations

import os
import shutil

from ...core.types import DoctorCheck
from ..linux_common.doctor import (  # noqa: F401  (format_doctor stays importable from here)
    check_accessibility_env,
    check_atspi,
    check_pillow,
    check_uinput,
    format_doctor,
)
from .atspi import AtspiClient  # noqa: F401
from .hyprland import HyprlandClient

WAYLAND_TOOLS = ("wtype", "wl-copy", "wl-paste", "grim", "busctl")


def _check_hyprland() -> DoctorCheck:
    sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
    if not sig:
        return DoctorCheck("hyprland_socket", False, "HYPRLAND_INSTANCE_SIGNATURE is not set")
    client = HyprlandClient(sig, timeout=0.5)
    if client.is_available():
        return DoctorCheck("hyprland_socket", True, f"connected to {client.socket_path}")
    return DoctorCheck("hyprland_socket", False, f"cannot talk to {client.socket_path}")


def _check_atspi() -> DoctorCheck:
    return check_atspi(required=True)


def _check_accessibility_env() -> DoctorCheck:
    return check_accessibility_env(required=True)


def _check_tools() -> DoctorCheck:
    missing = [t for t in WAYLAND_TOOLS if shutil.which(t) is None]
    if missing:
        return DoctorCheck("wayland_tools", False, "missing in PATH: " + ", ".join(missing))
    return DoctorCheck("wayland_tools", True, "all present: " + ", ".join(WAYLAND_TOOLS))


def _check_uinput() -> DoctorCheck:
    return check_uinput(required=False)


def _check_pillow() -> DoctorCheck:
    return check_pillow(required=False)


def run_doctor() -> list[DoctorCheck]:
    checks = []
    for fn in (
        _check_hyprland, _check_atspi, _check_accessibility_env,
        _check_tools, _check_uinput, _check_pillow,
    ):
        try:
            checks.append(fn())
        except Exception as e:  # a diagnostic must never crash the doctor
            checks.append(DoctorCheck(fn.__name__.removeprefix("_check_"), False, f"check crashed: {e}"))
    return checks
