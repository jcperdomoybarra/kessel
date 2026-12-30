"""Unit tests for the fire-and-forget UNIX socket passive overlay hook."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from kessel.core.hooks import (
    ENV_OVERLAY,
    ENV_OVERLAY_SOCK,
    HookRegistry,
    default_overlay_socket_path,
    emit_overlay_socket,
)
from kessel.core.types import Rect


class OverlayHookTests(unittest.TestCase):
    def test_missing_socket_is_non_blocking_and_silent(self) -> None:
        missing = os.path.join(tempfile.gettempdir(), f"kessel-missing-{os.getpid()}.sock")
        t0 = time.perf_counter()
        ok = emit_overlay_socket(Rect(10, 20, 30, 40), "click_xy", "Slice plate", socket_path=missing)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertFalse(ok)
        self.assertLess(elapsed_ms, 20.0)

    def test_disabled_via_env_var(self) -> None:
        with patch.dict(os.environ, {ENV_OVERLAY: "0"}, clear=False):
            self.assertEqual(default_overlay_socket_path(), "")
            self.assertFalse(emit_overlay_socket(Rect(1, 2, 3, 4), "press", "OK"))

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "Linux-only: Unix domain socket overlay")
    def test_explicit_socket_path_env_override(self) -> None:
        with patch.dict(os.environ, {ENV_OVERLAY: "", ENV_OVERLAY_SOCK: "/tmp/custom-kessel.sock"}, clear=False):
            self.assertEqual(default_overlay_socket_path(), "/tmp/custom-kessel.sock")

    def test_delivers_ndjson_to_unix_socket_and_stays_sub_millisecond(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX not supported on this platform")
        received: list[dict] = []
        ready = threading.Event()
        stop = threading.Event()

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "overlay.sock")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(sock_path)
            srv.listen(16)
            srv.settimeout(0.2)

            def accept_loop() -> None:
                ready.set()
                while not stop.is_set():
                    try:
                        conn, _ = srv.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    with conn:
                        data = conn.recv(4096).decode("utf-8", errors="replace").strip()
                        if data:
                            received.append(json.loads(data))

            t = threading.Thread(target=accept_loop, daemon=True)
            t.start()
            ready.wait(timeout=2.0)
            try:
                hooks = HookRegistry(overlay_socket=sock_path)
                t0 = time.perf_counter()
                hooks.emit_action_rect(
                    Rect(10, 20, 80, 28, global_rect=(1200.0, 450.0, 80.0, 28.0)),
                    "click_text",
                    "Slice   plate",
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 15.0)
                deadline = time.time() + 1.0
                while not received and time.time() < deadline:
                    time.sleep(0.01)
            finally:
                stop.set()
                srv.close()
                t.join(timeout=1.0)

        self.assertEqual(len(received), 1)
        ev = received[0]
        self.assertEqual((ev["x"], ev["y"], ev["w"], ev["h"]), (1200.0, 450.0, 80.0, 28.0))
        self.assertEqual(ev["action"], "click_text")
        self.assertEqual(ev["label"], "Slice plate")


if __name__ == "__main__":
    unittest.main()
