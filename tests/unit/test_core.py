"""Unit tests for kessel.core using an in-memory MockDriver."""

from __future__ import annotations

import ast
import json
import unittest
from dataclasses import replace
from pathlib import Path

from kessel.core import (
    ActionResult,
    DoctorCheck,
    Element,
    HookRegistry,
    KesselEngine,
    MediaState,
    OSDriver,
    Rect,
    RiskGuard,
    Snapshot,
    SnapshotStore,
    Window,
)

CORE_DIR = Path(__file__).resolve().parents[2] / "kessel" / "core"
FORBIDDEN_IMPORTS = {"gi", "fcntl", "termios", "subprocess", "dbus"}
FORBIDDEN_WORDS = ("hyprctl", "atspi", "wtype", "ydotool")

# cdp.py spawns the dedicated, cross-platform browser instance (launch_cdp_browser); nothing else may.
SUBPROCESS_ALLOWED = {"cdp.py"}


class MockDriver(OSDriver):
    name = "mock"

    def __init__(self, elements=None, windows=None):
        self.elements = elements if elements is not None else []
        self.windows = windows if windows is not None else [
            Window("0x1", 100, "firefox", "Mozilla Firefox", focused=True),
            Window("0x2", 200, "kitty", "~/Projects"),
        ]
        self.calls: list[tuple] = []
        self.fresh = (True, "")

    def doctor(self):
        return [DoctorCheck("mock", True, "ok")]

    def list_windows(self):
        return self.windows

    def move_window(self, window_id, workspace, *, follow=False):
        self.calls.append(("move_window", window_id, workspace, follow))
        return ActionResult(True, "move_window")

    def focus_window(self, window_id):
        self.calls.append(("focus_window", window_id))
        return ActionResult(True, "focus_window")

    def inspect(self, window=None, *, seen_only=True, max_elements=200):
        self.calls.append(("inspect",))
        return Snapshot("", window, [replace(e) for e in self.elements])

    def capture_visual(self, window=None, *, annotate_som=True):
        self.calls.append(("capture_visual",))
        return Snapshot("", window, [], mode="visual", image_b64="AAAA", image_mime="image/png")

    def press(self, element, *, delivery_mode="background"):
        self.calls.append(("press", element.label))
        return ActionResult(True, "press", delivery_mode=delivery_mode)

    def fill(self, element, text, *, submit=False, delivery_mode="background"):
        self.calls.append(("fill", element.label, text, submit))
        return ActionResult(True, "fill", delivery_mode=delivery_mode)

    def keys(self, combo, *, delivery_mode="background"):
        self.calls.append(("keys", combo))
        return ActionResult(True, "keys")

    def type_text(self, text, *, delivery_mode="background"):
        self.calls.append(("type_text", text))
        return ActionResult(True, "type_text")

    def click_xy(self, x, y, *, button="left", click_count=1, delivery_mode="foreground"):
        self.calls.append(("click_xy", x, y))
        return ActionResult(True, "click_xy", delivery_mode=delivery_mode)

    def scroll(self, direction, amount=3, *, x=None, y=None, delivery_mode="foreground"):
        self.calls.append(("scroll", direction, amount))
        return ActionResult(True, "scroll", delivery_mode=delivery_mode)

    def media_status(self):
        return [MediaState("spotify", "Playing")]

    def media_control(self, action, player=None):
        self.calls.append(("media_control", action, player))
        return ActionResult(True, "media_control")

    def verify_element_fresh(self, element):
        return self.fresh

    def calls_named(self, name):
        return [c for c in self.calls if c[0] == name]


def button(label, role="button", rect=None):
    return Element(0, role, label, rect=rect, native_ref=object())


def make_engine(labels=("OK",), **kwargs):
    driver = MockDriver([button(label) for label in labels])
    engine = KesselEngine(driver, **kwargs)
    snap = engine.inspect("firefox")
    return engine, driver, snap


