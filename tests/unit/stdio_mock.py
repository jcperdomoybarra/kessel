"""Driver factory for ``kessel serve-stdio --driver tests.unit.stdio_mock:make_driver`` in tests.

Stdlib + ``kessel.core`` only, so the child runs under any interpreter (no ``gi``).
"""

from __future__ import annotations

from kessel.core.types import ActionResult, DoctorCheck, Element, Rect, Snapshot, Window
from tests.unit.test_core import MockDriver

WINDOW_ID = "0x55a3c2d1e0f0"


def _foreground_required(action: str, delivery_mode: str) -> ActionResult:
    return ActionResult(False, action, code="foreground_required", delivery_mode=delivery_mode,
                        message=f"{action} sends real keystrokes; retry with delivery_mode='foreground'.")


class StdioMockDriver(MockDriver):
    """MockDriver with the real driver's delivery rules (keystrokes only in foreground)."""

    def keys(self, combo, *, delivery_mode="background"):
        if delivery_mode != "foreground":
            return _foreground_required("keys", delivery_mode)
        return ActionResult(True, "keys", path="wtype", delivery_mode=delivery_mode)

    def type_text(self, text, *, delivery_mode="background"):
        if delivery_mode != "foreground":
            return _foreground_required("type_text", delivery_mode)
        return ActionResult(True, "type_text", path="wtype", delivery_mode=delivery_mode)

    def press(self, element, *, delivery_mode="background"):
        return ActionResult(True, "press", verified=True, effect="confirmed", path="atspi_action",
                            delivery_mode=delivery_mode)

    def fill(self, element, text, *, submit=False, delivery_mode="background"):
        # A React field (Brave/X) rejects EditableText: Kessel needs real keystrokes.
        if element.attributes.get("react") and delivery_mode != "foreground":
            return _foreground_required("fill", delivery_mode)
        return ActionResult(True, "fill", verified=True, effect="confirmed", readback=text,
                            path="paste" if delivery_mode == "foreground" else "editable_text",
                            delivery_mode=delivery_mode)

    def click_xy(self, x, y, *, button="left", click_count=1, delivery_mode="foreground"):
        res = super().click_xy(x, y, button=button, click_count=click_count, delivery_mode=delivery_mode)
        res.data = {"x": x, "y": y}  # echoed so tests see the coordinates that reached the driver
        return res

    def scroll(self, direction, amount=3, *, x=None, y=None, delivery_mode="foreground"):
        res = super().scroll(direction, amount, x=x, y=y, delivery_mode=delivery_mode)
        res.data = {"x": x, "y": y}
        return res


HYBRID_ORIGIN = (1690, 969)  # the OrcaSlicer window from the Ace E2E run


class HybridMockDriver(StdioMockDriver):
    """OrcaSlicer/PrusaSlicer: dozens of unlabeled spin buttons, OpenGL buttons invisible to AT-SPI."""

    def capture_visual(self, window=None, *, annotate_som=True):
        self.calls.append(("capture_visual", annotate_som))
        x, y = HYBRID_ORIGIN
        return Snapshot("", window, [], width=420, height=300, mode="vision", image_b64="BBBB",
                        image_mime="image/png",
                        note=f"origin={x},{y}; size=420x300; 1 PNG px = 1 logical px; global = origin + pixel")


def make_hybrid_driver() -> HybridMockDriver:
    x, y = HYBRID_ORIGIN
    elements = [Element(0, "spin button", "", rect=Rect(0, 0, 60, 20, global_rect=(x + 10.0, y + 22.0 * i, 60.0, 20.0)))
                for i in range(36)]
    elements.append(Element(0, "label", "Layer height"))
    windows = [Window(WINDOW_ID, 5151, "OrcaSlicer", "OrcaSlicer", workspace="1", focused=True,
                      rect=Rect(x, y, 420, 300, global_rect=(float(x), float(y), 420.0, 300.0)))]
    return HybridMockDriver(elements, windows)


PRUSA_ORIGIN, PRUSA_SIZE = (1440, -111), (1920, 1056)  # DP-1 from the Printables/PrusaSlicer stress test


class PrusaMockDriver(StdioMockDriver):
    """PrusaSlicer: 5 AT-SPI controls (3 labeled) on a big window; the 3D canvas is pixels only."""

    def capture_visual(self, window=None, *, annotate_som=True):
        (x, y), (w, h) = PRUSA_ORIGIN, PRUSA_SIZE
        return Snapshot("", window, [], width=w, height=h, mode="vision", image_b64="CCCC", image_mime="image/png",
                        note=f"origin={x},{y}; size={w}x{h}; 1 PNG px = 1 logical px; global = origin + pixel")


def make_prusa_driver() -> PrusaMockDriver:
    (x, y), (w, h) = PRUSA_ORIGIN, PRUSA_SIZE
    elements = [Element(0, "push button", label, rect=Rect(0, 0, 80, 24, global_rect=(x + 20.0 + 90 * i, y + 40.0, 80.0, 24.0)))
                for i, label in enumerate(("Plater", "Print Settings", "Slice now", "", ""))]
    windows = [Window(WINDOW_ID, 6161, "PrusaSlicer", "prueba-hueco-v1 - PrusaSlicer", workspace="1", focused=True,
                      rect=Rect(x, y, w, h, global_rect=(float(x), float(y), float(w), float(h))))]
    return PrusaMockDriver(elements, windows)


def make_driver() -> StdioMockDriver:
    elements = [
        Element(0, "button", "OK", rect=Rect(10, 20, 80, 30, global_rect=(110.4, 220.0, 80.0, 30.0))),
        Element(0, "button", "Post"),
        Element(0, "entry", "What's happening?", attributes={"editable": True, "react": True}),
    ]
    windows = [
        Window(WINDOW_ID, 4242, "brave-browser", "X - Brave", workspace="2", focused=True,
               rect=Rect(100, 200, 640, 480, global_rect=(100.0, 200.0, 640.0, 480.0))),
        Window("0x2", 4343, "kitty", "~/Projects", workspace="1", on_screen=False),
    ]
    return StdioMockDriver(elements, windows)


class FocusLossMockDriver(StdioMockDriver):
    """A web field that never gains real focus: Kessel's fill refuses instead of typing blind."""

    def fill(self, element, text, *, submit=False, delivery_mode="background"):
        if delivery_mode != "foreground":
            return _foreground_required("fill", delivery_mode)
        return ActionResult(False, "fill", code="focus_failed", path="paste", delivery_mode=delivery_mode,
                            message="The field did not gain verified focus; nothing was typed.")


def make_focus_loss_driver() -> FocusLossMockDriver:
    base = make_driver()
    return FocusLossMockDriver(base.elements, base.windows)


class UnicodeMockDriver(StdioMockDriver):
    """Echoes typed/filled text (including non-ASCII) so encoding round-trips can be asserted."""

    def doctor(self):
        return [DoctorCheck("unicode", True, "listo ñ € →")]

    def type_text(self, text, *, delivery_mode="background"):
        res = super().type_text(text, delivery_mode=delivery_mode)
        res.readback = text
        res.message = f"typed: {text}"
        res.data = {"typed": text, "codepoints": [ord(c) for c in text]}
        return res


def make_unicode_driver() -> UnicodeMockDriver:
    base = make_driver()
    return UnicodeMockDriver(base.elements, base.windows)
