"""GTK 4: a window with a client side shadow, thousands of container nodes and no screen position."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from kessel.core.engram import EngramStore
from kessel.core.types import Rect, Window
from kessel.drivers.linux_common import atspi as atspi_mod
from kessel.drivers.linux_common import atspi_gtk4
from kessel.drivers.linux_common.atspi import client_area

APP, ENTRY, LABEL, PANEL, BUTTON, FRAME = 75, 79, 29, 39, 43, 23
SHOWING, SENSITIVE = 1 << 25, 1 << 24
ROOT_PATH = atspi_mod.ROOT[1]
CSD = (61, 61, 55, 67)


def node(role, name="", kids=(), *, box=(10, 10, 20, 20), state=SHOWING | SENSITIVE, **kw):
    return {"role": role, "name": name, "kids": list(kids), "box": box, "state": state, **kw}


class Gtk4(atspi_mod.AtspiClient):
    """``path -> node``; no D-Bus and, as GTK 4, no Collection and screen extents at (0, 0)."""

    screen_coords = True

    cache = None  # paths the application's cache holds; None: it has no cache
    stale = {}  # path -> parent the cache wrongly still gives it

    def __init__(self, nodes, *, toolkit=("GTK", "4.14.5"), title=""):
        super().__init__()
        self.nodes = {"/win": node(FRAME, title, box=(0, 0, 800, 600)), **{"/" + k: v for k, v in nodes.items()}}
        self.toolkit, self.title, self.calls = toolkit, title, []

    def _connect(self):
        pass

    def _pid_of(self, bus_name):
        return 7

    def cache_reply(self, bus_name, ms):
        if self.cache is None:
            return None
        up = {"/" + k: path for path, n in self.nodes.items() for k in n["kids"]}
        null = ("", "/org/a11y/atspi/null")
        items = []
        for path in [*self.cache, *self.stale]:
            n, parent = self.nodes[path], self.stale.get(path, up.get(path))
            kids = self.nodes[parent]["kids"] if parent else []
            index = kids.index(path[1:]) if path[1:] in kids else len(kids)
            items.append((("app", path), ("app", ROOT_PATH), ("app", parent) if parent else null, index,
                          len(n["kids"]), ["org.a11y.atspi.Accessible"], n["name"] or "ñ", n["role"], "",
                          [n["state"] & 0xFFFFFFFF, n["state"] >> 32]))
        Gio = atspi_mod.Gio
        call = Gio.DBusMessage.new_method_call("a.b", "/a", "a.b", "GetItems")
        call.set_serial(1)
        reply = call.new_method_reply()
        reply.set_serial(2)
        reply.set_body(atspi_mod.GLib.Variant(f"({atspi_gtk4.CACHE_SIGNATURE})", (items,)))
        return reply.get_signature(), bytes(reply.to_blob(Gio.DBusCapabilityFlags.NONE))

    def windows(self):
        return [("demo", self.title, ("app", "/win"))]

    def app_name(self, obj):
        return "demo"

    def call(self, o, iface, method, args=None, ms=3000):
        if method == "GetMatches":
            raise atspi_mod.GLib.Error("no Collection")
        if method == "Get" and args.unpack()[0].endswith("Application"):
            return (dict(zip(("ToolkitName", "Version"), self.toolkit))[args.unpack()[1]],)
        got = self._answer(o, iface, method, args)
        if got is None:
            raise atspi_mod.GLib.Error("gone")
        return got

    def many(self, calls, ms=3000):
        self.timed_out = False
        self.calls += calls
        return [self._answer(*c) for c in calls]

    def _answer(self, o, iface, method, args):
        n = self.nodes.get(o[1])
        if n is None:
            return None
        if method == "Get":
            prop = args.unpack()[1]
            return {"Name": (n["name"],), "Description": (n.get("desc", ""),),
                    "CharacterCount": (len(n.get("text", "")),), "NActions": (n.get("actions", 1),),
                    "Parent": None}.get(prop)
        if method == "GetExtents":
            x, y, w, h = n["box"]
            return ((0, 0, w, h),) if args.unpack()[0] == 0 else ((x, y, w, h),)
        if method == "GetText":
            return (n.get("text", ""),)
        return {"GetRole": (n["role"],), "GetState": ([n["state"] & 0xFFFFFFFF, n["state"] >> 32],),
                "GetChildren": ([("app", "/" + k) for k in n["kids"]],),
                "GetRelationSet": ([(kind, [("app", "/" + t)]) for kind, t in n.get("rel", ())],),
                "GetAttributes": ({},)}.get(method)

    def tops(self, *kids):
        self.nodes["/win"]["kids"] = list(kids)
        return self


def window(title="demo-app", rect=(0, 0, 922, 722)):
    return Window("0x1", 7, "demo", title, rect=Rect(*rect, "", rect), focused=True)


def deep(count):
    """``count`` containers in front of one button, and a hidden page with a button of its own."""
    nodes = {f"c{i}": node(PANEL, kids=[f"c{i + 1}"]) for i in range(count)}
    nodes[f"c{count}"] = node(BUTTON, "Deep")
    nodes["hidden"] = node(PANEL, kids=["ghost"], state=SENSITIVE)
    nodes["ghost"] = node(BUTTON, "Ghost")
    return nodes


class ClientAreaTest(unittest.TestCase):
    def test_the_size_must_be_the_window_without_its_shadow(self):
        self.assertEqual(client_area((0, 0, 922, 722), CSD, (800, 600)), (61, 55, 800, 600, 1))
        self.assertEqual(client_area((0, 0, 1844, 1444), [2 * v for v in CSD], (800, 600)), (122, 110, 1600, 1200, 2))
        self.assertIsNone(client_area((0, 0, 922, 722), CSD, (922, 722)))  # GTK 3 counts the shadow in
        self.assertIsNone(client_area((0, 0, 922, 722), None, (800, 600)))
        self.assertIsNone(client_area((0, 0, 800, 600), (0, 0, 0, 0), (800, 600)))


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class UntitledWindowTest(unittest.TestCase):
    def read(self, client, **kw):
        return client.inspect_window_mapped(window(), **kw)

    def test_an_untitled_window_with_a_shadow_is_found(self):
        client = Gtk4({"a": node(BUTTON, "Buscar")}).tops("a")
        self.assertEqual([e.label for e in self.read(client, csd=CSD).elements], ["Buscar"])

    def test_without_the_shadow_it_is_not_guessed(self):
        snap = self.read(Gtk4({"a": node(BUTTON, "Buscar")}).tops("a"))
        self.assertEqual((snap.elements, snap.note), ([], "window not found in the AT-SPI tree"))


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class BigWindowTest(unittest.TestCase):
    def read(self, client):
        return client.inspect_window_mapped(window("demo"), csd=CSD)

    def test_controls_beyond_350_nodes_are_read_and_hidden_ones_are_not(self):
        snap = self.read(Gtk4(deep(900), title="demo").tops("c0", "hidden"))
        self.assertEqual([e.label for e in snap.elements], ["Deep"])
        self.assertFalse(snap.truncated)

    def test_containers_are_not_asked_their_names(self):
        client = Gtk4(deep(50), title="demo").tops("c0")
        self.read(client)
        named = [o for o, _, method, args in client.calls if method == "Get" and args.unpack()[1] == "Name"]
        self.assertEqual(named, [("app", "/c50")])  # the button; hidden ones are not even walked
        self.assertNotIn(("app", "/ghost"), [o for o, *_ in client.calls])

    def test_a_cut_walk_says_so(self):
        client = Gtk4(deep(20), title="demo").tops("c0")
        walk = client._walk_gtk4
        client._walk_gtk4 = lambda obj, app, end: walk(obj, app, end, max_nodes=5)
        snap = self.read(client)
        self.assertTrue(snap.truncated)
        self.assertEqual(snap.note, atspi_mod.PARTIAL_NOTE)

    def test_the_walk_stops_on_time(self):
        client = Gtk4(deep(20), title="demo").tops("c0")
        client._walk_gtk4(("app", "/win"), "demo", time.perf_counter() - 1)
        self.assertTrue(client.cut)

    def test_qt_keeps_its_walk(self):
        client = Gtk4(deep(900), title="demo", toolkit=("Qt", "6.4")).tops("c0")
        self.assertEqual(self.read(client).elements, [])
        self.assertEqual(client.tree, {})


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class CacheWalkTest(unittest.TestCase):
    """The application's cache saves calls and changes nothing of what is listed."""

    def nodes(self):
        return {**deep(30), "row": node(PANEL, kids=["x", "y"]), "x": node(BUTTON, "X"), "y": node(BUTTON, "Y")}

    def read(self, cache=None, stale=None):
        client = Gtk4(self.nodes(), title="demo").tops("c0", "row", "hidden")
        client.cache, client.stale = cache, stale or {}
        snap = client.inspect_window_mapped(window("demo"), csd=CSD)
        client.calls.clear()
        client.tree = {}
        client._walk_gtk4(("app", "/win"), "demo", time.perf_counter() + 5)
        asked = {(o[1], method) for o, _, method, _ in client.calls}
        return [(e.label, e.native_ref) for e in snap.elements], asked

    def everything(self):
        return ["/win", *("/" + k for k in self.nodes())]

    def test_a_full_cache_leaves_nothing_to_ask(self):
        listed, _ = self.read()
        self.assertEqual([label for label, _ in listed], ["X", "Y", "Deep"])
        self.assertEqual(self.read(self.everything()), (listed, set()))

    def test_only_what_the_cache_lacks_is_asked(self):
        listed, asked = self.read([p for p in self.everything() if p not in ("/y", "/c7")])
        self.assertEqual(listed, self.read()[0])
        self.assertEqual(asked, {("/row", "GetChildren"), ("/y", "GetRole"), ("/y", "GetState"),
                                 ("/y", "GetChildren"), ("/c6", "GetChildren"), ("/c7", "GetRole"),
                                 ("/c7", "GetState"), ("/c7", "GetChildren")})

    def test_a_node_that_left_but_is_still_cached_is_not_listed(self):
        self.nodes_before = self.nodes
        self.nodes = lambda: {**self.nodes_before(), "gone": node(BUTTON, "Gone")}
        listed, asked = self.read(self.everything()[:-1], stale={"/gone": "/row"})
        self.assertEqual([label for label, _ in listed], ["X", "Y", "Deep"])
        self.assertEqual(asked, {("/row", "GetChildren")})

    def test_a_reply_of_another_shape_is_not_read(self):
        self.assertEqual(atspi_gtk4.cached(None), {})
        self.assertEqual(atspi_gtk4.cached(("a(so)", b"l" + bytes(40))), {})


