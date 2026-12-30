"""Minimal visual fallback for opaque apps: ``grim`` capture, in-memory SoM, ephemeral ``/dev/uinput``.

No daemon is ever required: pointer input moves the cursor with ``hyprctl dispatch movecursor`` and
emits events through a ``/dev/uinput`` device that is created and destroyed inside each call.
Importable without ``gi`` and without ``PIL`` (SoM and fractional-scale resizing need Pillow).
"""

from __future__ import annotations

import base64
try:
    import fcntl  # noqa: F401  (tests patch ``visual.fcntl``/``os``/``time``: the shared module objects)
except ImportError:  # pragma: no cover - Windows has no fcntl (Hyprland is Linux-only)
    fcntl = None  # type: ignore[assignment]
import os  # noqa: F401
import subprocess
import time  # noqa: F401
from dataclasses import dataclass
from typing import Callable

from ...core.types import ActionResult, Element, Snapshot, Window
from ..linux_common.som import (  # noqa: F401  (re-exports: the old public names)
    PNG_MAGIC,
    Image,
    ImageDraw,
    annotate_som_png,
    png_size,
    resize_png,
    screenshot_to_global,
)
from ..linux_common.uinput import (  # noqa: F401
    BTN_LEFT,
    BTN_MIDDLE,
    BTN_RIGHT,
    BUS_VIRTUAL,
    BUTTONS,
    CLICK_GAP,
    EV_KEY,
    EV_REL,
    EV_SYN,
    REL_HWHEEL,
    REL_WHEEL,
    REL_X,
    REL_Y,
    SCROLL_AXES,
    SYN_REPORT,
    UI_DEV_CREATE,
    UI_DEV_DESTROY,
    UI_DEV_SETUP,
    UI_SET_EVBIT,
    UI_SET_KEYBIT,
    UI_SET_RELBIT,
    UinputPointer,
    pack_input_event,
    pack_uinput_setup,
)
from ..linux_common.wlr_pointer import WlrPointerUnavailable, WlrVirtualPointer
from .hyprland import HyprlandClient, HyprlandError, monitor_logical_box

GRIM_TIMEOUT = 5.0

# ---------------------------------------------------------------------------
# Capture geometry (pure)
# ---------------------------------------------------------------------------


@dataclass
class CaptureRegion:
    grim_args: list[str]   # arguments after ``grim``; always ends with ``-`` (PNG on stdout)
    width: int             # logical size: 1 px of the returned PNG == 1 logical px
    height: int
    origin_x: int          # global logical coordinates of the PNG's top-left corner
    origin_y: int
    target: str            # "window" | "monitor"
    monitor: str = ""

    @property
    def command(self) -> list[str]:
        return ["grim", *self.grim_args]

    @property
    def command_line(self) -> str:
        quoted = [f'"{a}"' if " " in a else a for a in self.grim_args]
        return " ".join(["grim", *quoted])


def _focused_monitor(monitors: list[dict]) -> dict | None:
    return next((m for m in monitors if m.get("focused")), monitors[0] if monitors else None)


def capture_region_for_window(
    window: Window | None, monitors: list[dict] | None = None
) -> CaptureRegion | None:
    """Region to capture: the window's global rect, or the focused monitor when ``window`` is None.

    Returns ``None`` when there is nothing to capture (no rect, no monitor).
    """
    rect = window.rect if window else None
    if window is not None and rect is not None and rect.global_rect:
        gx, gy, gw, gh = rect.global_rect
        x, y = int(round(gx)), int(round(gy))
        w, h = max(1, int(round(gw))), max(1, int(round(gh)))
        return CaptureRegion(
            ["-g", f"{x},{y} {w}x{h}", "-"], w, h, x, y, "window", rect.monitor
        )
    if window is not None:
        return None
    mon = _focused_monitor(monitors or [])
    if not mon:
        return None
    mx, my, mw, mh = monitor_logical_box(mon)
    name = str(mon.get("name", ""))
    return CaptureRegion(
        ["-o", name, "-"], max(1, int(round(mw))), max(1, int(round(mh))),
        int(round(mx)), int(round(my)), "monitor", name,
    )


def window_is_visible(window: Window, monitors: list[dict]) -> bool:
    """True when the window's workspace is currently shown on some monitor."""
    ws = str(window.workspace)
    for m in monitors:
        for key in ("activeWorkspace", "specialWorkspace"):
            w = m.get(key) or {}
            if ws and ws in (str(w.get("name", "")), str(w.get("id", ""))):
                return True
    return False


def _ws_name(client: dict) -> str:
    return str((client.get("workspace") or {}).get("name", ""))


def _box(client: dict) -> tuple[float, float, float, float]:
    (x, y), (w, h) = client.get("at") or (0, 0), client.get("size") or (0, 0)
    return float(x), float(y), float(w), float(h)


