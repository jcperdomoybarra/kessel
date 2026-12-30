"""The ephemeral CLIPBOARD against a fake X server and an application that reads as Chromium does."""

import ctypes
import os
import sys
import threading
import time
import unittest
from collections import deque
from unittest import mock

from kessel.drivers.x11_atspi import input_x11
from kessel.drivers.x11_atspi.input_x11 import SelectionClear, SelectionRequest, X11Clipboard, type_raw_x11

APP_CLIPBOARD_WINDOW, APP_WINDOW, MANAGER_WINDOW = 0x800000, 0x800004, 0x1200001
ROOT = 0x100


class FakeServer:
    """Enough of libX11 for the CLIPBOARD owner: one selection, an event queue per connection."""

    def __init__(self):
        self.atoms, self.queues, self.windows = {}, {}, {}
        self.owner, self.last_id = 0, 0x1600000
        self.readers, self.replies = {}, {}
        self.fd, self._write_end = os.pipe()  # never readable: the owner polls

    def close(self):
        os.close(self.fd)
        os.close(self._write_end)

    def connect(self, *_args):
        self.last_id += 1
        self.queues[self.last_id] = deque()
        return self.last_id

    def XInternAtom(self, _dpy, name, _only):
        return self.atoms.setdefault(name, len(self.atoms) + 100)

    def XDefaultRootWindow(self, _dpy):
        return ROOT

    def XCreateSimpleWindow(self, dpy, *_args):
        self.last_id += 1
        self.windows[self.last_id] = dpy
        return self.last_id

    def XSetSelectionOwner(self, _dpy, _selection, win, _time):
        old, self.owner = self.owner, win
        if old in self.windows and old != win:
            self.queues[self.windows[old]].append((SelectionClear, 0, 0))

    def XGetSelectionOwner(self, _dpy, _selection):
        return self.owner

    def XGetInputFocus(self, _dpy, focus, _revert):
        focus._obj.value = APP_WINDOW

    def XDestroyWindow(self, _dpy, win):
        self.windows.pop(win, None)
        if self.owner == win:
            self.owner = 0

    def XConnectionNumber(self, _dpy):
        return self.fd

    def XPending(self, dpy):
        return len(self.queues[dpy])

    def XNextEvent(self, dpy, ref):
        ev = ref._obj
        ev.type, requestor, target = self.queues[dpy].popleft()
        req = ev.xselectionrequest
        req.requestor, req.target, req.property = requestor, target, target

    def XChangeProperty(self, _dpy, requestor, prop, _kind, _fmt, _mode, data, _count):
        self.replies[requestor] = bytes(data) if isinstance(data, bytes) else b"targets"

    def XSendEvent(self, _dpy, requestor, _propagate, _mask, ref):
        data = self.replies.pop(requestor, None) if ref._obj.xselection.property else None
        if answered := self.readers.pop(requestor, None):
            answered(data)

    def XFlush(self, _dpy):
        pass

    def XSync(self, _dpy, _discard):
        pass

    def XCloseDisplay(self, _dpy):
        pass

    # -- the other clients ------------------------------------------------
    def request(self, requestor, target, answered):
        if self.owner not in self.windows:
            return answered(None)
        self.readers[requestor] = answered
        atom = self.XInternAtom(0, target.encode(), 0)
        self.queues[self.windows[self.owner]].append((SelectionRequest, requestor, atom))

    def read(self, requestor=MANAGER_WINDOW):
        """The clipboard as another application gets it now; ``None`` when nobody answers."""
        got, done = [], threading.Event()
        self.request(requestor, "UTF8_STRING", lambda data: (got.append(data), done.set()))
        done.wait(0.5)
        return got[0].decode() if got and got[0] is not None else None


