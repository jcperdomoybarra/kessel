"""Environment diagnostics for the X11 + AT-SPI2 driver. Read-only; never changes the system.

Only the X display and the XTEST extension are required: AT-SPI2 is optional on X11 because the
visual fallback (``XGetImage`` + XTest) still works, e.g. on the Hermes Bot Screen (``NO_AT_BRIDGE=1``).
"""

from __future__ import annotations

import os

from ...core.types import DoctorCheck
from ..linux_common.atspi import AtspiClient
from ..linux_common.doctor import (  # noqa: F401  (format_doctor stays importable from here)
    check_accessibility_env,
    check_pillow,
    format_doctor,
)
from .input_x11 import XTestClient
from .x11 import X11Client

VISUAL_HINT = "the visual fallback (XGetImage + XTest) is used instead"


def run_doctor(
    x11: X11Client | None = None, xtest: XTestClient | None = None, atspi: AtspiClient | None = None
) -> list[DoctorCheck]:
    x11 = x11 or X11Client()
    xtest = xtest or XTestClient(x11)

    def x11_display() -> DoctorCheck:
        ok, detail = x11.is_available()
        return DoctorCheck("x11_display", ok, detail)

    def xtest_extension() -> DoctorCheck:
        ok, detail = xtest.is_available()
        return DoctorCheck("xtest_extension", ok, detail)

    def ewmh_wm() -> DoctorCheck:
        name = x11.wm_name()
        if name:
            return DoctorCheck("ewmh_wm", True, f"EWMH window manager: {name}", required=False)
        return DoctorCheck(
            "ewmh_wm", False, "no EWMH window manager detected (focus/move_window need one)", required=False
        )

    def atspi_bus() -> DoctorCheck:
        ok, detail = (atspi or AtspiClient()).is_available()
        if not ok:
            detail = f"{detail}; optional on X11: {VISUAL_HINT}"
        return DoctorCheck("atspi_bus", ok, detail, required=False)

    def accessibility_env() -> DoctorCheck:
        if os.environ.get("NO_AT_BRIDGE") == "1":
            return DoctorCheck(
                "accessibility_env", False,
                f"NO_AT_BRIDGE=1: apps will not expose AT-SPI2 controls; {VISUAL_HINT}", required=False,
            )
        return check_accessibility_env(required=False)

    def pillow() -> DoctorCheck:
        return check_pillow(required=False)

    checks = []
    for fn in (x11_display, xtest_extension, ewmh_wm, atspi_bus, accessibility_env, pillow):
        try:
            checks.append(fn())
        except Exception as e:  # a diagnostic must never crash the doctor
            required = fn.__name__ in ("x11_display", "xtest_extension")
            checks.append(DoctorCheck(fn.__name__, False, f"check crashed: {e}", required=required))
    return checks