class EngramRetryTest(unittest.TestCase):
    def store(self, clock):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return EngramStore(Path(tmp.name) / "e.db", clock_fn=lambda: clock[0])

    def test_a_new_launch_tries_the_controls_again(self):
        store = self.store([1000.0])
        for _ in range(2):
            store.record_inspect("demo", structured_count=0)
        self.assertTrue(store.should_skip_structured("demo"))
        store.record_boot_ms("demo", 900)
        self.assertFalse(store.should_skip_structured("demo"))

    def test_the_skip_is_short(self):
        clock = [1000.0]
        store = self.store(clock)
        for _ in range(2):
            store.record_inspect("demo", structured_count=0)
        clock[0] += 301
        self.assertFalse(store.should_skip_structured("demo"))


# -- task 36: what is read can be clicked, where it is ---------------------------------------------------------------

from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.core.types import ActionResult
from kessel.drivers.x11_atspi.x11 import map_x11_atspi_rect

CHECK, ROW, MENU, MENU_ITEM, TOGGLE, SCROLL = 7, 32, 33, 35, 62, 49
HAS_POPUP = 1 << 42
SELECTABLE_ROW = {"actions": 0}


def label(text, box=(20, 20, 60, 20), *, named=True):
    return node(LABEL, text if named else "", box=box, text=text)


