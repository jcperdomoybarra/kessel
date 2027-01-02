"""Kessel computer-use provider for Hermes (``computer_use.backend: kessel``).

A thin translator: stdlib + Hermes types only (no ``gi`` in Hermes' venv). Every AT-SPI2/Hyprland
call runs in a per-session ``kessel serve-stdio`` child spoken to over NDJSON; the child keeps the
snapshot tokens warm, exits as soon as its stdin closes or after $KESSEL_IDLE_TIMEOUT idle seconds,
and is respawned transparently by the next call, so nothing runs between calls or sessions.
While this profile's Hermes Bot Screen runs, the child is pointed at it (``desktop_env``), else at the host;
with ``KESSEL_DISPLAY_TARGET: bot`` (environment or ``mcp_servers.kessel.env``) never at the host.
Install by symlinking this directory to ``~/.hermes/plugins/kessel``.
"""

from __future__ import annotations

import atexit, collections, contextlib, hashlib, importlib, json, os, queue, re, shutil, subprocess, sys, threading, time, weakref
from pathlib import Path
from typing import Any, Optional

from tools.computer_use.backend import ActionResult, CaptureResult, ComputerUseBackend, ComputerUseProvider, UIElement

from . import screen

REPO_ROOT = Path(__file__).resolve().parents[3]  # resolve(): works through a ~/.hermes/plugins symlink
SYSTEM_PYTHON = "/usr/bin/python3"
RISK_MODES = ("enforce", "delegated", "off")
MAX_ELEMENTS = 200
START_TIMEOUT, CALL_TIMEOUT, STOP_GRACE = 10.0, 30.0, 1.5
DEFAULT_IDLE_TIMEOUT = 60.0  # an idle serve-stdio exits (0 MB); the next call respawns it
HYBRID_NOTE = "hybrid_ui: most AT-SPI controls lack labels; visual screenshot attached"
EDITABLE_ROLES = ("entry", "text", "password text")  # not combo box: typing there should stay keystrokes


def kessel_command() -> Optional[list[str]]:
    """``serve-stdio`` argv: $KESSEL_PYTHON, $KESSEL_BIN, system python on this repo, then ``kessel`` on PATH."""
    if py := os.environ.get("KESSEL_PYTHON"):
        return [py, "-m", "kessel.cli.main", "serve-stdio"]
    if exe := os.environ.get("KESSEL_BIN"):
        return [exe, "serve-stdio"]
    if (REPO_ROOT / "kessel" / "cli" / "main.py").is_file() and os.access(SYSTEM_PYTHON, os.X_OK):
        return [SYSTEM_PYTHON, "-m", "kessel.cli.main", "serve-stdio"]
    if exe := shutil.which("kessel"):
        return [exe, "serve-stdio"]
    return None


def _bot_desktop() -> Any:
    """Hermes' ``bots.desktop.runtime`` (the per-profile Bot Screen), or None outside hermes-agent."""
    try:
        return importlib.import_module("bots.desktop.runtime")
    except Exception:  # ImportError, or a Hermes without its config/agent packages
        return None


def _apply_bot_desktop_env(env: dict[str, str]) -> dict[str, str]:
    """Retarget ``env`` at the Bot Screen while it runs (Hermes' own ``desktop_env``); unchanged otherwise.
    Once retargeted the child must never reach Hyprland: it would drive the human's seat, not ``:20``."""
    if (runtime := _bot_desktop()) is None:
        return env
    try:
        new = dict(runtime.desktop_env(env))
    except Exception:
        return env
    x11_only = (new.get("XDG_SESSION_TYPE") or "").lower() == "x11" and not new.get("WAYLAND_DISPLAY")
    if x11_only or new.get("DISPLAY") != env.get("DISPLAY"):
        new.pop("HYPRLAND_INSTANCE_SIGNATURE", None)
    return new


def _bot_desktop_available() -> bool:
    """The Bot Screen is up or could be started (its binaries are installed). File reads only, never spawns."""
    if (runtime := _bot_desktop()) is None:
        return False
    try:
        return bool(runtime.is_running()) or not runtime.missing_binaries()
    except Exception:
        return False


