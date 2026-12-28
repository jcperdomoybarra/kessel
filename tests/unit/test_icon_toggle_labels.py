"""Icon-only responsive toggles (Wikipedia Vector 2022 search at ~720 px) and narrow CDP click_text recovery."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from dataclasses import replace
from typing import Any

from kessel.core import cdp
from kessel.core.types import ActionResult, Element, Snapshot
from tests.unit.test_mtp_runner import SIZE, T3_ID, NarrowStructuredDriver, make_runner


def _el(tag: str = "a", **kw: Any) -> dict[str, Any]:
    return {"tag": tag, "attrs": kw.pop("attrs", {}), "inner": kw.pop("inner", ""), "text": kw.pop("text", ""),
            "svg": kw.pop("svg", None), "img": kw.pop("img", None)}


def _labels(*els: dict[str, Any]) -> list[str]:
    script = (
        "var document={getElementById:function(){return null;}};" + cdp._LABEL_JS
        + "var specs=" + json.dumps(list(els)) + ";"
        "console.log(JSON.stringify(specs.map(function(d){var el={tagName:d.tag.toUpperCase(),"
        "getAttribute:function(n){return d.attrs[n]===undefined?null:d.attrs[n];},"
        "innerText:d.inner,textContent:d.text,"
        "querySelector:function(){return d.svg?{tagName:'title',textContent:d.svg}:"
        "d.img?{tagName:'IMG',getAttribute:function(){return d.img;}}:null;}};return labelOf(el);})));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=20)
    return json.loads(out.stdout)


@unittest.skipUnless(shutil.which("node"), "node not available")
class IconToggleLabelTests(unittest.TestCase):
    def test_hidden_span_text_labels_the_toggle(self):
        # display:none label span: innerText is empty, textContent still says "Search"
        (label,) = _labels(_el(attrs={"title": "Search Wikipedia [alt-shift-f]"}, inner="", text="Search"))
        self.assertEqual(label, "Search")

    def test_title_only_icon_drops_accesskey_hint(self):
        (label,) = _labels(_el(attrs={"title": "Search Wikipedia [alt-shift-f]"}))
        self.assertEqual(label, "Search Wikipedia")

    def test_priority_aria_label_then_visible_text_then_title(self):
        a, b, c = _labels(
            _el(attrs={"aria-label": "  Main   menu ", "title": "x"}, inner="Hamburger"),
            _el(attrs={"title": "Appearance"}, inner="Visible"),
            _el("button", attrs={"title": "Appearance"}, inner="", text=""),
        )
        self.assertEqual((a, b, c), ("Main menu", "Visible", "Appearance"))

    def test_svg_title_and_img_alt_and_neighbours_stay_distinct(self):
        svg, img, appearance, search = _labels(
            _el("button", svg="Close"), _el("a", img="Logo"),
            _el(attrs={"title": "Appearance"}), _el(attrs={"title": "Search Wikipedia [alt-shift-f]"}, text="Search"))
        self.assertEqual((svg, img), ("Close", "Logo"))
        self.assertNotEqual(appearance, search)


class NarrowCdpClickTextTests(unittest.TestCase):
    def test_narrow_cdp_miss_maximizes_and_refreshes_dom_before_ocr(self):
        driver = NarrowStructuredDriver()
        ocr_calls: list[int] = []

        class StubCdp:
            def is_enabled(self):
                return True

            def is_browser_window(self, window):
                return True

            def inspect_window(self, window, **kw):
                els = [Element(0, "link", "Menu", attributes={"backend": "cdp"})]
                if driver.width >= 1000:
                    els.append(replace(driver.search_button, attributes={"backend": "cdp"}))
                return Snapshot("", window, els, mode="cdp")

            def verify_element_fresh(self, element):
                return True, ""

            def press(self, element, delivery_mode="background"):
                return ActionResult(True, "press")

        runner = make_runner(driver, perception={"ocr_png": lambda png: (ocr_calls.append(1) or [], "fake")})
        runner.engine.cdp = StubCdp()
        out = runner.run([{"op": "focus", "window": T3_ID}, {"op": "read_screen", "mode": "structured"},
                          {"op": "click_text", "match": "Search Wikipedia", "delivery_mode": "foreground"}])
        self.assertTrue(out["ok"], out)
        self.assertEqual(ocr_calls, [])  # DOM retry on the wide layout, no OCR pass at all
        self.assertEqual(len(driver.ops("toggle_maximize")), 2)  # maximize + restore
        self.assertEqual(driver.width, SIZE[0])


if __name__ == "__main__":
    unittest.main()
