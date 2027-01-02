"""Token-budget and field-preservation tests for compact structured reads (#50)."""

from __future__ import annotations

import base64
import re
import unittest

from kessel.adapters.mcp import McpServer
from kessel.adapters.mcp.compact import abbreviate_role, display_token
from kessel.adapters.mcp.runner import MtpRunner, normalize_ocr_line
from kessel.core.engine import KesselEngine
from kessel.core.safety import SnapshotStore, StaleElementError, compute_element_token, token_matches
from kessel.core.types import Element, Rect, Snapshot, Window
from tests.unit.stdio_mock import make_driver

SNAPSHOT_ID = "a1b2c3d4e5f6"
WINDOW_ID = "0xabc"
ORIGIN = (100.0, 200.0)
SIZE = (1280, 800)

ROLES = ["button", "entry", "link", "table cell", "checkbox", "menu item", "label", "text",
         "combo box", "radio button"]
LABELS = ["Save changes", "Search", "Open documentation", "Username", "Password", "Submit", "Settings",
          "Notifications", "Delete item", "Send message", "Category", "Price", "Status", "Description",
          "Add to cart", "Cancel", "Apply", "Filter results", "Refresh", "Back to home"]
STATES = [None, None, None, ["checked"], ["disabled"], ["focused"], ["selected"]]


