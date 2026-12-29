"""``KdeWaylandDriver``: KWin 6 windows (ephemeral scripts) + AT-SPI2 + spectacle + uinput + MPRIS.

*Unit-tested, pending live QA on a real Plasma session.* No daemon and no mandatory extension: KWin
scripts are loaded and unloaded per call, ``spectacle`` writes the PNG to stdout, ``/dev/uinput``
devices exist only inside a ``with`` block.
"""

from __future__ import annotations

import shutil
from typing import Callable

from ...core.driver import OSDriver
from ...core.types import ActionResult, DoctorCheck, Element, MediaState, Snapshot, Window
from ..linux_common import wayland_input as wl
from ..linux_common.atspi import AtspiClient
from ..linux_common.atspi_actions import press_atspi
from ..linux_common.atspi_focus import non_text_focus, read_dialog, select_all_keys
from ..linux_common.doctor import check_accessibility_env, check_pillow, check_uinput
from ..linux_common.mpris import MprisClient
from ..linux_common.uinput import UinputAbsPointer, UinputKeyboard
from .kwin import KWinClient, KWinError

SPECTACLE_ARGS = ["spectacle", "-b", "-n", "-f", "-o", "-"]


def spectacle_capture() -> bytes:
    """Full-desktop PNG straight from ``spectacle`` (background, no notification, stdout)."""
    png = wl.run_binary(SPECTACLE_ARGS)
    if png is None:
        raise wl.CaptureError("spectacle is not installed or failed (install the 'spectacle' package)")
    return png


