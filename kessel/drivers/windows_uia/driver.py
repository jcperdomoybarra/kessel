"""``WindowsUiaDriver``: Win32 windows, input and capture + UI Automation controls."""

from __future__ import annotations

import base64
import ntpath
import shutil
import time
import uuid
from collections.abc import Callable

from ...common.som import annotate_som_png, encode_rgb_png
from ...common.text import norm_text, shows_written
from ...core.driver import OSDriver
from ...core.types import ActionResult, DoctorCheck, Element, MediaState, Snapshot, Window
from .uia import CLICKABLE_ROLES, TEXT_FIELD_ROLES, UiaClient, UiaError, UiaNode, to_rect
from .win32 import CLOAKED_SHELL, WHEEL_DELTA, Win32Api, Win32Error, WindowInfo

_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
_DIALOG_CLASS = "#32770"

_MODIFIERS = {
    "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12,
    "win": 0x5B, "super": 0x5B, "meta": 0x5B, "cmd": 0x5B,
}
_KEYS = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "escape": 0x1B, "esc": 0x1B, "backspace": 0x08,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "space": 0x20,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pgup": 0x21, "prior": 0x21, "pagedown": 0x22, "pgdn": 0x22, "next": 0x22,
    "menu": 0x5D, "print": 0x2C,
    **{f"f{i}": 0x6F + i for i in range(1, 25)},
}
_SHIFT_STATE = ((1, 0x10), (2, 0x11), (4, 0x12))  # VkKeyScanW bit -> modifier key

FOCUS_WAIT, STATE_WAIT, CLOSE_WAIT, READBACK_WAIT, POLL = 0.5, 0.3, 0.5, 0.4, 0.015


def _wait(done: Callable[[], bool], timeout: float) -> bool:
    end = time.monotonic() + timeout
    while True:
        if done():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(POLL)


def _wid(hwnd: int) -> str:
    return f"0x{hwnd:08x}"


def _parse_wid(window_id: object) -> int | None:
    try:
        hwnd = int(str(window_id), 0)
    except ValueError:
        return None
    return hwnd if hwnd > 0 else None


def _app_name(info: WindowInfo) -> str:
    return ntpath.splitext(ntpath.basename(info.exe))[0].lower() or info.class_name


def _listable(info: WindowInfo) -> bool:
    if not info.visible or info.toolwindow or info.class_name in _SHELL_CLASSES:
        return False
    if info.cloaked not in (0, CLOAKED_SHELL):  # cloaked by its own app: nothing to see anywhere
        return False
    if not info.title and not (info.owner and info.class_name == _DIALOG_CLASS):
        return False
    return info.minimized or (info.rect[2] > 0 and info.rect[3] > 0)


def _fail(
    action: str, code: str, message: str, delivery_mode: str = "background", **extra: object
) -> ActionResult:
    return ActionResult(ok=False, action=action, code=code, message=message, delivery_mode=delivery_mode, **extra)


def _foreground_required(action: str, delivery_mode: str) -> ActionResult:
    return _fail(action, "foreground_required",
                 f"{action} sends real input events; retry with delivery_mode='foreground'.", delivery_mode)


def _uia_fail(action: str, error: UiaError, delivery_mode: str) -> ActionResult:
    if error.kind == "timeout":
        return _fail(action, "no_reply", "The application did not answer in time; the action may still happen. "
                     "Inspect again before repeating it.", delivery_mode, effect="unverifiable")
    code = {"gone": "stale_element", "disabled": "element_disabled"}.get(error.kind, "action_failed")
    return _fail(action, code, f"UI Automation failed: {error}", delivery_mode)


