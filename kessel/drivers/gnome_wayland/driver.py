"""``GnomeWaylandDriver``: AT-SPI2 windows (+ optional ``window-calls``) + gnome-screenshot + uinput + MPRIS.

*Unit-tested, pending live QA on a real GNOME session.* Zero-setup mode lists windows through AT-SPI2
only; if the ``window-calls`` extension is on D-Bus it is used automatically (opaque windows, focus,
workspace moves). No daemon, no mandatory extension; ``/dev/uinput`` devices live inside a ``with``.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from typing import Callable

from ...core.driver import OSDriver
from ...core.types import ActionResult, DoctorCheck, Element, MediaState, Snapshot, Window
from ..linux_common import wayland_input as wl
from ..linux_common.atspi import AtspiClient
from ..linux_common.atspi_actions import press_atspi
from ..linux_common.atspi_focus import non_text_focus, read_dialog, select_all_keys
from ..linux_common.doctor import check_pillow, check_uinput
from ..linux_common.mpris import MprisClient
from ..linux_common.uinput import UinputAbsPointer, UinputKeyboard
from .mutter import MutterClient


def gnome_screenshot_capture() -> bytes:
    """Full-desktop PNG from ``gnome-screenshot -f <tmp>``; the temp file is always deleted."""
    fd, path = tempfile.mkstemp(prefix="kessel-shot-", suffix=".png")
    os.close(fd)
    try:
        if wl.run(["gnome-screenshot", "-f", path], timeout=8.0)[0] != 0:
            raise wl.CaptureError("gnome-screenshot is not installed or failed")
        with open(path, "rb") as f:
            png = f.read()
        if not png:
            raise wl.CaptureError("gnome-screenshot wrote an empty file")
        return png
    except OSError as e:
        raise wl.CaptureError(str(e)) from e
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


class GnomeWaylandDriver(OSDriver):
    name = "gnome_wayland"

    def __init__(
        self,
        mutter: MutterClient | None = None,
        atspi: AtspiClient | None = None,
        mpris: MprisClient | None = None,
        abs_pointer_factory: Callable[[], object] | None = None,
        keyboard_factory: Callable[[], object] | None = None,
        capture_runner: Callable[[], bytes] | None = None,
    ) -> None:
        self.mutter = mutter or MutterClient()
        self.atspi = atspi or AtspiClient()
        self.mpris = mpris or MprisClient()
        self.abs_pointer_factory = abs_pointer_factory or UinputAbsPointer
        self.keyboard_factory = keyboard_factory or UinputKeyboard
        self.capture_runner = capture_runner or gnome_screenshot_capture

    # -- windows -----------------------------------------------------------
    def doctor(self) -> list[DoctorCheck]:
        def wayland_session() -> DoctorCheck:
            session = os.environ.get("XDG_SESSION_TYPE", "").lower()
            display = os.environ.get("WAYLAND_DISPLAY", "")
            if session == "wayland" or display:
                return DoctorCheck("wayland_session", True, f"Wayland session ({display or 'XDG_SESSION_TYPE=wayland'})")
            return DoctorCheck("wayland_session", False, "not a Wayland session (use the x11_atspi driver on X11)")

        def atspi_bus() -> DoctorCheck:
            ok, detail = self.atspi.is_available()
            return DoctorCheck("atspi_bus", ok, detail)

        def gnome_window_calls() -> DoctorCheck:
            if self.mutter.has_window_calls():
                return DoctorCheck(
                    "gnome_window_calls", True,
                    "window-calls extension found: full mode (opaque windows, focus, workspace moves)",
                    required=False,
                )
            return DoctorCheck(
                "gnome_window_calls", False,
                "window-calls extension not installed: zero-setup mode, windows come from AT-SPI2 only "
                "(no opaque windows, no move_window; install 'window-calls' for full mode)",
                required=False,
            )

        def gnome_screenshot() -> DoctorCheck:
            if shutil.which("gnome-screenshot"):
                return DoctorCheck("gnome_screenshot", True, "gnome-screenshot found", required=False)
            return DoctorCheck(
                "gnome_screenshot", False, "gnome-screenshot not installed (needed for visual capture)", required=False
            )

        checks: list[DoctorCheck] = []
        for fn, required in (
            (wayland_session, True), (atspi_bus, True), (gnome_window_calls, False),
            (lambda: check_uinput(required=False), False), (gnome_screenshot, False),
            (lambda: check_pillow(required=False), False),
        ):
            try:
                checks.append(fn())
            except Exception as e:  # a diagnostic must never crash the doctor
                checks.append(DoctorCheck(getattr(fn, "__name__", "check"), False, f"check crashed: {e}", required=required))
        return checks

    def list_windows(self) -> list[Window]:
        try:
            return self.mutter.list_windows(self.atspi)
        except Exception:  # no AT-SPI bus and no extension: nothing to list
            return []

    def move_window(self, window_id: str, workspace: str, *, follow: bool = False) -> ActionResult:
        return self.mutter.move_window(window_id, workspace, follow=follow)

    def focus_window(self, window_id: str) -> ActionResult:
        return self.mutter.focus_window(window_id, self.atspi)

    def close_window(self, window_id: str) -> ActionResult:
        if self.mutter.has_window_calls() and str(window_id).isdigit():
            return self.mutter.close_window(window_id)
        # window-calls is optional: without it (or for an AT-SPI-only id) use the keyboard fallback.
        focused = self.focus_window(window_id)
        if not focused.ok:
            return focused
        res = self.keys("alt+f4", delivery_mode="foreground")
        if res.ok:
            res.action = "close_window"
        return res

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
            window = next((w for w in self.list_windows() if w.focused), None)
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
        return wl.capture_snapshot(window, self.mutter.desktop_box(), self.capture_runner, elements, annotate_som)

    def verify_element_fresh(self, element: Element) -> tuple[bool, str]:
        return self.atspi.verify_fresh(element)

    def page_texts(self, window: Window) -> list[str]:
        return self.atspi.page_texts(window)

    # -- actions -----------------------------------------------------------
    def _active_check(self, obj: tuple[str, str]) -> bool | None:
        """Window-level focus check, only possible when ``window-calls`` reports the focused window."""
        if not self.mutter.has_window_calls():
            return None
        active = next((w for w in self.mutter.list_windows(self.atspi) if w.focused), None)
        return wl.active_window_matches(self.atspi, obj, active)

    def press(self, element: Element, *, delivery_mode: str = "background") -> ActionResult:
        return press_atspi(self.atspi, element)

    def fill(
        self, element: Element, text: str, *, submit: bool = False, delivery_mode: str = "background"
    ) -> ActionResult:
        return wl.fill(
            self.atspi, element, text, submit=submit, delivery_mode=delivery_mode,
            window_id=element.attributes.get("window_id"), keyboard_factory=self.keyboard_factory,
            focus_window=self.focus_window, active_check=self._active_check,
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
            self.abs_pointer_factory, self.mutter.desktop_box, x, y,
            button=button, click_count=click_count, delivery_mode=delivery_mode,
        )

    def scroll(
        self, direction: str, amount: int = 3, *, x: float | None = None, y: float | None = None,
        delivery_mode: str = "foreground",
    ) -> ActionResult:
        return wl.scroll(
            self.abs_pointer_factory, self.mutter.desktop_box, direction, amount, x=x, y=y,
            delivery_mode=delivery_mode,
        )

    # -- media -------------------------------------------------------------
    def media_status(self) -> list[MediaState]:
        return self.mpris.status()

    def media_control(self, action: str, player: str | None = None) -> ActionResult:
        return self.mpris.control(action, player)