class TestCore(unittest.TestCase):
    def test_core_has_no_os_specific_imports(self):
        files = list(CORE_DIR.glob("*.py"))
        self.assertTrue(files)
        for path in files:
            source = path.read_text()
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    mods = [node.module or ""]
                else:
                    continue
                for mod in mods:
                    if mod == "subprocess" and path.name in SUBPROCESS_ALLOWED:
                        continue
                    self.assertNotIn(mod.split(".")[0], FORBIDDEN_IMPORTS, f"{path.name}: {mod}")
            lowered = source.lower()
            for word in FORBIDDEN_WORDS:
                self.assertNotIn(word, lowered, f"{path.name} mentions {word}")

    def test_snapshot_tokens_and_stale_rejection(self):
        engine, driver, snap = make_engine(["OK", "Cancel"])
        el = snap.elements[0]
        self.assertEqual(len(el.token), 16)
        self.assertNotEqual(el.token, snap.elements[1].token)
        self.assertTrue(engine.press(0, token=el.token, snapshot_id=snap.snapshot_id).ok)
        self.assertEqual(len(driver.calls_named("press")), 1)

        bad = engine.press(0, token="deadbeefdeadbeef")
        self.assertFalse(bad.ok)
        self.assertEqual(bad.code, "stale_element")
        self.assertEqual(engine.press(99).code, "stale_element")
        self.assertEqual(engine.press(0, snapshot_id="nope").code, "stale_element")

        # A newer snapshot invalidates tokens of the old one.
        engine.inspect("firefox")
        old = engine.press(0, token=el.token)
        self.assertEqual(old.code, "stale_element")
        self.assertEqual(len(driver.calls_named("press")), 1)

    def test_snapshot_store_is_bounded_and_deterministic(self):
        store = SnapshotStore()
        first = store.register(Snapshot("s0", None, [button("A")]))
        token = first.elements[0].token
        for i in range(1, 12):
            store.register(Snapshot(f"s{i}", None, [button("A")]))
        self.assertIsNone(store.get("s0"))
        self.assertEqual(store.latest_snapshot_id, "s11")
        again = SnapshotStore().register(Snapshot("s0", None, [button("A")]))
        self.assertEqual(again.elements[0].token, token)
        self.assertTrue(store.register(Snapshot("", None, [])).snapshot_id)

    def test_live_freshness_check_prevents_a1_bug(self):
        engine, driver, _ = make_engine()
        driver.fresh = (False, "label changed")
        res = engine.press(0)
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "stale_element")
        self.assertIn("label changed", res.message)
        self.assertEqual(driver.calls_named("press"), [])

    def test_risk_guard_enforce_delegated_off(self):
        risky = ["Post", "Publicar", "Borrar", "Delete", "Send", "Comprar",
                 "Programar post"]  # whole word "post" is blocked on purpose
        safe = ["Homero", "Pausa (k)", "Customize Sidebar", "Payment settings"]
        engine, driver, _ = make_engine(risky + safe)
        for i, label in enumerate(risky):
            res = engine.press(i)
            self.assertEqual(res.code, "confirmation_required", label)
            self.assertTrue(engine.press(i, confirmed=True).ok, label)
        for i, label in enumerate(safe, start=len(risky)):
            self.assertTrue(engine.press(i).ok, label)
        self.assertEqual(len(driver.calls_named("press")), len(risky) + len(safe))

        for mode in ("delegated", "off"):
            engine, driver, _ = make_engine(["Delete"], risk_guard=RiskGuard(mode))
            self.assertTrue(engine.press(0).ok, mode)
        with self.assertRaises(ValueError):
            RiskGuard("nope")

    def test_risk_guard_asks_before_trashing(self):
        guard = RiskGuard()
        for label in ("Mover a la papelera", "Mover ala papelera", "Mover a papelera", "Tirar 3 a la Papelera…",
                      "Vaciar la papelera", "Vaciar papelera", "Suprimir", "Suprimir archivo", "Move to Trash", "Move to the Rubbish Bin", "Move to Bin",
                      "Move to Wastebasket", "Empty Trash"):
            self.assertTrue(guard.is_risky(Element(0, "menu item", label))[0], label)
        # opening the trash or taking something out of it loses nothing
        for label in ("Papelera", "Abrir la papelera", "Trash", "Open Trash", "Restaurar de la papelera",
                      "Restore from Trash", "Binary", "Suprimido"):
            self.assertFalse(guard.is_risky(Element(0, "menu item", label))[0], label)

    def test_risk_guard_asks_before_losing_work(self):
        guard = RiskGuard()
        for label in ("Cerrar sin guardar", "Salir sin guardar", "No guardar", "Descartar", "Descartar cambios",
                      "Close without Saving", "Quit without saving", "Exit Without Saving", "Don't Save",
                      "Don\u2019t save", "Dont Save", "Do not save", "Discard", "Discard changes", "Sobrescribir",
                      "Sobreescribir", "Overwrite", "Revertir", "Revert", "Revert to Saved", "Reemplazar archivo",
                      "Replace file"):
            self.assertTrue(guard.is_risky(Element(0, "push button", label))[0], label)
        for label in ("Guardar", "Guardar como...", "Cerrar", "Cancelar", "Save", "Save As…", "Close", "Cancel",
                      "Reemplazar", "Reemplazar todo", "Replace", "Replace All"):
            self.assertFalse(guard.is_risky(Element(0, "push button", label))[0], label)

    def test_risk_guard_replace_asks_only_in_an_overwrite_question(self):
        guard = RiskGuard()
        overwrite = ("Ya existe un archivo llamado «lista.txt». ¿Quiere", "Cancelar", "Reemplazar")
        english = ("A file named “a.txt” already exists. Do you want to replace it?", "Cancel", "Replace")
        conflict = ("Confirmar para reemplazar archivos", "Omitir", "Reemplazar todo", "Reemplazar")
        find_bar = ("lista.txt", "Buscar:", "Reemplazar por:", "Reemplazar", "Reemplazar todo")
        find_dialog = ("Buscar y reemplazar", "Buscar todo", "Reemplazar", "Reemplazar todo")
        cases = (
            (True, overwrite, True), (True, english, True), (True, conflict, True),
            (True, ("Cancelar", "Reemplazar"), True), (True, (), True),  # in doubt inside a dialog, ask
            (True, find_dialog, False), (True, ("Find and Replace", "Replace All"), False),
            (False, find_bar, False), (False, find_bar + ("este archivo ya existe",), False),
            (False, ("Reemplazar",), False),
            (False, overwrite, True),  # a question drawn inside a window: web page, driver without modality
        )
        for label in ("Reemplazar", "Replace", "Reemplazar todo", "Replace All"):
            for dialog, screen, risky in cases:
                got = guard.is_risky(Element(0, "push button", label), dialog=dialog, screen=screen)[0]
                self.assertEqual(got, risky, (label, dialog, screen))
        self.assertFalse(guard.is_risky(Element(0, "push button", "Cancelar"), dialog=True, screen=overwrite)[0])

    def test_press_reemplazar_in_a_dialog_requires_confirmation(self):
        for modal, mode, allowed in ((True, "enforce", False), (False, "enforce", True),
                                     (True, "delegated", True), (True, "off", True)):
            engine, driver, _ = make_engine(["Reemplazar"], risk_guard=RiskGuard(mode))
            driver.reports_modal = True
            driver.windows[0].modal = modal
            engine.inspect(driver.windows[0].id)
            self.assertEqual(engine.press(0).ok, allowed, (modal, mode))
            self.assertTrue(engine.press(0, confirmed=True).ok)

    def test_risk_guard_fill_submit(self):
        engine, driver, _ = make_engine(["Send"])
        self.assertEqual(engine.fill(0, "hi", submit=True).code, "confirmation_required")
        self.assertEqual(driver.calls_named("fill"), [])
        self.assertTrue(engine.fill(0, "hi", submit=True, confirmed=True).ok)

        engine, driver, _ = make_engine(["Message"])
        driver.elements[0].role = "text"
        engine.inspect("firefox")
        self.assertTrue(engine.fill(0, "hi").ok)

        # A non-actionable role is only risky when submit=True.
        guard = RiskGuard()
        label = Element(0, "text", "Delete")
        self.assertFalse(guard.is_risky(label)[0])
        self.assertTrue(guard.is_risky(label, submit=True)[0])

    def test_input_fence_aborts_before_driver(self):
        engine, driver, _ = make_engine()

        def fence():
            raise RuntimeError("user is typing")

        self.assertEqual(engine.press(0, input_fence=fence).code, "input_interrupted")
        self.assertEqual(engine.fill(0, "x", input_fence=fence).code, "input_interrupted")
        self.assertEqual(engine.keys("ctrl+l", input_fence=fence).code, "input_interrupted")
        self.assertEqual(engine.type_text("x", input_fence=fence).code, "input_interrupted")
        res = engine.click_xy(1, 1, delivery_mode="foreground", input_fence=fence)
        self.assertEqual(res.code, "input_interrupted")
        res = engine.scroll("down", delivery_mode="foreground", input_fence=fence)
        self.assertEqual(res.code, "input_interrupted")
        self.assertEqual(
            [c for c in driver.calls if c[0] != "inspect" and c[0] != "capture_visual"], []
        )

    def test_click_xy_and_scroll_require_foreground(self):
        engine, driver, _ = make_engine()
        self.assertEqual(engine.click_xy(5, 6).code, "foreground_required")
        self.assertEqual(engine.scroll("down").code, "foreground_required")
        self.assertEqual(driver.calls_named("click_xy"), [])
        self.assertEqual(driver.calls_named("scroll"), [])
        self.assertTrue(engine.click_xy(5, 6, delivery_mode="foreground").ok)
        self.assertTrue(engine.scroll("down", 2, delivery_mode="foreground").ok)
        self.assertEqual(len(driver.calls_named("click_xy")), 1)
        self.assertEqual(len(driver.calls_named("scroll")), 1)

    def test_opaque_app_triggers_visual_fallback(self):
        driver = MockDriver([])
        engine = KesselEngine(driver)
        snap = engine.inspect("firefox")
        self.assertEqual(len(driver.calls_named("capture_visual")), 1)
        self.assertEqual(snap.mode, "visual")
        self.assertIn("visual capture", snap.note)
        self.assertEqual(engine.snapshots.latest_snapshot_id, snap.snapshot_id)

        driver = MockDriver([])
        snap = KesselEngine(driver).inspect("firefox", fallback_visual=False)
        self.assertEqual(driver.calls_named("capture_visual"), [])
        self.assertEqual(snap.mode, "ax")

    def test_hooks_receive_rect_and_never_break_action(self):
        rect = Rect(10, 20, 30, 40)
        driver = MockDriver([button("OK", rect=rect)])
        hooks = HookRegistry()
        seen = []

        def broken(r, action, label):
            raise RuntimeError("boom")

        hooks.on_action_rect(broken)
        hooks.on_action_rect(lambda r, a, l: seen.append((r, a, l)))
        engine = KesselEngine(driver, hooks=hooks)
        engine.inspect("firefox")
        self.assertTrue(engine.press(0).ok)
        self.assertEqual(seen, [(rect, "press", "OK")])
        engine.click_xy(7, 8, delivery_mode="foreground")
        self.assertEqual(seen[-1][0], Rect(7, 8, 1, 1))

    def test_window_resolution_and_json_serialization(self):
        engine, driver, snap = make_engine()
        self.assertEqual(engine.resolve_window().id, "0x1")  # focused
        self.assertEqual(engine.resolve_window("0x2").app, "kitty")
        self.assertEqual(engine.resolve_window(200).id, "0x2")
        self.assertEqual(engine.resolve_window("KITTY").id, "0x2")
        self.assertEqual(engine.resolve_window("mozilla").id, "0x1")
        self.assertIsNone(engine.resolve_window("nothing"))
        self.assertEqual(engine.focus_window("kitty").ok, True)
        self.assertEqual(engine.move_window("kitty", "3", follow=True).ok, True)
        self.assertEqual(engine.focus_window("nothing").code, "window_not_found")

        # two windows of one app (JC's minimized Chrome + Kessel's CDP Chrome): visible/focused wins
        driver.windows[:] = [
            Window("0xa", 1, "Google-chrome", "Nueva pestaña - Google Chrome", on_screen=False),
            Window("0xb", 2, "Google-chrome", "Printables - Google Chrome", on_screen=True),
            Window("0xc", 3, "Google-chrome", "Docs - Google Chrome", on_screen=True, focused=True),
        ]
        self.assertEqual(engine.resolve_window("google-chrome").id, "0xc")  # focused first
        driver.windows[2] = replace(driver.windows[2], focused=False)
        self.assertEqual(engine.resolve_window("google-chrome").id, "0xb")  # then on screen, driver order
        self.assertEqual(engine.resolve_window("Google Chrome").id, "0xb")  # title substring: same rule

        res = ActionResult(True, "press", snapshot=snap)
        for obj in (snap, res, snap.elements[0], snap.window):
            payload = json.dumps(obj.to_dict())
            self.assertNotIn("native_ref", payload)
        self.assertNotIn("native_ref", snap.elements[0].to_dict())
        json.dumps(DoctorCheck("a", True, "b").to_dict())
        json.dumps(MediaState("p", "Playing").to_dict())
        json.dumps(Rect(1, 2, 3, 4, global_rect=(1, 2, 3, 4)).to_dict())


if __name__ == "__main__":
    unittest.main()
