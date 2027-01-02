"""Reproducible benchmark for reading a 20 000-file folder in Windows Explorer (UI Automation).

The fake ``comtypes`` tree models a Windows Explorer window with a virtualized ``Items View`` list
holding 20 000 file ``ListItem`` elements: a header plus 30 on-screen rows at the top and 19 970
offscreen rows below.  Every COM call (property read, walker step, FindAll/FindFirst, array access)
has a realistic per-call latency budget, so the benchmark reports both the COM call count and the
modeled wall time BEFORE (full read) and AFTER (``seen_only`` + ``max_elements`` budget) the change.
"""

from __future__ import annotations

import types
import unittest

from kessel.drivers.windows_uia import uia as U

APP = 0x100
FILES = 20_000
VISIBLE_ROWS = 30
WIN = (0, 0, 1600, 900)
LIST_RECT = (0, 120, 1200, 700)
HEADER_H, ROW_H = 24, 22

# Realistic COM IPC cost: Explorer at 20 000 files spends ~0.50 s for ~100 000 property/tree calls.
COM_CALL_S = 0.000005  # 5 microseconds per COM round trip


class Cost:
    """Counts COM calls and models wall time at a fixed per-call cost."""

    def __init__(self) -> None:
        self.calls = 0
        self.simulated_s = 0.0

    def reset(self) -> None:
        self.calls = 0
        self.simulated_s = 0.0

    def hit(self, count: int = 1) -> None:
        self.calls += count
        self.simulated_s += count * COM_CALL_S


class FakeElement:
    __slots__ = ("props", "children", "cost", "name")

    def __init__(self, props: dict, children=(), cost: Cost | None = None, name: str = "") -> None:
        self.props = props
        self.children = list(children)
        self.cost = cost
        self.name = name

    def GetCachedPropertyValue(self, prop):
        self.cost.hit()
        if prop == 30001:  # BoundingRectangle
            return self.props.get(prop)
        return self.props.get(prop, False)

    GetCurrentPropertyValue = GetCachedPropertyValue

    def FindAllBuildCache(self, scope, condition, _cache):
        self.cost.hit()
        assert scope == U._TREE_SCOPE_CHILDREN
        return FakeElementArray([c for c in self.children if matches(c, condition)], self.cost)

    def FindFirstBuildCache(self, scope, condition, _cache):
        self.cost.hit()
        assert scope == U._TREE_SCOPE_CHILDREN
        for child in self.children:
            if matches(child, condition):
                return child
        return None


class ElementWithoutFindAll(FakeElement):
    """Same element, but the provider does not implement FindAllBuildCache -> walker fallback."""

    @property
    def FindAllBuildCache(self):
        raise AttributeError("FindAllBuildCache")


class FakeElementArray:
    def __init__(self, elements, cost: Cost) -> None:
        self._elements = elements
        self._cost = cost

    @property
    def Length(self):
        self._cost.hit()
        return len(self._elements)

    def GetElement(self, index):
        self._cost.hit()
        return self._elements[index]


def matches(element: FakeElement, condition) -> bool:
    if condition is None:
        return True
    prop, value = condition
    actual = element.props.get(prop, False)
    return bool(actual) is bool(value)


class FakeWalker:
    def __init__(self, root: FakeElement, cost: Cost) -> None:
        self._cost = cost
        self._next: dict[FakeElement, FakeElement] = {}
        self._link(root)

    def _link(self, element: FakeElement) -> None:
        for a, b in zip(element.children, element.children[1:]):
            self._next[a] = b
        for child in element.children:
            if child.children:
                self._link(child)

    def GetFirstChildElementBuildCache(self, element, _cache):
        self._cost.hit()
        return element.children[0] if element.children else None

    def GetNextSiblingElementBuildCache(self, element, _cache):
        self._cost.hit()
        return self._next.get(element)


class FakeCache:
    def __init__(self, cost: Cost) -> None:
        self._cost = cost

    def AddProperty(self, _prop) -> None:
        self._cost.hit()