class WindowsUiaDriver(OSDriver):
    name = "windows_uia"
    reports_modal = True
    close_prompt_before_close = True
    controls_first = True  # reading controls is cheap; a press needs no pointer

    def __init__(self, win32: Win32Api | None = None, uia: UiaClient | None = None) -> None:
        self.win32 = win32 or Win32Api()
        self.uia = uia or UiaClient()

    # -- diagnostics -------------------------------------------------------
    def doctor(self) -> list[DoctorCheck]:
        if not self.win32.available:
            return [DoctorCheck("win32", False, f"{self.win32.error or 'Win32 unavailable'}; "
                                "the windows_uia driver runs on Windows only")]
        checks = [DoctorCheck("win32", True, "user32/gdi32/dwmapi loaded")]
        desktop = self.win32.input_desktop_available()
        checks.append(DoctorCheck(
            "desktop", desktop,
            "interactive desktop reachable (input to elevated windows is still silently blocked by Windows "
            "unless Kessel is elevated too)" if desktop
            else "no interactive desktop: unlock the session and do not run Kessel as a service",
        ))
        ok = self.uia.available
        checks.append(DoctorCheck(
            "uia", ok, "UI Automation ready" if ok
            else f"UI Automation unavailable ({self.uia.error}); run: pip install comtypes. "
            "Without it only windows, input and screenshots work.",
            required=False,
        ))
        try:
            import PIL  # noqa: F401
            pillow = True
        except ImportError:
            pillow = False
        checks.append(DoctorCheck(
            "pillow", pillow, "set-of-marks annotation available" if pillow
            else "not installed: screenshots are not annotated (pip install Pillow)", required=False,
        ))
        try:
            from ... import perception as perception_mod
            tesseract = perception_mod.resolve_tesseract_bin()
            tess_ok = bool(tesseract) and (tesseract != "tesseract" or shutil.which(tesseract) is not None)
        except Exception:
            tesseract, tess_ok = "tesseract", False
        try:
            import rapidocr_onnxruntime  # noqa: F401
            rapid = True
        except Exception:
            rapid = False
        ocr_bits = [f"tesseract: {tesseract}" if tess_ok else "tesseract not found",
                    "rapidocr available" if rapid else "rapidocr unavailable"]
        checks.append(DoctorCheck(
            "ocr", tess_ok or rapid, "; ".join(ocr_bits), required=False,
        ))
        return checks

    # -- windows -----------------------------------------------------------
    def _info(self, window_id: object) -> WindowInfo | None:
        hwnd = _parse_wid(window_id)
        try:
            return self.win32.window_info(hwnd) if hwnd else None
        except Win32Error:
            return None

    def _missing(self, action: str, window_id: str) -> ActionResult:
        why = "" if self.win32.available else f" ({self.win32.error})"
        return _fail(action, "window_not_found", f"No window {window_id}{why}.")

    def _window(self, info: WindowInfo, foreground: int, monitors: list, listed: dict[int, WindowInfo]) -> Window:
        owner = listed.get(info.owner)
        rect = to_rect(info.rect, monitors) if info.rect[2] > 0 and not info.minimized else None
        return Window(
            id=_wid(info.hwnd), pid=info.pid, app=_app_name(info), title=info.title,
            workspace="other" if info.cloaked == CLOAKED_SHELL else "",
            focused=info.hwnd == foreground,
            on_screen=not info.minimized and not info.cloaked,
            rect=rect,
            modal=owner is not None and not owner.enabled,
            transient_for=_wid(owner.hwnd) if owner else None,
        )

    def list_windows(self) -> list[Window]:
        """Bottom-to-top, the order ``find_blocking_modal`` expects."""
        try:
            infos = [self.win32.window_info(h) for h in reversed(self.win32.enum_windows())]
            listed = {i.hwnd: i for i in infos if i and _listable(i)}
            foreground, monitors = self.win32.foreground_window(), self.win32.monitors()
        except Win32Error:
            return []
        return [self._window(i, foreground, monitors, listed) for i in listed.values()]

    def windows_settled(self, window_id: str) -> bool:
        """False while the window's process is still handling the input just sent (a dialog may still map)."""
        info = self._info(window_id)
        if info is None or info.pid <= 0:
            return True
        idle = getattr(self.win32, "wait_input_idle", None)
        if not callable(idle):
            return True
        try:
            return bool(idle(info.pid, 0.0))
        except Exception:
            return True

    def move_window(self, window_id: str, workspace: str, *, follow: bool = False) -> ActionResult:
        return _fail("move_window", "not_supported",
                     "Windows has no public API to move another application's window between virtual desktops.")

    def _owned_dialog(self, hwnd: int) -> str | None:
        return next((w.id for w in self.list_windows() if w.transient_for == _wid(hwnd)), None)

    def _blocked_by_dialog(self, action: str, info: WindowInfo) -> ActionResult | None:
        if info.enabled:
            return None
        dialog = self._owned_dialog(info.hwnd)
        return _fail(action, "modal_dialog_open",
                     f"Window {_wid(info.hwnd)} is disabled by a modal dialog{f' ({dialog})' if dialog else ''}.",
                     data={"window": _wid(info.hwnd), "dialog": dialog})

    def _activate(self, hwnd: int) -> bool:
        if self.win32.foreground_window() == hwnd:
            return True
        self.win32.set_foreground(hwnd)
        return _wait(lambda: self.win32.foreground_window() == hwnd, FOCUS_WAIT)

    def focus_window(self, window_id: str) -> ActionResult:
        info = self._info(window_id)
        if info is None:
            return self._missing("focus_window", window_id)
        if blocked := self._blocked_by_dialog("focus_window", info):
            return blocked
        try:
            focused = self._activate(info.hwnd)
        except Win32Error as e:
            return _fail("focus_window", "focus_failed", str(e))
        if not focused:
            return _fail("focus_window", "focus_failed",
                         f"Windows did not bring {window_id} to the foreground.", verified=False)
        return ActionResult(ok=True, action="focus_window", verified=True, effect="confirmed",
                            delivery_mode="foreground", message=f"Focused {info.title or window_id}.")

    def close_window(self, window_id: str) -> ActionResult:
        info = self._info(window_id)
        if info is None:
            return self._missing("close_window", window_id)
        if blocked := self._blocked_by_dialog("close_window", info):
            return blocked
        try:
            if not self.win32.post_close(info.hwnd):
                return _fail("close_window", "action_failed",
                             "Windows refused the close request (is the window elevated?).")

            def gone() -> bool:
                live = self.win32.window_info(info.hwnd)
                return live is None or not live.visible

            closed = _wait(gone, CLOSE_WAIT)
        except Win32Error as e:
            return _fail("close_window", "action_failed", str(e))
        return ActionResult(
            ok=True, action="close_window", verified=closed, effect="confirmed" if closed else "unverifiable",
            message=f"Closed {window_id}." if closed
            else "Asked to close; the window is still open (it may be asking to save).",
        )

    def toggle_maximize(self, window_id: str) -> ActionResult:
        info = self._info(window_id)
        if info is None:
            return self._missing("toggle_maximize", window_id)
        if blocked := self._blocked_by_dialog("toggle_maximize", info):
            return blocked
        want = not info.maximized
        try:
            (self.win32.maximize if want else self.win32.restore)(info.hwnd)

            def done() -> bool:
                live = self.win32.window_info(info.hwnd)
                return live is not None and live.maximized == want

            changed = _wait(done, FOCUS_WAIT)
        except Win32Error as e:
            return _fail("toggle_maximize", "action_failed", str(e))
        if not changed:
            return _fail("toggle_maximize", "action_failed", "The window did not change size.", verified=False)
        return ActionResult(ok=True, action="toggle_maximize", verified=True, effect="confirmed",
                            message=f"{'Maximized' if want else 'Restored'} {window_id}.")

    # -- snapshots ---------------------------------------------------------
    def inspect(
        self, window: Window | None = None, *, seen_only: bool = True, max_elements: int = 200
    ) -> Snapshot:
        def empty(note: str) -> Snapshot:
            return Snapshot(snapshot_id="", window=window, note=note)

        try:
            if window is None:
                foreground = _wid(self.win32.foreground_window())
                window = next((w for w in self.list_windows() if w.id == foreground), None)
                if window is None:
                    return empty("no focused window" if self.win32.available else self.win32.error)
            info = self._info(window.id)
            if info is None:
                return empty(f"window {window.id} no longer exists")
            if not self.uia.available:
                return empty(f"UI Automation unavailable: {self.uia.error}")
            monitors = self.win32.monitors()
            elements, truncated, scrolled = self.uia.inspect(
                info.hwnd, window.id, monitors, seen_only=seen_only, max_elements=max_elements
            )
        except (UiaError, Win32Error) as e:
            return empty(f"UI Automation read failed: {e}")
        cut = truncated
        note = ""
        if not elements:
            note = "the read was cut short" if truncated else "no controls exposed by this window"
        hint = ""
        if scrolled:
            shown = sorted(scrolled, key=lambda item: item[1])[:3]
            parts = ", ".join(
                f"'{name or 'list'}' shows {max(percent, 0.1):.1f}% of it" for name, percent in shown)
            sentence = f"more content is scrolled out of view ({parts}): scroll to see the rest"
            note = f"{note}; {sentence}" if note else sentence
            truncated = True
            if not cut:
                hint = "scroll to see the rest, see note"
        return Snapshot(
            snapshot_id=uuid.uuid4().hex[:12], window=window, elements=elements,
            width=info.rect[2], height=info.rect[3], mode="ax", truncated=truncated, note=note,
            truncated_hint=hint,
        )

    def _occlusion(self, info: WindowInfo) -> str | None:
        """Why the screen pixels on the window's rect are mostly someone else's; ``None`` if they are not."""
        above: list[WindowInfo] = []
        for hwnd in self.win32.enum_windows():  # topmost first
            if hwnd == info.hwnd:
                break
            other = self.win32.window_info(hwnd)
            if (other and other.visible and not other.minimized and not other.cloaked
                    and not other.transparent and other.pid != info.pid):  # own menus and popups belong in the shot
                above.append(other)
        x, y, w, h = info.rect
        points = [(x + w * (i + 0.5) / 16, y + h * (j + 0.5) / 16) for i in range(16) for j in range(16)]
        visible = []  # for each covered point, the index of the window that shows there
        for px, py in points:
            for i, o in enumerate(above):
                left, top, width, height = o.rect
                if left <= px < left + width and top <= py < top + height:
                    visible.append(i)
                    break
        if len(visible) <= len(points) / 2:
            return None
        worst = above[max(set(visible), key=visible.count)]
        return f"covered by '{_app_name(worst)}' ('{worst.title}')"

    def capture_visual(self, window: Window | None = None, *, annotate_som: bool = True) -> Snapshot:
        def fail(note: str) -> Snapshot:
            return Snapshot(snapshot_id="", window=window, mode="vision", note=note)

        try:
            vx, vy, vw, vh = self.win32.virtual_screen()
            x, y, w, h = vx, vy, vw, vh
            if window is not None:
                info = self._info(window.id)
                if info is None:
                    return fail(f"Window {window.id} no longer exists.")
                if info.cloaked or info.minimized or not info.visible:
                    return fail(
                        f"Window {window.id} is minimized, hidden or on another virtual desktop; not capturing "
                        "(kessel never changes your desktop or focus for a screenshot)."
                    )
                if reason := self._occlusion(info):
                    return fail(f"window_occluded: {reason}. Focus the target window or move the covering "
                                "window before visual capture, or use mode='ax'.")
                left, top, width, height = info.rect
                x, y = max(left, vx), max(top, vy)
                w, h = min(left + width, vx + vw) - x, min(top + height, vy + vh) - y
            if w <= 0 or h <= 0:
                return fail("Nothing to capture: the window has no on-screen geometry.")
        except Win32Error as e:
            return fail(f"Win32 unavailable: {e}")

        elements: list[Element] = []
        if annotate_som and window is not None:
            try:  # UI Automation trouble must never block a screenshot
                elements = [e for e in self.inspect(window).elements if e.rect and e.rect.global_rect]
            except Exception:
                elements = []
        try:
            png = encode_rgb_png(w, h, self.win32.capture_rgb(x, y, w, h))
        except (Win32Error, ValueError) as e:
            return fail(f"screen capture failed: {e}")
        if elements:
            png = annotate_som_png(png, elements, x, y)
        return Snapshot(
            snapshot_id=uuid.uuid4().hex[:12], window=window, elements=elements, width=w, height=h,
            mode="som" if elements else "vision",
            image_b64=base64.b64encode(png).decode("ascii"), image_mime="image/png",
            note=f"origin={x},{y}; size={w}x{h}; 1 PNG px = 1 logical px; global = origin + pixel",
        )

    def page_texts(self, window: Window) -> list[str]:
        """Visible page text of a browser Document node through UI Automation (no CDP, no OCR)."""
        hwnd = _parse_wid(window.id)
        if not hwnd:
            return []
        bounds = window.rect.global_rect if window.rect else None
        try:
            return self.uia.page_texts(hwnd, bounds=bounds)
        except Exception:  # page text is an optional shortcut: never break a read because of it
            return []

    def verify_element_fresh(self, element: Element) -> tuple[bool, str]:
        return self.uia.verify_fresh(element)

    def read_dialog(self, window: Window) -> tuple[list[tuple[str, bool, bool]], bool, list[str]] | None:
        hwnd = _parse_wid(window.id)
        return self.uia.read_dialog(hwnd) if hwnd else None

    # -- element actions ---------------------------------------------------
    def _live(
        self, action: str, element: Element, delivery_mode: str
    ) -> tuple[UiaNode | None, ActionResult | None]:
        if element.native_ref is None:
            return None, _fail(action, "action_failed", "Element has no UI Automation reference.", delivery_mode)
        try:
            node = self.uia.backend.refresh(element.native_ref)
        except UiaError as e:
            return None, _uia_fail(action, e, delivery_mode)
        if node is None:
            return None, _fail(action, "stale_element", "The control no longer exists. Re-inspect.", delivery_mode)
        if not node.enabled:
            return None, _fail(action, "element_disabled", f"'{element.label}' is disabled.", delivery_mode)
        return node, None

    def press(self, element: Element, *, delivery_mode: str = "background") -> ActionResult:
        node, err = self._live("press", element, delivery_mode)
        if err:
            return err
        backend = self.uia.backend
        if element.role in ("list item", "tree item", "table cell", "tab"):
            order = ("selection_item", "invoke", "toggle", "expand_collapse")
        elif element.role == "check box":
            order = ("toggle", "invoke", "selection_item", "expand_collapse")
        else:
            order = ("invoke", "toggle", "selection_item", "expand_collapse")
        actions = {"invoke": backend.invoke, "toggle": backend.toggle,
                   "selection_item": backend.select, "expand_collapse": backend.expand_collapse}
        for pattern in order:
            if pattern not in node.patterns:
                continue
            try:
                actions[pattern](element.native_ref)
            except UiaError as e:
                if e.kind == "not_supported":
                    continue
                return _uia_fail("press", e, delivery_mode)
            return self._pressed(element, node, pattern, delivery_mode)
        return self._click_element(element, delivery_mode)

    def _pressed(self, element: Element, before: UiaNode, pattern: str, delivery_mode: str) -> ActionResult:
        def done(verified: bool | None, message: str) -> ActionResult:
            return ActionResult(
                ok=True, action="press", path=f"uia_{pattern}", delivery_mode=delivery_mode, verified=verified,
                effect="confirmed" if verified else "unverifiable", message=message,
            )

        if pattern not in ("toggle", "selection_item"):
            return done(None, f"Pressed '{element.label}'.")
        gone = False

        def changed() -> bool:
            nonlocal gone
            try:
                node = self.uia.backend.refresh(element.native_ref)
            except UiaError:
                return False
            gone = node is None
            if gone:
                return True
            return node.toggle_state != before.toggle_state if pattern == "toggle" else bool(node.selected)

        if not _wait(changed, STATE_WAIT):
            return _fail("press", "not_verified", f"'{element.label}' did not change state.", delivery_mode,
                         verified=False, effect="suspected_noop", path=f"uia_{pattern}")
        if gone:
            return done(None, f"Pressed '{element.label}'; the control then went away.")
        return done(True, f"{'Toggled' if pattern == 'toggle' else 'Selected'} '{element.label}'.")

    def _click_element(self, element: Element, delivery_mode: str) -> ActionResult:
        """Pointer fallback for controls without a press pattern, after verifying what is under the point."""
        def fail(code: str, why: str) -> ActionResult:
            return _fail("press", code, f"'{element.label}' {why}; nothing was clicked.", delivery_mode)

        if element.role not in CLICKABLE_ROLES:
            return fail("action_failed", "has no press pattern (use click_text)")
        if delivery_mode != "foreground":
            return fail("foreground_required",
                        "has no UI Automation pattern that presses it, only the pointer can: "
                        "use delivery_mode='foreground'")
        info = self._info(element.attributes.get("window_id"))
        if info is None:
            return fail("window_not_found", "is in a window that no longer exists")
        if not info.enabled:
            return fail("modal_dialog_open", "is behind a modal dialog")
        try:
            if not self._activate(info.hwnd):
                return fail("focus_failed", "is in a window that did not take the focus")
            node = self.uia.backend.refresh(element.native_ref)
            if node is not None and node.offscreen and "scroll_item" in node.patterns:
                self.uia.backend.scroll_into_view(element.native_ref)
                node = self.uia.backend.refresh(element.native_ref)
            if node is None or node.rect is None or node.offscreen:
                return fail("action_failed", "has no point in view to click (scroll to it first)")
            x, y = round(node.rect[0] + node.rect[2] / 2), round(node.rect[1] + node.rect[3] / 2)
            hit = self.win32.root_window_at(x, y)
            if hit != info.hwnd:
                top = self.win32.window_info(hit) if hit else None
                if top is None or top.pid != info.pid:
                    return fail("window_occluded", "is covered by another window")
            self._click(x, y, "left", 1)
        except UiaError as e:
            return _uia_fail("press", e, delivery_mode)
        except Win32Error as e:
            return fail("action_failed", f"could not be clicked ({e})")
        return ActionResult(ok=True, action="press", path="pointer", delivery_mode="foreground",
                            effect="unverifiable", message=f"Clicked '{element.label}' with the pointer.")

    def _has_keyboard(self, element: Element, hwnd: int) -> bool:
        try:
            return self.win32.foreground_window() == hwnd and self.uia.backend.has_focus(element.native_ref)
        except (UiaError, Win32Error):
            return False

    def _take_focus(self, element: Element) -> int | None:
        """Activate the window and focus the control; its handle only once both are verified."""
        info = self._info(element.attributes.get("window_id"))
        if info is None or not info.enabled:
            return None
        try:
            if not self._activate(info.hwnd):
                return None
            if not self._has_keyboard(element, info.hwnd):
                self.uia.backend.set_focus(element.native_ref)
        except (UiaError, Win32Error):
            return None
        return info.hwnd if _wait(lambda: self._has_keyboard(element, info.hwnd), FOCUS_WAIT) else None

    def _read(self, element: Element) -> str | None:
        try:
            return self.uia.backend.get_value(element.native_ref)
        except UiaError:
            return None

    def _submit(self, element: Element, done: ActionResult) -> ActionResult:
        """Enter after a successful write, only with verified focus."""
        def failed(code: str, why: str) -> ActionResult:
            return ActionResult(
                ok=False, action="fill", code=code, verified=done.verified, effect=done.effect, path=done.path,
                delivery_mode="foreground", readback=done.readback, message=why,
            )

        if self._take_focus(element) is None:
            return failed("focus_failed", "Text was written but Enter was not sent: the field has no verified focus.")
        try:
            self._tap(_KEYS["enter"])
        except Win32Error as e:
            return failed("submit_failed", f"Text was written but Enter could not be sent: {e}")
        done.delivery_mode = "foreground"
        done.message = f"{done.message.rstrip('.')} and sent Enter."
        return done

    def fill(
        self, element: Element, text: str, *, submit: bool = False, delivery_mode: str = "background"
    ) -> ActionResult:
        node, err = self._live("fill", element, delivery_mode)
        if err:
            return err
        if node.read_only:
            return _fail("fill", "action_failed", f"'{element.label}' is read-only.", delivery_mode)
        text = str(text)

        # 1) ValuePattern: fully in the background, no focus needed.
        if "value" in node.patterns:
            written = False
            try:
                self.uia.backend.set_value(element.native_ref, text)
                written = True
            except UiaError as e:
                if e.kind in ("timeout", "gone", "disabled"):
                    return _uia_fail("fill", e, delivery_mode)
            got = self._read(element) if written and not node.password else None
            if written and (node.password or (got is not None and norm_text(got) == norm_text(text))):
                done = ActionResult(
                    ok=True, action="fill", path="uia_value", delivery_mode="background", readback=got,
                    verified=None if node.password else True,
                    effect="unverifiable" if node.password else "confirmed",
                    message=f"Filled '{element.label}' via ValuePattern.",
                )
                if not submit:
                    return done
                if delivery_mode != "foreground":
                    return ActionResult(
                        ok=False, action="fill", code="foreground_required", verified=done.verified,
                        effect=done.effect, path=done.path, delivery_mode=delivery_mode, readback=got,
                        message="Text was written in the background, but sending Enter requires "
                        "delivery_mode='foreground'.",
                    )
                return self._submit(element, done)

        # 2) Keyboard fallback: only in foreground and only with verified focus.
        if element.role not in TEXT_FIELD_ROLES:
            return _fail("fill", "action_failed", f"'{element.label}' is not a text field.", delivery_mode)
        if delivery_mode != "foreground":
            return _fail("fill", "foreground_required",
                         "The control does not accept a background value; retry with delivery_mode='foreground'.",
                         delivery_mode)
        if element.role != "document text" and any(c in text for c in "\r\n\t"):
            return _fail("fill", "not_supported",
                         "Typing a line break or tab here could submit the form or leave the field; nothing was sent.",
                         "foreground")
        if self._take_focus(element) is None:
            return _fail("fill", "focus_failed", "Target field did not gain verified focus; no keys sent.",
                         "foreground")
        before = None if node.password else self._read(element)
        try:
            self._tap(ord("A"), (_MODIFIERS["ctrl"],))
            self._tap(_KEYS["backspace"])
            self._type(text)
        except (Win32Error, ValueError) as e:
            return _fail("fill", "type_failed", f"Typing failed: {e}", "foreground",
                         verified=False, effect="suspected_noop", path="sendinput")
        got: str | None = None
        if before is not None:
            def written() -> bool:
                nonlocal got
                got = self._read(element)
                return got is not None and shows_written(got, text, before)

            if not _wait(written, READBACK_WAIT):
                return _fail("fill", "not_verified", "Keys were sent but the field does not show the text.",
                             "foreground", verified=False, effect="suspected_noop", path="sendinput", readback=got)
        verified = True if before is not None else None
        done = ActionResult(
            ok=True, action="fill", path="sendinput", delivery_mode="foreground", readback=got, verified=verified,
            effect="confirmed" if verified else "unverifiable",
            message=f"Filled '{element.label}' by typing.",
        )
        return self._submit(element, done) if submit else done

    # -- raw input ---------------------------------------------------------
    def _tap(self, vk: int, modifiers: tuple[int, ...] = ()) -> None:
        held: list[int] = []
        try:
            for code in (*modifiers, vk):
                self.win32.key(code, True)
                held.append(code)
        finally:  # never leave a key stuck down
            for code in reversed(held):
                self.win32.key(code, False)

    def _type(self, text: str) -> None:
        """Type into the focus. A line break is Shift+Enter, never a bare Enter that would submit."""
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if any(c < " " and c not in "\n\t" for c in text):
            raise ValueError("control characters cannot be typed")
        for char in text:
            if char == "\n":
                self._tap(_KEYS["enter"], (_MODIFIERS["shift"],))
            elif char == "\t":
                self._tap(_KEYS["tab"])
            else:
                self.win32.unicode_char(char)

    def select_all_keys(self, window: Window) -> tuple[str | None, str]:
        """Combo that selects all where the focus is; localized apps may not use Ctrl+A.

        Spanish Windows Notepad ("Bloc de notas") binds Ctrl+A to Archivo > Abrir; its Select All is Ctrl+E.
        English Notepad (and the rest) keep Ctrl+A, so English/Linux behaviour is unchanged.
        """
        title = (window.title or "").casefold()
        if (window.app or "").casefold() == "notepad" and "bloc de notas" in title:
            return "ctrl+e", ""
        return "ctrl+a", ""

    def _parse_combo(self, combo: str) -> tuple[tuple[int, ...], int]:
        tokens = [t.strip() for t in str(combo).strip().split("+")]
        if not all(tokens):
            raise ValueError(f"malformed key combo {combo!r}")
        *names, key = tokens
        modifiers: list[int] = []
        for name in names:
            if name.casefold() not in _MODIFIERS:
                raise ValueError(f"unknown modifier {name!r} in {combo!r}")
            modifiers.append(_MODIFIERS[name.casefold()])
        low = key.casefold()
        if low in _KEYS or low in _MODIFIERS:
            return tuple(modifiers), _KEYS.get(low) or _MODIFIERS[low]
        char = {"plus": "+", "minus": "-"}.get(low, key)
        if len(char) != 1 or not char.isprintable():
            raise ValueError(f"unknown key {key!r} in {combo!r}")
        if char.isascii() and char.isalnum():
            if char.isupper() and not modifiers:
                modifiers.append(_MODIFIERS["shift"])
            return tuple(modifiers), ord(char.upper())
        found = self.win32.vk_for_char(char)
        if found is None:
            raise ValueError(f"key {key!r} is not in the current keyboard layout")
        vk, state = found
        modifiers += [code for bit, code in _SHIFT_STATE if state & bit and code not in modifiers]
        return tuple(modifiers), vk

    def keys(self, combo: str, *, delivery_mode: str = "background") -> ActionResult:
        if delivery_mode != "foreground":
            return _foreground_required("keys", delivery_mode)
        try:
            # A lone non-ASCII character (e.g. 'ñ', '€'): type it as Unicode, independent of the layout.
            token = combo.strip() if isinstance(combo, str) else ""
            lone_char = (len(token) == 1 and token.isprintable() and not token.isspace()
                         and not token.isascii() and token.casefold() not in _KEYS
                         and token.casefold() not in _MODIFIERS)
            if lone_char:
                self._type(token)
            else:
                modifiers, vk = self._parse_combo(combo)
                self._tap(vk, modifiers)
        except ValueError as e:
            return _fail("keys", "invalid_combo", str(e), delivery_mode)
        except Win32Error as e:
            return _fail("keys", "keys_failed", str(e), delivery_mode)
        return ActionResult(ok=True, action="keys", path="sendinput", delivery_mode="foreground",
                            effect="unverifiable", message=f"Sent {combo}.")

    def type_text(self, text: str, *, delivery_mode: str = "background") -> ActionResult:
        if delivery_mode != "foreground":
            return _foreground_required("type_text", delivery_mode)
        text = str(text)
        try:
            self._type(text)
        except (Win32Error, ValueError) as e:
            return _fail("type_text", "type_failed", f"Typing failed: {e}", delivery_mode, path="sendinput")
        return ActionResult(ok=True, action="type_text", path="sendinput", delivery_mode="foreground",
                            effect="unverifiable", message=f"Typed {len(text)} characters.")

    def _on_screen(self, x: float, y: float) -> bool:
        vx, vy, vw, vh = self.win32.virtual_screen()
        return vx <= x < vx + vw and vy <= y < vy + vh

    def _click(self, x: int, y: int, button: str, count: int) -> None:
        self.win32.set_cursor_pos(x, y)
        for _ in range(count):
            self.win32.mouse_button(button, True)
            self.win32.mouse_button(button, False)

    def click_xy(
        self, x: float, y: float, *, button: str = "left", click_count: int = 1,
        delivery_mode: str = "foreground",
    ) -> ActionResult:
        if delivery_mode != "foreground":
            return _foreground_required("click_xy", delivery_mode)
        if button not in ("left", "right", "middle"):
            return _fail("click_xy", "invalid_button", f"Unknown button {button!r}.", delivery_mode)
        try:
            if not self._on_screen(x, y):
                return _fail("click_xy", "out_of_bounds", f"({x}, {y}) is off the screen.", delivery_mode)
            self._click(round(x), round(y), button, max(1, int(click_count)))
        except Win32Error as e:
            return _fail("click_xy", "action_failed", str(e), delivery_mode)
        return ActionResult(ok=True, action="click_xy", path="sendinput", delivery_mode="foreground",
                            effect="unverifiable", message=f"Clicked ({round(x)}, {round(y)}).")

    def scroll(
        self, direction: str, amount: int = 3, *, x: float | None = None, y: float | None = None,
        delivery_mode: str = "foreground",
    ) -> ActionResult:
        if delivery_mode != "foreground":
            return _foreground_required("scroll", delivery_mode)
        steps = {"up": (1, False), "down": (-1, False), "left": (-1, True), "right": (1, True)}
        if direction not in steps:
            return _fail("scroll", "invalid_direction", f"Unknown scroll direction {direction!r}.", delivery_mode)
        sign, horizontal = steps[direction]
        try:
            if x is not None and y is not None:
                if not self._on_screen(x, y):
                    return _fail("scroll", "out_of_bounds", f"({x}, {y}) is off the screen.", delivery_mode)
                self.win32.set_cursor_pos(round(x), round(y))
            for _ in range(max(1, int(amount))):
                self.win32.wheel(sign * WHEEL_DELTA, horizontal=horizontal)
        except Win32Error as e:
            return _fail("scroll", "action_failed", str(e), delivery_mode)
        return ActionResult(ok=True, action="scroll", path="sendinput", delivery_mode="foreground",
                            effect="unverifiable", message=f"Scrolled {direction}.")

    # -- media -------------------------------------------------------------
    def media_status(self) -> list[MediaState]:
        return []

    def media_control(self, action: str, player: str | None = None) -> ActionResult:
        return _fail("media_control", "not_supported", "Media control is not implemented on Windows yet.")
