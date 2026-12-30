"""Unit tests for the pure-stdlib Wayland ``zwlr_virtual_pointer_manager_v1`` client."""

from __future__ import annotations

import socket
import struct
import sys
import threading
import unittest
from unittest import mock

from kessel.drivers.hyprland_atspi import visual
from kessel.drivers.linux_common.wlr_pointer import (
    WLR_INTERFACE,
    WL_DISPLAY_ID,
    WlrPointerUnavailable,
    WlrVirtualPointer,
    wl_fixed,
    wl_msg,
    wl_string,
)


class MockWaylandCompositor:
    """Minimal Wayland wire-protocol server over ``socketpair`` enforcing strict sequential IDs."""

    def __init__(self, *, expose_wlr: bool = True, error_on_bind: bool = False) -> None:
        self.expose_wlr = expose_wlr
        self.error_on_bind = error_on_bind
        self.client_sock, self.server_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self.requests: list[tuple[int, int, bytes]] = []
        self.expected_new_id = 2
        self.reg_id = 0
        self.mgr_id = 0
        self.ptr_id = 0
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _check_new_id(self, oid: int, new_id: int) -> bool:
        if new_id != self.expected_new_id:
            self.server_sock.sendall(
                wl_msg(WL_DISPLAY_ID, 0, struct.pack("<II", oid, 1) + wl_string(f"non-sequential id {new_id}"))
            )
            return False
        self.expected_new_id += 1
        return True

    def _serve(self) -> None:
        buf = b""
        try:
            while True:
                chunk = self.server_sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
                off = 0
                while off + 8 <= len(buf):
                    oid, op_sz = struct.unpack_from("<II", buf, off)
                    op, sz = op_sz & 0xFFFF, op_sz >> 16
                    if sz < 8 or off + sz > len(buf):
                        break
                    payload = buf[off + 8 : off + sz]
                    self.requests.append((oid, op, payload))
                    if oid == WL_DISPLAY_ID and op == 1:  # get_registry
                        reg_id = struct.unpack_from("<I", payload, 0)[0]
                        if self._check_new_id(oid, reg_id):
                            self.reg_id = reg_id
                            if self.expose_wlr:
                                self.server_sock.sendall(
                                    wl_msg(reg_id, 0, struct.pack("<I", 30) + wl_string(WLR_INTERFACE) + struct.pack("<I", 2))
                                )
                    elif oid == self.reg_id and op == 0:  # bind
                        _, slen = struct.unpack_from("<II", payload, 0)
                        id_off = 8 + ((slen + 3) & ~3) + 4
                        new_id = struct.unpack_from("<I", payload, id_off)[0]
                        if self.error_on_bind:
                            self.server_sock.sendall(
                                wl_msg(WL_DISPLAY_ID, 0, struct.pack("<II", oid, 1) + wl_string("denied"))
                            )
                        elif self._check_new_id(oid, new_id):
                            self.mgr_id = new_id
                    elif oid == self.mgr_id and op == 0:  # create_virtual_pointer
                        _, new_id = struct.unpack_from("<II", payload, 0)
                        if self._check_new_id(oid, new_id):
                            self.ptr_id = new_id
                    elif oid == WL_DISPLAY_ID and op == 0:  # sync
                        cb_id = struct.unpack_from("<I", payload, 0)[0]
                        if self._check_new_id(oid, cb_id):
                            self.server_sock.sendall(wl_msg(cb_id, 0, struct.pack("<I", 0)))
                    off += sz
                buf = buf[off:]
        except OSError:
            pass
        finally:
            try:
                self.server_sock.close()
            except OSError:
                pass

    def close(self) -> None:
        for s in (self.client_sock, self.server_sock):
            try:
                s.close()
            except OSError:
                pass
        self._thread.join(timeout=1.0)


class FakeHypr:
    def __init__(self) -> None:
        self.moves: list[tuple[float, float]] = []

    def move_cursor(self, x: float, y: float) -> bool:
        self.moves.append((x, y))
        return True