class FakeAutomation:
    def __init__(self, root: FakeElement, cost: Cost) -> None:
        self.root = root
        self.cost = cost
        self.ControlViewWalker = FakeWalker(root, cost)
        self.ReservedNotSupportedValue = object()

    def CreateCacheRequest(self):
        self.cost.hit()
        return FakeCache(self.cost)

    def ElementFromHandleBuildCache(self, _hwnd, _cache):
        self.cost.hit()
        return self.root

    def CreatePropertyCondition(self, prop, value):
        self.cost.hit()
        return (prop, value)


def _props(control_type: int, name: str, rect, extra: dict | None = None) -> dict:
    props = {
        30003: control_type, 30005: name, 30001: rect, 30010: True, 30022: False,
        30079: False, 30096: 0, 30034: False, 30108: False,
    }
    if extra:
        props.update(extra)
    return props


def build_explorer_tree(files: int = FILES, visible: int = VISIBLE_ROWS, element_cls=FakeElement):
    cost = Cost()
    items = []
    for i in range(files):
        onscreen = i < visible
        y = LIST_RECT[1] + HEADER_H + i * ROW_H
        props = _props(
            U.LIST_ITEM, f"file_{i:05d}.txt", (LIST_RECT[0], y, 300, ROW_H),
            {30022: not onscreen, 30009: True, 30011: f"item{i}", 30012: "SysListView32",
             30036: True},  # SelectionItemPattern available
        )
        items.append(element_cls(props, cost=cost, name=f"file_{i:05d}.txt"))
    header = element_cls(
        _props(U.HEADER, "Name", (LIST_RECT[0], LIST_RECT[1], LIST_RECT[2], HEADER_H),
               {30009: True, 30012: "SysHeader32"}),
        cost=cost, name="Name",
    )
    vertical_percent = (visible / files) * 100.0 if files else 100.0
    list_props = _props(
        U.LIST, "Items View", LIST_RECT,
        {30008: True, 30012: "DirectUIHWND", 30034: True, 30056: vertical_percent,
         30057: False, 30058: True, 30108: True},
    )
    items_view = element_cls(list_props, [header, *items], cost=cost, name="Items View")
    toolbar_button = element_cls(
        _props(U.BUTTON, "New folder", (10, 10, 100, 30), {30031: True}),
        cost=cost, name="New folder",
    )
    root = element_cls(
        _props(U.WINDOW, "Downloads", WIN), [toolbar_button, items_view], cost=cost, name="Downloads",
    )
    automation = FakeAutomation(root, cost)
    return root, automation, cost


def make_backend(automation: FakeAutomation):
    module = types.SimpleNamespace(
        IUIAutomationValuePattern="value", IUIAutomationInvokePattern="invoke",
    )
    return U.ComtypesUiaBackend(lambda: (automation, module))


