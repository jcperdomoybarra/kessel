"""Large Qt windows and frozen applications: fewer D-Bus calls, and no timeout waited for twice."""

from __future__ import annotations

import unittest

from kessel.core.types import Element, Rect, Window
from kessel.drivers.linux_common import atspi as atspi_mod
from kessel.drivers.linux_common.atspi_actions import press_atspi
from tests.unit.test_scrolled_table import FakeTable

SHOWING, ENABLED, SENSITIVE = 1 << 25, 1 << 8, 1 << 24


class Desktop(atspi_mod.AtspiClient):
    """``bus -> (pid, window title)``; the applications in ``frozen`` answer nothing. No D-Bus."""

    def __init__(self, apps, *, frozen=()):
        super().__init__()
        self.apps, self.frozen, self.asked, self.matches = apps, set(frozen), [], 0

    def _connect(self):
        pass

    def _pid_of(self, bus_name):
        return self.apps[bus_name][0]

    def app_name(self, obj):
        return obj[0]

    def call(self, o, iface, method, args=None, ms=3000):
        if method == "GetMatches":
            self.matches += 1
            raise atspi_mod.GLib.Error("unexpected")
        return ([(bus, atspi_mod.ROOT[1]) for bus in self.apps],)

    def many(self, calls, ms=3000):
        self.timed_out, out = False, []
        for o, _, method, args in calls:
            bus, path = o
            self.asked.append((bus, method))
            if bus in self.frozen:
                self.timed_out = True
                out.append(None)
            elif method == "GetChildren":
                out.append(([(bus, "/win")],))
            else:
                out.append((bus if path == atspi_mod.ROOT[1] else self.apps[bus][1],))
        return out


def window(pid, title):
    return Window("0x1", pid, "demo", title, rect=Rect(0, 0, 800, 600, "", (0, 0, 800, 600)), focused=True)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class FindWindowTest(unittest.TestCase):
    APPS = {":qt": (7, "Designer"), ":other": (8, "Mail")}

    def test_only_the_windows_process_is_asked(self):
        client = Desktop(self.APPS, frozen=[":other"])
        self.assertEqual(client.find_window(window(7, "Designer")), (":qt", "/win"))
        self.assertEqual({bus for bus, _ in client.asked}, {":qt"})

    def test_without_that_process_the_title_is_looked_for_in_the_rest(self):
        client = Desktop(self.APPS)
        self.assertEqual(client.find_window(window(99, "Mail")), (":other", "/win"))

    def test_a_frozen_process_is_not_asked_again_by_the_title_search(self):
        client = Desktop(self.APPS, frozen=[":qt"])
        self.assertIsNone(client.find_window(window(7, "Designer")))
        self.assertEqual([m for bus, m in client.asked if bus == ":qt"], ["GetChildren"])


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class FrozenReadTest(unittest.TestCase):
    def test_no_controls_query_after_the_popup_query_times_out(self):
        client = Desktop({":qt": (7, "Designer")}, frozen=[":qt"])
        client.find_window = lambda w: (":qt", "/win")
        snap = client.inspect_window_mapped(window(7, "Designer"))
        self.assertIn("did not answer", snap.note)
        self.assertEqual((client.matches, client.asked), (0, [(":qt", "GetChildren")]))


class NoReply(RuntimeError):
    """Stands for ``GLib.Error`` of a D-Bus call that timed out."""

    domain, code = "g-io-error-quark", 24


class Press:
    def __init__(self, state_error=None):
        self.state_error, self.calls = state_error, []

    def call(self, obj, iface, method, args=None, ms=3000):
        self.calls.append((method, ms))
        if method == "GetState":
            if self.state_error:
                raise self.state_error
            return ([ENABLED | SENSITIVE, 0],)
        return (True,)


class FrozenPressTest(unittest.TestCase):
    def press(self, atspi, role="entry"):
        return press_atspi(atspi, Element(0, role, "Name", native_ref=("app", "/1")))

    def test_a_frozen_app_is_given_one_short_timeout_and_nothing_is_sent(self):
        atspi = Press(NoReply("Timeout was reached"))
        res = self.press(atspi)
        self.assertEqual((res.ok, res.code), (False, "action_failed"))
        self.assertIn("not pressed", res.message)
        self.assertEqual(atspi.calls, [("GetState", 1000)])

    def test_a_state_that_cannot_be_read_for_another_reason_still_presses(self):
        atspi = Press(RuntimeError("org.freedesktop.DBus.Error.UnknownMethod"))
        self.assertTrue(self.press(atspi).ok)
        self.assertIn("DoAction", [m for m, _ in atspi.calls])


class QtTable(FakeTable):
    """The scrolled table as a Qt one; records whose parent is asked."""

    def __init__(self):
        super().__init__()
        self.parents = []

    def call(self, o, iface, method, args=None, ms=3000):
        if method == "Get":
            return ({"ToolkitName": "Qt", "Version": "6.12"}[args.unpack()[1]],)
        return super().call(o, iface, method, args, ms)

    def many(self, calls, ms=3000):
        self.parents += [o for o, _, m, a in calls if m == "Get" and a.unpack()[1] == "Parent"]
        return super().many(calls, ms)


@unittest.skipIf(atspi_mod.GLib is None, "needs gi")
class QtParentTest(unittest.TestCase):
    def test_no_parent_is_asked_twice_nor_for_a_hit_tested_cell(self):
        client = QtTable()
        snap = client.inspect_window_mapped(Window("w", 1, "demo", "Demo"))
        self.assertIn("row 25000 col 0", [e.label for e in snap.elements])
        self.assertEqual(len(client.parents), len(set(client.parents)))
        self.assertFalse([o for o in client.parents if o[1].startswith("/c/250")])


if __name__ == "__main__":
    unittest.main()