def _child_env(base_env: Optional[dict[str, str]] = None) -> dict[str, str]:
    env = screen.target(dict(os.environ if base_env is None else base_env), _apply_bot_desktop_env)
    env.pop("PYTHONHOME", None)  # Hermes' interpreter settings must not leak into system python
    if (REPO_ROOT / "kessel" / "__init__.py").is_file():
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(REPO_ROOT), env.get("PYTHONPATH"))))
    return env


def risk_mode_for(permission_mode: str) -> str:
    """$KESSEL_RISK_MODE wins; an approval bypass (``unrestricted``) delegates risk to Hermes; else enforce."""
    if (env := os.environ.get("KESSEL_RISK_MODE", "").strip().lower()) in RISK_MODES:
        return env
    return "delegated" if permission_mode == "unrestricted" else "enforce"


class KesselError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _pump(stream, sink) -> None:
    with contextlib.suppress(OSError, ValueError):
        for line in stream:
            sink(line)
    sink(None)


def _center(bounds: tuple[int, int, int, int]) -> Optional[tuple[float, float]]:
    x, y, w, h = bounds
    return None if not (w or h) else (x + w / 2, y + h / 2)


def idle_timeout() -> float:
    """$KESSEL_IDLE_TIMEOUT seconds (default 60; ``0`` keeps serve-stdio alive for the whole session)."""
    try:
        return max(0.0, float(os.environ.get("KESSEL_IDLE_TIMEOUT", "").strip() or DEFAULT_IDLE_TIMEOUT))
    except ValueError:
        return DEFAULT_IDLE_TIMEOUT


def resolve_point_coords(x: float, y: float, origin: Optional[tuple[float, float]],
                         size: Optional[tuple[int, int]] = None) -> tuple[float, float]:
    """Capture pixel (0..w, 0..h) -> global: always origin + pixel, no guessing; kept as is with no capture."""
    return (x, y) if origin is None else (origin[0] + x, origin[1] + y)


def needs_visual_supplement(elements: list[dict], width: int = 0, height: int = 0) -> bool:
    """Hybrid apps: <25 % of the AT-SPI controls labeled (OrcaSlicer), or a big window exposing a
    handful of controls (PrusaSlicer: its 3D canvas and icons are invisible to AT-SPI).
    Menu-bar headers do not count: they say nothing about the window below them."""
    elements = [e for e in elements if e.get("role") not in ("menu", "label")]
    if not elements:
        return True
    labeled = sum(1 for e in elements if (e.get("label") or "").strip())
    return labeled / len(elements) < 0.25 or (len(elements) <= 8 and width * height >= 400_000)


def _snap_size(snap: dict[str, Any]) -> tuple[int, int]:
    rect = (snap.get("window") or {}).get("rect") or {}
    return int(snap.get("width") or rect.get("w") or 0), int(snap.get("height") or rect.get("h") or 0)


_ORIGIN_RE = re.compile(r"\s*\borigin=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)\b")


def _capture_origin(snap: dict[str, Any]) -> Optional[tuple[float, float]]:
    if m := _ORIGIN_RE.search(snap.get("note") or ""):
        return float(m.group(1)), float(m.group(2))
    g = (((snap.get("window") or {}).get("rect") or {}).get("global_rect")) or None
    return (float(g[0]), float(g[1])) if g else None


def _sanitize_note(note: str) -> str:
    parts = [_ORIGIN_RE.sub("", s).strip() for s in (note or "").split(";")]
    return "; ".join(s for s in parts if s and not s.lower().startswith("global = origin"))


def _oob_error(x: float, y: float, size: Optional[tuple[int, int]]) -> Optional[str]:
    if not size or size[0] <= 0 or size[1] <= 0 or (0 <= x <= size[0] and 0 <= y <= size[1]):
        return None
    return (f"Coordinates ({x:g}, {y:g}) are outside the captured image (0..{size[0]}, 0..{size[1]}). "
            f"Pass image-relative pixels (0..{size[0]}, 0..{size[1]}); Kessel adds the window offset automatically.")


_LIVE: "weakref.WeakSet[KesselBackend]" = weakref.WeakSet()


@atexit.register
def _stop_all() -> None:
    for backend in list(_LIVE):
        with contextlib.suppress(Exception):
            backend.stop()


