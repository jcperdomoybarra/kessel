"""Window-versus-screen arithmetic. Boxes are ``(x, y, w, h)`` in global pixels."""
from __future__ import annotations

Box = tuple[float, float, float, float]

SLACK = 2  # px: borders and rounding, not worth a move


def _overlap(a: Box, b: Box) -> float:
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return max(0.0, w) * max(0.0, h)


def off_screen(box: Box, monitors: list[Box]) -> bool:
    """Is part of ``box`` on no monitor at all? (Monitors are assumed not to overlap.)"""
    inner = (box[0] + SLACK, box[1] + SLACK, box[2] - 2 * SLACK, box[3] - 2 * SLACK)
    if not monitors or inner[2] <= 0 or inner[3] <= 0:
        return False
    return sum(_overlap(inner, m) for m in monitors) < inner[2] * inner[3]


def best_monitor(box: Box, monitors: list[Box]) -> int:
    """Index of the monitor showing most of ``box`` (the first one if it shows on none)."""
    return max(range(len(monitors)), key=lambda i: _overlap(box, monitors[i]))


def fit_box(box: Box, area: Box) -> Box:
    """``box`` moved (and only if too large, shrunk) so that it lies inside ``area``."""
    x, y, w, h = box
    w, h = min(w, area[2]), min(h, area[3])
    return (min(max(x, area[0]), area[0] + area[2] - w), min(max(y, area[1]), area[1] + area[3] - h), w, h)


MOVED = "warning: part of the window was outside the screen; moved it inside"
STUCK = "warning: part of the window is outside the screen and it could not be moved"
TILED = "warning: part of the window is outside the screen (tiled window, left where it is)"
