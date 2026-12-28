"""Compositor-independent environment checks. Read-only; never changes the system."""

from __future__ import annotations

import glob
import importlib.util
import os

from ...core.types import DoctorCheck
from .atspi import AtspiClient


def check_atspi(required: bool = True) -> DoctorCheck:
    ok, detail = AtspiClient().is_available()
    return DoctorCheck("atspi_bus", ok, detail, required=required)


def check_accessibility_env(required: bool = True) -> DoctorCheck:
    if os.environ.get("ACCESSIBILITY_ENABLED") == "1":
        return DoctorCheck("accessibility_env", True, "ACCESSIBILITY_ENABLED=1 in environment", required=required)
    pattern = os.path.expanduser("~/.config/environment.d/*.conf")
    for path in sorted(glob.glob(pattern)):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                if any(
                    line.split("#", 1)[0].replace(" ", "").strip().startswith("ACCESSIBILITY_ENABLED=1")
                    for line in f
                ):
                    return DoctorCheck(
                        "accessibility_env", True, f"ACCESSIBILITY_ENABLED=1 in {path}", required=required
                    )
        except OSError:
            continue
    return DoctorCheck(
        "accessibility_env", False,
        "ACCESSIBILITY_ENABLED=1 not found in environment nor ~/.config/environment.d/",
        required=required,
    )


def check_uinput(required: bool = False) -> DoctorCheck:
    path = "/dev/uinput"
    if not os.path.exists(path):
        return DoctorCheck("uinput_access", False, f"{path} does not exist", required=required)
    if os.access(path, os.R_OK | os.W_OK):
        return DoctorCheck("uinput_access", True, f"{path} readable and writable", required=required)
    return DoctorCheck(
        "uinput_access", False,
        f"no read/write access to {path} (only needed for the visual fallback)", required=required,
    )


def check_pillow(required: bool = False) -> DoctorCheck:
    if importlib.util.find_spec("PIL") is not None:
        return DoctorCheck("pillow", True, "PIL importable", required=required)
    return DoctorCheck("pillow", False, "PIL not installed (only needed for visual SoM)", required=required)


def format_doctor(checks: list[DoctorCheck]) -> str:
    lines = []
    for c in checks:
        mark = "ok  " if c.ok else ("FAIL" if c.required else "warn")
        lines.append(f"[{mark}] {c.name}: {c.detail}")
    failed = sum(1 for c in checks if not c.ok and c.required)
    warned = sum(1 for c in checks if not c.ok and not c.required)
    lines.append("")
    lines.append(
        "All required checks passed." if not failed else f"{failed} required check(s) failed."
        + (f" {warned} warning(s)." if warned else "")
    )
    if not failed and warned:
        lines[-1] += f" {warned} warning(s)."
    return "\n".join(lines)