def read(nodes, *top, popups=None):
    client = Gtk4(nodes, title="demo").tops(*top)
    snap = client.inspect_window_mapped(
        window("demo"), csd=CSD, popups=popups,
        map_rect=lambda e, w: map_x11_atspi_rect(e, w, window("demo"), [], csd=CSD))
    return client, snap


def by_label(snap):
    return {e.label: e for e in snap.elements}


def box(element):
    return tuple(element.rect.global_rect)


class CsdRectTest(unittest.TestCase):
    def test_the_shadow_is_an_offset_not_a_scale(self):
        rect = map_x11_atspi_rect((830, 6, 34, 34), (0, 0, 960, 600),
                                  window(rect=(0, 0, 1082, 722)), [], csd=CSD)
        self.assertEqual(rect.global_rect, (891, 61, 34, 34))

    def test_hidpi(self):
        rect = map_x11_atspi_rect((10, 20, 30, 40), (0, 0, 800, 600), window(rect=(0, 0, 1844, 1444)), [],
                                  csd=[2 * v for v in CSD])
        self.assertEqual(rect.global_rect, (142, 150, 60, 80))

    def test_gtk3_counts_the_shadow_and_is_left_alone(self):
        args = ((100, 100, 30, 40), (0, 0, 922, 722), window(), [])
        self.assertEqual(map_x11_atspi_rect(*args, csd=CSD).global_rect, map_x11_atspi_rect(*args).global_rect)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class NamesTest(unittest.TestCase):
    def test_a_menu_item_takes_the_text_of_the_label_it_points_to(self):
        _, snap = read({"a": node(MENU_ITEM, rel=[(2, "l")]), "l": label("Preferencias", named=False)}, "a")
        self.assertEqual([(e.role, e.label) for e in snap.elements], [("menu item", "Preferencias")])

    def test_a_row_takes_its_labels_and_not_those_of_its_buttons(self):
        client, snap = read({"r": node(ROW, kids=["p", "b"], **SELECTABLE_ROW), "p": node(PANEL, kids=["x", "y"]),
                             "x": label("LENOVO"), "y": label("No montado"),
                             "b": node(BUTTON, "Expulsar", ["z"]), "z": label("Expulsar")}, "r")
        row = by_label(snap)["LENOVO No montado"]
        self.assertTrue(client.verify_fresh(row)[0])
        client.nodes["/x"].update(name="OTRO", text="OTRO")  # a list reuses its rows
        self.assertFalse(client.verify_fresh(row)[0])

    def test_an_unnamed_icon_button_is_listed_and_marked(self):
        _, snap = read({"a": node(BUTTON), "off": node(BUTTON, state=SHOWING),
                        "far": node(BUTTON, box=(10, -500, 20, 20))}, "a", "off", "far")
        self.assertEqual([(e.label, e.attributes.get("unnamed")) for e in snap.elements], [("", True)])

    def test_a_menu_button_is_one_control_where_the_outer_one_is(self):
        _, snap = read({"b": node(BUTTON, "Menu", ["t"], box=(830, 6, 34, 34), actions=0,
                                  state=SHOWING | SENSITIVE | HAS_POPUP),
                        "t": node(TOGGLE, "Menu", box=(835, 11, 34, 34))}, "b")
        self.assertEqual([(e.role, e.label) for e in snap.elements], [("toggle button", "Menu")])
        self.assertEqual(box(snap.elements[0]), (891, 61, 34, 34))
        self.assertTrue(snap.elements[0].attributes["opens_menu"])


