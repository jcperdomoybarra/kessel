"""Task 32: Yes / No answers and Enter / space in a dialog ask before data is lost; OCR button borders."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard, activation_key
from kessel.core.types import Element, Window
from kessel.drivers.linux_common import atspi_focus
from tests.unit.test_modal_dialogs import DIALOG, ModalDriver
from tests.unit.test_mtp_runner import T3_ID, OpaqueAppDriver, make_runner

SAVE_QUESTIONS = (
    "Do you want to save the modified files?", "pe Do you want:to save the modified files?",
    "Save changes to document before closing?", "Do you want to save the changes you made?",
    "The document has been modified. Do you want to save it?", "Save the file?",
    "¿Guardar los cambios del documento «nota.txt» antes de cerrar?", "¿Desea guardar el documento?",
    "¿Quiere guardar las modificaciones?", "Se ha modificado el proyecto. ¿Guardarlo?",
    "¿Guardar el formulario? Si no guarda, los cambios se perderán.",
)
LOSING_QUESTIONS = (
    "Discard unsaved changes?", "Close without saving?", "Your changes will be lost. Continue?",
    "¿Descartar los cambios?", "¿Salir sin guardar?", "Los cambios no guardados se perderán. ¿Salir?",
    "foo.ui already exists. Do you want to replace it?", "El archivo ya existe. ¿Quiere reemplazarlo?",
    "Are you sure you want to delete 3 files?", "¿Seguro que quiere eliminar la carpeta?",
)
HARMLESS_QUESTIONS = (
    "Show tips at startup?", "Do you want to save the password?", "¿Quiere guardar la contraseña?",
    "Send a crash report?", "¿Abrir el enlace en el navegador?",
)


def risky(label, *texts, dialog=True):
    return RiskGuard().is_risky(Element(0, "button", label), dialog=dialog, screen=texts)[0]


class AnswerTest(unittest.TestCase):
    def test_no_to_a_save_question_asks_and_yes_does_not(self):
        for question in SAVE_QUESTIONS:
            for no, yes in (("No", "Yes"), ("No", "Sí")):
                self.assertTrue(risky(no, "Qt Linguist", question, yes, no), question)
                self.assertFalse(risky(yes, "Qt Linguist", question, yes, no), question)

    def test_yes_to_losing_data_asks_and_no_does_not(self):
        for question in LOSING_QUESTIONS:
            self.assertTrue(risky("Yes", "", question), question)
            self.assertTrue(risky("Sí", "", question), question)
            self.assertFalse(risky("No", "Save As", question), question)

    def test_innocuous_yes_no_and_non_dialogs_do_not_ask(self):
        for question in HARMLESS_QUESTIONS:
            for label in ("Yes", "No", "Sí"):
                self.assertFalse(risky(label, "App", question), (question, label))
        self.assertFalse(risky("No", "Do you want to save the changes?", dialog=False))
        self.assertFalse(risky("No", "Do you want to save the changes?", dialog=None))

    def test_ok_in_a_destructive_dialog_asks(self):
        for question in (*LOSING_QUESTIONS, "¿Borrar el archivo?", "Delete this file permanently?",
                         "Esta acción destruirá los datos.", "Remove the account?"):
            for label in ("Aceptar", "OK", "Accept"):
                self.assertTrue(risky(label, "Confirmar", question), (question, label))

    def test_ok_in_a_harmless_dialog_does_not_ask(self):
        for text in (*HARMLESS_QUESTIONS, "Guardar cambios", "Settings", "Ajustes guardados"):
            for label in ("Aceptar", "OK"):
                self.assertFalse(risky(label, "App", text), (text, label))
        self.assertFalse(risky("OK"))  # nothing readable: only a data-losing question makes an OK ask
        self.assertFalse(risky("Aceptar", "¿Borrar el archivo?", dialog=False))

    def test_a_dialog_that_says_nothing_readable_asks(self):
        self.assertTrue(risky("No"))


def buttons(*labels, focused="", default=""):
    return [(label, label == focused, label == default) for label in labels]


class DialogDriver(ModalDriver):
    """A modal dialog in front from the start; what it says and which button has the focus / is the default."""

    def __init__(self, question, labels, *, focused="", default="", field_focused=False, **kw):
        super().__init__(**kw)
        for window in self.windows:
            window.focused = False
        self.open_dialog(focused=True)  # where the keys go
        self.view = (buttons(*labels, focused=focused, default=default), bool(focused) or field_focused, [question])
        self.reads = 0

    def read_dialog(self, window):
        self.reads += 1
        return self.view

    def sent(self):
        return [c for c in self.calls if c[0] in ("keys", "type_text", "press", "fill", "click_xy")]


REPLACE = "El archivo ya existe. ¿Quiere reemplazarlo?"


def replace_dialog(**kw):
    return DialogDriver(REPLACE, ("Cancelar", "Reemplazar"), **{"focused": "Reemplazar", **kw})


class ActivationKeyTest(unittest.TestCase):
    def keys(self, driver, combo, **kw):
        return KesselEngine(driver).keys(combo, delivery_mode="foreground", **kw)

    def test_which_combos_activate(self):
        for combo, kind in (("Return", "enter"), ("enter", "enter"), ("KP_Enter", "enter"), ("ctrl+Return", "enter"),
                            ("space", "space"), ("shift+space", "space"), ("ctrl+space", ""), ("Escape", ""),
                            ("ctrl+l", ""), ("Tab", "")):
            self.assertEqual(activation_key(combo), kind, combo)

    def test_enter_and_space_on_a_focused_replace_button_ask(self):
        for combo in ("Return", "Enter", "KP_Enter", "space"):
            driver = replace_dialog()
            res = self.keys(driver, combo)
            self.assertEqual(res.code, "confirmation_required", combo)
            self.assertIn("'Reemplazar'", res.message)
            self.assertEqual(driver.sent(), [], combo)
            self.assertTrue(self.keys(driver, combo, confirmed=True).ok, combo)

    def test_enter_from_a_field_is_judged_by_the_default_button_and_space_is_typed(self):
        driver = replace_dialog(focused="", default="Reemplazar", field_focused=True)
        self.assertEqual(self.keys(driver, "Return").code, "confirmation_required")
        self.assertTrue(self.keys(driver, "space").ok)

    def test_the_focused_button_wins_over_the_default(self):
        self.assertTrue(self.keys(replace_dialog(focused="Cancelar", default="Reemplazar"), "Return").ok)
        save = ("Do you want to save the changes?", ("Yes", "No", "Cancel"))
        self.assertTrue(self.keys(DialogDriver(*save, default="Yes"), "Return").ok)
        self.assertEqual(self.keys(DialogDriver(*save, focused="No", default="Yes"), "Return").code,
                         "confirmation_required")

    def test_unknown_target_asks_only_where_something_can_be_lost(self):
        self.assertEqual(self.keys(replace_dialog(focused=""), "Return").code, "confirmation_required")
        harmless = DialogDriver("Show tips at startup?", ("Yes", "No"))
        self.assertTrue(self.keys(harmless, "Return").ok)

    def test_nothing_is_read_without_a_dialog_or_for_other_keys(self):
        driver = replace_dialog()
        self.assertTrue(self.keys(driver, "ctrl+l").ok)
        self.assertEqual(driver.reads, 0)
        driver.windows.pop()  # the dialog is gone
        self.assertTrue(self.keys(driver, "Return").ok)
        self.assertEqual(driver.reads, 0)
        for mode in ("delegated", "off"):
            engine = KesselEngine(replace_dialog(), risk_guard=RiskGuard(mode))
            self.assertTrue(engine.keys("Return", delivery_mode="foreground").ok, mode)

    def test_runner_keys_return(self):
        for extra, code in (({}, "confirmation_required"), ({"confirmed": True}, None)):
            driver = replace_dialog()
            out = make_runner(driver).run([{"op": "keys", "combo": "Return", "window": DIALOG, **extra}])
            self.assertEqual(out["error_code"], code, out["steps"])
            self.assertEqual(len(driver.sent()), 0 if code else 1)

    def test_runner_type_is_refused_before_anything_is_typed(self):
        for step in ({"text": "x.ui", "submit": True}, {"text": "a b"}, {"text": "x", "submit": True, "clear": True}):
            driver = replace_dialog()
            out = make_runner(driver).run([{"op": "type", "window": DIALOG, **step}])
            self.assertEqual(out["error_code"], "confirmation_required", (step, out["steps"]))
            self.assertEqual(driver.sent(), [], step)
        for step in ({"text": "x.ui"}, {"text": "a b", "submit": True, "confirmed": True}):
            driver = replace_dialog()
            out = make_runner(driver).run([{"op": "type", "window": DIALOG, **step}])
            self.assertTrue(out["ok"], (step, out["steps"]))
        field = replace_dialog(focused="", default="Cancelar", field_focused=True)
        self.assertTrue(make_runner(field).run([{"op": "type", "window": DIALOG, "text": "a b", "submit": True}])["ok"])

    def test_fill_submit_goes_to_the_default_button(self):
        driver = replace_dialog(focused="", default="Reemplazar")
        driver.elements = [Element(0, "entry", "Nombre")]
        engine = KesselEngine(driver)
        engine.inspect(DIALOG)
        self.assertEqual(engine.fill(0, "a", submit=True).code, "confirmation_required")
        self.assertEqual(driver.sent(), [])
        self.assertTrue(engine.fill(0, "a", submit=False).ok)


class ClickAnswerTest(unittest.TestCase):
    QUESTION = "Do you want to save the modified files?"

    def lines(self, question):
        return {"ocr_png": lambda png: ([{"text": question, "x": 40, "y": 20, "w": 300, "h": 14},
                                         {"text": "No", "x": 150, "y": 70, "w": 20, "h": 14}], "fake")}

    def click(self, question, match="No", **step):
        driver = DialogDriver(question, ("Yes", "No"), default="Yes")
        out = make_runner(driver, perception=self.lines(question)).run(
            [{"op": "click_text", "match": match, "window": DIALOG, **step}])
        return out, driver

    def test_click_text_no_by_ocr(self):
        out, driver = self.click(self.QUESTION)
        self.assertEqual(out["error_code"], "confirmation_required", out["steps"])
        self.assertEqual(driver.sent(), [])
        self.assertTrue(self.click(self.QUESTION, confirmed=True)[0]["ok"])
        self.assertTrue(self.click("Show tips at startup?")[0]["ok"])

    def test_press_no_asks_the_dialog_for_its_question(self):
        for question, ok in ((self.QUESTION, False), ("Show tips at startup?", True)):
            driver = DialogDriver(question, ("Yes", "No"))
            driver.elements = [Element(0, "button", "No")]
            engine = KesselEngine(driver)
            engine.inspect(DIALOG)
            self.assertEqual(engine.press(0).ok, ok, question)
            self.assertTrue(engine.press(0, confirmed=True).ok)

    def test_structured_click_text_no(self):
        driver = DialogDriver(self.QUESTION, ("Yes", "No"))
        driver.elements = [Element(0, "button", "No")]
        out = make_runner(driver, perception=None).run(
            [{"op": "read_screen", "window": DIALOG, "mode": "structured"}, {"op": "click_text", "match": "No"}])
        self.assertEqual(out["error_code"], "confirmation_required", out["steps"])
        self.assertEqual(driver.sent(), [])


class OcrButtonBorderTest(unittest.TestCase):
    """OCR reads the button borders as '|' and '[' and fuses the row into one line."""

    WORDS = (("Cerrar", 108.0, 78.0, 130.0, 16.0), ("sin", 169.0, 69.0, 18.0, 29.0), ("guardar", 191.0, 78.0, 46.0, 16.0),
             ("|", 244.0, 69.0, 5.0, 29.0), ("[", 253.0, 69.0, 9.0, 29.0), ("(Cancelar", 261.0, 78.0, 71.0, 16.0))
    LINE = {"text": "Cerrar sin guardar | [ (Cancelar", "x": 108.0, "y": 69.0, "w": 224.0, "h": 29.0}

    def click(self, match, words):
        driver = ModalDriver()
        driver.open_dialog()
        line = {**self.LINE, **({"words": self.WORDS} if words else {})}
        out = make_runner(driver, perception={"ocr_png": lambda png: ([dict(line)], "fake")}).run(
            [{"op": "click_text", "match": match, "window": DIALOG}])
        return out, driver.ops("click_xy")

    def test_the_safe_button_is_clicked_and_the_destructive_one_still_asks(self):
        for words in (True, False):
            out, clicks = self.click("Cancelar", words)
            self.assertTrue(out["ok"], (words, out["steps"]))
            self.assertEqual(len(clicks), 1)
            for match in ("Cerrar sin guardar", "sin guardar", "guardar"):
                out, clicks = self.click(match, words)
                self.assertEqual(out["error_code"], "confirmation_required", (words, match, out["steps"]))
                self.assertEqual(clicks, [])


class ReadDialogTest(unittest.TestCase):
    def test_buttons_focus_default_and_texts_from_at_spi(self):
        showing, focused, default = 1 << 25, 1 << 12, 1 << (39 - 32)
        nodes = {  # object: (role, state words, name, children)
            "alert": (2, (showing, 0), "Pregunta", ["label", "cancel", "replace", "hidden"]),
            "label": (29, (showing, 0), REPLACE, []),
            "cancel": (43, (showing, 0), "Cancelar", []),
            "replace": (43, (showing | focused, default), "Reemplazar", []),
            "hidden": (43, (0, 0), "Borrar", []),
        }

        def answer(obj, method, arg):
            role, state, name, kids = nodes[obj]
            return {"ChildCount": (len(kids),), "GetRole": (role,), "GetState": (list(state),), "Name": (name,),
                    "Description": ("",), "GetChildren": ([(k,) for k in kids],)}[arg if method == "Get" else method]

        # children come back as tuples, as D-Bus object references do
        nodes.update({(k,): v for k, v in list(nodes.items())})
        atspi = SimpleNamespace(find_window=lambda w: ("alert",), prop=lambda n: ("props", "Get", n),
                                many=lambda calls, ms=0: [answer(o, m, a) for o, _, m, a in calls])
        got = atspi_focus.read_dialog(atspi, Window("1", 1, "xed", ""))
        self.assertEqual(got, ([("Cancelar", False, False), ("Reemplazar", True, True)], True, [REPLACE]))


class ClearOnlyTest(unittest.TestCase):
    """Spanish 'Borrar' on a developer-id clear control is not a delete; outside dialogs only."""

    def _risky(self, label, aid="", dialog=None):
        attrs = {"automation_id": aid} if aid else {}
        return RiskGuard().is_risky(Element(0, "button", label, attributes=attrs), dialog=dialog)[0]

    def test_clear_ids_exempt_only_a_bare_borrar(self):
        for aid in ("clearButton", "ClearButton", "btnClear", "clear_button", "clear.button", "clear"):
            self.assertFalse(self._risky("Borrar", aid), aid)
            self.assertTrue(self._risky("Borrar", aid, dialog=True), aid)
        self.assertFalse(self._risky("Borrar", "bt_clear"))

    def test_other_labels_and_ids_stay_risky(self):
        for label, aid in (("Borrar", ""), ("Borrar", "deleteButton"), ("Borrar", "clearHistoryButton"),
                           ("Borrar", "PrimaryButton"), ("Borrar", "clearAll"),
                           ("Borrar", "clearMemoryButton"), ("Borrar", "removeButton"),
                           ("Borrar todo", "clearButton"), ("Borrar entrada", "clearButton"),
                           ("Eliminar", "clearButton"), ("Delete", "clearButton")):
            self.assertTrue(self._risky(label, aid), (label, aid))

    def test_runner_click_text_allows_clear_and_blocks_real_deletes(self):
        class Recorder(OpaqueAppDriver):
            def __init__(self, elements):
                super().__init__(elements=elements)
                self.presses = []

            def press(self, element, *, delivery_mode="background"):
                self.presses.append(element.label)
                return super().press(element, delivery_mode=delivery_mode)

        def click(elements, match):
            driver = Recorder(elements)
            out = make_runner(driver, perception=None).run([
                {"op": "focus", "window": T3_ID},
                {"op": "read_screen", "mode": "structured"},
                {"op": "click_text", "match": match},
            ])
            return out, driver

        out, driver = click([Element(0, "button", "Borrar",
                                     attributes={"automation_id": "clearButton"})], "Borrar")
        self.assertTrue(out["ok"], out["steps"])
        self.assertEqual(driver.presses, ["Borrar"])
        for label, aid in (("Borrar", "deleteButton"), ("Eliminar", "clearButton"),
                           ("Borrar todo", "clearButton")):
            out, driver = click([Element(0, "button", label, attributes={"automation_id": aid})], label)
            self.assertEqual(out["error_code"], "confirmation_required", (label, aid))
            self.assertEqual(driver.presses, [], (label, aid))
            self.assertEqual(driver.ops("click_xy"), [], (label, aid))

    def test_runner_click_text_keeps_borrar_clear_blocked_in_a_dialog(self):
        class DialogRecorder(ModalDriver):
            def __init__(self, elements):
                super().__init__(elements=elements)
                self.open_dialog()
                self.presses = []

            def press(self, element, *, delivery_mode="background"):
                self.presses.append(element.label)
                return super().press(element, delivery_mode=delivery_mode)

        driver = DialogRecorder([Element(0, "button", "Borrar",
                                         attributes={"automation_id": "clearButton"})])
        out = make_runner(driver, perception=None).run([
            {"op": "focus", "window": DIALOG},
            {"op": "read_screen", "mode": "structured"},
            {"op": "click_text", "match": "Borrar"},
        ])
        self.assertEqual(out["error_code"], "confirmation_required", out["steps"])
        self.assertEqual(driver.presses, [])
        self.assertEqual(driver.ops("click_xy"), [])


if __name__ == "__main__":
    unittest.main()