class WindowsLargeFolderPerfTest(unittest.TestCase):
    def test_20k_file_list_before_vs_after(self):
        _root, automation, cost = build_explorer_tree()
        backend = make_backend(automation)

        # BEFORE: legacy full read_tree() (default seen_only=False), capped by NODE_LIMIT=4000.
        cost.reset()
        before_nodes, before_truncated = backend.read_tree(APP)
        before_calls, before_s = cost.calls, cost.simulated_s

        # AFTER: UiaClient.inspect() now passes seen_only=True and max_elements=200.
        cost.reset()
        after_nodes, after_truncated = backend.read_tree(APP, seen_only=True, max_elements=200)
        after_calls, after_s = cost.calls, cost.simulated_s

        print(
            f"\nwindows large folder BEFORE: nodes={len(before_nodes)} com_calls={before_calls} "
            f"modeled={before_s:.3f}s | AFTER: nodes={len(after_nodes)} com_calls={after_calls} "
            f"modeled={after_s:.3f}s"
        )

        # Visible content is preserved.
        after_by_name = {n.name: n for n in after_nodes}
        self.assertIn("Items View", after_by_name)
        self.assertTrue(after_by_name["Items View"].has_header)
        self.assertIn("Name", after_by_name)
        for i in range(VISIBLE_ROWS):
            self.assertIn(f"file_{i:05d}.txt", after_by_name)
        self.assertNotIn("file_01500.txt", after_by_name)
        self.assertTrue(before_truncated)
        self.assertTrue(after_truncated)

        # The huge folder no longer walks 4 000 nodes / makes ~100 000 COM calls.
        self.assertGreaterEqual(len(before_nodes), 3000)
        self.assertLess(len(after_nodes), 100)
        self.assertLess(after_calls, before_calls // 50, (before_calls, after_calls))
        self.assertGreater(before_s, 0.4)  # matches the real ~0.50 s Explorer read
        self.assertLess(after_s, 0.09)     # meets the ~0.09 s target with margin

    def test_walker_fallback_stops_past_the_visible_viewport_band(self):
        _root, automation, cost = build_explorer_tree(element_cls=ElementWithoutFindAll)
        backend = make_backend(automation)
        cost.reset()
        nodes, truncated = backend.read_tree(APP, seen_only=True, max_elements=200)
        calls = cost.calls

        by_name = {n.name: n for n in nodes}
        self.assertTrue(by_name["Items View"].has_header)
        for i in range(VISIBLE_ROWS):
            self.assertIn(f"file_{i:05d}.txt", by_name)
        self.assertNotIn("file_00100.txt", by_name)
        self.assertTrue(truncated)
        self.assertLess(len(nodes), 100)
        self.assertLess(calls, 5000, calls)  # well under the ~100k full walk

    def test_max_elements_budget_caps_bulk_children(self):
        _root, automation, _cost = build_explorer_tree()
        backend = make_backend(automation)
        nodes, truncated = backend.read_tree(APP, seen_only=True, max_elements=1)
        names = [n.name for n in nodes if n.name.startswith("file_")]
        self.assertLessEqual(len(names), U.MAX_STATIC_LABELS + 1)
        self.assertTrue(truncated)

    def test_offscreen_subtree_is_not_recursed_when_seen_only(self):
        cost = Cost()
        hidden_child = FakeElement(
            _props(U.BUTTON, "HiddenChild", (10, 10, 40, 20), {30031: True}), cost=cost)
        offscreen_pane = FakeElement(
            _props(U.PANE, "Offscreen pane", (0, 0, 100, 100), {30022: True}),
            [hidden_child], cost=cost)
        ok = FakeElement(_props(U.BUTTON, "OK", (200, 150, 60, 30), {30031: True}), cost=cost)
        root = FakeElement(_props(U.WINDOW, "App", WIN), [offscreen_pane, ok], cost=cost)
        backend = make_backend(FakeAutomation(root, cost))

        seen_nodes, _ = backend.read_tree(APP, seen_only=True, max_elements=50)
        seen_names = [n.name for n in seen_nodes]
        self.assertIn("Offscreen pane", seen_names)
        self.assertNotIn("HiddenChild", seen_names)
        self.assertIn("OK", seen_names)

        full_nodes, _ = backend.read_tree(APP)  # backwards-compatible default: full read
        self.assertIn("HiddenChild", [n.name for n in full_nodes])

    def test_inspect_passes_hints_only_to_backends_that_accept_them(self):
        calls = []

        class NewBackend:
            available, error = True, ""

            def read_tree(self, hwnd, *, seen_only=False, max_elements=None):
                calls.append((hwnd, seen_only, max_elements))
                return [U.UiaNode(None, U.WINDOW, name="App")], False

        from kessel.drivers.windows_uia.win32 import Monitor
        U.UiaClient(NewBackend()).inspect(
            APP, "0x00000100", [Monitor("DISPLAY1", 0, 0, 1920, 1080, True)],
            seen_only=False, max_elements=7,
        )
        self.assertEqual(calls, [(APP, False, 7)])

        # Old backend mocks (read_tree(hwnd) only) still work unchanged.
        class OldBackend:
            available, error = True, ""

            def read_tree(self, hwnd):
                calls.append(hwnd)
                return [U.UiaNode(None, U.WINDOW, name="App")], False

        U.UiaClient(OldBackend()).inspect(
            APP, "0x00000100", [Monitor("DISPLAY1", 0, 0, 1920, 1080, True)],
        )
        self.assertEqual(calls[-1], APP)


if __name__ == "__main__":
    unittest.main()