class KesselBackend(ComputerUseBackend):
    def __init__(self, *, permission_mode: str = "standard", command: Optional[list[str]] = None) -> None:
        self.permission_mode = permission_mode
        self.risk_mode = risk_mode_for(permission_mode)
        self._command = command
        self.proc: Optional[subprocess.Popen] = None
        self.server_info: dict[str, Any] = {}
        self._lock = threading.RLock()
        self._lines: queue.Queue = queue.Queue()
        self._stderr: collections.deque = collections.deque(maxlen=20)
        self._readers: list[threading.Thread] = []
        self._next_id = 0
        self._wid_to_str: dict[int, str] = {}
        self._last_target: Optional[dict[str, Any]] = None
        self._last_app: Optional[str] = None
        self._last_capture_origin: Optional[tuple[float, float]] = None
        self._last_capture_size: Optional[tuple[int, int]] = None
        self._forget_snapshot()

    @property
    def driver(self) -> Optional[str]:
        """The kessel driver ``ping`` reported at start() (e.g. ``x11_atspi`` on the Bot Screen)."""
        return self.server_info.get("driver")

    # -- lifecycle --------------------------------------------------------

    def is_available(self) -> bool:
        return sys.platform == "linux" and (self._command or kessel_command()) is not None

    def start(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        cmd = self._command or kessel_command()
        if cmd is None:
            raise RuntimeError("kessel not found: set KESSEL_PYTHON or KESSEL_BIN, or put `kessel` on PATH.")
        self.proc = proc = subprocess.Popen(
            [*cmd, "--risk-mode", self.risk_mode, "--idle-timeout", f"{idle_timeout():g}"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1, env=_child_env(),
            start_new_session=True,  # Ctrl-C in Hermes must not kill the session's server
        )
        self._lines, self._stderr = queue.Queue(), collections.deque(maxlen=20)
        self._readers = [threading.Thread(target=_pump, args=(proc.stdout, self._lines.put), daemon=True),
                         threading.Thread(target=_pump, args=(proc.stderr, self._stderr.append), daemon=True)]
        for t in self._readers:
            t.start()
        _LIVE.add(self)
        try:
            self.server_info = self._call("ping", _timeout=START_TIMEOUT)
        except KesselError as e:
            self.stop()
            raise RuntimeError(f"kessel serve-stdio did not start: {e}{self._stderr_tail()}") from e

    def stop(self) -> None:
        """shutdown + close stdin, wait briefly, then terminate/kill: never leaves an orphan."""
        proc, self.proc = self.proc, None
        _LIVE.discard(self)
        if proc is None:
            return
        with contextlib.suppress(OSError, ValueError):
            if proc.poll() is None:
                proc.stdin.write(json.dumps({"id": 0, "method": "shutdown"}) + "\n")
                proc.stdin.flush()
        with contextlib.suppress(OSError, ValueError):
            proc.stdin.close()
        try:
            proc.wait(timeout=STOP_GRACE)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for t in self._readers:
            t.join(timeout=1.0)
        for stream in (proc.stdout, proc.stderr):
            with contextlib.suppress(OSError, ValueError):
                stream.close()

    def _stderr_tail(self) -> str:
        tail = "".join(line for line in self._stderr if line).strip()
        return f" (stderr: {tail[-500:]})" if tail else ""

    def _call(self, method: str, _timeout: float = CALL_TIMEOUT, **params: Any) -> Any:
        with self._lock:
            if self.proc is not None and self.proc.poll() is not None:  # idle timeout: respawn, 0 MB meanwhile
                self.stop()
                self._forget_snapshot()  # the new child has no tokens: old indices -> stale_element
                try:
                    self.start()
                except RuntimeError as e:
                    raise KesselError("backend_unavailable", str(e)) from e
            proc = self.proc
            if proc is None or proc.poll() is not None:
                raise KesselError("backend_unavailable", "kessel serve-stdio is not running.")
            self._next_id += 1
            rid = self._next_id
            try:
                proc.stdin.write(json.dumps({"id": rid, "method": method, "params": params}) + "\n")
                proc.stdin.flush()
            except (OSError, ValueError) as e:
                self.stop()
                raise KesselError("transport_outcome_unknown", f"kessel pipe broke: {e}") from e
            deadline = time.monotonic() + _timeout
            while True:
                try:
                    line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
                except queue.Empty:
                    self.stop()  # a late reply would desync the pipe: restart on next start()
                    raise KesselError("timeout_outcome_unknown", f"kessel {method} timed out after {_timeout}s.")
                if line is None:
                    self.stop()
                    raise KesselError("transport_outcome_unknown",
                                      f"kessel serve-stdio exited during {method}.{self._stderr_tail()}")
                with contextlib.suppress(json.JSONDecodeError):
                    if (msg := json.loads(line)).get("id") == rid:
                        break
        if msg.get("ok"):
            return msg.get("result")
        err = msg.get("error") or {}
        raise KesselError(err.get("code") or "error", err.get("message") or "")

    # -- translation ------------------------------------------------------

    def _wid_int(self, wid: str) -> int:
        """Hyprland ``"0x55a3..."`` -> int (deterministic); any other id gets a stable hash."""
        try:
            n = int(wid, 16) if wid.lower().startswith("0x") else int(wid)
        except ValueError:
            n = int(hashlib.sha256(wid.encode()).hexdigest()[:12], 16)
        self._wid_to_str[n] = wid
        return n

    def _wid_str(self, n: int) -> str:
        return self._wid_to_str.get(int(n)) or hex(int(n))

    def _forget_snapshot(self) -> None:
        self._snapshot_id: Optional[str] = None
        self._snapshot_window = 0
        self._elements: dict[int, UIElement] = {}
        self._last_editable: set[int] = set()
        self._pending_fill: Optional[tuple[int, Optional[str]]] = None  # (index, token) type_text writes into

    def _result(self, action: str, d: dict[str, Any], mode: str) -> ActionResult:
        code, escalation = d.get("code"), None
        if code == "foreground_required":
            code = "background_unavailable"
            escalation = {"recommended": "foreground", "reason": d.get("message") or "needs foreground delivery"}
        meta = {k: d[k] for k in ("readback", "data") if d.get(k)}
        return ActionResult(ok=bool(d.get("ok")), action=action, message=d.get("message") or "", meta=meta,
                            verified=d.get("verified"), effect=d.get("effect"), escalation=escalation,
                            path=d.get("path"), delivery_mode=mode, code=code)

    def _act(self, action: str, method: str, mode: str, **params: Any) -> ActionResult:
        try:
            return self._result(action, self._call(method, delivery_mode=mode, **params), mode)
        except KesselError as e:
            return ActionResult(ok=False, action=action, code=e.code, message=str(e), delivery_mode=mode)

    def _refuse(self, action: str, code: str, message: str, mode: str = "background") -> ActionResult:
        return ActionResult(ok=False, action=action, code=code, message=message, delivery_mode=mode)

    def _element(self, action: str, index: int, mode: str) -> tuple[Optional[UIElement], Optional[ActionResult]]:
        if (el := self._elements.get(index)) is None:
            return None, self._refuse(action, "stale_element",
                                      f"Element {index} is not in the latest capture; capture again.", mode)
        return el, None

    def _fence(self) -> None:
        """The screen-lease fence. It raises on purpose: tool.py turns that into human_has_control."""
        if self.input_fence:
            self.input_fence()

    def _begin(self, *, keep_fill: bool = False) -> None:
        """Before any input; any input but type_text ends the click/set_value -> field hand-off."""
        self._fence()
        if not keep_fill:
            self._pending_fill = None

    def _raise_target(self, action: str, mode: str) -> Optional[ActionResult]:
        """Focus the captured window before foreground input so keystrokes never land elsewhere."""
        if not (self._last_target or {}).get("window_id"):
            return self._refuse(action, "no_target", "No captured window; capture or focus_app first.", mode)
        res = self._act(action, "focus_window", mode, window=self._wid_str(self._last_target["window_id"]))
        if not res.ok:
            return res
        self._fence()  # focus changed: re-check before the input itself
        return None

    # -- discovery ----------------------------------------------------------

    def list_windows(self) -> list[dict[str, Any]]:
        rows = sorted(self._call("list_windows"), key=lambda w: not w.get("focused"))
        return [{"app_name": w.get("app") or "", "pid": int(w.get("pid") or 0),
                 "window_id": self._wid_int(w["id"]), "title": w.get("title") or "",
                 "off_screen": not w.get("on_screen", True), "z_index": 1 if w.get("focused") else 0,
                 "workspace": str(w.get("workspace") or ""), "focused": bool(w.get("focused"))}
                for w in rows]

    def list_apps(self) -> list[dict[str, Any]]:
        apps: dict[tuple[str, int], dict[str, Any]] = {}
        for w in self.list_windows():
            if w["app_name"]:
                key = (w["app_name"], w["pid"])
                apps.setdefault(key, {"name": w["app_name"], "pid": w["pid"], "window_count": 0})
                apps[key]["window_count"] += 1
        return list(apps.values())

    def capture(self, mode: str = "som", app: Optional[str] = None, pid: Optional[int] = None,
                window_id: Optional[int] = None) -> CaptureResult:
        if mode not in ("som", "vision", "ax"):
            raise ValueError(f"bad capture mode {mode!r}")
        query = self._wid_str(window_id) if window_id else str(pid) if pid else app or None
        self._forget_snapshot()
        self._last_target = self._last_app = self._last_capture_origin = self._last_capture_size = None
        try:
            if mode == "vision":
                snap = self._call("capture_visual", window=query, annotate_som=False)
            else:  # som: structured controls when exposed, the PNG only as visual fallback
                snap = self._call("inspect", window=query, max_elements=MAX_ELEMENTS,
                                  fallback_visual=mode == "som")
                if mode == "som" and snap.get("elements") and needs_visual_supplement(snap["elements"], *_snap_size(snap)):
                    shot = self._call("capture_visual", window=(snap.get("window") or {}).get("id") or query,
                                      annotate_som=False)  # plain PNG: SoM pills would renumber the elements
                    png = {k: shot.get(k) for k in ("image_b64", "image_mime", "width", "height")}
                    notes = (HYBRID_NOTE, shot.get("note"), snap.get("note")) if png["image_b64"] else \
                        (snap.get("note"), shot.get("note"))  # e.g. window_occluded: elements only
                    snap = {**snap, **(png if png["image_b64"] else {}), "note": "; ".join(filter(None, notes))}
        except KesselError as e:
            if e.code != "window_not_found":
                raise
            return CaptureResult(mode=mode, width=0, height=0, note=str(e))
        win = snap.get("window") or {}
        wid = self._wid_int(win["id"]) if win.get("id") else 0
        if wid:
            self._last_target, self._last_app = {"pid": win.get("pid"), "window_id": wid}, win.get("app")
        self._snapshot_id, self._snapshot_window = snap.get("snapshot_id"), wid
        width, height = _snap_size(snap)
        # One space for the model: element bounds, PNG pixels and click/scroll x,y are all capture-relative
        origin = _capture_origin(snap) if width and height else None
        ox, oy = origin or (0.0, 0.0)
        for e in snap.get("elements") or []:
            g = (e.get("rect") or {}).get("global_rect")  # global logical px
            attrs = {k: v for k, v in (e.get("attributes") or {}).items() if k != "window_id"}
            if e.get("value"):
                attrs["value"] = e["value"]
            if attrs.get("editable") is True or e.get("role") in EDITABLE_ROLES:
                self._last_editable.add(e["index"])
            self._elements[e["index"]] = UIElement(
                index=e["index"], role=e.get("role") or "", label=e.get("label") or "",
                bounds=tuple(int(round(v)) for v in (g[0] - ox, g[1] - oy, g[2], g[3])) if g else (0, 0, 0, 0),
                app=win.get("app") or "", pid=int(win.get("pid") or 0), window_id=wid, attributes=attrs,
                element_token=e.get("token") or None)
        png = snap.get("image_b64") if mode != "ax" else None
        note = _sanitize_note(snap.get("note") or "")
        if mode == "ax" and not self._elements:
            note = (note + " No accessible controls: use mode='vision' or 'som'.").strip()
        if origin and (self._elements or png):  # nothing seen (failed grab): no phantom origin to click against
            self._last_capture_origin, self._last_capture_size = origin, (width, height)
            note = f"{note}. Coordinates are image/window-relative logical pixels (0..{width}, 0..{height}).".lstrip(". ")
            if png and not self._elements and mode != "vision":  # a vision capture never reads them
                note += " No accessible controls: coordinate click/type/keys/scroll require delivery_mode='foreground'."
        return CaptureResult(
            mode=mode, width=width, height=height, png_b64=png,
            elements=list(self._elements.values()), app=win.get("app") or "", window_title=win.get("title") or "",
            png_bytes_len=len(png) * 3 // 4 if png else 0,
            image_mime_type=(snap.get("image_mime") or "image/png") if png else None,
            note=note, ax_max_elements=MAX_ELEMENTS if mode != "vision" else 0)

    # -- input --------------------------------------------------------------

    def click(self, *, element: Optional[int] = None, x: Optional[int] = None, y: Optional[int] = None,
              button: str = "left", click_count: int = 1, modifiers: Optional[list[str]] = None,
              delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        mode = delivery_mode or "background"
        self._begin()
        if modifiers:
            return self._refuse("click", "unsupported_action", "Modifier clicks are not supported.", mode)
        if element is not None:
            el, err = self._element("click", element, mode)
            if err:
                return err
            if button == "left" and click_count == 1:  # AT-SPI action: no geometry needed
                res = self._act("click", "press", mode, index=element, token=el.element_token,
                                snapshot_id=self._snapshot_id)
                if element in self._last_editable and res.code != "stale_element":
                    self._pending_fill = (element, el.element_token)  # the next type_text fills this field
                return res
            if (center := _center(el.bounds)) is None:
                return self._refuse("click", "unsupported_action",
                                    f"{button} x{click_count} click needs geometry; element {element} has none.", mode)
            x, y = center
        if x is None or y is None:
            return self._refuse("click", "invalid_arguments", "click needs element= or both x and y.", mode)
        if element is None and self._last_capture_origin is not None and (oob := _oob_error(x, y, self._last_capture_size)):
            return self._refuse("click", "out_of_bounds", oob, mode)
        x, y = resolve_point_coords(x, y, self._last_capture_origin)
        if bring_to_front and (err := self._raise_target("click", mode)):
            return err
        return self._act("click", "click_xy", mode, x=x, y=y, button=button, click_count=click_count)

    def drag(self, *, from_element=None, to_element=None, from_xy=None, to_xy=None, button="left",
             modifiers=None, delivery_mode=None, bring_to_front=False) -> ActionResult:
        self._begin()
        return self._refuse("drag", "unsupported_action", "drag is not supported by kessel v1.",
                            delivery_mode or "background")

    def scroll(self, *, direction: str, amount: int = 3, element: Optional[int] = None, x: Optional[int] = None,
               y: Optional[int] = None, modifiers: Optional[list[str]] = None, delivery_mode: Optional[str] = None,
               bring_to_front: bool = False) -> ActionResult:
        mode = delivery_mode or "background"
        self._begin()
        if modifiers:
            return self._refuse("scroll", "unsupported_action", "Modifier scrolls are not supported.", mode)
        if element is not None:
            el, err = self._element("scroll", element, mode)
            if err:
                return err
            if (center := _center(el.bounds)) is None:
                return self._refuse("scroll", "unsupported_action", f"Element {element} has no geometry.", mode)
            x, y = center
        if (x is None) != (y is None):
            return self._refuse("scroll", "invalid_arguments", "scroll needs both x and y, or neither.", mode)
        if x is not None:
            if element is None and self._last_capture_origin is not None and (oob := _oob_error(x, y, self._last_capture_size)):
                return self._refuse("scroll", "out_of_bounds", oob, mode)
            x, y = resolve_point_coords(x, y, self._last_capture_origin)
        if bring_to_front and (err := self._raise_target("scroll", mode)):
            return err
        return self._act("scroll", "scroll", mode, direction=direction, amount=amount, x=x, y=y)

    def type_text(self, text: str, *, delivery_mode: Optional[str] = None,
                  bring_to_front: bool = False) -> ActionResult:
        mode = delivery_mode or "background"
        self._begin(keep_fill=True)
        if self._pending_fill:  # after click/set_value on a field: write there with verified focus + read-back,
            index, token = self._pending_fill  # never blind keystrokes (focus_failed rather than a 1-key shortcut)
            res = self._act("type_text", "fill", mode, index=index, text=text, token=token,
                            snapshot_id=self._snapshot_id)
            if res.ok or res.code == "stale_element":
                self._pending_fill = None
            return res
        if mode == "foreground" and (err := self._raise_target("type_text", mode)):
            return err
        return self._act("type_text", "type_text", mode, text=text)

    def key(self, keys: str, *, delivery_mode: Optional[str] = None, bring_to_front: bool = False) -> ActionResult:
        mode = delivery_mode or "background"
        self._begin()
        if mode == "foreground" and (err := self._raise_target("key", mode)):
            return err
        return self._act("key", "keys", mode, combo=keys)

    def set_value(self, value: str, element: Optional[int] = None) -> ActionResult:
        self._begin()
        if element is None:
            return self._refuse("set_value", "invalid_arguments", "set_value needs element= from a capture.")
        el, err = self._element("set_value", element, "background")
        if err:
            return err
        res = self._act("set_value", "fill", "background", index=element, text=value,
                        token=el.element_token, snapshot_id=self._snapshot_id)
        if res.code == "background_unavailable":
            self._pending_fill = (element, el.element_token)
            res.escalation = {"recommended": "foreground", "reason": (
                f"{res.message} Re-issue as type(text=<value>, delivery_mode='foreground'): kessel focuses "
                f"element #{element} and writes the value with read-back.")}
        return res

    def focus_app(self, app: str, raise_window: bool = False) -> ActionResult:
        self._begin()
        wanted, windows = app.strip().casefold(), self.list_windows()
        match = (next((w for w in windows if w["app_name"].casefold() == wanted), None)
                 or next((w for w in windows if wanted and wanted in w["app_name"].casefold()), None)
                 or next((w for w in windows if wanted and wanted in w["title"].casefold()), None))
        if match is None:
            self._last_target = self._last_app = None
            return self._refuse("focus_app", "window_not_found", f"No window found for app '{app}'.")
        if match["window_id"] != self._snapshot_window:
            self._forget_snapshot()  # indices from another window must never hit this one
        self._last_target = {"pid": match["pid"], "window_id": match["window_id"]}
        self._last_app = match["app_name"]
        if not raise_window:
            return ActionResult(ok=True, action="focus_app", message=(
                f"Targeted {match['app_name']} (pid {match['pid']}, window {match['window_id']}) without raising."))
        self._fence()  # after the window read, right before the focus change
        return self._act("focus_app", "focus_window", "foreground", window=self._wid_str(match["window_id"]))


class KesselProvider(ComputerUseProvider):
    name = "kessel"
    display_name = "Kessel (structured Linux: Wayland/X11 + AT-SPI2)"

    def create_backend(self, *, permission_mode: str) -> ComputerUseBackend:
        return KesselBackend(permission_mode=permission_mode)

    def is_available(self) -> bool:
        """Cheap: Linux + a kessel executable + a graphical session (Hyprland, Wayland, X11) or Hermes'
        Bot Screen (running or installed). Never spawns."""
        if sys.platform != "linux" or kessel_command() is None:
            return False
        if not screen.bot_only() and any(
                os.environ.get(k) for k in ("HYPRLAND_INSTANCE_SIGNATURE", "WAYLAND_DISPLAY", "DISPLAY")):
            return True
        return _bot_desktop_available()

    def doctor(self) -> Optional[int]:
        """``kessel doctor`` in the child env: the Bot Screen while it is up, else the host desktop."""
        cmd = kessel_command()
        if cmd is None:
            print("kessel: executable not found (set KESSEL_PYTHON or KESSEL_BIN).")
            return 1
        try:
            r = subprocess.run([*cmd[:-1], "doctor"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=30, env=_child_env())
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            print(f"kessel doctor failed: {e}")
            return 1
        print(r.stdout, end="")
        if r.stderr:
            print(r.stderr, end="", file=sys.stderr)
        return r.returncode


def register(ctx) -> None:
    ctx.register_computer_use_provider(KesselProvider())
