"""Reading Chrome/Chromium/Brave/Edge pages WITHOUT Kessel's CDP connection (UIA, AT-SPI, runner)."""

from __future__ import annotations

import types
import unittest
from dataclasses import replace
from unittest import mock

from kessel.adapters.mcp.runner import MtpRunner, _browser_chrome_only
from kessel.core.cdp import CdpClient, CdpConfig
from kessel.core.engine import KesselEngine
from kessel.core.types import Element, Rect, Snapshot, Window
from kessel.drivers.linux_common import atspi as atspi_mod
from kessel.drivers.windows_uia import WindowsUiaDriver
from kessel.drivers.windows_uia import uia as U
from kessel.drivers.windows_uia.uia import UiaClient
from tests.unit.stdio_mock import StdioMockDriver
from tests.unit.test_cdp_integration import RecordingPerception
from tests.unit.test_windows_uia import (
    APP,
    APP_ID,
    FakeBackend,
    FakeElement,
    FakeWin32,
    info,
    node,
)

ARTICLE = [
    "Alan Turing",
    "Alan Mathison Turing (23 June 1912 – 7 June 1954) was an English mathematician.",
]
BROWSER = Window(
    "0xb1", 500, "brave-browser", "Alan Turing - Wikipedia - Brave", focused=True,
    rect=Rect(0, 0, 1200, 800, global_rect=(0.0, 0.0, 1200.0, 800.0)),
)


# -- Windows UI Automation ---------------------------------------------------------


class TextBackend(FakeBackend):
    """Fake UIA backend that can answer TextPattern reads for selected document nodes."""

    def __init__(self, *nodes, trees=None, texts=None):
        super().__init__(*nodes, trees=trees)
        self.texts = dict(texts or {})

    def read_text(self, ref):
        self.calls.append(("read_text", ref))
        if ref in self.texts:
            return self.texts[ref]
        raise U.UiaError("not_supported", "no text pattern")


