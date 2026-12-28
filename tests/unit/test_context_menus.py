"""Right-click menus: toolkits publish them outside the window, with coordinates of their own."""

from __future__ import annotations

import unittest

from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.core.types import Rect, Window
from kessel.drivers.linux_common import atspi as atspi_mod

ROLE_FRAME, MENU, MENU_ITEM, PUSH_BUTTON, ROLE_WINDOW = 23, 33, 35, 43, 69
SHOWING = 1 << 25
ROOT_PATH = atspi_mod.ROOT[1]


class FakeTree(atspi_mod.AtspiClient):
    """``path -> (role, name, screen extents, window extents, children)``; no D-Bus.

    The window sits at (200, 100). As GTK3 does, the open menu is a nameless sibling ``window`` of the
    frame, and its window coordinates are relative to itself."""

    def __init__(self):
        super().__init__()
        self.pressed, self.closed = [], False
        self.nodes = {
            ROOT_PATH: (75, "demo", None, None, ["/win", "/popup", "/tooltip"]),
            "/win": (ROLE_FRAME, "Demo", (200, 100, 800, 600), (0, 0, 800, 600), ["/save"]),
            "/save": (PUSH_BUTTON, "Guardar", (220, 120, 80, 30), (20, 20, 80, 30), []),
            "/popup": (ROLE_WINDOW, "", (500, 300, 186, 70), (0, 0, 186, 70), ["/menu"]),
            "/menu": (MENU, "", (506, 305, 174, 60), (6, 5, 174, 60), ["/open", "/delete"]),
            "/open": (MENU_ITEM, "Abrir", (506, 309, 174, 27), (6, 9, 174, 27), []),
            "/delete": (MENU_ITEM, "Eliminar", (506, 336, 174, 27), (6, 36, 174, 27), []),
            "/tooltip": (ROLE_WINDOW, "", (210, 150, 90, 20), (0, 0, 90, 20), []),
        }

    def add(self, path, role, scr, children=()):
        self.nodes[path] = (role, "", scr, (0, 0, *scr[2:]) if scr else None, list(children))
        root = self.nodes[ROOT_PATH]
        self.nodes[ROOT_PATH] = (*root[:4], [*root[4], path])

    def _connect(self):
        pass

    def find_window(self, window):
        return ("app", "/win")

    def app_name(self, obj):
        return "demo"

    def _collect(self, obj, app, seen, max_nodes=350, *, max_bulk=200):
        self.walked = self.bulk_cut = False
        found, todo = [], list(self.nodes[obj[1]][4])
        while todo:
            path = todo.pop(0)
            found.append(("app", path))
            todo += self.nodes[path][4]
        return found

    def many(self, calls, ms=3000):
        self.timed_out = False
        return [self._answer(*c) for c in calls]

    def _answer(self, o, iface, method, args):
        role, name, scr, win, children = self.nodes[o[1]]
        if method == "GetRole":
            return (role,)
        if method == "GetState":
            return ([0 if self.closed and o[1] not in ("/win", "/save") else SHOWING, 0],)
        if method == "GetChildren":
            return ([("app", c) for c in children],)
        if method == "GetExtents":
            ext = scr if args.unpack()[0] == 0 else win
            return (ext,) if ext else None
        return (name,) if args.unpack()[1] == "Name" else (0,)


def main_window(**kw):
    kw.setdefault("focused", True)
    return Window("w", 1, "demo", "Demo", rect=Rect(200, 100, 800, 600, "", (200, 100, 800, 600)), **kw)


def labels(snap):
    return sorted(e.label for e in snap.elements)


def rect_of(snap, label):
    return next(e for e in snap.elements if e.label == label).rect


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class ContextMenuTest(unittest.TestCase):
    def read(self, tree=None, window=None, *, screen_coords=True):
        tree = tree or FakeTree()
        tree.screen_coords = screen_coords  # set by the X11 driver
        return tree.inspect_window_mapped(window or main_window())

    def test_the_open_menu_is_read_where_it_is_on_screen(self):
        snap = self.read()
        self.assertEqual(labels(snap), ["Abrir", "Eliminar", "Guardar"])
        self.assertEqual(rect_of(snap, "Eliminar").global_rect, (506, 336, 174, 27))
        self.assertEqual(rect_of(snap, "Guardar").global_rect, (220, 120, 80, 30))

    def test_menu_items_inside_the_window_tree_are_placed_by_screen_coordinates(self):
        tree = FakeTree()  # Chrome: the menu is a child of the frame, its window coordinates are its own
        tree.nodes["/win"] = (*tree.nodes["/win"][:4], ["/save", "/menu"])
        tree.nodes[ROOT_PATH] = (*tree.nodes[ROOT_PATH][:4], ["/win"])
        self.assertEqual(rect_of(self.read(tree), "Eliminar").global_rect, (506, 336, 174, 27))

    def test_without_real_screen_coordinates_the_menu_has_no_rect(self):
        snap = self.read(screen_coords=False)  # Wayland: no guessed position, AT-SPI press only
        self.assertIsNone(rect_of(snap, "Eliminar"))
        self.assertIsNotNone(rect_of(snap, "Guardar"))

    def test_a_menu_away_from_the_window_is_not_its_own(self):
        tree = FakeTree()
        tree.nodes["/popup"] = (ROLE_WINDOW, "", (1400, 900, 186, 70), (0, 0, 186, 70), ["/menu"])
        self.assertEqual(labels(self.read(tree)), ["Guardar"])

    def test_with_two_windows_only_the_focused_one_takes_the_menu(self):
        tree = FakeTree()
        tree.add("/other", ROLE_FRAME, (250, 150, 800, 600))
        self.assertIn("Eliminar", labels(self.read(tree, main_window(focused=True))))
        self.assertEqual(labels(self.read(tree, main_window(focused=False))), ["Guardar"])

    def test_a_closed_menu_is_neither_read_nor_pressed_from_an_old_snapshot(self):
        tree = FakeTree()
        delete = next(e for e in self.read(tree).elements if e.label == "Eliminar")
        self.assertTrue(tree.verify_fresh(delete)[0])
        tree.closed = True
        self.assertFalse(tree.verify_fresh(delete)[0])
        self.assertEqual(labels(self.read(tree)), ["Guardar"])

    def test_delete_in_the_menu_needs_confirmation(self):
        tree = FakeTree()

        class Driver:
            def list_windows(self):
                return [main_window()]

            def inspect(self, window, **kw):
                tree.screen_coords = True
                return tree.inspect_window_mapped(window, **kw)

            def verify_element_fresh(self, element):
                return tree.verify_fresh(element)

            def press(self, element, **kw):
                raise AssertionError("pressed without confirmation")

        engine = KesselEngine(Driver(), RiskGuard("enforce"))
        snap = engine.inspect("w", fallback_visual=False)
        index = next(e.index for e in snap.elements if e.label == "Eliminar")
        self.assertEqual(engine.press(index).code, "confirmation_required")


if __name__ == "__main__":
    unittest.main()