def _overlap_ratio(target: dict, other: dict) -> float:
    """Fraction of ``target``'s area covered by ``other``."""
    tx, ty, tw, th = _box(target)
    ox, oy, ow, oh = _box(other)
    if tw <= 0 or th <= 0:
        return 0.0
    ix = max(0.0, min(tx + tw, ox + ow) - max(tx, ox))
    iy = max(0.0, min(ty + th, oy + oh) - max(ty, oy))
    return ix * iy / (tw * th)


def _describe(client: dict) -> str:
    return f"'{client.get('class') or '?'}' ('{client.get('title') or ''}')"


def detect_occlusion(target_client: dict, clients: list[dict], monitors: list[dict]) -> str | None:
    """Why ``grim`` would photograph something other than ``target_client``; ``None`` if it is on top.

    Pure: works on ``hyprctl -j clients`` / ``monitors`` dicts.
    """
    address = target_client.get("address")
    mon_id = target_client.get("monitor")
    monitor = next((m for m in monitors if mon_id is not None and mon_id in (m.get("id"), m.get("name"))), None)
    target_ws = _ws_name(target_client)
    special = str(((monitor or {}).get("specialWorkspace") or {}).get("name") or "")
    if special and target_ws != special:
        cover = next((c for c in clients if _ws_name(c) == special and c.get("mapped", True)
                      and not c.get("hidden")), None)
        by = f" by {_describe(cover)}" if cover else ""
        return f"covered by active special workspace '{special}'{by}"

    target_ws_id = (target_client.get("workspace") or {}).get("id")
    target_focused = target_client.get("focusHistoryID") == 0
    for other in clients:
        if (other.get("address") == address or not other.get("mapped", True) or other.get("hidden")
                or (other.get("workspace") or {}).get("id") != target_ws_id):
            continue
        other_focused = other.get("focusHistoryID") == 0
        if other.get("fullscreen") and not target_client.get("fullscreen") and (other_focused or not target_focused):
            return f"covered by {_describe(other)}"
        on_top = other_focused or (not target_focused and not target_client.get("floating"))
        if other.get("floating") and on_top and _overlap_ratio(target_client, other) > 0.5:
            return f"covered by {_describe(other)}"
    return None


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def _run_grim(command: list[str]) -> tuple[int, bytes, str]:
    try:
        r = subprocess.run(command, capture_output=True, timeout=GRIM_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        return 127, b"", str(e)
    return r.returncode, r.stdout, r.stderr.decode("utf-8", errors="replace").strip()


def capture_screen(
    hypr: HyprlandClient,
    window: Window | None = None,
    *,
    elements: list[Element] | None = None,
    annotate_som: bool = True,
    runner: Callable[[list[str]], tuple[int, bytes, str]] = _run_grim,
) -> Snapshot:
    """PNG of a window (or the focused monitor) read from grim's stdout; no temp files."""
    elements = elements or []

    def fail(note: str) -> Snapshot:
        return Snapshot(snapshot_id="", window=window, mode="vision", note=note)

    try:
        monitors = hypr.monitors()
    except HyprlandError as e:
        if window is None:
            return fail(f"Hyprland unavailable: {e}")
        monitors = []
    if window is not None and monitors and not window_is_visible(window, monitors):
        return fail(
            f"Window {window.id} is on workspace '{window.workspace}', which is not visible; "
            "not capturing (kessel never changes your workspace or focus for a screenshot)."
        )
    if window is not None and monitors:
        try:
            clients = hypr.clients()
        except HyprlandError:
            clients = []
        target = next((c for c in clients if c.get("address") == window.id), None)
        if target is not None and (reason := detect_occlusion(target, clients, monitors)):
            return Snapshot(  # grim -g would return the covering window labelled as this one
                snapshot_id="", window=window, elements=elements, width=0, height=0, mode="vision",
                image_b64=None, image_mime=None,
                note=f"window_occluded: {reason}. Focus the target window or hide the covering overlay "
                "before visual capture, or use mode='ax'.",
            )
    region = capture_region_for_window(window, monitors)
    if region is None:
        return fail("Nothing to capture: the window has no geometry or no monitor is available.")

    code, png, err = runner(region.command)
    if code != 0 or png_size(png) is None:
        return fail(f"grim failed ({code}): {err or 'no PNG returned'}")

    note = [f"origin={region.origin_x},{region.origin_y}", f"size={region.width}x{region.height}"]
    phys = png_size(png)
    if Image is None and phys != (region.width, region.height):
        note.append(
            f"PNG is {phys[0]}x{phys[1]} physical px (Pillow missing, not resized): "
            f"multiply image coordinates by {region.width / phys[0]:.4f} before screenshot_to_global"
        )
    else:
        png = resize_png(png, region.width, region.height)
    use_som = bool(annotate_som and elements)
    if use_som:
        png = annotate_som_png(png, elements, region.origin_x, region.origin_y)
    note.append("1 PNG px = 1 logical px; global = origin + pixel")
    return Snapshot(
        snapshot_id="", window=window, elements=elements,
        width=region.width, height=region.height,
        mode="som" if use_som else "vision",
        image_b64=base64.b64encode(png).decode("ascii"), image_mime="image/png",
        note="; ".join(note),
    )


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def _fail(action: str, code: str, message: str, delivery_mode: str) -> ActionResult:
    return ActionResult(ok=False, action=action, code=code, message=message, delivery_mode=delivery_mode)


def _foreground_required(action: str, delivery_mode: str) -> ActionResult:
    return _fail(
        action, "foreground_required",
        f"{action} moves the real pointer; use delivery_mode='foreground'.", delivery_mode,
    )


def _with_pointer(action: str, delivery_mode: str, pointer_factory, use,
                  *, wlr_factory=None) -> tuple[str, ActionResult | None]:
    """Run ``use(pointer)`` on the native Wayland virtual pointer first, falling back to ``/dev/uinput``."""
    if pointer_factory is None:
        try:
            wlr = (wlr_factory or WlrVirtualPointer)()
            wlr.__enter__()
        except (WlrPointerUnavailable, OSError):
            wlr = None
        if wlr is not None:
            try:
                use(wlr)
            except OSError as e:
                return "wlr_virtual_pointer", _fail(
                    action, "wlr_pointer_failed", f"Wayland virtual pointer failed: {e}", delivery_mode
                )
            finally:
                wlr.__exit__(None, None, None)
            return "wlr_virtual_pointer", None

    try:
        pointer = (pointer_factory or UinputPointer)()
        pointer.__enter__()
    except OSError as e:
        return "hypr_uinput", _fail(
            action, "uinput_unavailable",
            f"/dev/uinput is not accessible ({e}); add your user to the 'input' group or a udev rule.",
            delivery_mode,
        )
    try:
        use(pointer)
    except OSError as e:
        return "hypr_uinput", _fail(action, "uinput_write_failed", f"uinput write failed: {e}", delivery_mode)
    finally:
        pointer.__exit__(None, None, None)
    return "hypr_uinput", None


def click_xy_wl(
    hypr: HyprlandClient,
    x: float,
    y: float,
    *,
    button: str = "left",
    click_count: int = 1,
    delivery_mode: str = "foreground",
    pointer_factory=None,
    wlr_factory=None,
) -> ActionResult:
    """Click at global logical ``(x, y)``: ``movecursor`` + native Wayland virtual pointer (or uinput fallback)."""
    if delivery_mode != "foreground":
        return _foreground_required("click_xy", delivery_mode)
    if button not in BUTTONS:
        return _fail("click_xy", "invalid_button", f"Unknown button '{button}'.", delivery_mode)
    if not hypr.move_cursor(x, y):
        return _fail("click_xy", "cursor_move_failed", "Hyprland refused to move the cursor.", delivery_mode)

    def _do_click(p) -> None:
        if hasattr(p, "nudge"):
            p.nudge()
            hypr.move_cursor(x, y)
            time.sleep(0.08)  # let GTK3/wxWidgets submenus register pointer_enter before button press
        p.click(button, click_count)

    path, err = _with_pointer("click_xy", delivery_mode, pointer_factory, _do_click, wlr_factory=wlr_factory)
    if err:
        return err
    return ActionResult(
        ok=True, action="click_xy", message=f"Clicked {button} x{click_count} at {x:g},{y:g}",
        path=path, delivery_mode="foreground", effect="unverifiable",
        data={"x": x, "y": y, "button": button, "click_count": click_count},
    )


def scroll_wl(
    hypr: HyprlandClient,
    direction: str,
    amount: int = 3,
    *,
    x: float | None = None,
    y: float | None = None,
    delivery_mode: str = "foreground",
    pointer_factory=None,
    wlr_factory=None,
) -> ActionResult:
    """Scroll the wheel (optionally after moving the cursor to ``(x, y)``)."""
    if delivery_mode != "foreground":
        return _foreground_required("scroll", delivery_mode)
    if direction not in SCROLL_AXES:
        return _fail(
            "scroll", "invalid_direction",
            f"Direction must be one of up, down, left, right (got '{direction}').", delivery_mode,
        )
    if x is not None and y is not None and not hypr.move_cursor(x, y):
        return _fail("scroll", "cursor_move_failed", "Hyprland refused to move the cursor.", delivery_mode)

    def _do_scroll(p) -> None:
        if x is not None and y is not None and hasattr(p, "nudge"):
            p.nudge()
            hypr.move_cursor(x, y)
            time.sleep(0.02)
        p.scroll(direction, amount)

    path, err = _with_pointer("scroll", delivery_mode, pointer_factory, _do_scroll, wlr_factory=wlr_factory)
    if err:
        return err
    return ActionResult(
        ok=True, action="scroll", message=f"Scrolled {direction} x{amount}",
        path=path, delivery_mode="foreground", effect="unverifiable",
        data={"direction": direction, "amount": amount, "x": x, "y": y},
    )
