"""High-level engine applying the safety pipeline on top of an OSDriver."""

from __future__ import annotations

from typing import Callable

from .cdp import CdpClient
from .driver import OSDriver
from .hooks import HookRegistry
from .safety import (
    InputInterruptedError,
    RiskGuard,
    SnapshotStore,
    StaleElementError,
    activation_key,
    check_input_fence,
    is_answer,
    judged_by_screen,
)
from .types import (
    ActionResult,
    DoctorCheck,
    Element,
    MediaState,
    Rect,
    Snapshot,
    Window,
)

Fence = Callable[[], None] | None

VISUAL_FALLBACK_NOTE = (
    "The app did not expose accessible controls; a visual capture was used instead."
)
# ``verify_element_fresh`` reason for a D-Bus timeout: the element may well be there, so never look for it elsewhere
APP_UNRESPONSIVE = "the app is not answering"


def _fail(action: str, code: str, message: str, delivery_mode: str = "background") -> ActionResult:
    return ActionResult(
        ok=False, action=action, code=code, message=message, delivery_mode=delivery_mode
    )


def _modal_blocks(modal: Window, target: Window, by_id: dict[str, Window], order: dict[str, int]) -> bool:
    if modal.transient_for:  # a modal dialog blocks its parent and the parent's parents
        parent, seen = modal.transient_for, set()
        while parent and parent not in seen:
            if parent == target.id:
                return True
            seen.add(parent)
            parent = by_id[parent].transient_for if parent in by_id else None
        return False
    # no parent: it blocks its process's windows (two such modals: only the upper one blocks the lower)
    return modal.pid > 0 and modal.pid == target.pid and (not target.modal or order[modal.id] > order[target.id])


def find_blocking_modal(windows: list[Window], window_id: str) -> Window | None:
    """The topmost visible modal window blocking ``window_id`` (``windows`` bottom-to-top), following
    dialogs of dialogs to the deepest one. None when nothing blocks it."""
    by_id = {w.id: w for w in windows}
    order = {w.id: i for i, w in enumerate(windows)}
    target, blocker, seen = by_id.get(window_id), None, {window_id}
    while target is not None:
        target = next((m for m in reversed(windows) if m.id not in seen and m.modal and m.on_screen
                       and _modal_blocks(m, target, by_id, order)), None)
        if target is not None:
            seen.add(target.id)
            blocker = target
    return blocker


