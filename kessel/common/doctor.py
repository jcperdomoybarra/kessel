"""Platform-neutral doctor output formatting (pure stdlib)."""

from __future__ import annotations

from ..core.types import DoctorCheck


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
