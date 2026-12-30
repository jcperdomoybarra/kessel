"""``kessel serve-stdio``: one :class:`KesselEngine` per agent session over NDJSON on stdin/stdout.

Request ``{"id": 1, "method": "inspect", "params": {...}}`` -> one response line:
``{"id": 1, "ok": true, "result": ...}`` or ``{"id": 1, "ok": false, "error": {"code", "message"}}``.

``ok`` is transport success: an action the engine refused (``stale_element``,
``confirmation_required``, ``foreground_required``...) is a normal result whose own ``ok`` is false.
Snapshots and element tokens stay warm while the session lives; the process exits on ``shutdown``,
when stdin closes (the parent died) or after ``--idle-timeout`` seconds without a request, so
nothing is left running between sessions or while the agent sits idle.
"""

from __future__ import annotations

import importlib
import json
import os
import queue
import select
import sys
import threading
from typing import Any, Callable, Iterator, TextIO

from kessel import __version__
from kessel.core.engine import KesselEngine
from kessel.core.safety import RiskGuard
from kessel.core.types import ActionResult, Snapshot

RISK_MODES = ("enforce", "delegated", "off")
DELIVERY_MODES = ("background", "foreground")


def configure_utf8_stdio(*streams: TextIO | None) -> None:
    """Force real stdio streams to UTF-8 regardless of the locale/PYTHONIOENCODING (Windows cp1252).

    Rules (localhost/MCP NDJSON) carry arbitrary Unicode: reading with cp1252 mangles typed ``ñ``/``€``
    into mojibake and writing with cp1252 raises UnicodeEncodeError on ``→``. Explicit text streams
    (tests' StringIO) and custom wrappers without ``reconfigure`` are left untouched.
    """
    for stream in streams or (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        encoding = (getattr(stream, "encoding", "") or "").replace("_", "-").casefold()
        if encoding in ("utf-8", "utf8"):
            continue  # already UTF-8 (normal Linux): leave behaviour untouched
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


class RpcError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _delivery(params: dict[str, Any]) -> str:
    mode = params.get("delivery_mode") or "background"
    if mode not in DELIVERY_MODES:
        raise RpcError("invalid_params", f"delivery_mode must be one of {DELIVERY_MODES}, not {mode!r}.")
    return mode


def _dump(value: Any) -> Any:
    if isinstance(value, (ActionResult, Snapshot)):
        return value.to_dict()
    if isinstance(value, list):
        return [_dump(v) for v in value]
    return value


class StdioServer:
    def __init__(self, engine: KesselEngine) -> None:
        self.engine = engine
        self.running = True
        self.methods: dict[str, Callable[[dict[str, Any]], Any]] = {
            "ping": self._ping,
            "doctor": self._doctor,
            "list_windows": lambda p: [w.to_dict() for w in engine.list_windows()],
            "move_window": lambda p: engine.move_window(
                p["window"], p["workspace"], follow=bool(p.get("follow"))),
            "focus_window": lambda p: engine.focus_window(p["window"]),
            "inspect": self._inspect,
            "capture_visual": self._capture_visual,
            "press": lambda p: engine.press(
                p["index"], token=p.get("token"), snapshot_id=p.get("snapshot_id"),
                confirmed=bool(p.get("confirmed")), delivery_mode=_delivery(p)),
            "fill": lambda p: engine.fill(
                p["index"], p["text"], token=p.get("token"), snapshot_id=p.get("snapshot_id"),
                submit=bool(p.get("submit")), confirmed=bool(p.get("confirmed")),
                delivery_mode=_delivery(p)),
            "keys": lambda p: engine.keys(
                p["combo"], delivery_mode=_delivery(p), confirmed=bool(p.get("confirmed"))),
            "type_text": lambda p: engine.type_text(
                p["text"], delivery_mode=_delivery(p), confirmed=bool(p.get("confirmed"))),
            "click_xy": lambda p: engine.click_xy(
                p["x"], p["y"], button=p.get("button", "left"),
                click_count=int(p.get("click_count", 1)), delivery_mode=_delivery(p)),
            "scroll": lambda p: engine.scroll(
                p["direction"], int(p.get("amount", 3)), x=p.get("x"), y=p.get("y"),
                delivery_mode=_delivery(p)),
            "media_status": lambda p: [s.to_dict() for s in engine.media_status()],
            "media_control": lambda p: engine.media_control(p["action"], p.get("player")),
            "shutdown": self._shutdown,
        }

    # -- methods ---------------------------------------------------------

    def _ping(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"version": __version__, "driver": self.engine.driver.name,
                "risk_mode": self.engine.risk_guard.mode}

    def _doctor(self, params: dict[str, Any]) -> dict[str, Any]:
        checks = self.engine.doctor()
        return {"ok": all(c.ok for c in checks if c.required), "checks": [c.to_dict() for c in checks]}

    def _window_id(self, query: Any) -> str | None:
        """Resolve an explicit query to a window id; never fall through to the focused window."""
        if query is None:
            return None
        window = self.engine.resolve_window(query)
        if window is None:
            raise RpcError("window_not_found", f"No window matches '{query}'.")
        return window.id

    def _inspect(self, params: dict[str, Any]) -> Snapshot:
        return self.engine.inspect(
            self._window_id(params.get("window")),
            seen_only=bool(params.get("seen_only", True)),
            max_elements=int(params.get("max_elements", 200)),
            fallback_visual=bool(params.get("fallback_visual", True)),
        )

    def _capture_visual(self, params: dict[str, Any]) -> Snapshot:
        return self.engine.capture_visual(
            self._window_id(params.get("window")),
            annotate_som=bool(params.get("annotate_som", True)),
        )

    def _shutdown(self, params: dict[str, Any]) -> dict[str, Any]:
        self.running = False
        return {"stopping": True}

    # -- protocol --------------------------------------------------------

    def handle_line(self, line: str) -> dict[str, Any]:
        rid = None
        try:
            try:
                request = json.loads(line)
            except json.JSONDecodeError as e:
                raise RpcError("invalid_json", f"Invalid JSON: {e}") from e
            if not isinstance(request, dict):
                raise RpcError("invalid_request", "A request must be a JSON object.")
            rid = request.get("id")
            method, params = request.get("method"), request.get("params") or {}
            if not isinstance(params, dict):
                raise RpcError("invalid_request", "params must be an object.")
            handler = self.methods.get(method) if isinstance(method, str) else None
            if handler is None:
                raise RpcError("unknown_method", f"Unknown method {method!r}.")
            try:
                result = handler(params)
            except (KeyError, TypeError, ValueError) as e:
                raise RpcError("invalid_params", f"{method}: {type(e).__name__}: {e}") from e
            return {"id": rid, "ok": True, "result": _dump(result)}
        except RpcError as e:
            return {"id": rid, "ok": False, "error": {"code": e.code, "message": str(e)}}
        except Exception as e:  # a driver bug must not kill the session
            return {"id": rid, "ok": False,
                    "error": {"code": "internal_error", "message": f"{type(e).__name__}: {e}"}}

    def serve(self, stdin: TextIO, stdout: TextIO, idle_timeout: float | None = None) -> int:
        for line in _lines(stdin, idle_timeout):
            if not line.strip():
                continue
            response = self.handle_line(line)
            try:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()
            except (BrokenPipeError, OSError):
                return 0
            if not self.running:
                break
        return 0


def _lines(stdin: TextIO, idle_timeout: float | None) -> Iterator[str]:
    """Request lines; with ``idle_timeout > 0`` on a real fd, stop after that many idle seconds.

    Reads the raw fd so ``select`` never misses a request already sitting in Python's buffer.
    """
    try:
        fd = stdin.fileno() if idle_timeout and idle_timeout > 0 else None
    except (AttributeError, OSError, ValueError):  # StringIO in tests
        fd = None
    if fd is None:
        yield from stdin
        return
    if os.name == "nt":
        yield from _lines_windows(fd, idle_timeout)
        return
    buf = b""
    while True:
        while b"\n" not in buf:
            if not select.select([fd], [], [], idle_timeout)[0]:
                return  # idle: exit so the session holds no memory until the next call
            chunk = os.read(fd, 65536)
            if not chunk:
                if buf:
                    yield buf.decode("utf-8", errors="replace")
                return
            buf += chunk
        line, buf = buf.split(b"\n", 1)
        yield line.decode("utf-8", errors="replace") + "\n"


def _lines_windows(fd: int, idle_timeout: float) -> Iterator[str]:
    """Windows pipes cannot be polled with select(); read them on a daemon thread and time out on the queue."""
    chunks: "queue.Queue[bytes]" = queue.Queue()

    def reader() -> None:
        try:
            while True:
                chunk = os.read(fd, 65536)
                chunks.put(chunk)
                if not chunk:
                    return
        except OSError:
            chunks.put(b"")

    threading.Thread(target=reader, daemon=True).start()
    buf = b""
    eof = False
    while True:
        while b"\n" not in buf:
            if eof:
                if buf:
                    yield buf.decode("utf-8", errors="replace")
                return
            try:
                chunk = chunks.get(timeout=idle_timeout)
            except queue.Empty:
                return  # idle: exit so the session holds no memory until the next call
            if not chunk:
                eof = True
            else:
                buf += chunk
        line, buf = buf.split(b"\n", 1)
        yield line.decode("utf-8", errors="replace") + "\n"


def load_driver(spec: str | None):
    """Autodetected driver (empty), a driver name/alias (``x11``) or ``MODULE:FACTORY`` (tests, plugins)."""
    from kessel.drivers import make_driver, resolve_driver_name

    if not spec:
        return make_driver()
    if ":" not in spec and resolve_driver_name(spec) is not None:
        return make_driver(spec)
    module, _, attr = spec.partition(":")
    return getattr(importlib.import_module(module), attr or "make_driver")()


def serve(
    *, engine: KesselEngine | None = None, risk_mode: str = "enforce", driver_spec: str | None = None,
    stdin: TextIO | None = None, stdout: TextIO | None = None, idle_timeout: float | None = None,
) -> int:
    configure_utf8_stdio(stdin if stdin is not None else sys.stdin,
                         stdout if stdout is not None else sys.stdout)
    if stdout is None:
        configure_utf8_stdio(sys.stderr)
    engine = engine or KesselEngine(load_driver(driver_spec))
    engine.risk_guard = RiskGuard(risk_mode)
    out = stdout if stdout is not None else sys.stdout
    if stdout is None:
        sys.stdout = sys.stderr  # stray prints from drivers must never corrupt the protocol
    try:
        return StdioServer(engine).serve(stdin if stdin is not None else sys.stdin, out, idle_timeout)
    except KeyboardInterrupt:
        return 0
    finally:
        if stdout is None:
            sys.stdout = out