@unittest.skipIf(sys.platform == "win32", "Linux-only: Wayland zwlr_virtual_pointer protocol")
class WlrPointerTests(unittest.TestCase):
    def test_bind_nudge_click_scroll_and_destroy_wire_protocol(self):
        comp = MockWaylandCompositor(expose_wlr=True)
        try:
            with WlrVirtualPointer(sock=comp.client_sock, sleep_fn=lambda _: None) as ptr:
                ptr.nudge()
                ptr.click("left", 1)
                ptr.scroll("down", 2)
        finally:
            comp.close()

        ptr_id, mgr_id = comp.ptr_id, comp.mgr_id
        ptr_ops = [(oid, op) for oid, op, _ in comp.requests if oid == ptr_id]
        # motion(+1), frame, motion(-1), frame, btn_down, frame, btn_up, frame,
        # 2x (axis_source, axis_discrete, frame), destroy
        self.assertEqual(ptr_ops[:4], [(ptr_id, 0), (ptr_id, 4), (ptr_id, 0), (ptr_id, 4)])
        self.assertEqual(ptr_ops[4:8], [(ptr_id, 2), (ptr_id, 4), (ptr_id, 2), (ptr_id, 4)])
        self.assertEqual(ptr_ops[-1], (ptr_id, 8))
        self.assertIn((mgr_id, 1), [(oid, op) for oid, op, _ in comp.requests])

        # Verify motion fixed-point (+1.0, -1.0) and BTN_LEFT press/release
        motions = [struct.unpack("<Iii", p) for oid, op, p in comp.requests if oid == ptr_id and op == 0]
        self.assertEqual([(dx, dy) for _, dx, dy in motions], [(wl_fixed(1.0), 0), (wl_fixed(-1.0), 0)])
        buttons = [struct.unpack("<III", p) for oid, op, p in comp.requests if oid == ptr_id and op == 2]
        self.assertEqual([(btn, st) for _, btn, st in buttons], [(0x110, 1), (0x110, 0)])

    def test_unavailable_when_global_missing_or_protocol_error(self):
        comp = MockWaylandCompositor(expose_wlr=False)
        try:
            with self.assertRaises(WlrPointerUnavailable):
                WlrVirtualPointer(sock=comp.client_sock, sleep_fn=lambda _: None).__enter__()
        finally:
            comp.close()

        comp2 = MockWaylandCompositor(expose_wlr=True, error_on_bind=True)
        try:
            with self.assertRaises(WlrPointerUnavailable):
                WlrVirtualPointer(sock=comp2.client_sock, sleep_fn=lambda _: None).__enter__()
        finally:
            comp2.close()

    def test_click_xy_wl_prefers_wlr_virtual_pointer_and_falls_back_to_uinput(self):
        comp = MockWaylandCompositor(expose_wlr=True)
        hypr = FakeHypr()
        try:
            with mock.patch.object(visual.time, "sleep"):
                res = visual.click_xy_wl(
                    hypr, 548, 53.5,
                    wlr_factory=lambda: WlrVirtualPointer(sock=comp.client_sock, sleep_fn=lambda _: None),
                )
        finally:
            comp.close()
        self.assertTrue(res.ok)
        self.assertEqual(res.path, "wlr_virtual_pointer")
        self.assertEqual(hypr.moves, [(548, 53.5), (548, 53.5)])

        # Fallback to UinputPointer when WlrVirtualPointer is unavailable
        class DummyUinput:
            events: list[str] = []

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def click(self, btn, cnt):
                self.events.append(f"uinput:{btn}:{cnt}")

        DummyUinput.events = []
        with mock.patch.object(visual, "UinputPointer", DummyUinput), mock.patch.object(visual.time, "sleep"):
            res2 = visual.click_xy_wl(
                FakeHypr(), 100, 200,
                wlr_factory=lambda: (_ for _ in ()).throw(WlrPointerUnavailable("no wlr")),
            )
        self.assertTrue(res2.ok)
        self.assertEqual(res2.path, "hypr_uinput")
        self.assertEqual(DummyUinput.events, ["uinput:left:1"])


if __name__ == "__main__":
    unittest.main()