class KesselEngine:
    def __init__(
        self,
        driver: OSDriver,
        risk_guard: RiskGuard | None = None,
        hooks: HookRegistry | None = None,
        snapshots: SnapshotStore | None = None,
        cdp: CdpClient | None = None,
    ) -> None:
        self.driver = driver
        self.cdp = cdp or CdpClient()
        self.risk_guard = risk_guard or RiskGuard()
        self.hooks = hooks or HookRegistry()
        self.snapshots = snapshots or SnapshotStore()
        self.secret_prompt: str = ""  # window class of a password prompt a launch saw open

    # -- windows ---------------------------------------------------------

    @staticmethod
    def is_cdp_element(element: Element) -> bool:
        return element.attributes.get("backend") == "cdp"

    def doctor(self) -> list[DoctorCheck]:
        return [*self.driver.doctor(), self._cdp_check()]

    def _cdp_check(self) -> DoctorCheck:
        st = self.cdp.status()
        if not st["enabled"]:
            return DoctorCheck("cdp", True, "disabled (default; opt-in via kessel cdp on)", required=False)
        addr = f"{st['host']}:{st['port']}"
        if st["reachable"]:
            return DoctorCheck("cdp", True, f"enabled ({addr}, {st['tabs']} tabs)", required=False)
        return DoctorCheck(
            "cdp", False, f"enabled but {addr} is not reachable (run kessel cdp launch)", required=False
        )

    def list_windows(self) -> list[Window]:
        return self.driver.list_windows()

    @property
    def reports_modal(self) -> bool:
        return getattr(self.driver, "reports_modal", False) is True

    @property
    def close_prompt_before_close(self) -> bool:
        return getattr(self.driver, "close_prompt_before_close", False) is True

    def is_dialog(self, window: Window | None) -> bool:
        """False where the driver does not report modality."""
        return self.reports_modal and window is not None and bool(window.modal or window.transient_for)

    def blocking_modal(self, window_id: str | None) -> Window | None:
        """Always None, without listing windows, for drivers that do not report modality."""
        if window_id is None or not self.reports_modal:
            return None
        return find_blocking_modal(self.driver.list_windows(), window_id)

    def resolve_window(self, query: str | int | None = None) -> Window | None:
        """Match by exact id, pid, app name or title substring (case-insensitive)."""
        windows = self.driver.list_windows()
        if query is None:
            return next((w for w in windows if w.focused), None)
        text = str(query)
        for w in windows:
            if w.id == text:
                return w
        if text.isdigit():
            for w in windows:
                if w.pid == int(text):
                    return w
        lowered = text.casefold()
        # several windows of one app (two Chrome instances): the focused, then a visible one beats a
        # minimized one; ties keep the driver's order
        rank = lambda w: (not w.focused, not w.on_screen)  # noqa: E731
        apps = [w for w in windows if w.app.casefold() == lowered]
        if apps:
            return min(apps, key=rank)
        titled = [w for w in windows if lowered in w.title.casefold()]
        return min(titled, key=rank) if titled else None

    def _require_window(
        self, action: str, query: str | int
    ) -> tuple[Window | None, ActionResult | None]:
        window = self.resolve_window(query)
        if window is None:
            return None, _fail(action, "window_not_found", f"No window matches '{query}'.")
        return window, None

    def move_window(
        self, window_query: str | int, workspace: str, *, follow: bool = False
    ) -> ActionResult:
        window, err = self._require_window("move_window", window_query)
        if err:
            return err
        return self.driver.move_window(window.id, workspace, follow=follow)

    def focus_window(self, window_query: str | int) -> ActionResult:
        window, err = self._require_window("focus_window", window_query)
        if err:
            return err
        return self.driver.focus_window(window.id)

    def close_window(self, window_query: str | int) -> ActionResult:
        """Ask the window manager to close the window; drivers without a native close get ``Alt+F4``."""
        window, err = self._require_window("close_window", window_query)
        if err:
            return err
        native = getattr(self.driver, "close_window", None)
        if callable(native):
            return native(window.id)
        focused = self.driver.focus_window(window.id)
        if not focused.ok:
            return focused
        res = self.driver.keys("alt+f4", delivery_mode="foreground")
        if res.ok:
            res.action = "close_window"
        return res

    def select_all_keys(self, window: Window) -> tuple[str | None, str]:
        """``(combo, "")`` that selects all in ``window``, or ``(None, why it cannot be known)``."""
        fn = getattr(self.driver, "select_all_keys", None)
        return fn(window) if callable(fn) else ("ctrl+a", "")

    def wait_input_handled(self, window: Window) -> None:
        """Wait for the application to answer after the input just sent, where the driver can tell."""
        if callable(fn := getattr(self.driver, "wait_input_handled", None)):
            fn(window)

    def typing_warning(self, window: Window | None) -> str:
        """What to add to a "typed" message when the focused control of ``window`` takes no text, else ``""``."""
        fn = getattr(self.driver, "non_text_focus", None)
        found = fn(window) if window is not None and callable(fn) else None
        if not found:
            return ""
        role, name = found
        return f"; warning: the focused control is {role}{f' {name!r}' if name else ''}, not a text field"

    def _read_dialog(self, window: Window) -> tuple[list, bool, list[str]] | None:
        fn = getattr(self.driver, "read_dialog", None)
        return fn(window) if callable(fn) else None

    def dialog_texts(self, window: Window) -> list[str]:
        """What a dialog says (its question), empty where it cannot be read."""
        found = self._read_dialog(window)
        return found[2] if found else []

    def page_texts(self, window: Window, *, thorough: bool = False) -> list[str]:
        """The visible text of a web page in ``window`` that its controls do not carry. CDP answers when it
        can; ``thorough`` adds the driver's text too (it sees cross-origin frames), for the risk checks."""
        texts = self.cdp.page_texts(window) or []
        if texts and not thorough:
            return texts
        fn = getattr(self.driver, "page_texts", None)
        return [*texts, *(fn(window) if callable(fn) else [])]

    def activation_gate(
        self, action: str, what: str, key: str, window: Window | None, delivery_mode: str, **how: bool
    ) -> ActionResult | None:
        """The refusal when ``key`` (see ``activation_key``) would activate a destructive button of a dialog.
        ``window``: where the keys go, the focused one if not given. Nothing is read unless it is a dialog."""
        if not key or delivery_mode != "foreground" or self.risk_guard.mode != "enforce" or not self.reports_modal:
            return None
        window = window or self.resolve_window(None)
        if not self.is_dialog(window) or (found := self._read_dialog(window)) is None:
            return None
        buttons, focused, texts = found
        reason = self.risk_guard.check_activation(key, buttons, focused=focused,
                                                  screen=[window.title, *texts], **how)
        if not reason:
            return None
        return _fail(action, "confirmation_required",
                     f"{what} {reason}. It was not sent. Ask the user and retry with confirmed=True.", delivery_mode)

    def typing_gate(
        self, text: str, window: Window | None, delivery_mode: str, *, submit: bool = False
    ) -> ActionResult | None:
        """``activation_gate`` for typing: a space activates a focused button, ``submit`` presses Enter after."""
        err = None
        if " " in text:
            err = self.activation_gate("type_text", "typing a space", "space", window, delivery_mode,
                                       known_only=True)
        if err is None and submit:
            err = self.activation_gate("type_text", "pressing Enter after the text", "enter", window, delivery_mode)
        return err

    def completion_popups(self, window: Window) -> list[tuple[int, int, int, int]]:
        """Root rects of the completion popups open over ``window``; empty where the driver cannot list them."""
        fn = getattr(self.driver, "completion_popups", None)
        return fn(window) if callable(fn) else []

    def fit_window(self, window_id: str) -> str:
        """Keep a window Kessel is about to use inside the screen; returns a warning, or ``""``."""
        fit = getattr(self.driver, "fit_window", None)
        return fit(window_id) if callable(fit) else ""

    def toggle_maximize(self, window_query: str | int) -> ActionResult:
        window, err = self._require_window("toggle_maximize", window_query)
        if err:
            return err
        return self.driver.toggle_maximize(window.id)

    # -- snapshots -------------------------------------------------------

    def inspect(
        self,
        window_query: str | int | None = None,
        *,
        seen_only: bool = True,
        max_elements: int = 200,
        fallback_visual: bool = True,
    ) -> Snapshot:
        window = self.resolve_window(window_query)
        if window is not None and self.cdp.is_enabled() and self.cdp.is_browser_window(window):
            cdp_snap = self.cdp.inspect_window(window, seen_only=seen_only, max_elements=max_elements)
            if cdp_snap is not None and cdp_snap.elements:
                return self.snapshots.register(cdp_snap)
        snapshot = self.driver.inspect(
            window, seen_only=seen_only, max_elements=max_elements
        )
        if not snapshot.elements and fallback_visual:
            visual = self.driver.capture_visual(window or snapshot.window, annotate_som=True)
            why, said = snapshot.note or "", VISUAL_FALLBACK_NOTE
            # Only say the app exposed nothing when it really was asked and answered. A missing window, a
            # skipped/timed-out read or a cut-off walk means the controls were not read.
            if why and not why.startswith("no controls exposed") and "AT-SPI bus unreachable" not in why:
                said = f"Accessible controls could not be read ({why}); a visual capture was used instead."
            visual.note = f"{said} {visual.note}".strip()
            snapshot = visual
        return self.snapshots.register(snapshot)

    def capture_visual(
        self, window_query: str | int | None = None, *, annotate_som: bool = True
    ) -> Snapshot:
        window = self.resolve_window(window_query)
        snapshot = self.driver.capture_visual(window, annotate_som=annotate_som)
        return self.snapshots.register(snapshot)

    # -- element actions -------------------------------------------------

    def _prepare_element(
        self,
        action: str,
        index: int,
        token: str | None,
        snapshot_id: str | None,
        *,
        confirmed: bool,
        submit: bool,
        input_fence: Fence,
        delivery_mode: str,
    ) -> tuple[Element | None, ActionResult | None]:
        """Shared pipeline: resolve, freshness, risk, fence, hook."""
        try:
            snapshot, element = self.snapshots.resolve(index, token=token, snapshot_id=snapshot_id)
        except StaleElementError as exc:
            return None, _fail(action, "stale_element", str(exc), delivery_mode)
        verifier = self.cdp if self.is_cdp_element(element) else self.driver
        fresh, reason = verifier.verify_element_fresh(element)
        if reason == APP_UNRESPONSIVE:
            return None, _fail(
                action, "app_unresponsive",
                f"The app is not answering; nothing was sent to '{element.label}'. Retry in a moment.",
                delivery_mode,
            )
        if not fresh:
            return None, _fail(
                action, "stale_element",
                f"Element changed since the snapshot: {reason}. Re-inspect.", delivery_mode,
            )
        window = snapshot.window
        dialog = self.is_dialog(window)
        screen = [window.title if window else "", *(e.label for e in snapshot.elements)]
        if dialog and not confirmed and is_answer(element.label):  # the question is not among the controls
            texts = self.dialog_texts(window)
            screen = [*screen, *texts] if texts else []
        allowed, reason = self.risk_guard.check(
            element, confirmed=confirmed, action=action, submit=submit, dialog=dialog, screen=screen,
        )
        # a web page's question is not among its controls either; asked second, so that it can only add a refusal
        if allowed and not confirmed and window and judged_by_screen(element.label) and (
                page := self.page_texts(window, thorough=True)):
            allowed, reason = self.risk_guard.check(
                element, action=action, submit=submit, dialog=dialog, screen=[*screen, *page])
        if not allowed:
            return None, _fail(action, "confirmation_required", reason, delivery_mode)
        if submit and dialog and not confirmed:  # fill's Enter goes to the dialog's default button
            if err := self.activation_gate(action, "submit", "enter", window, "foreground", from_field=True):
                err.delivery_mode = delivery_mode
                return None, err
        try:
            check_input_fence(input_fence)
        except InputInterruptedError as exc:
            return None, _fail(action, "input_interrupted", str(exc), delivery_mode)
        if element.rect:
            self.hooks.emit_action_rect(element.rect, action, element.label)
        return element, None

    def press(
        self,
        index: int,
        *,
        token: str | None = None,
        snapshot_id: str | None = None,
        confirmed: bool = False,
        delivery_mode: str = "background",
        input_fence: Fence = None,
    ) -> ActionResult:
        element, err = self._prepare_element(
            "press", index, token, snapshot_id,
            confirmed=confirmed, submit=False,
            input_fence=input_fence, delivery_mode=delivery_mode,
        )
        if err:
            return err
        if element.attributes.get("pointer_only"):
            return self._press_by_pointer(element, self.snapshots.resolve(index, snapshot_id=snapshot_id)[0].window,
                                          delivery_mode)
        backend = self.cdp if self.is_cdp_element(element) else self.driver
        return backend.press(element, delivery_mode=delivery_mode)

    def _press_by_pointer(self, element: Element, window: Window | None, delivery_mode: str) -> ActionResult:
        """A control no click action works on (GTK 4 check box or list row, item of a Qt combo box list): a real
        click on it, after the same risk and freshness checks as any press."""
        def fail(code: str, why: str) -> ActionResult:
            return _fail("press", code, f"'{element.label}' {why}; nothing was clicked.", delivery_mode)

        if delivery_mode != "foreground":
            return fail("foreground_required",
                        "has no accessibility action that clicks it, only the pointer can: "
                        "use delivery_mode='foreground'")
        if "disabled" in element.attributes.get("states", ()):
            return fail("element_disabled", "is disabled")
        box = element.rect.global_rect if element.rect else None
        spot = element.attributes.get("click_at")
        if box is None or spot is None or window is None:
            return fail("action_failed", "has no point in view to click (scroll to it, or use click_text)")
        if dialog := self.blocking_modal(window.id):
            return fail("modal_dialog_open", f"is behind the modal dialog {dialog.id}")
        live = self.resolve_window(window.id)
        if live is None or not live.focused:
            focused = self.driver.focus_window(window.id)
            if not focused.ok:
                return fail(focused.code or "focus_failed", "is in a window that did not take the focus")
        done = self.driver.click_xy(box[0] + spot[0] * box[2], box[1] + spot[1] * box[3], delivery_mode=delivery_mode)
        if not done.ok:
            return ActionResult(
                ok=False, action="press", code=done.code or "action_failed", path="pointer",
                delivery_mode=delivery_mode,
                message=f"Could not click '{element.label}' with the pointer: {done.message or done.action}.",
                data=done.data,
            )
        return ActionResult(ok=True, action="press", path="pointer", delivery_mode=delivery_mode,
                            effect="unverifiable", message=f"Clicked '{element.label}' with the pointer.")

    def fill(
        self,
        index: int,
        text: str,
        *,
        token: str | None = None,
        snapshot_id: str | None = None,
        submit: bool = False,
        confirmed: bool = False,
        delivery_mode: str = "background",
        input_fence: Fence = None,
    ) -> ActionResult:
        element, err = self._prepare_element(
            "fill", index, token, snapshot_id,
            confirmed=confirmed, submit=submit,
            input_fence=input_fence, delivery_mode=delivery_mode,
        )
        is_cdp = not err and self.is_cdp_element(element)  # CDP types into the page, not into the focused window
        err = err or (None if is_cdp else self._prompt_gate("fill", delivery_mode))
        if err:
            return err
        backend = self.cdp if is_cdp else self.driver
        return backend.fill(element, text, submit=submit, delivery_mode=delivery_mode)

    # -- raw input -------------------------------------------------------

    def _fence(self, action: str, input_fence: Fence, delivery_mode: str) -> ActionResult | None:
        try:
            check_input_fence(input_fence)
        except InputInterruptedError as exc:
            return _fail(action, "input_interrupted", str(exc), delivery_mode)
        return None

    def _prompt_gate(self, action: str, delivery_mode: str) -> ActionResult | None:
        """Refuse input while the password prompt a launch saw is open: it takes the keyboard, so keys would land
        in it even with the app focused, and a background fill may type them too. Lists windows only after such a
        launch."""
        if not self.secret_prompt:
            return None
        win = next((w for w in self.driver.list_windows() if w.on_screen and w.app == self.secret_prompt), None)
        if win is None:
            self.secret_prompt = ""
            return None
        return _fail(action, "password_prompt_open",
                     f"A password prompt ({win.app}, {win.id}) is open and takes the keyboard; nothing was sent. "
                     "Ask the user to answer it, then retry.", delivery_mode)

    def keys(
        self, combo: str, *, delivery_mode: str = "background", input_fence: Fence = None,
        confirmed: bool = False, window: Window | None = None,
    ) -> ActionResult:
        err = None if confirmed else self.activation_gate(
            "keys", f"keys {combo}", activation_key(combo), window, delivery_mode)
        err = err or self._fence("keys", input_fence, delivery_mode) or self._prompt_gate("keys", delivery_mode)
        return err or self.driver.keys(combo, delivery_mode=delivery_mode)

    def type_text(
        self, text: str, *, delivery_mode: str = "background", input_fence: Fence = None,
        submit: bool = False, confirmed: bool = False, window: Window | None = None,
    ) -> ActionResult:
        """``submit``: the caller presses Enter next, so it is judged before anything is typed."""
        err = None if confirmed else self.typing_gate(text, window, delivery_mode, submit=submit)
        err = err or self._fence("type_text", input_fence, delivery_mode)
        err = err or self._prompt_gate("type_text", delivery_mode)
        return err or self.driver.type_text(text, delivery_mode=delivery_mode)

    def click_xy(
        self,
        x: float,
        y: float,
        *,
        button: str = "left",
        click_count: int = 1,
        delivery_mode: str = "background",
        input_fence: Fence = None,
        label: str = "",
    ) -> ActionResult:
        if delivery_mode != "foreground":
            return _fail(
                "click_xy", "foreground_required",
                "click_xy moves the real pointer; use delivery_mode='foreground'.",
                delivery_mode,
            )
        err = self._fence("click_xy", input_fence, delivery_mode)
        if err:
            return err
        self.hooks.emit_action_rect(Rect(x, y, 1, 1), "click_xy", label)
        return self.driver.click_xy(
            x, y, button=button, click_count=click_count, delivery_mode=delivery_mode
        )

    def scroll(
        self,
        direction: str,
        amount: int = 3,
        *,
        x: float | None = None,
        y: float | None = None,
        delivery_mode: str = "background",
        input_fence: Fence = None,
    ) -> ActionResult:
        if delivery_mode != "foreground":
            return _fail(
                "scroll", "foreground_required",
                "scroll moves the real pointer; use delivery_mode='foreground'.",
                delivery_mode,
            )
        err = self._fence("scroll", input_fence, delivery_mode)
        if err:
            return err
        return self.driver.scroll(direction, amount, x=x, y=y, delivery_mode=delivery_mode)

    # -- media -----------------------------------------------------------

    def media_status(self) -> list[MediaState]:
        return self.driver.media_status()

    def media_control(self, action: str, player: str | None = None) -> ActionResult:
        return self.driver.media_control(action, player)
