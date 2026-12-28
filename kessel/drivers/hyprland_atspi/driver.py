"""``HyprlandAtspiDriver``: Hyprland windows + AT-SPI2 controls + MPRIS media + safe Wayland input."""

from __future__ import annotations

from ...core.driver import OSDriver
from ...core.types import (
    ActionResult,
    DoctorCheck,
    Element,
    MediaState,
    Snapshot,
    Window,
)
from ..linux_common.atspi_focus import non_text_focus, read_dialog, select_all_keys
from ..linux_common.wl_keyboard import WlVirtualKeyboard
from . import input_wl, visual
from .atspi import AtspiClient
from .doctor import run_doctor
from .hyprland import HyprlandClient, HyprlandError
from .mpris import MprisClient


class HyprlandAtspiDriver(OSDriver):
    name = "hyprland_atspi"
    reports_modal = True

    def __init__(
        self,
        hypr: HyprlandClient | None = None,
        atspi: AtspiClient | None = None,
        mpris: MprisClient | None = None,
    ) -> None:
        self.hypr = hypr or HyprlandClient()
        self.atspi = atspi or AtspiClient()
        self.mpris = mpris or MprisClient()
        self.keyboard = WlVirtualKeyboard(self.hypr.keyboard_layout)
        self._parents: dict[str, str] = {}  # modal dialog -> the window it was opened from
        self._refused: set[str] = set()  # dialogs known only because the window behind refused the focus

    # -- windows -----------------------------------------------------------
    def doctor(self) -> list[DoctorCheck]:
        return run_doctor()

    def list_windows(self) -> list[Window]:
        windows = self.hypr.list_windows()
        self._mark_modals(windows)
        return windows

    def windows_settled(self, window_id: str) -> bool:
        """False while the application has opened or closed a window that Hyprland does not show so yet. The
        question also waits for the application to finish with the input it was just sent."""
        windows = self.hypr.list_windows()
        pid = next((w.pid for w in windows if w.id == window_id), 0)
        titles = self.atspi.window_titles({pid}).get(pid) if pid > 0 else None
        return titles is None or len(titles) == sum(w.pid == pid for w in windows)

    def _mark_modals(self, windows: list[Window]) -> None:
        """Hyprland does not list which windows are modal: ask the applications that show several windows."""
        apps: dict[int, list[Window]] = {}
        for w in windows:
            if w.pid > 0 and w.on_screen:
                apps.setdefault(w.pid, []).append(w)
        apps = {pid: wins for pid, wins in apps.items() if len(wins) > 1}
        told = self.atspi.window_titles(set(apps)) if apps else {}
        alive = {w.id for w in windows}
        self._refused &= alive
        self._parents = {d: p for d, p in self._parents.items() if d in alive}
        for pid, wins in apps.items():
            titles = told.get(pid, [])
            plain = {t for t, modal in titles if not modal}
            for title in (t for t, modal in titles if modal):
                free = [w for w in wins if not w.modal]
                named = [w for w in free if w.title == title] or [w for w in free if w.title not in plain]
                if named and len(free) > 1:  # a dialog may carry its parent's title: it is the smaller one
                    min(named, key=lambda w: w.rect.w * w.rect.h if w.rect else 0).modal = True
            for w in wins:
                w.modal = w.modal or w.id in self._refused
            self._set_parents(wins)

    def _set_parents(self, wins: list[Window]) -> None:
        """Each modal of one application hangs from the modal below it, the first from the window last used."""
        modals, plain = [w for w in wins if w.modal], [w.id for w in wins if not w.modal]
        if not modals:
            return
        first = modals[0].id
        if self._parents.get(first) not in plain and plain:
            recent = {c.get("address"): c.get("focusHistoryID", 0) for c in self.hypr.clients()} if plain[1:] else {}
            self._parents[first] = min(plain, key=lambda i: recent.get(i, 0))
        for w, below in zip(modals[1:], modals):
            self._parents[w.id] = below.id
        for w in modals:
            w.transient_for = self._parents.get(w.id)

    def move_window(self, window_id: str, workspace: str, *, follow: bool = False) -> ActionResult:
        return self.hypr.move_window(window_id, workspace, follow=follow)

    def close_window(self, window_id: str) -> ActionResult:
        return self.hypr.close_window(window_id)

    def focus_window(self, window_id: str) -> ActionResult:
        """Hyprland answers ``ok`` even when it refuses, which it does for the window behind a modal dialog."""
        res = self.hypr.focus_window(window_id)
        if not res.ok:
            return res
        active = self.hypr.active_window().get("address")
        if not active:
            return res
        clients = self.hypr.clients()
        pid = next((c.get("pid") for c in clients if c.get("address") == window_id), None)
        family = [c for c in clients if pid and c.get("pid") == pid and c.get("address") != window_id]
        if active == window_id:
            self._refused -= {c["address"] for c in family}
            return res
        dialogs = [c for c in family if c.get("floating") and c.get("mapped", True) and not c.get("hidden")]
        if not dialogs:
            return res
        dlg = min(dialogs, key=lambda c: (c["address"] != active, c.get("focusHistoryID", 0)))
        self._refused.add(dlg["address"])
        return ActionResult(
            ok=False, action=res.action, code="modal_dialog_open", data={"window": window_id, "dialog": dlg["address"]},
            message=f"Modal dialog '{dlg.get('title') or '(untitled)'}' ({dlg['address']}) is open in front of window "
                    f"{window_id}, which cannot take the focus; nothing was sent. Use window={dlg['address']}.")

    def fit_window(self, window_id: str) -> str:
        return self.hypr.fit_window(window_id)

    def toggle_maximize(self, window_id: str) -> ActionResult:
        return self.hypr.toggle_maximize(window_id)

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
        try:
            clients, monitors = self.hypr.clients(), self.hypr.monitors()
            if window is None:
                window = next((w for w in self.hypr.list_windows() if w.focused), None)
        except HyprlandError as e:
            clients, monitors = [], []
            if window is None:
                return Snapshot(snapshot_id="", window=None, note=f"Hyprland unavailable: {e}")
        if window is None:
            return Snapshot(snapshot_id="", window=None, note="no focused window")
        hypr_win = next((c for c in clients if c.get("address") == window.id), None)
        snap = self.atspi.inspect_window(
            window, hypr_win, monitors, seen_only=seen_only, max_elements=max_elements
        )
        for element in snap.elements:  # fill() needs the window to take focus in foreground
            element.attributes["window_id"] = window.id
        return snap

    def capture_visual(self, window: Window | None = None, *, annotate_som: bool = True) -> Snapshot:
        elements: list[Element] = []
        if annotate_som and window is not None:
            try:  # opaque apps expose 0 controls -> clean "vision" capture
                elements = [e for e in self.inspect(window).elements if e.rect and e.rect.global_rect]
            except Exception:  # AT-SPI trouble must never block a screenshot
                elements = []
        return visual.capture_screen(
            self.hypr, window, elements=elements, annotate_som=annotate_som
        )

    def verify_element_fresh(self, element: Element) -> tuple[bool, str]:
        return self.atspi.verify_fresh(element)

    def page_texts(self, window: Window) -> list[str]:
        return self.atspi.page_texts(window)

    # -- actions -----------------------------------------------------------
    def press(self, element: Element, *, delivery_mode: str = "background") -> ActionResult:
        return input_wl.press_atspi(self.atspi, element)

    def fill(
        self, element: Element, text: str, *, submit: bool = False, delivery_mode: str = "background"
    ) -> ActionResult:
        return input_wl.fill_atspi(
            self.atspi, self.hypr, element, text,
            submit=submit, delivery_mode=delivery_mode,
            window_id=element.attributes.get("window_id"), keyboard=self.keyboard,
        )

    def keys(self, combo: str, *, delivery_mode: str = "background") -> ActionResult:
        return input_wl.send_keys(combo, delivery_mode=delivery_mode, keyboard=self.keyboard)

    def type_text(self, text: str, *, delivery_mode: str = "background") -> ActionResult:
        return input_wl.type_raw(text, delivery_mode=delivery_mode, keyboard=self.keyboard)

    def click_xy(
        self, x: float, y: float, *, button: str = "left", click_count: int = 1,
        delivery_mode: str = "foreground",
    ) -> ActionResult:
        return visual.click_xy_wl(
            self.hypr, x, y, button=button, click_count=click_count, delivery_mode=delivery_mode
        )

    def scroll(
        self, direction: str, amount: int = 3, *, x: float | None = None, y: float | None = None,
        delivery_mode: str = "foreground",
    ) -> ActionResult:
        return visual.scroll_wl(
            self.hypr, direction, amount, x=x, y=y, delivery_mode=delivery_mode
        )

    # -- media -------------------------------------------------------------
    def media_status(self) -> list[MediaState]:
        return self.mpris.status()

    def media_control(self, action: str, player: str | None = None) -> ActionResult:
        return self.mpris.control(action, player)