def windows_driver(backend, *, exe=r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
    win32 = FakeWin32(info(APP, exe=exe, title="Example - Google Chrome"))
    return WindowsUiaDriver(win32, UiaClient(backend)), win32


def tree_with(*children, root_name="Example - Google Chrome"):
    root = node("root", U.WINDOW, root_name, rect=(100.0, 50.0, 800.0, 600.0))
    return {APP: [root, *children]}


class WindowsPageTextTests(unittest.TestCase):
    def test_document_text_pattern_returns_visible_page_text_without_cdp_or_ocr(self):
        doc = node("doc", U.DOCUMENT, "", rect=(110.0, 130.0, 780.0, 500.0), patterns=["text"])
        backend = TextBackend(trees=tree_with(doc), texts={"doc": "Alan Turing\n\nEnglish mathematician  and\nlogician"})
        driver, _ = windows_driver(backend)
        win = next(w for w in driver.list_windows() if w.id == APP_ID)
        self.assertEqual(driver.page_texts(win), ["Alan Turing", "English mathematician and", "logician"])
        self.assertIn(("read_text", "doc"), backend.calls)

    def test_document_children_fallback_returns_visible_text_and_links_only(self):
        doc = node("doc", U.DOCUMENT, "", rect=(110.0, 130.0, 780.0, 500.0), patterns=["text"])
        children = [
            node("h", U.TEXT, "Alan Turing", rect=(150.0, 160.0, 250.0, 28.0)),
            node("p", U.TEXT, "English mathematician and logician", rect=(150.0, 200.0, 500.0, 22.0)),
            node("a", U.HYPERLINK, "Read more", rect=(150.0, 230.0, 120.0, 20.0)),
            node("dup", U.TEXT, "Read more", rect=(150.0, 230.0, 120.0, 20.0)),
            node("offscreen", U.TEXT, "Below the fold", offscreen=True, rect=(150.0, 250.0, 300.0, 20.0)),
            node("tiny", U.TEXT, "Screen reader only", rect=(150.0, 270.0, 1.0, 1.0)),
            node("other", U.TEXT, "Another window", rect=(2000.0, 200.0, 150.0, 20.0)),
            node("btn", U.BUTTON, "Click me", rect=(150.0, 300.0, 80.0, 24.0)),
        ]
        backend = TextBackend(trees=tree_with(doc, *children))  # read_text -> not_supported
        driver, _ = windows_driver(backend)
        win = next(w for w in driver.list_windows() if w.id == APP_ID)
        self.assertEqual(driver.page_texts(win), ["Alan Turing", "English mathematician and logician", "Read more"])

    def test_text_pattern_wins_over_children_and_blank_document_is_ignored(self):
        doc = node("doc", U.DOCUMENT, "", rect=(110.0, 130.0, 780.0, 500.0), patterns=["text"])
        child = node("c", U.TEXT, "Child copy", rect=(150.0, 160.0, 250.0, 28.0))
        backend = TextBackend(trees=tree_with(doc, child), texts={"doc": "From the document"})
        driver, _ = windows_driver(backend)
        win = next(w for w in driver.list_windows() if w.id == APP_ID)
        self.assertEqual(driver.page_texts(win), ["From the document"])

        hidden_doc = node("doc", U.DOCUMENT, "", offscreen=True, rect=(110.0, 130.0, 780.0, 500.0))
        backend = TextBackend(trees=tree_with(hidden_doc), texts={"doc": "Not showing"})
        driver, _ = windows_driver(backend)
        self.assertEqual(driver.page_texts(win), [])

    def test_no_document_or_uia_error_returns_no_page_text(self):
        backend = TextBackend(trees=tree_with(node("label", U.TEXT, "Just a label")))
        driver, _ = windows_driver(backend)
        win = next(w for w in driver.list_windows() if w.id == APP_ID)
        self.assertEqual(driver.page_texts(win), [])

        backend.errors["read_tree"] = U.UiaError("failed", "access denied")
        self.assertEqual(driver.page_texts(win), [])

    def test_driver_page_texts_handles_bad_window_id(self):
        driver = object.__new__(WindowsUiaDriver)
        driver.uia = mock.Mock()
        self.assertEqual(driver.page_texts(Window("not-a-window", 1, "chrome", "x")), [])
        driver.uia.page_texts.assert_not_called()

    def test_comtypes_backend_read_text_uses_text_pattern_document_range(self):
        document_range = mock.Mock()
        document_range.GetText.return_value = "Hello\nWorld"
        pattern = mock.Mock(DocumentRange=document_range)
        unknown = mock.Mock()
        unknown.QueryInterface.return_value = pattern
        element = FakeElement({30003: U.DOCUMENT}, patterns={10014: unknown})
        automation = mock.Mock()
        automation.ReservedNotSupportedValue = object()
        backend = U.ComtypesUiaBackend(lambda: (automation, types.SimpleNamespace(
            IUIAutomationTextPattern="text")))
        self.assertEqual(backend.read_text(element), "Hello\nWorld")
        document_range.GetText.assert_called_once_with(-1)


# -- Linux AT-SPI ------------------------------------------------------------------


class RoleWeb(atspi_mod.AtspiClient):
    """AT-SPI fake with a small tree; Collection.GetMatches honors the role rule and scope."""

    def __init__(self, toolkit, nodes):
        super().__init__()
        self.toolkit = toolkit
        self.nodes = nodes  # {path: (parent_path, role_id, name, (x, y, w, h))}
        self.calls = []
        self.asked = []

    def _connect(self):
        pass

    def find_window(self, window):
        self.asked.append("find")
        return ("app", "/win")

    @staticmethod
    def _roles(args):
        rule, _, _, _ = args.unpack()
        return {32 * i + bit for i, word in enumerate(rule[4])
                for bit in range(32) if (word & 0xFFFFFFFF) >> bit & 1}

    def _descends(self, path, scope):
        if scope == "/win":
            return True
        cur = path
        while cur != "/win":
            parent = self.nodes[cur][0]
            if parent == scope:
                return True
            cur = parent
        return False

    def call(self, o, iface, method, args=None, ms=3000):
        self.asked.append(method)
        if method == "Get":
            return (self.toolkit,)
        if method == "GetMatches":
            roles = self._roles(args)
            scope = o[1]
            self.calls.append((scope, roles))
            return ([("app", path) for path in self.nodes if self._descends(path, scope)
                     and self.nodes[path][1] in roles],)
        raise AssertionError(f"unexpected call {method}")

    def many(self, calls, ms=3000):
        self.timed_out = False
        out = []
        for o, _, method, _ in calls:
            if o[1] == "/win":
                out.append(((0, 0, 800, 600),))
            elif method == "Get":
                path = o[1]
                out.append((self.nodes[path][2],))
            else:
                path = o[1]
                out.append((self.nodes[path][3],))
        return out


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class LinuxPageTextTests(unittest.TestCase):
    WINDOW = Window("w", 1, "brave-browser", "Alan Turing - Brave")

    def test_reads_paragraph_heading_and_static_text_inside_document_web(self):
        web = RoleWeb("Chromium", {
            "/win": (None, 69, "Window", (0, 0, 800, 600)),
            "/doc": ("/win", atspi_mod.ROLE_DOCUMENT_WEB, "", (0, 50, 800, 550)),
            "/h": ("/doc", atspi_mod.ROLE_HEADING, "Alan Turing", (20, 80, 260, 28)),
            "/p": ("/doc", atspi_mod.ROLE_PARAGRAPH, "English mathematician", (20, 120, 500, 22)),
            "/s": ("/doc", atspi_mod.ROLE_STATIC, "23 June 1912", (20, 150, 180, 18)),
            "/tiny": ("/doc", atspi_mod.ROLE_STATIC, "Screen reader only", (20, 170, 1, 1)),
            "/below": ("/doc", atspi_mod.ROLE_PARAGRAPH, "Below the fold", (20, 900, 300, 20)),
        })
        self.assertEqual(web.page_texts(self.WINDOW),
                         ["Alan Turing", "English mathematician", "23 June 1912"])
        role_sets = [roles for _, roles in web.calls]
        self.assertIn(atspi_mod.ROLE_DOCUMENT_WEB, role_sets[0])
        self.assertTrue(any({atspi_mod.ROLE_PARAGRAPH, atspi_mod.ROLE_HEADING,
                             atspi_mod.ROLE_STATIC} <= roles for roles in role_sets))
        self.assertIn("/doc", [scope for scope, _ in web.calls])

    def test_document_frame_is_also_accepted_and_flat_fallback_works(self):
        framed = RoleWeb("Google Chrome", {
            "/win": (None, 69, "Window", (0, 0, 800, 600)),
            "/frame": ("/win", atspi_mod.ROLE_DOCUMENT_FRAME, "", (0, 50, 800, 550)),
            "/p": ("/frame", atspi_mod.ROLE_PARAGRAPH, "Framed paragraph", (20, 120, 500, 22)),
        })
        self.assertEqual(framed.page_texts(self.WINDOW), ["Framed paragraph"])

        flat = RoleWeb("msedge", {
            "/win": (None, 69, "Window", (0, 0, 800, 600)),
            "/h": ("/win", atspi_mod.ROLE_HEADING, "Flat heading", (20, 80, 200, 28)),
            "/s": ("/win", atspi_mod.ROLE_STATIC, "Flat static", (20, 120, 200, 18)),
        })
        self.assertEqual(flat.page_texts(self.WINDOW), ["Flat heading", "Flat static"])

    def test_non_browser_toolkit_is_asked_once(self):
        web = RoleWeb("gtk", {"/win": (None, 69, "Window", (0, 0, 800, 600)),
                              "/p": ("/win", atspi_mod.ROLE_PARAGRAPH, "not web", (20, 80, 200, 20))})
        self.assertEqual(web.page_texts(self.WINDOW), [])
        del web.asked[:]
        self.assertEqual(web.page_texts(self.WINDOW), [])
        self.assertEqual(web.asked, [])

    def test_other_browser_toolkit_names_are_accepted(self):
        for toolkit in ("Brave", "Chromium", "Google Chrome", "Microsoft Edge"):
            with self.subTest(toolkit=toolkit):
                web = RoleWeb(toolkit, {
                    "/win": (None, 69, "Window", (0, 0, 800, 600)),
                    "/doc": ("/win", atspi_mod.ROLE_DOCUMENT_WEB, "", (0, 50, 800, 550)),
                    "/p": ("/doc", atspi_mod.ROLE_PARAGRAPH, "Page text", (20, 80, 200, 20)),
                })
                self.assertEqual(web.page_texts(self.WINDOW), ["Page text"])


# -- Runner fallback ---------------------------------------------------------------


class BrowserDriver(StdioMockDriver):
    def __init__(self, *, elements=(), texts=()):
        super().__init__(list(elements), [replace(BROWSER)])
        self.texts = list(texts)
        self.page_texts_calls = []

    def page_texts(self, window):
        self.page_texts_calls.append(window)
        return list(self.texts)


def runner_for(driver, perception="ocr"):
    engine = KesselEngine(driver, cdp=CdpClient(config=CdpConfig(enabled=False)))
    p = RecordingPerception([{"text": "OCR fallback", "x": 10, "y": 200, "w": 180, "h": 20}]) \
        if perception == "ocr" else None
    return MtpRunner(engine, perception=p, sleep_fn=lambda _s: None)


def elem(label, role, box):
    g = tuple(float(v) for v in box)
    return Element(0, role, label, rect=Rect(*g, global_rect=g))


def chrome_elements():
    return [
        elem("Wikipedia", "tab", (10, 5, 120, 30)),
        elem("Navigation", "tool bar", (0, 35, 1200, 40)),
        elem("Search or type URL", "entry", (220, 40, 700, 30)),
        elem("Back", "button", (10, 40, 32, 30)),
    ]


class RunnerWithoutCdpTests(unittest.TestCase):
    def test_mode_text_returns_page_text_without_ocr_or_png(self):
        driver = BrowserDriver(texts=ARTICLE)
        perception = RecordingPerception([])
        engine = KesselEngine(driver, cdp=CdpClient(config=CdpConfig(enabled=False)))
        runner = MtpRunner(engine, perception=perception, sleep_fn=lambda _s: None)
        out = runner.run([{"op": "focus", "window": "brave-browser"},
                          {"op": "read_screen", "mode": "text"}], return_image="never")
        self.assertEqual(out["steps"][1]["message"], "text: 2 blocks")
        self.assertEqual(out["screen_text"].splitlines()[2:], ARTICLE)
        self.assertEqual(perception.calls, [])
        self.assertEqual(driver.calls_named("capture_visual"), [])
        self.assertTrue(driver.page_texts_calls)

    def test_auto_with_zero_elements_uses_page_text_before_ocr(self):
        driver = BrowserDriver(elements=[], texts=ARTICLE)
        perception = RecordingPerception([])
        engine = KesselEngine(driver, cdp=CdpClient(config=CdpConfig(enabled=False)))
        runner = MtpRunner(engine, perception=perception, sleep_fn=lambda _s: None)
        out = runner.run([{"op": "focus", "window": "brave-browser"},
                          {"op": "read_screen"}], return_image="never")
        self.assertEqual(out["steps"][1]["message"], "auto: 0 elements -> page text (2 blocks)")
        self.assertIn(ARTICLE[1], out["screen_text"])
        self.assertEqual(perception.calls, [])
        self.assertEqual(driver.calls_named("capture_visual"), [])
        self.assertEqual(len(driver.page_texts_calls), 1)

    def test_auto_with_only_browser_chrome_surfaces_page_text_without_ocr(self):
        driver = BrowserDriver(elements=chrome_elements(), texts=ARTICLE)
        perception = RecordingPerception([])
        engine = KesselEngine(driver, cdp=CdpClient(config=CdpConfig(enabled=False)))
        runner = MtpRunner(engine, perception=perception, sleep_fn=lambda _s: None)
        out = runner.run([{"op": "focus", "window": "brave-browser"},
                          {"op": "read_screen"}], return_image="never")
        msg = out["steps"][1]["message"]
        self.assertIn("browser chrome elements + page text", msg)
        self.assertIn("(2 blocks)", msg)
        self.assertIn("Search or type URL", out["screen_text"])
        self.assertIn(ARTICLE[1], out["screen_text"])
        self.assertIn("page text (2 blocks):", out["screen_text"])
        self.assertEqual(perception.calls, [])
        self.assertEqual(driver.calls_named("capture_visual"), [])
        self.assertEqual(len(driver.page_texts_calls), 1)

    def test_auto_chrome_only_without_page_text_still_falls_back_to_ocr(self):
        driver = BrowserDriver(elements=chrome_elements()[:3], texts=[])
        perception = RecordingPerception([])
        engine = KesselEngine(driver, cdp=CdpClient(config=CdpConfig(enabled=False)))
        runner = MtpRunner(engine, perception=perception, sleep_fn=lambda _s: None)
        out = runner.run([{"op": "focus", "window": "brave-browser"},
                          {"op": "read_screen"}], return_image="never")
        self.assertIn("ocr_png", perception.calls)
        self.assertTrue(driver.calls_named("capture_visual"))
        self.assertNotIn("page text", out["steps"][1]["message"])

    def test_web_content_controls_are_not_treated_as_chrome(self):
        elements = [*chrome_elements(), elem("Read more", "link", (100, 300, 120, 24))]
        driver = BrowserDriver(elements=elements, texts=ARTICLE)
        engine = KesselEngine(driver, cdp=CdpClient(config=CdpConfig(enabled=False)))
        runner = MtpRunner(engine, perception=None, sleep_fn=lambda _s: None)
        out = runner.run([{"op": "focus", "window": "brave-browser"},
                          {"op": "read_screen"}], return_image="never")
        self.assertEqual(out["steps"][1]["message"], "structured: 5 elements")
        self.assertNotIn(ARTICLE[1], out["screen_text"])
        self.assertEqual(driver.page_texts_calls, [])

    def test_browser_chrome_helper_checks_roles_and_geometry(self):
        win = BROWSER
        snap = Snapshot("s", win, chrome_elements(), width=1200, height=800, mode="ax")
        self.assertTrue(_browser_chrome_only(snap))
        web = Snapshot("s", win, [*chrome_elements(), elem("Body text", "heading", (100, 400, 200, 30))],
                       width=1200, height=800, mode="ax")
        self.assertFalse(_browser_chrome_only(web))
        cdp = Snapshot("s", win, [], width=1200, height=800, mode="cdp")
        self.assertFalse(_browser_chrome_only(cdp))


class WindowsRunnerIntegrationTests(unittest.TestCase):
    def test_windows_uia_document_text_feeds_runner_auto_without_ocr(self):
        doc = node("doc", U.DOCUMENT, "", rect=(110.0, 130.0, 780.0, 500.0), patterns=["text"])
        backend = TextBackend(trees=tree_with(doc), texts={"doc": "Alan Turing\nEnglish mathematician"})
        win32 = FakeWin32(info(APP, exe=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                               title="Alan Turing - Google Chrome"))
        driver = WindowsUiaDriver(win32, UiaClient(backend))
        engine = KesselEngine(driver, cdp=CdpClient(config=CdpConfig(enabled=False)))
        perception = RecordingPerception([])
        runner = MtpRunner(engine, perception=perception, sleep_fn=lambda _s: None)
        out = runner.run([{"op": "focus", "window": "chrome"},
                          {"op": "read_screen", "window": "chrome"}], return_image="never")
        self.assertTrue(out["ok"], out)
        self.assertIn("Alan Turing", out["screen_text"])
        self.assertIn("English mathematician", out["screen_text"])
        self.assertIn("page text", out["steps"][1]["message"])
        self.assertEqual(perception.calls, [])


if __name__ == "__main__":
    unittest.main()