def make_snapshot(n: int) -> Snapshot:
    win = Window(WINDOW_ID, 1234, "brave-browser", "Dashboard — Brave", workspace="1", focused=True,
                 rect=Rect(*ORIGIN, *SIZE, global_rect=(*ORIGIN, *SIZE)))
    elements = []
    for i in range(n):
        role = ROLES[i % len(ROLES)]
        label = LABELS[i % len(LABELS)] + ("" if i % 5 else f" {i}")
        value = f"value-{i}" if role in ("entry", "text", "table cell") and i % 3 == 0 else ""
        x, y = (i % 10) * 120 + 10, (i // 10) * 36 + 10
        attrs: dict = {}
        if role == "entry":
            attrs["editable"] = True
        if states := STATES[i % len(STATES)]:
            attrs["states"] = states
        element = Element(i, role, label, value,
                          Rect(x, y, 110, 28, global_rect=(x + ORIGIN[0], y + ORIGIN[1], 110, 28)),
                          attributes=attrs)
        element.token = compute_element_token(SNAPSHOT_ID, i, role, label)
        elements.append(element)
    return Snapshot(SNAPSHOT_ID, win, elements, width=SIZE[0], height=SIZE[1], mode="ax",
                    note="origin=100,200")


def make_ocr_lines(count: int = 30) -> list[dict]:
    return [
        normalize_ocr_line({"text": f"{LABELS[i % len(LABELS)]} line {i}",
                            "x": 10 + (i % 8) * 100, "y": i * 18, "w": 90, "h": 14})
        for i in range(count)
    ]


def legacy_runner_text(snap: Snapshot) -> str:
    """The verbose pre-#50 read_screen structured format, for before/after measurement."""
    ox, oy = ORIGIN
    win = snap.window
    lines = [f"window: {win.app} — {win.title} ({win.id})",
             f"source: structured snapshot_id={snap.snapshot_id}  size: {snap.width}x{snap.height}  "
             f"coords: capture-relative (0..{snap.width}, 0..{snap.height})"]
    for e in snap.elements:
        g = e.rect.global_rect if e.rect else None
        rect = f"{g[0] - ox:g},{g[1] - oy:g} {g[2]:g}x{g[3]:g}" if g else "-"
        line = f"[{e.index}] {e.role} | {e.label} | {e.value} | {rect} | {e.token}"
        if states := e.attributes.get("states"):
            line += f" | {','.join(states)}"
        lines.append(line)
    if snap.note and not snap.note.startswith("cdp:"):
        lines.append(f"({snap.note})")
    return "\n".join(lines)


def legacy_append_ocr(snap: Snapshot, lines: list[dict]) -> str:
    body = [f"- {ln['text']} @ ({ln['cx']:g},{ln['cy']:g})" for ln in lines]
    head = "ocr (few accessible controls; these lines have no index, use click_text):"
    return "\n".join([legacy_runner_text(snap), head, *body])


def legacy_server_text(snap: Snapshot) -> str:
    ox, oy = ORIGIN
    win = snap.window
    lines = [f"snapshot_id: {snap.snapshot_id}  mode: {snap.mode}  driver: mock",
             f"window: {win.app} — {win.title} ({win.id})",
             f"size: {snap.width}x{snap.height}",
             f"coords: image/window-relative logical pixels (0..{snap.width}, 0..{snap.height}); "
             "Kessel adds window offset automatically (do NOT add offsets)",
             "truncated: false"]
    for e in snap.elements:
        g = e.rect.global_rect if e.rect else None
        rect = f"{g[0] - ox:g},{g[1] - oy:g} {g[2]:g}x{g[3]:g}" if g else "-"
        line = f"[{e.index}] {e.role} | {e.label} | {e.value} | {rect} | token={e.token}"
        if e.attributes.get("editable") or e.role in ("entry", "text", "password text"):
            line += " | editable"
        if states := e.attributes.get("states"):
            line += f" | {', '.join(states)}"
        lines.append(line)
    return "\n".join(lines)


def compact_runner_text(snap: Snapshot) -> tuple[str, MtpRunner]:
    runner = MtpRunner(KesselEngine(make_driver()))
    runner.ctx.window, runner.ctx.origin, runner.ctx.size = snap.window, ORIGIN, SIZE
    text = runner._structured_text(snap)
    runner._append_ocr(snap, "few accessible controls", make_ocr_lines())
    return text, runner


def _parse_elements(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        m = re.match(r"^\[(\d+)\] ([^|]+)\|([^|]*)\|([^|]*)\|([^|]+)\|([^|]+)(?:\|(.*))?$", line)
        if not m:
            continue
        idx, role, label, value, rect, token, flags = m.groups()
        out.append({"index": int(idx), "role": role, "label": label, "value": value,
                    "rect": rect, "token": token, "flags": flags.split(",") if flags else []})
    return out


class TokenBudgetTest(unittest.TestCase):
    def test_100_and_200_element_snapshots_are_meaningfully_compact(self):
        for n in (100, 200):
            with self.subTest(elements=n):
                snap = make_snapshot(n)
                old_runner = legacy_append_ocr(snap, make_ocr_lines())
                _, runner = compact_runner_text(snap)
                new_runner = runner.ctx.screen_text
                old_server = legacy_server_text(snap)
                new_server = McpServer(KesselEngine(make_driver()))._describe(snap, ORIGIN, SIZE)

                old_runner_tok = len(old_runner) / 4
                new_runner_tok = len(new_runner) / 4
                old_server_tok = len(old_server) / 4
                new_server_tok = len(new_server) / 4

                # Both paths must shed a substantial share of the legacy byte count.
                self.assertLessEqual(new_runner_tok, old_runner_tok * 0.75)
                self.assertLessEqual(new_server_tok, old_server_tok * 0.70)
                self.assertLess(len(new_runner), len(old_runner))
                self.assertLess(len(new_server), len(old_server))

                if n == 100:
                    self.assertLessEqual(new_runner_tok, 1600)
                    self.assertLessEqual(new_server_tok, 1400)
                else:
                    self.assertLessEqual(new_runner_tok, 2800)
                    self.assertLessEqual(new_server_tok, 2600)

    def test_header_and_legend_are_compact_and_self_describing(self):
        snap = make_snapshot(20)
        runner = MtpRunner(KesselEngine(make_driver()))
        runner.ctx.window, runner.ctx.origin, runner.ctx.size = snap.window, ORIGIN, SIZE
        text = runner._structured_text(snap)
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith("window: brave-browser — Dashboard — Brave (0xabc)"))
        self.assertIn("source: structured snapshot_id=" + SNAPSHOT_ID, text)
        self.assertIn("size: 1280x800", text)
        self.assertIn("coords: relative (0..1280, 0..800)", text)
        self.assertIn("fmt: [i] role|label|value|x,y wxh|token|flags", text)
        self.assertIn("btn=button", text)
        self.assertIn("ent=entry", text)
        self.assertIn("cb=combo box", text)
        self.assertIn("ed=editable", text)
        self.assertEqual(len(lines), 2 + 1 + 20 + 1)  # header + fmt + elements + note

    def test_server_describe_keeps_contract_header(self):
        snap = make_snapshot(10)
        text = McpServer(KesselEngine(make_driver()))._describe(snap, ORIGIN, SIZE)
        for expected in ("snapshot_id: " + SNAPSHOT_ID, "mode: ax", "driver: mock",
                         "window: brave-browser — Dashboard — Brave (0xabc)",
                         "size: 1280x800", "coords: image/window-relative logical pixels (0..1280, 0..800);",
                         "truncated: false"):
            self.assertIn(expected, text)


class FieldPreservationTest(unittest.TestCase):
    def test_every_actionable_field_survives_round_trip(self):
        snap = make_snapshot(40)
        snap.elements[0].attributes["states"] = ["disabled", "checked"]
        snap.elements[2].attributes["states"] = ["focused"]
        runner = MtpRunner(KesselEngine(make_driver()))
        runner.ctx.window, runner.ctx.origin, runner.ctx.size = snap.window, ORIGIN, SIZE
        text = runner._structured_text(snap)
        parsed = _parse_elements(text)
        self.assertEqual(len(parsed), len(snap.elements))
        header = text.splitlines()[2]
        legend = header.split("; roles: ", 1)[1].split("; flags: ", 1)[0]
        inverse = {code: name.split("/")[0] for code, name in
                   (part.split("=", 1) for part in legend.split(","))}
        flag_legend = header.split("; flags: ", 1)[1]
        flag_inverse = {code: name.split("/")[0] for code, name in
                        (part.split("=", 1) for part in flag_legend.split(","))}
        ox, oy = ORIGIN
        for got, element in zip(parsed, snap.elements):
            self.assertEqual(got["index"], element.index)
            self.assertEqual(got["role"], abbreviate_role(element.role))
            self.assertEqual(inverse.get(got["role"], got["role"]), element.role)
            self.assertEqual(got["label"], element.label)
            self.assertEqual(got["value"], element.value)
            g = element.rect.global_rect
            self.assertEqual(got["rect"], f"{g[0] - ox:g},{g[1] - oy:g} {g[2]:g}x{g[3]:g}")
            editable = (bool(element.attributes.get("editable"))
                        or element.role in ("entry", "text", "password text"))
            expected_flags = (["editable"] if editable else []) + list(element.attributes.get("states") or [])
            self.assertEqual([flag_inverse.get(code, code) for code in got["flags"]], expected_flags)
            # The displayed token is compact yet resolves to the exact element.
            self.assertEqual(len(got["token"]), 3)
            self.assertTrue(token_matches(got["token"], element.token))
            store = SnapshotStore()
            # Tokens are already populated; register would regenerate them for a fresh id.
            store.register(snap)
            _, resolved = store.resolve(element.index, token=got["token"], snapshot_id=snap.snapshot_id)
            self.assertIs(resolved, element)
            _, resolved_full = store.resolve(element.index, token=element.token,
                                             snapshot_id=snap.snapshot_id)
            self.assertIs(resolved_full, element)
            with self.assertRaises(StaleElementError):
                store.resolve(element.index, token="!!!!", snapshot_id=snap.snapshot_id)

    def test_ocr_lines_keep_text_and_coordinates_without_boilerplate(self):
        snap = make_snapshot(4)
        lines = make_ocr_lines(12)
        runner = MtpRunner(KesselEngine(make_driver()))
        runner.ctx.window, runner.ctx.origin, runner.ctx.size = snap.window, ORIGIN, SIZE
        runner._append_ocr(snap, "few accessible controls", lines)
        text = runner.ctx.screen_text
        self.assertIn("ocr (few accessible controls; use click_text):", text)
        self.assertNotIn(" @ (", text)
        parsed = []
        for raw in text.splitlines():
            m = re.match(r"^(.*)@(-?[\d.]+),(-?[\d.]+)$", raw)
            if m:
                parsed.append((m.group(1), float(m.group(2)), float(m.group(3))))
        self.assertEqual(parsed, [(ln["text"], ln["cx"], ln["cy"]) for ln in lines])

    def test_inspect_output_token_works_with_kessel_press(self):
        driver = make_driver()
        server = McpServer(KesselEngine(driver))
        result = server._inspect({"window": None, "seen_only": True, "max_elements": 200,
                                  "fallback_visual": False, "include_image": False})
        text = result["content"][0]["text"]
        sid = text.split("snapshot_id: ", 1)[1].split()[0]
        line = next(line for line in text.splitlines() if line.startswith("[0]"))
        short_token = line.split("|")[4]
        self.assertEqual(len(short_token), 3)
        # The short displayed token is accepted, and the canonical token remains accepted too.
        res = server.engine.press(0, token=short_token, snapshot_id=sid)
        self.assertTrue(res.ok, res.message)
        full_token = server.engine.snapshots.get(sid).elements[0].token
        res = server.engine.press(0, token=full_token, snapshot_id=sid)
        self.assertTrue(res.ok, res.message)

    def test_display_token_is_a_prefix_of_base64_form(self):
        snap = make_snapshot(5)
        for element in snap.elements:
            shown = display_token(element.token)
            self.assertEqual(len(shown), 3)
            full = base64.urlsafe_b64encode(bytes.fromhex(element.token)).decode().rstrip("=")
            self.assertTrue(full.startswith(shown))


if __name__ == "__main__":
    unittest.main()