class App:
    """Chromium on Ctrl+V: TARGETS, the text, and TARGETS again. It pastes only if every read is answered."""

    def __init__(self, server, reads=("TARGETS", "TARGETS", "UTF8_STRING", "TARGETS", "TARGETS")):
        self.server, self.reads, self.pasted = server, reads, []
        self.before = None  # what happens between Ctrl+V and the first read
        self.done = threading.Event()

    def send_combo(self, combo):
        if combo != "ctrl+v":
            return
        self.done.clear()
        if self.before:
            self.before()
        if self.reads:
            self._next(0, None)

    def _next(self, i, text):
        def answered(data):
            if data is None:
                return
            got = data.decode() if self.reads[i] == "UTF8_STRING" else text
            if i + 1 == len(self.reads):
                self.pasted.append(got)
                self.done.set()
            else:  # the next read leaves a moment after this answer arrives
                threading.Timer(0.005, self._next, (i + 1, got)).start()

        self.server.request(APP_CLIPBOARD_WINDOW, self.reads[i], answered)


@unittest.skipIf(sys.platform == "win32", "Linux-only: X11 clipboard paste")
class PasteTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        patcher = mock.patch.object(input_x11, "open_display", self.server.connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cb = X11Clipboard(which=lambda _tool: None)
        self.cb._lib = lambda: self.server
        self.cb._x11_read_rich = lambda: None
        self.cb._x11_read = self.server.read
        self.cb.restore("the user's clipboard")
        patcher = mock.patch.object(input_x11, "SERVE_WAIT", 0.5)  # how long an app that never reads takes
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.cb.finish()
        self.eventually("the user's clipboard")
        self.cb._drop_keeper()

    def eventually(self, content):
        end = time.monotonic() + 1.0
        while (got := self.server.read()) != content and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(got, content)

    def type(self, app, text):
        return type_raw_x11(app, self.cb, text, delivery_mode="foreground")

    def test_the_text_arrives_although_the_app_keeps_reading_after_it_got_it(self):
        app = App(self.server)
        res = self.type(app, "señor €\nfin")
        self.assertTrue(res.ok, res.message)
        self.assertTrue(app.done.wait(1.0), "a read of the application was never answered")
        self.assertEqual(app.pasted, ["señor €\nfin"])

    def test_consecutive_pastes_all_arrive_and_the_user_clipboard_survives(self):
        app = App(self.server)
        for text in ("uno ñ ", "dos 👍 ", "tres\n"):
            self.assertTrue(self.type(app, text).ok)
            self.assertTrue(app.done.wait(1.0))
        self.assertEqual(app.pasted, ["uno ñ ", "dos 👍 ", "tres\n"])

    def test_an_app_that_never_reads_is_not_reported_as_typed(self):
        res = self.type(App(self.server, reads=()), "señor")
        self.assertFalse(res.ok)
        self.assertEqual(res.code, "type_failed")

    def test_a_read_by_a_clipboard_manager_is_not_the_application_reading(self):
        app = App(self.server, reads=())
        app.before = lambda: self.server.request(MANAGER_WINDOW, "UTF8_STRING", lambda _data: None)
        self.assertFalse(self.type(app, "señor").ok)

    def test_a_clipboard_manager_reading_first_does_not_take_the_text_from_the_app(self):
        app = App(self.server)
        app.before = lambda: self.server.request(MANAGER_WINDOW, "UTF8_STRING", lambda _data: None)
        self.assertTrue(self.type(app, "señor").ok)
        self.assertTrue(app.done.wait(1.0))
        self.assertEqual(app.pasted, ["señor"])

    def test_finish_gives_the_user_clipboard_back_at_once(self):
        self.assertTrue(self.type(App(self.server), "señor").ok)
        self.cb.finish()
        self.assertEqual(self.server.read(), "the user's clipboard")

    def test_something_copied_right_after_a_paste_is_not_overwritten(self):
        self.assertTrue(self.type(App(self.server), "señor").ok)
        copier = self.server.connect()
        win = self.server.XCreateSimpleWindow(copier)
        self.server.XSetSelectionOwner(copier, 0, win, 0)
        time.sleep(input_x11.PASTE_QUIET + 0.1)
        self.assertEqual(self.server.owner, win)
        self.server.XDestroyWindow(copier, win)
        self.cb.restore("the user's clipboard")


if __name__ == "__main__":
    unittest.main()
