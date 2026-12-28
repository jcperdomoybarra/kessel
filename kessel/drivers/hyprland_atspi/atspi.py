"""Hyprland flavour of the AT-SPI2 reader: shared client + Hyprland rect mapping.

Every public (and test-visible private) symbol of the old module is re-exported from
:mod:`kessel.drivers.linux_common.atspi`.
"""

from __future__ import annotations

from ...core.types import Snapshot, Window
from ..linux_common.atspi import (  # noqa: F401  (re-exports)
    A,
    BUDGET,
    CAREFUL_APPS,
    EDITABLE_ROLES,
    GLIB_ERRORS,
    ROLE_APPLICATION,
    ROLE_NAMES,
    ROLE_TABLE,
    ROOT,
    STATE_ACTIVE,
    STATE_SHOWING,
    WIDE_NODE,
    Gio,
    GLib,
    _left_ms,
    _timed_out,
    canonical_role,
    default_map_atspi_rect,
    same_title,
    should_walk_carefully,
)
from ..linux_common.atspi import AtspiClient as _CommonAtspiClient
from .hyprland import map_atspi_rect


class AtspiClient(_CommonAtspiClient):
    def inspect_window(
        self,
        window: Window,
        hypr_win: dict | None,
        monitors: list[dict],
        *,
        seen_only: bool = True,
        max_elements: int = 200,
    ) -> Snapshot:
        return self.inspect_window_mapped(
            window,
            map_rect=lambda ext, wext: map_atspi_rect(ext, wext, hypr_win, monitors),
            seen_only=seen_only,
            max_elements=max_elements,
        )
