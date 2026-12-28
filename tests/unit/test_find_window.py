"""Which AT-SPI window is this one, when its title does not say: GTK message dialogs have no title on X11 and
are named after their kind ('Pregunta'); LibreOffice names its own 'Advertencia' whatever the title."""

from __future__ import annotations

import unittest

from kessel.core.types import Rect, Window
from kessel.drivers.linux_common import atspi as atspi_mod

ALERT, FRAME, CHOOSER = 2, 23, 19
SHOWING, ACTIVE, MODAL = 1 << 25, 1 << 1, 1 << 16
MAIN = ("/main", "*a.txt (~/docs)", FRAME, SHOWING, (0, 0, 660, 534))
ASK = ("/ask", "Pregunta", ALERT, SHOWING | ACTIVE | MODAL, (42, 216, 585, 160))
ASK_RECT = (47, 245, 575, 126)  # the same dialog without its title bar and borders


class Tops(atspi_mod.AtspiClient):
    """``(path, name, role, state, screen extents)`` of the windows of process 58; no D-Bus."""

    screen_coords = True

    def __init__(self, *tops, pid=58):
        super().__init__()
        self.tops, self.pid = {t[0]: t for t in tops}, pid

    def _connect(self):
        pass

    def _pid_of(self, bus_name):
        return self.pid

    def windows(self):
        return [("xed", t[1], ("app", t[0])) for t in self.tops.values()]

    def many(self, calls, ms=3000):
        self.timed_out = False
        out = []
        for o, _, method, args in calls:
            _, _, role, state, ext = self.tops[o[1]]
            out.append({"GetRole": (role,), "GetState": ([state, 0],), "GetExtents": (ext,)}[method])
        return out


def win(title="", rect=ASK_RECT, pid=58, **kw):
    return Window("0x1", pid, "Xed", title, rect=Rect(*rect, "", rect) if rect else None, **kw)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class FindWindowTest(unittest.TestCase):
    def found(self, client, window):
        ref = client.find_window(window)
        return ref and ref[1]

    def test_an_untitled_dialog_is_found_by_its_place(self):
        self.assertEqual(self.found(Tops(MAIN, ASK), win(modal=True, focused=True)), "/ask")

    def test_a_title_that_atspi_does_not_have(self):
        warn = ("/warn", "Advertencia", *ASK[2:])
        window = win("¿Quiere guardar el documento?", modal=True, focused=True)
        self.assertEqual(self.found(Tops(MAIN, warn), window), "/warn")

    def test_a_dialog_not_published_yet_is_not_its_parent(self):
        self.assertIsNone(self.found(Tops(MAIN), win(modal=True)))
        self.assertIsNone(self.found(Tops(MAIN), win(rect=(5, 29, 650, 500), modal=True)))

    def test_two_dialogs_in_the_same_place_are_not_guessed(self):
        other = ("/ask2", *ASK[1:])
        self.assertIsNone(self.found(Tops(MAIN, ASK, other), win(modal=True, focused=True)))
        behind = ("/ask2", "Pregunta", ALERT, SHOWING | MODAL, ASK[4])
        self.assertEqual(self.found(Tops(MAIN, behind, ASK), win(modal=True, focused=True)), "/ask")

    def test_a_hidden_window_or_an_unknown_place_does_not_count(self):
        hidden = (*ASK[:3], MODAL, ASK[4])
        self.assertIsNone(self.found(Tops(MAIN, hidden), win(modal=True)))
        self.assertIsNone(self.found(Tops(MAIN, ASK), win(rect=None, modal=True)))

    def test_another_process_is_never_guessed(self):
        self.assertIsNone(self.found(Tops(MAIN, ASK, pid=99), win(modal=True)))
        self.assertIsNone(self.found(Tops(MAIN, ASK), win(pid=0, modal=True)))

    def test_without_screen_coordinates_the_size_decides(self):
        tops = Tops(MAIN, (*ASK[:4], (0, 0, 585, 160)))  # Wayland: nobody knows where a window is
        tops.screen_coords = False
        self.assertEqual(self.found(tops, win(modal=True)), "/ask")
        self.assertIsNone(self.found(tops, win(rect=(47, 245, 300, 90), modal=True)))

    def test_the_title_still_decides_alone(self):
        moved = win("*a.txt (~/docs)", rect=(900, 500, 650, 500))
        self.assertEqual(self.found(Tops(MAIN, ASK), moved), "/main")

    def test_two_windows_with_one_title_are_told_apart(self):
        a, b = (("/a", "Fotos", FRAME, SHOWING, (0, 0, 660, 534)), ("/b", "Fotos", FRAME, SHOWING, (300, 90, 660, 534)))
        self.assertEqual(self.found(Tops(a, b), win("Fotos", rect=(305, 119, 650, 500))), "/b")
        scaled = [("/a", "Fotos", FRAME, SHOWING, (0, 0, 1920, 1080)),
                  ("/b", "Fotos", FRAME, SHOWING | ACTIVE, (0, 0, 1920, 1080))]
        self.assertEqual(self.found(Tops(*scaled), win("Fotos", rect=(0, 0, 1440, 810), focused=True)), "/b")


if __name__ == "__main__":
    unittest.main()