class KdeWaylandDriver(OSDriver):
    name = "kde_wayland"

    def __init__(
        self,
        kwin: KWinClient | None = None,
        atspi: AtspiClient | None = None,
        mpris: MprisClient | None = None,
        abs_pointer_factory: Callable[[], object] | None = None,
        keyboard_factory: Callable[[], object] | None = None,
        capture_runner: Callable[[], bytes] | None = None,
    ) -> None:
        self.kwin = kwin or KWinClient()
        self.atspi = atspi or AtspiClient()
        self.mpris = mpris or MprisClient()
        self.abs_pointer_factory = abs_pointer_factory or UinputAbsPointer
        self.keyboard_factory = keyboard_factory or UinputKeyboard
        self.capture_runner = capture_runner or spectacle_capture

    # -- windows -----------------------------------------------------------
    def doctor(self) -> list[DoctorCheck]:
        def kwin_dbus() -> DoctorCheck:
            ok, detail = self.kwin.is_available()
            return DoctorCheck("kwin_dbus", ok, detail)

        def atspi_bus() -> DoctorCheck:
            ok, detail = self.atspi.is_available()
            return DoctorCheck("atspi_bus", ok, detail)

        def spectacle() -> DoctorCheck:
            if shutil.which("spectacle"):
                return DoctorCheck("spectacle", True, "spectacle found", required=False)
            return DoctorCheck(
                "spectacle", False, "spectacle not installed (needed for visual capture)", required=False
            )

        checks: list[DoctorCheck] = []
        for fn, required in (
            (kwin_dbus, True), (atspi_bus, True),
            (lambda: check_accessibility_env(required=False), False),
            (lambda: check_uinput(required=False), False),
            (spectacle, False),
            (lambda: check_pillow(required=False), False),
        ):
            try:
                checks.append(fn())
            except Exception as e:  # a diagnostic must never crash the doctor
                checks.append(DoctorCheck(getattr(fn, "__name__", "check"), False, f"check crashed: {e}", required=required))
        return checks

    def list_windows(self) -> list[Window]:
        try:
            return self.kwin.list_windows()
        except KWinError:
            try:  # no KWin scripting: AT-SPI2 still knows the top-level windows
                return self.atspi.list_accessible_windows()
            except Exception:
                return []

    def move_window(self, window_id: str, workspace: str, *, follow: bool = False) -> ActionResult:
        return self.kwin.move_window(window_id, workspace, follow=follow)

    def focus_window(self, window_id: str) -> ActionResult:
        return self.kwin.focus_window(window_id)

    def close_window(self, window_id: str) -> ActionResult:
        return self.kwin.close_window(window_id)

    def select_all_keys(self, window: Window) -> tuple[str | None, str]:
        return select_all_keys(self.atspi, window)

    def non_text_focus(self, window: Window) -> tuple[str, str] | None:
        return non_text_focus(self.atspi, window)

    def read_dialog(self, window: Window):
        return read_dialog(self.atspi, window)

    # -- snapshots ---------------------------------------------------------
    def inspect(
        self, window: Window | None = None, *, seen_only: bool = True, max_elements: int = 200
    ) -> Snapshot:
        if window is None:
            try:
                window = self.kwin.active_window()
            except KWinError as e:
                return Snapshot(snapshot_id="", window=None, note=f"KWin unavailable: {e}")
        if window is None:
            return Snapshot(snapshot_id="", window=None, note="no focused window")
        snap = self.atspi.inspect_window_mapped(window, seen_only=seen_only, max_elements=max_elements)
        for element in snap.elements:  # fill() needs the window to take focus in foreground
            element.attributes["window_id"] = window.id
        return snap

    def capture_visual(self, window: Window | None = None, *, annotate_som: bool = True) -> Snapshot:
        elements: list[Element] = []
        if annotate_som and window is not None and window.on_screen:
            try:  # opaque apps expose 0 controls -> clean "vision" capture
                elements = [e for e in self.inspect(window).elements if e.rect and e.rect.global_rect]
            except Exception:  # AT-SPI trouble must never block a screenshot
                elements = []
        return wl.capture_snapshot(window, self._box(), self.capture_runner, elements, annotate_som)

    def verify_element_fresh(self, element: Element) -> tuple[bool, str]:
        return self.atspi.verify_fresh(element)

    def page_texts(self, window: Window) -> list[str]:
        return self.atspi.page_texts(window)

    # -- actions -----------------------------------------------------------
    def _box(self) -> tuple[float, float, float, float]:
        try:
            return self.kwin.desktop_box()
        except KWinError:
            return (0.0, 0.0, 1920.0, 1080.0)

    def _active_check(self, obj: tuple[str, str]) -> bool | None:
        try:
            active = self.kwin.active_window()
        except KWinError:
            return None
        return wl.active_window_matches(self.atspi, obj, active)

    def press(self, element: Element, *, delivery_mode: str = "background") -> ActionResult:
        return press_atspi(self.atspi, element)

    def fill(
        self, element: Element, text: str, *, submit: bool = False, delivery_mode: str = "background"
    ) -> ActionResult:
        return wl.fill(
            self.atspi, element, text, submit=submit, delivery_mode=delivery_mode,
            window_id=element.attributes.get("window_id"), keyboard_factory=self.keyboard_factory,
            focus_window=self.kwin.focus_window, active_check=self._active_check,
        )

    def keys(self, combo: str, *, delivery_mode: str = "background") -> ActionResult:
        return wl.send_keys(self.keyboard_factory, combo, delivery_mode=delivery_mode)

    def type_text(self, text: str, *, delivery_mode: str = "background") -> ActionResult:
        return wl.type_raw(self.keyboard_factory, text, delivery_mode=delivery_mode)

    def click_xy(
        self, x: float, y: float, *, button: str = "left", click_count: int = 1,
        delivery_mode: str = "foreground",
    ) -> ActionResult:
        return wl.click_xy(
            self.abs_pointer_factory, self._box, x, y,
            button=button, click_count=click_count, delivery_mode=delivery_mode,
        )

    def scroll(
        self, direction: str, amount: int = 3, *, x: float | None = None, y: float | None = None,
        delivery_mode: str = "foreground",
    ) -> ActionResult:
        return wl.scroll(
            self.abs_pointer_factory, self._box, direction, amount, x=x, y=y, delivery_mode=delivery_mode
        )

    # -- media -------------------------------------------------------------
    def media_status(self) -> list[MediaState]:
        return self.mpris.status()

    def media_control(self, action: str, player: str | None = None) -> ActionResult:
        return self.mpris.control(action, player)
