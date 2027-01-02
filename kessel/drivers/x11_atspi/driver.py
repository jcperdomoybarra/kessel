"""``X11AtspiDriver``: EWMH windows + AT-SPI2 controls + MPRIS media + XGetImage/XTest visual fallback."""

from __future__ import annotations

import base64

from ...core.driver import OSDriver
from ...core.types import (
    ActionResult,
    DoctorCheck,
    Element,
    MediaState,
    Snapshot,
    Window,
)
from ..linux_common.atspi import AtspiClient
from ..linux_common.atspi_actions import press_atspi
from ..linux_common.atspi_focus import non_text_focus, read_dialog, select_all_keys
from ..linux_common.mpris import MprisClient
from ..linux_common.som import annotate_som_png
from . import input_x11
from .doctor import run_doctor
from .input_x11 import X11Clipboard, XTestClient
from .x11 import X11Client, X11Error, clip_region, detect_x11_occlusion, map_x11_atspi_rect, parse_xid


class X11AtspiDriver(OSDriver):
    name = "x11_atspi"
    reports_modal = True

    def __init__(
        self,
        x11: X11Client | None = None,
        xtest: XTestClient | None = None,
        clipboard: X11Clipboard | None = None,
        atspi: AtspiClient | None = None,
        mpris: MprisClient | None = None,
    ) -> None:
        self.x11 = x11 or X11Client()
        self.xtest = xtest or XTestClient(self.x11)
        self.clipboard = clipboard or X11Clipboard(
            getattr(self.x11, "display", None), getattr(self.x11, "xauthority", None)
        )
        self.atspi = atspi or AtspiClient()
        self.atspi.screen_coords = True  # on X11 AT-SPI screen extents are root window coordinates
        self.mpris = mpris or MprisClient()

    # -- windows -----------------------------------------------------------
    def doctor(self) -> list[DoctorCheck]:
        return run_doctor(self.x11, self.xtest, self.atspi)

    def list_windows(self) -> list[Window]:
        try:
            return self.x11.list_windows()
        except X11Error:
            try:  # no X display reachable: AT-SPI still knows the top-level windows
                return self.atspi.list_accessible_windows()
            except Exception:
                return []

    def move_window(self, window_id: str, workspace: str, *, follow: bool = False) -> ActionResult:
        return self.x11.move_window(window_id, workspace, follow=follow)

    def focus_window(self, window_id: str) -> ActionResult:
        return self.x11.focus_window(window_id)

    def fit_window(self, window_id: str) -> str:
        return self.x11.fit_window(window_id)

    def toggle_maximize(self, window_id: str) -> ActionResult:
        return self.x11.toggle_maximize(window_id)

    def select_all_keys(self, window: Window) -> tuple[str | None, str]:
        return select_all_keys(self.atspi, window)

    def non_text_focus(self, window: Window) -> tuple[str, str] | None:
        return non_text_focus(self.atspi, window)

    def read_dialog(self, window: Window):
        return read_dialog(self.atspi, window)

    def wait_input_handled(self, window: Window) -> None:
        """Returns once the application answers, which it does when it is done with the input just sent."""
        if window.pid > 0:
            self.atspi.window_titles({window.pid})

    def windows_settled(self, window_id: str) -> bool:
        """False while the application has opened or closed a window that X does not show so yet (same
        contract as Hyprland: an application that does not answer AT-SPI is taken as settled)."""
        try:
            windows = self.x11.list_windows()
        except X11Error:
            return True
        pid = next((w.pid for w in windows if w.id == window_id), 0)
        if pid <= 0:
            return True
        titles_fn = getattr(self.atspi, "window_titles", None)
        if not callable(titles_fn):
            return True
        try:
            titles = titles_fn({pid}).get(pid)
        except Exception:
            return True
        return titles is None or len(titles) == sum(w.pid == pid for w in windows)

    def completion_popups(self, window: Window) -> list[tuple[int, int, int, int]]:
        try:
            return self.x11.completion_popups(window.id)
        except (X11Error, ValueError):
            return []

    def _app_popups(self, pid: int) -> list[tuple[int, int, int, int]]:
        try:
            return self.x11.app_popups(pid) if pid > 0 else []
        except X11Error:
            return []

    # -- snapshots ---------------------------------------------------------
    def inspect(
        self, window: Window | None = None, *, seen_only: bool = True, max_elements: int = 200
    ) -> Snapshot:
        try:
            monitors = self.x11.monitors()
            if window is None:
                window = self.x11.active_window()
        except X11Error as e:
            monitors = []
            if window is None:
                return Snapshot(snapshot_id="", window=None, note=f"X11 unavailable: {e}")
        if window is None:
            return Snapshot(snapshot_id="", window=None, note="no focused window")
        read_frame = getattr(self.x11, "frame_extents", None)
        frame = read_frame(window.id) if read_frame else None
        read_csd = getattr(self.x11, "gtk_frame_extents", None)
        csd = read_csd(window.id) if read_csd else None
        snap = self.atspi.inspect_window_mapped(
            window,
            map_rect=lambda ext, wext: map_x11_atspi_rect(ext, wext, window, monitors, frame=frame, csd=csd),
            seen_only=seen_only,
            max_elements=max_elements,
            **({"csd": csd} if csd else {}),
            **({"popups": lambda: self._app_popups(window.pid)} if hasattr(self.x11, "app_popups") else {}),
        )
        if window.rect and window.rect.global_rect:  # captures and coordinates are client pixels, not the frame
            snap.width, snap.height = (int(v) for v in window.rect.global_rect[2:])
        for element in snap.elements:  # fill() needs the window to take focus in foreground
            element.attributes["window_id"] = window.id
        return snap

    def capture_visual(self, window: Window | None = None, *, annotate_som: bool = True) -> Snapshot:
        def fail(note: str) -> Snapshot:
            return Snapshot(snapshot_id="", window=window, mode="vision", note=note)

        try:
            current = self.x11.current_workspace()
            stacking = self.x11.list_windows_stacking() if window is not None else []
            screen_w, screen_h = self.x11.screen_size()
        except X11Error as e:
            return fail(f"X11 unavailable: {e}")

        if window is None:
            region = (0, 0, screen_w, screen_h)
        else:
            live = next((w for w in stacking if w.id == window.id), None)
            if live is None and _is_xid(window.id):
                return fail(f"Window {window.id} no longer exists.")
            target = live or window
            if target.workspace not in (current, "all"):
                return fail(
                    f"Window {window.id} is on workspace '{target.workspace}', which is not visible; "
                    "not capturing (kessel never changes your workspace or focus for a screenshot)."
                )
            if not target.on_screen:
                return fail(
                    f"Window {window.id} is minimized or unmapped; not capturing "
                    "(kessel never changes your workspace or focus for a screenshot)."
                )
            if live is not None and (reason := detect_x11_occlusion(window.id, stacking, current)):
                return Snapshot(  # XGetImage on the rect would return the covering window
                    snapshot_id="", window=window, width=0, height=0, mode="vision",
                    image_b64=None, image_mime=None,
                    note=f"window_occluded: {reason}. Focus the target window or move the covering "
                    "window before visual capture, or use mode='ax'.",
                )
            grect = target.rect.global_rect if target.rect else None
            region = None
            if grect:
                region = clip_region(
                    int(round(grect[0])), int(round(grect[1])), max(1, int(round(grect[2]))),
                    max(1, int(round(grect[3]))), screen_w, screen_h,
                )
            if region is None:
                return fail("Nothing to capture: the window has no on-screen geometry.")

        elements: list[Element] = []
        if annotate_som and window is not None:
            try:  # opaque apps (or NO_AT_BRIDGE=1) expose 0 controls -> clean "vision" capture
                elements = [e for e in self.inspect(window).elements if e.rect and e.rect.global_rect]
            except Exception:  # AT-SPI trouble must never block a screenshot
                elements = []

        ox, oy, width, height = region
        try:
            png = self.x11.grab_region_png(ox, oy, width, height)
        except X11Error as e:
            return fail(f"XGetImage capture failed: {e}")
        use_som = bool(annotate_som and elements)
        if use_som:
            png = annotate_som_png(png, elements, ox, oy)
        return Snapshot(
            snapshot_id="", window=window, elements=elements, width=width, height=height,
            mode="som" if use_som else "vision",
            image_b64=base64.b64encode(png).decode("ascii"), image_mime="image/png",
            note=f"origin={ox},{oy}; size={width}x{height}; 1 PNG px = 1 logical px; global = origin + pixel",
        )

    def verify_element_fresh(self, element: Element) -> tuple[bool, str]:
        fresh, why = self.atspi.verify_fresh(element)
        if fresh and element.attributes.get("pointer_only") and self._under_popup(element):
            return False, "a menu or popover is open over it"
        return fresh, why

    def _under_popup(self, element: Element) -> bool:
        """Would a click on this GTK 4 control hit a popover of its application instead?"""
        box = element.rect.global_rect if element.rect else None
        spot = element.attributes.get("click_at")
        if box is None or spot is None or element.attributes.get("popup"):
            return False
        x, y = box[0] + spot[0] * box[2], box[1] + spot[1] * box[3]
        return any(px <= x < px + pw and py <= y < py + ph
                   for px, py, pw, ph in self._app_popups(self.atspi.pid_of(element.native_ref[0]) or 0))

    def page_texts(self, window: Window) -> list[str]:
        return self.atspi.page_texts(window)

    # -- actions -----------------------------------------------------------
    def press(self, element: Element, *, delivery_mode: str = "background") -> ActionResult:
        return press_atspi(self.atspi, element)

    def fill(
        self, element: Element, text: str, *, submit: bool = False, delivery_mode: str = "background"
    ) -> ActionResult:
        return input_x11.fill_x11(
            self.atspi, self.x11, self.xtest, self.clipboard, element, text,
            submit=submit, delivery_mode=delivery_mode,
            window_id=element.attributes.get("window_id"),
        )

    def keys(self, combo: str, *, delivery_mode: str = "background") -> ActionResult:
        if combo.lower().endswith(("+v", "+insert")):
            self.clipboard.finish()  # a paste now must get the user's clipboard, not the text just typed
        return input_x11.send_keys_x11(self.xtest, combo, delivery_mode=delivery_mode)

    def type_text(self, text: str, *, delivery_mode: str = "background") -> ActionResult:
        return input_x11.type_raw_x11(self.xtest, self.clipboard, text, delivery_mode=delivery_mode)

    def click_xy(
        self, x: float, y: float, *, button: str = "left", click_count: int = 1,
        delivery_mode: str = "foreground",
    ) -> ActionResult:
        return input_x11.click_xy_x11(
            self.xtest, x, y, button=button, click_count=click_count, delivery_mode=delivery_mode
        )

    def scroll(
        self, direction: str, amount: int = 3, *, x: float | None = None, y: float | None = None,
        delivery_mode: str = "foreground",
    ) -> ActionResult:
        return input_x11.scroll_x11(self.xtest, direction, amount, x=x, y=y, delivery_mode=delivery_mode)

    # -- media -------------------------------------------------------------
    def media_status(self) -> list[MediaState]:
        return self.mpris.status()

    def media_control(self, action: str, player: str | None = None) -> ActionResult:
        return self.mpris.control(action, player)


def _is_xid(window_id: str) -> bool:
    try:
        parse_xid(window_id)
    except (ValueError, TypeError):
        return False
    return True