class PointerTree(Gtk4):
    """Also answers the name of an action: ``names`` of a node, else 'click'."""

    def _answer(self, o, iface, method, args):
        if method == "GetName":
            return (self.nodes[o[1]].get("names", ["click"])[args.unpack()[0]],)
        return super()._answer(o, iface, method, args)


class Driver:
    def __init__(self, client):
        self.client, self.clicks, self.pressed = client, [], []

    def verify_element_fresh(self, element):
        return self.client.verify_fresh(element)

    def list_windows(self):
        return [window("demo")]

    def focus_window(self, window_id):
        return ActionResult(ok=True, action="focus_window")

    def click_xy(self, x, y, **kw):
        self.clicks.append((x, y))
        return ActionResult(ok=True, action="click_xy")

    def press(self, element, **kw):
        self.pressed.append(element.label)
        return ActionResult(ok=True, action="press")


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class PointerOnlyTest(unittest.TestCase):
    def press(self, nodes, *top, wanted, delivery="foreground", confirmed=False):
        client = PointerTree(nodes, title="demo").tops(*top)
        snap = client.inspect_window_mapped(window("demo"), csd=CSD, popups=list,
                                            map_rect=lambda e, w: map_x11_atspi_rect(e, w, window("demo"), [], csd=CSD))
        driver = Driver(client)
        engine = KesselEngine(driver, RiskGuard("enforce"))
        engine.snapshots.register(snap)
        element = next(e for e in snap.elements if e.label == wanted)
        res = engine.press(element.index, snapshot_id=snap.snapshot_id, delivery_mode=delivery, confirmed=confirmed)
        return res, driver

    CHECKBOX = {"c": node(CHECK, "Todo", box=(10, 100, 200, 20), actions=0)}

    def test_a_checkbox_without_action_is_clicked_at_its_centre(self):
        res, driver = self.press(self.CHECKBOX, "c", wanted="Todo")
        self.assertTrue(res.ok, res.message)
        self.assertEqual((driver.clicks, driver.pressed), ([(171, 165)], []))

    def test_never_with_the_pointer_in_the_background(self):
        res, driver = self.press(self.CHECKBOX, "c", wanted="Todo", delivery="background")
        self.assertEqual((res.code, driver.clicks), ("foreground_required", []))

    def test_a_row_that_only_selects_is_clicked_clear_of_its_button(self):
        nodes = {"r": node(ROW, kids=["l", "b"], box=(10, 100, 200, 40), names=["listitem.select"]),
                 "l": label("Fila", box=(12, 102, 40, 20)), "b": node(BUTTON, "Quitar", box=(90, 105, 40, 30))}
        res, driver = self.press(nodes, "r", wanted="Fila")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(driver.clicks, [(61 + 32, 55 + 112)])

    def test_a_destructive_row_asks_first(self):
        nodes = {"r": node(ROW, kids=["l"], box=(10, 100, 200, 40), **SELECTABLE_ROW),
                 "l": label("Borrar todo el historial de la aplicacion ya")}
        res, driver = self.press(nodes, "r", wanted="Borrar todo el historial de la aplicacion ya")
        self.assertEqual((res.code, driver.clicks), ("confirmation_required", []))

    def test_a_row_scrolled_out_of_its_view_is_not_clicked(self):
        nodes = {"s": node(SCROLL, kids=["r"], box=(0, 0, 400, 200)),
                 "r": node(ROW, kids=["l"], box=(10, 300, 200, 40), **SELECTABLE_ROW),
                 "l": label("Abajo", box=(12, 302, 40, 20))}
        res, driver = self.press(nodes, "s", wanted="Abajo")
        self.assertEqual((res.code, driver.clicks), ("action_failed", []))

    def test_no_pointer_where_popups_cannot_be_seen(self):
        client = PointerTree(self.CHECKBOX, title="demo").tops("c")
        snap = client.inspect_window_mapped(window("demo"), csd=CSD)
        self.assertNotIn("click_at", snap.elements[0].attributes)

    def test_not_through_an_open_popover(self):
        from kessel.drivers.x11_atspi.driver import X11AtspiDriver
        client = PointerTree(self.CHECKBOX, title="demo").tops("c")
        snap = client.inspect_window_mapped(window("demo"), csd=CSD, popups=list,
                                            map_rect=lambda e, w: map_x11_atspi_rect(e, w, window("demo"), [], csd=CSD))
        popups = []
        x11 = type("X", (), {"app_popups": lambda _, pid: popups})()
        driver = X11AtspiDriver(x11, object(), object(), client, object())
        client.pid_of = lambda bus: 7
        self.assertTrue(driver.verify_element_fresh(snap.elements[0])[0])
        popups.append((100, 100, 200, 200))
        self.assertEqual(driver.verify_element_fresh(snap.elements[0]), (False, "a menu or popover is open over it"))

    def test_one_that_moved_is_stale(self):
        client = PointerTree(self.CHECKBOX, title="demo").tops("c")
        snap = client.inspect_window_mapped(window("demo"), csd=CSD)
        client.nodes["/c"]["box"] = (10, 140, 200, 20)
        self.assertEqual(client.verify_fresh(snap.elements[0]), (False, "it moved"))

    def test_an_unnamed_button_asks_and_a_menu_button_does_not(self):
        nodes = {"a": node(BUTTON), "b": node(BUTTON, kids=["t"], actions=0, state=SHOWING | SENSITIVE | HAS_POPUP),
                 "t": node(TOGGLE)}
        client = PointerTree(nodes, title="demo").tops("a", "b")
        snap = client.inspect_window_mapped(window("demo"), csd=CSD)
        guard = RiskGuard("enforce")
        self.assertEqual({e.role: guard.check(e)[0] for e in snap.elements},
                         {"button": False, "toggle button": True})


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class PopoverTest(unittest.TestCase):
    NODES = {"b": node(BUTTON, "Menu", ["m"], box=(830, 6, 34, 34), state=SHOWING | SENSITIVE | HAS_POPUP),
             "m": node(MENU, "Menu", ["i"], box=(830, 6, 310, 277)),
             "i": node(MENU_ITEM, "Ayuda", box=(878, 52, 250, 32))}

    def test_the_items_are_where_the_popover_window_is(self):
        _, snap = read(self.NODES, "b", popups=lambda: [(10, 10, 90, 20), (753, 74, 310, 277)])
        self.assertEqual(box(by_label(snap)["Ayuda"]), (801, 120, 250, 32))
        self.assertTrue(by_label(snap)["Ayuda"].attributes["popup"])

    def test_without_its_window_there_is_no_rect(self):
        for popups in (None, lambda: []):
            _, snap = read(self.NODES, "b", popups=popups)
            self.assertIsNone(by_label(snap)["Ayuda"].rect)


class ClosedReadTest(unittest.TestCase):
    def test_a_read_of_a_window_that_closed_says_so(self):
        from tests.unit.test_mtp_runner import OpaqueAppDriver, make_runner
        runner = make_runner(OpaqueAppDriver())
        runner.ctx.screen_text, runner.ctx.window_id = "window: app — Ajustes (0xdead)\nsource: ocr", "0x1"
        runner._mark_closed_read()
        self.assertTrue(runner.ctx.screen_text.startswith("(window 0xdead closed after this read)\n"))


if __name__ == "__main__":
    unittest.main()
