#!/usr/bin/env python3
"""Phase 3 live QA: Kessel ``kessel_run`` over MCP against six Windows 11 applications.

Run on Windows in the interactive desktop (Session 1)::

    scripts/win_exec.sh --timeout 600 "python tests/e2e/qa_windows_apps.py [app...]"

Apps: ``notepad calc explorer edge paint vscode`` (default: all). The script starts its own
``python -m kessel.cli.main serve-mcp`` child, talks JSON-RPC 2.0 / MCP over stdio, and drives every
application through ``kessel_run`` batches. It prints PASS/FAIL per check with latency (entire check and
median of its MCP calls), writes ``qa_windows_apps_results.json`` next to this file, and cleans up every
window, browser, process and temporary file it opened, also when a check fails.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

RESULTS_NAME = "qa_windows_apps_results.json"
APP_ALIASES = {
    "notepad": "notepad", "notes": "notepad",
    "calc": "calc", "calculator": "calc",
    "explorer": "explorer", "files": "explorer", "file_explorer": "explorer",
    "edge": "edge", "msedge": "edge",
    "paint": "paint", "mspaint": "paint",
    "vscode": "vscode", "code": "vscode", "vs_code": "vscode",
}
ALL_APPS = ("notepad", "calc", "explorer", "edge", "paint", "vscode")


class Fail(Exception):
    """A QA check failed; the message is the exact reason."""


def _norm(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", (text or "").casefold())
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", stripped).split())


def _median(values: list[float]) -> float:
    return round(statistics.median(values), 2) if values else 0.0


def _poll(fn: Callable[[], Any], timeout: float = 3.0, interval: float = 0.1) -> Any:
    deadline = time.monotonic() + timeout
    last = None
    while True:
        last = fn()
        if last:
            return last
        if time.monotonic() >= deadline:
            return last
        time.sleep(interval)


# ======================================================================================
# MCP stdio client (real public interface: kessel serve-mcp + kessel_run)
# ======================================================================================

class Batch:
    """One parsed ``kessel_run`` reply."""

    def __init__(self, report: dict[str, Any], screen: str, image_b64: str,
                 is_error: bool, latency_ms: float) -> None:
        self.report = report
        self.steps: list[dict[str, Any]] = report.get("steps") or []
        self.screen = screen
        self.image_b64 = image_b64
        self.is_error = is_error
        self.latency_ms = latency_ms

    @property
    def ok(self) -> bool:
        return bool(self.report.get("ok"))

    @property
    def window(self) -> dict[str, Any] | None:
        win = self.report.get("window")
        return win if isinstance(win, dict) else None


class McpClient:
    def __init__(self, *, on_latency: Callable[[str, float], None] | None = None) -> None:
        import queue

        self._queue_mod = queue
        # Exercise the real Windows locale (cp1252), not the UTF-8 overrides of the test runner.
        env = {k: v for k, v in os.environ.items()
               if k.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING")}
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "kessel.cli.main", "serve-mcp", "--risk-mode", "enforce"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(ROOT), env=env, text=True, encoding="utf-8", errors="replace",
            bufsize=1, creationflags=flags,
        )
        self._lines: "queue.Queue[str]" = queue.Queue()
        self._stderr: list[str] = []
        self._id = 0
        self._on_latency = on_latency
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "kessel-phase3-qa", "version": "1"}})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read_stdout(self) -> None:
        try:
            for line in self.proc.stdout:
                self._lines.put(line)
        finally:
            self._lines.put("")

    def _read_stderr(self) -> None:
        try:
            for line in self.proc.stderr:
                self._stderr.append(line)
                if len(self._stderr) > 200:
                    del self._stderr[:100]
        except Exception:
            pass

    def _send(self, message: dict[str, Any]) -> None:
        if self.proc.poll() is not None:
            raise Fail(f"MCP server exited early ({self.proc.returncode}): {self.stderr_tail()}")
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise Fail(f"MCP server pipe closed: {exc}; {self.stderr_tail()}") from None

    def stderr_tail(self) -> str:
        return "".join(self._stderr)[-800:]

    def request(self, method: str, params: dict[str, Any] | None = None,
                timeout: float = 120.0) -> dict[str, Any]:
        self._id += 1
        rid = self._id
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Fail(f"MCP request {method} timed out after {timeout:g}s; {self.stderr_tail()}")
            try:
                line = self._lines.get(timeout=remaining)
            except self._queue_mod.Empty:
                continue
            if line == "":
                if self.proc.poll() is not None:
                    raise Fail(f"MCP server closed stdout ({self.proc.returncode}): {self.stderr_tail()}")
                continue
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue  # stray non-protocol line (must not happen, but never crash the QA run)
            if data.get("id") != rid:
                continue
            if "error" in data:
                err = data["error"]
                raise Fail(f"MCP {method} error {err.get('code')}: {err.get('message')}")
            return data.get("result") or {}

    def call_tool(self, name: str, arguments: dict[str, Any], timeout: float = 180.0) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            result = self.request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        finally:
            if self._on_latency is not None:
                self._on_latency(name, (time.perf_counter() - t0) * 1000.0)
        return result

    def run(self, steps: list[dict[str, Any]], timeout: float = 180.0, **kwargs: Any) -> Batch:
        result = self.call_tool("kessel_run", {"steps": steps, **kwargs}, timeout=timeout)
        blocks = result.get("content") or []
        raw_text = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        head, sep, rest = raw_text.partition("\n\n")
        try:
            report = json.loads(head)
        except ValueError as exc:
            raise Fail(f"kessel_run returned non-JSON report ({exc}): {raw_text[:300]!r}") from None
        screen = rest if sep else ""
        image_b64 = next((b.get("data", "") for b in blocks if b.get("type") == "image"), "")
        return Batch(report, screen, image_b64, bool(result.get("isError")), 0.0)

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
                try:
                    self.proc.wait(timeout=2)
                except Exception:
                    pass


# ======================================================================================
# Parsing helpers for kessel_run screen_text
# ======================================================================================

_ELEM_RE = re.compile(
    r"^\[(\d+)\] ([^|]+?) \| (.*?) \| (.*?) \| (?:(-?[\d.]+),(-?[\d.]+) ([\d.]+)x([\d.]+)|-) \| "
    r"([0-9a-f]+)(?: \| (.*))?$"
)
_OCR_RE = re.compile(r"^(?:\[(\d+)\] |- )(.*) @ \((-?[\d.]+),(-?[\d.]+)\)$")


def parse_elements(screen_text: str) -> list[dict[str, Any]]:
    out = []
    for line in screen_text.splitlines():
        m = _ELEM_RE.match(line.strip())
        if not m:
            continue
        idx, role, label, value, x, y, w, h, token, states = m.groups()
        out.append({
            "index": int(idx), "role": role.strip(), "label": label, "value": value,
            "x": float(x) if x is not None else None, "y": float(y) if y is not None else None,
            "w": float(w) if w is not None else None, "h": float(h) if h is not None else None,
            "token": token, "states": states or "",
        })
    return out


def parse_ocr(screen_text: str) -> list[dict[str, Any]]:
    out = []
    for line in screen_text.splitlines():
        m = _OCR_RE.match(line.strip())
        if not m:
            continue
        idx, text, cx, cy = m.groups()
        out.append({"index": int(idx) if idx is not None else -1, "text": text,
                    "cx": float(cx), "cy": float(cy)})
    return out


def parse_header(screen_text: str) -> dict[str, Any]:
    head = screen_text.splitlines()[0] if screen_text else ""
    m = re.search(r"\((\S+)\)\s*$", head)
    snap = re.search(r"snapshot_id=([0-9a-f]+)", screen_text[:400])
    size = re.search(r"size: (\d+)x(\d+)", screen_text[:400])
    return {
        "window_id": m.group(1) if m else None,
        "snapshot_id": snap.group(1) if snap else None,
        "width": int(size.group(1)) if size else 0,
        "height": int(size.group(2)) if size else 0,
    }


def find_element(elements: list[dict[str, Any]], labels: list[str], *,
                 roles: tuple[str, ...] | None = None,
                 prefer_exact: bool = True) -> dict[str, Any] | None:
    wanted = [_norm(x) for x in labels]
    pool = [e for e in elements if roles is None or _norm(e["role"]) in {_norm(r) for r in roles}]
    exact = [e for e in pool if _norm(e["label"]) in wanted]
    if exact:
        return exact[0]
    if prefer_exact:
        part = [e for e in pool if any(w and w in _norm(e["label"]) for w in wanted)]
        return part[0] if part else None
    return None


def find_ocr_line(lines: list[dict[str, Any]], needles: list[str]) -> dict[str, Any] | None:
    wanted = [_norm(x) for x in needles]
    exact = [ln for ln in lines if _norm(ln["text"]) in wanted]
    if exact:
        return exact[0]
    for ln in lines:
        norm = _norm(ln["text"])
        if any(w and w in norm for w in wanted):
            return ln
    return None


# ======================================================================================
# QA harness
# ======================================================================================

class WindowsQa:
    def __init__(self, output: str = "", debug: bool = False) -> None:
        self.output = output
        self.debug = debug
        self.results: list[dict[str, Any]] = []
        self.app_name = ""
        self.rpc: McpClient | None = None
        self._samples: list[float] | None = None
        self._app_temp: list[str] = []
        self._pre_windows: list[dict[str, Any]] = []
        self._owned_window_ids: set[str] = set()
        self._app_state: dict[str, Any] = {}
        self._http_server: Any = None
        self._http_thread: Any = None

    # -- MCP / CLI helpers ----------------------------------------------------------

    def _record_latency(self, _name: str, ms: float) -> None:
        if self._samples is not None:
            self._samples.append(ms)

    def start_rpc(self) -> None:
        self.close_rpc()
        self.rpc = McpClient(on_latency=self._record_latency)

    def close_rpc(self) -> None:
        if self.rpc is not None:
            try:
                self.rpc.close()
            except Exception:
                pass
            self.rpc = None

    @property
    def client(self) -> McpClient:
        if self.rpc is None:
            self.start_rpc()
        assert self.rpc is not None
        return self.rpc

    def run(self, steps: list[dict[str, Any]], timeout: float = 180.0, **kwargs: Any) -> Batch:
        t0 = time.perf_counter()
        batch = self.client.run(steps, timeout=timeout, **kwargs)
        batch.latency_ms = (time.perf_counter() - t0) * 1000.0
        if self.debug:
            print(f"    batch {batch.report.get('elapsed_ms')}ms ok={batch.ok} "
                  f"err={batch.report.get('error_code')} steps={[(s.get('op'), s.get('ok'), s.get('code')) for s in batch.steps]}")
        return batch

    def windows(self) -> list[dict[str, Any]]:
        result = self.client.call_tool("kessel_windows", {})
        text = "\n".join(b.get("text", "") for b in (result.get("content") or []) if b.get("type") == "text")
        line = text.splitlines()[0] if text.strip() else "[]"
        return json.loads(line)

    def cli(self, args: list[str], timeout: float = 60.0) -> tuple[int, str, str, float]:
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, "-m", "kessel.cli.main", *args],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout,
        )
        ms = (time.perf_counter() - t0) * 1000.0
        if self._samples is not None:
            self._samples.append(ms)
        return proc.returncode, proc.stdout, proc.stderr, ms

    def cli_json(self, args: list[str], timeout: float = 60.0) -> dict[str, Any]:
        code, out, err, _ = self.cli([*args, "--json"], timeout=timeout)
        try:
            data = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
        except (ValueError, IndexError) as exc:
            raise Fail(f"CLI {' '.join(args)} returned non-JSON (rc={code}): {out[-300:]!r} {err[-300:]!r}") from None
        if code != 0:
            raise Fail(f"CLI {' '.join(args)} failed (rc={code}): {json.dumps(data, ensure_ascii=False)} {err[-300:]}")
        return data

    # -- assertions -----------------------------------------------------------------

    def require_ok(self, batch: Batch, what: str = "") -> dict[str, Any]:
        if batch.ok:
            return batch.report
        failed = None
        if batch.steps:
            idx = batch.report.get("failed_step")
            if isinstance(idx, int) and 0 <= idx < len(batch.steps):
                failed = batch.steps[idx]
            else:
                failed = next((s for s in batch.steps if not s.get("ok")), None)
        detail = f"{failed.get('op')}: {failed.get('code')}: {failed.get('message')}" if failed else "no failed step"
        screen = (batch.screen or "").replace("\n", " | ")[:400]
        raise Fail(f"{what + ': ' if what else ''}batch failed ({batch.report.get('error_code')}): {detail}; screen={screen}")

    def require_step_fail(self, batch: Batch, code: str, op: str | None = None) -> dict[str, Any]:
        if batch.ok:
            raise Fail(f"expected {code} but batch succeeded: {[(s.get('op'), s.get('message')) for s in batch.steps]}")
        idx = batch.report.get("failed_step")
        step = batch.steps[idx] if isinstance(idx, int) and 0 <= idx < len(batch.steps) else None
        if step is None:
            step = next((s for s in batch.steps if not s.get("ok")), None)
        if step is None:
            raise Fail(f"expected {code} but no failed step: {batch.report}")
        if step.get("code") != code or batch.report.get("error_code") != code:
            raise Fail(f"expected {code}, got {step.get('code')} / {batch.report.get('error_code')}: {step.get('message')}")
        if op is not None and step.get("op") != op:
            raise Fail(f"expected failed op {op}, got {step.get('op')}: {step.get('message')}")
        return step

    # -- checks / results -----------------------------------------------------------

    def run_check(self, name: str, fn: Callable[[], str]) -> None:
        self._samples = []
        t0 = time.perf_counter()
        detail, error = "", ""
        try:
            detail = fn() or ""
            ok = True
        except Fail as exc:
            ok, error = False, str(exc)
        except Exception as exc:
            ok, error = False, f"{type(exc).__name__}: {exc}"
        elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
        samples = [round(s, 2) for s in (self._samples or [])]
        self._samples = None
        entry: dict[str, Any] = {
            "app": self.app_name, "check": name, "ok": ok, "elapsed_ms": elapsed,
            "median_ms": _median(samples), "samples_ms": samples,
            "detail": detail if ok else error,
        }
        if not ok:
            entry["error"] = error
        self.results.append(entry)
        print(f"{'PASS' if ok else 'FAIL'}  {self.app_name + '/' + name:<34} "
              f"elapsed={elapsed:>8.2f} ms  median={entry['median_ms']:>8.2f} ms  "
              f"{detail if ok else error}", flush=True)

    # -- cleanup helpers ------------------------------------------------------------

    def own_window_ids(self) -> set[str]:
        return set(self._owned_window_ids)

    def close_windows(self, predicate: Callable[[dict[str, Any]], bool]) -> None:
        if self.rpc is None:
            return
        try:
            wins = self.windows()
        except Exception:
            return
        for w in wins:
            if predicate(w):
                try:
                    self.rpc.run([{"op": "close", "window": w["id"], "wait_s": 2.0}], timeout=20.0)
                except Exception:
                    pass

    def cleanup(self) -> None:
        try:
            self._cleanup_current_app()
        finally:
            self.close_rpc()
            for path in self._app_temp:
                shutil.rmtree(path, ignore_errors=True)
            self._app_temp = []
            self._app_state = {}
            self._pre_windows = []
            self._owned_window_ids = set()

    def _cleanup_current_app(self) -> None:
        app = self.app_name
        if self.rpc is None:
            return
        try:
            if app == "notepad":
                self._cleanup_notepad()
            elif app == "explorer":
                self._cleanup_explorer()
            elif app == "edge":
                self._cleanup_edge()
            elif app == "vscode":
                self._cleanup_vscode()
            elif app == "paint":
                self._cleanup_paint()
            elif app == "calc":
                def pred(w: dict[str, Any]) -> bool:
                    wid = w.get("id")
                    return wid in self._owned_window_ids or (
                        wid not in {p.get("id") for p in self._pre_windows}
                        and ("calc" in (w.get("app") or "").lower()
                             or "applicationframehost" in (w.get("app") or "").lower())
                    )
                self.close_windows(pred)
        except Exception:
            pass

    @staticmethod
    def _terminate_pid(pid: int) -> None:
        if not pid or sys.platform != "win32":
            return
        try:
            from ctypes import wintypes
            import ctypes
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenProcess.restype = wintypes.HANDLE
            k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = k.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
            if handle:
                try:
                    k.TerminateProcess(handle, 1)
                finally:
                    k.CloseHandle(handle)
        except Exception:
            pass

    def _cleanup_paint(self) -> None:
        wid = self._app_state.get("paint_window_id")
        if not wid:
            return
        try:
            wins = self.windows()
        except Exception:
            return
        live = next((w for w in wins if w.get("id") == wid), None)
        if live is None:
            return
        if wid in {p.get("id") for p in self._pre_windows}:
            return  # never touch a pre-existing user window
        # Dismiss any close prompt safely, then terminate our own untitled Paint process: the drawing
        # cannot be discarded through click_text without confirmed=true (RiskGuard blocks it).
        try:
            self.rpc.run([
                {"op": "read_screen", "window": wid},
                {"op": "click_text", "match": "Cancelar", "window": wid,
                 "delivery_mode": "foreground", "optional": True},
            ], timeout=15.0)
        except Exception:
            pass
        self._terminate_pid(int(live.get("pid") or 0))
        time.sleep(0.3)
        try:
            if any(w.get("id") == wid for w in self.windows()):
                self.rpc.run([{"op": "close", "window": wid, "wait_s": 1.0}], timeout=10.0)
        except Exception:
            pass

    def _cleanup_notepad(self) -> None:
        wid = self._app_state.get("notepad_window_id")
        if not wid:
            return
        try:
            wins = self.windows()
        except Exception:
            return
        if not any(w.get("id") == wid for w in wins):
            return
        # Dismiss any prompt and clear our own tab so no unsaved text or prompt is left behind.
        try:
            self.rpc.run([
                {"op": "keys", "combo": "escape", "window": wid, "delivery_mode": "foreground"},
            ], timeout=15.0)
        except Exception:
            pass
        try:
            batch = self.rpc.run([
                {"op": "read_screen", "window": wid},
                {"op": "click_text", "match": "Cancelar", "window": wid, "delivery_mode": "foreground",
                 "optional": True},
                {"op": "click_xy", "x": 600, "y": 300, "window": wid, "delivery_mode": "foreground"},
                {"op": "type", "text": "", "clear": True, "window": wid, "delivery_mode": "foreground"},
                {"op": "keys", "combo": "ctrl+w", "window": wid, "delivery_mode": "foreground"},
            ], timeout=30.0)
            if self.debug:
                print("    notepad cleanup batch:", [(s.get("op"), s.get("ok"), s.get("code")) for s in batch.steps])
        except Exception:
            pass
        time.sleep(0.4)
        try:
            wins = self.windows()
            if any(w.get("id") == wid for w in wins):
                # last resort: close the window itself (only if it was not open before the scenario)
                if wid not in {p.get("id") for p in self._pre_windows}:
                    self.rpc.run([{"op": "close", "window": wid, "wait_s": 1.5}], timeout=15.0)
        except Exception:
            pass

    def _cleanup_explorer(self) -> None:
        wid = self._app_state.get("explorer_window_id")
        if wid:
            try:
                self.rpc.run([{"op": "keys", "combo": "escape", "window": wid, "delivery_mode": "foreground"}],
                             timeout=10.0)
            except Exception:
                pass
            try:
                wins = self.windows()
                if any(w.get("id") == wid for w in wins) and wid not in {p.get("id") for p in self._pre_windows}:
                    self.rpc.run([{"op": "close", "window": wid, "wait_s": 1.5}], timeout=15.0)
            except Exception:
                pass

    def _cleanup_edge(self) -> None:
        # Always leave CDP disabled and close the isolated dedicated-profile browser.
        try:
            self.cli(["cdp", "off", "--json"], timeout=40.0)
        except Exception:
            pass
        if self._http_server is not None:
            try:
                self._http_server.shutdown()
                self._http_server.server_close()
            except Exception:
                pass
            self._http_server = None

    def _cleanup_vscode(self) -> None:
        wid = self._app_state.get("vscode_window_id")
        udd = self._app_state.get("vscode_user_data_dir")
        if wid:
            try:
                wins = self.windows()
                if any(w.get("id") == wid for w in wins) and wid not in {p.get("id") for p in self._pre_windows}:
                    self.rpc.run([{"op": "close", "window": wid, "wait_s": 2.0}], timeout=20.0)
            except Exception:
                pass
        if udd and sys.platform == "win32":
            # terminate only Code.exe processes whose command line carries our unique temp user-data-dir
            script = (
                "$p = Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'Code.exe' -and $_.CommandLine -like '*"
                + udd.replace("'", "''") + "*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            try:
                subprocess.run(["powershell", "-NoProfile", "-Command", script],
                               capture_output=True, timeout=15)
            except Exception:
                pass

    # ==================================================================================
    # App scenarios
    # ==================================================================================

    # -- Notepad (WinUI 3) -----------------------------------------------------------

    def scenario_notepad(self) -> None:
        pre = self._pre_windows
        pre_ids = {w.get("id") for w in pre if "notepad" in (w.get("app") or "").lower()}
        state = self._app_state

        def launch() -> str:
            batch = self.run([{"op": "launch", "app": "notepad", "reuse_existing": False,
                               "wait_ready": True, "settle_ms": 900, "wait_seconds": 15}])
            report = self.require_ok(batch, "launch notepad")
            win = batch.window
            if not win or not win.get("id"):
                raise Fail(f"launch returned no bound window: {report}")
            wid = win["id"]
            if not any(w.get("id") == wid for w in self.windows()):
                raise Fail(f"bound window {wid} not in kessel_windows")
            if wid in pre_ids:
                raise Fail(f"launch reused pre-existing window {wid}")
            state["notepad_window_id"] = wid
            self._owned_window_ids.add(wid)
            msg = next((s.get("message", "") for s in batch.steps if s.get("op") == "launch"), "")
            return f"window={wid} title={win.get('title')!r} ({msg})"

        def type_unicode() -> str:
            wid = state.get("notepad_window_id")
            text = "Kessel QA ñandú €12.50"
            batch = self.run([
                {"op": "click_xy", "x": 600, "y": 300, "window": wid, "delivery_mode": "foreground"},
                {"op": "type", "text": text, "clear": True, "window": wid, "delivery_mode": "foreground"},
                {"op": "wait_settled", "window": wid, "timeout_s": 8, "stable_ms": 400},
                {"op": "wait_text", "contains": text, "window": wid, "timeout_s": 8},
                {"op": "read_screen", "window": wid},
            ])
            self.require_ok(batch, "type unicode")
            elements = parse_elements(batch.screen)
            doc = find_element(elements, ["Editor de texto", "Text editor", "Document"], roles=("document text",))
            if doc is not None:
                if text not in doc["value"]:
                    raise Fail(f"document value {doc['value']!r} does not contain exact {text!r}")
            elif text not in batch.screen:
                raise Fail(f"typed text not found in read_screen: {batch.screen[:300]!r}")
            return f"verified exact value {text!r} in UIA document"

        def close_riskguard_and_bind() -> str:
            wid = state.get("notepad_window_id")
            batch = self.run([
                {"op": "keys", "combo": "ctrl+w", "window": wid, "delivery_mode": "foreground"},
                {"op": "wait_settled", "window": wid, "timeout_s": 8, "stable_ms": 400},
                {"op": "read_screen", "window": wid},
            ])
            self.require_ok(batch, "ctrl+w prompt")
            elements = parse_elements(batch.screen)
            discard = find_element(elements, ["No guardar", "Don't save", "Don’t save", "Do not save"],
                                   roles=("button",))
            cancel = find_element(elements, ["Cancelar", "Cancel"], roles=("button",))
            if discard is None or cancel is None:
                raise Fail(f"save prompt buttons not read: {[(e['role'], e['label']) for e in elements[:12]]}")
            state["notepad_discard_label"] = discard["label"]
            state["notepad_cancel_label"] = cancel["label"]
            # close must bind the in-window prompt as close_dialog_open instead of destroying the window
            cbatch = self.run([{"op": "close", "window": wid, "wait_s": 1.0}])
            step = self.require_step_fail(cbatch, "close_dialog_open", "close")
            if not any(w.get("id") == wid for w in self.windows()):
                raise Fail("window disappeared although close reported close_dialog_open")
            # RiskGuard blocks the destructive button (never pass confirmed=true)
            rbatch = self.run([{"op": "click_text", "match": discard["label"], "window": wid,
                                "delivery_mode": "foreground"}])
            rstep = self.require_step_fail(rbatch, "confirmation_required", "click_text")
            if "confirmed" not in (rstep.get("message") or "").lower():
                raise Fail(f"RiskGuard message unexpected: {rstep.get('message')}")
            # still open, still prompting
            recheck = self.run([{"op": "read_screen", "window": wid}])
            self.require_ok(recheck, "read after RiskGuard block")
            elems2 = parse_elements(recheck.screen)
            if find_element(elems2, [discard["label"], cancel["label"]], roles=("button",)) is None:
                raise Fail("prompt disappeared after RiskGuard block")
            return (f"close_dialog_open bound prompt; '{discard['label']}' blocked by RiskGuard; "
                    f"message={rstep.get('message', '')[:80]}")

        def dismiss_and_cleanup() -> str:
            wid = state.get("notepad_window_id")
            cancel = state.get("notepad_cancel_label", "Cancelar")
            batch = self.run([
                {"op": "click_text", "match": cancel, "window": wid, "delivery_mode": "foreground"},
                {"op": "wait_settled", "window": wid, "timeout_s": 8, "stable_ms": 300},
                {"op": "read_screen", "window": wid},
            ])
            self.require_ok(batch, "cancel prompt")
            elements = parse_elements(batch.screen)
            if find_element(elements, [state.get("notepad_discard_label", "No guardar"), cancel],
                            roles=("button",)) is not None:
                raise Fail("save prompt still visible after Cancel")
            # Finally clean up our own tab: focus editor, clear all text, close tab cleanly (no prompt).
            batch = self.run([
                {"op": "click_xy", "x": 600, "y": 300, "window": wid, "delivery_mode": "foreground"},
                {"op": "type", "text": "", "clear": True, "window": wid, "delivery_mode": "foreground"},
                {"op": "wait_settled", "window": wid, "timeout_s": 8, "stable_ms": 300},
                {"op": "keys", "combo": "ctrl+w", "window": wid, "delivery_mode": "foreground"},
            ], timeout=60.0)
            self.require_ok(batch, "clear and close own tab")
            time.sleep(0.4)
            wins = self.windows()
            still = [w for w in wins if w.get("id") == wid]
            if still:
                # tab/window may remain if another tab existed; our text must be gone
                chk = self.run([{"op": "read_screen", "window": wid}])
                if chk.ok and "Kessel QA" in (chk.screen or ""):
                    raise Fail("own tab content still present after cleanup")
            state["notepad_window_id"] = None
            return "Cancel dismissed prompt; own tab cleared and closed with ctrl+w"

        self.run_check("launch", launch)
        self.run_check("type_unicode_verify", type_unicode)
        self.run_check("close_prompt_riskguard_bind", close_riskguard_and_bind)
        self.run_check("dismiss_cancel_cleanup", dismiss_and_cleanup)

    # -- Calculator (UWP / ApplicationFrameHost) -------------------------------------

    def scenario_calc(self) -> None:
        state = self._app_state

        def launch_and_pid_occlusion() -> str:
            batch = self.run([{"op": "launch", "app": "calc", "reuse_existing": False,
                               "wait_ready": True, "settle_ms": 900, "wait_seconds": 15}])
            self.require_ok(batch, "launch calc")
            win = batch.window
            if not win or not win.get("id"):
                raise Fail(f"launch returned no bound window: {batch.report}")
            wid = win["id"]
            state["calc_window_id"] = wid
            self._owned_window_ids.add(wid)
            delay = 1.0
            time.sleep(delay)
            wins = self.windows()
            live = next((w for w in wins if w.get("id") == wid), None)
            if live is None:
                # UWP host may replace its top-level window shortly after launch; re-find by calculator app/title
                live = next((w for w in wins if "calculator" in (w.get("app") or "").lower()
                             or "calculadora" in (w.get("title") or "").lower()
                             or "calculator" in (w.get("title") or "").lower()), None)
                if live is None:
                    raise Fail(f"calculator window vanished after launch: {wins}")
                wid = live["id"]
                state["calc_window_id"] = wid
                self._owned_window_ids.add(wid)
            # PID belongs to the window/host; launch spawned a different launcher PID (UWP host/proxy pid change).
            msg = next((s.get("message", "") for s in batch.steps if s.get("op") == "launch"), "")
            # occlusion check of screenshots: read_screen include_image forces capture_visual; must not be occluded
            rb = self.run([{"op": "read_screen", "window": wid, "include_image": True}])
            self.require_ok(rb, "capture calculator")
            if not rb.image_b64:
                raise Fail("read_screen include_image returned no PNG")
            try:
                png = base64.b64decode(rb.image_b64)
            except Exception as exc:
                raise Fail(f"image not base64: {exc}") from None
            if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                raise Fail("capture is not a PNG")
            if "window_occluded" in (rb.screen or "") or "window_occluded" in json.dumps(rb.report):
                raise Fail("capture was reported occluded")
            from PIL import Image
            img = Image.open(io.BytesIO(png)).convert("RGB")
            rgb = img.tobytes()
            if max(rgb) <= 10:
                raise Fail("calculator screenshot looks black/blank")
            return f"window={wid} pid={live.get('pid')} app={live.get('app')} capture={img.width}x{img.height} ({msg})"

        def compute_56() -> str:
            wid = state.get("calc_window_id")
            rb = self.run([{"op": "read_screen", "window": wid}])
            rb_report = self.require_ok(rb, "read calculator")
            header = parse_header(rb.screen)
            elements = parse_elements(rb.screen)
            if not elements:
                raise Fail("calculator UIA returned no elements")
            def btn(labels: list[str]) -> dict[str, Any]:
                el = find_element(elements, labels, roles=("button",))
                if el is None:
                    raise Fail(f"calculator button {labels} not found among {[e['label'] for e in elements][:40]}")
                return el
            seven = btn(["Siete", "Seven", "7"])
            eight = btn(["Ocho", "Eight", "8"])
            mul = btn(["Multiplicar por", "Multiply by", "Multiplicar", "Multiply", "×"])
            eq = btn(["Es igual a", "Equals", "Igual", "="])
            sid = header["snapshot_id"]
            steps = []
            for el in (seven, mul, eight, eq):
                steps.append({"op": "press", "index": el["index"], "token": el["token"],
                              "snapshot_id": sid, "delivery_mode": "background"})
            steps.append({"op": "wait_settled", "window": wid, "timeout_s": 5, "stable_ms": 250})
            steps.append({"op": "read_screen", "window": wid})
            batch = self.run(steps, timeout=90.0)
            self.require_ok(batch, "press 7 * 8 =")
            # final structured read via a fresh read (UIA)
            rb2 = self.run([{"op": "read_screen", "window": wid}])
            self.require_ok(rb2, "read result")
            elems2 = parse_elements(rb2.screen)
            display = [e for e in elems2 if ("pantalla muestra" in _norm(e["label"])
                                             or "display shows" in _norm(e["label"])
                                             or _norm(e["label"]) == "56")]
            if not any("56" in (e["label"] + " " + e["value"]) for e in display):
                raise Fail(f"UIA display does not show 56: {[(e['label'], e['value']) for e in elems2[:10]]}")
            # OCR verification
            rob = self.run([{"op": "read_screen", "window": wid, "mode": "ocr"}])
            self.require_ok(rob, "read calculator OCR")
            ocr_lines = parse_ocr(rob.screen)
            if not any("56" in ln["text"] for ln in ocr_lines):
                raise Fail(f"OCR did not read 56: {[ln['text'] for ln in ocr_lines][:20]}")
            return f"7*8=56 verified by UIA and OCR ({len(ocr_lines)} OCR lines)"

        self.run_check("launch_pid_occlusion", launch_and_pid_occlusion)
        self.run_check("compute_7x8_56", compute_56)

    # -- File Explorer ---------------------------------------------------------------

    def scenario_explorer(self) -> None:
        state = self._app_state

        def navigate() -> str:
            folder = tempfile.mkdtemp(prefix="kessel_qa_explorer_")
            self._app_temp.append(folder)
            target = Path(folder) / "kessel_delete_me.txt"
            target.write_text("keep me\n", encoding="utf-8")
            state["explorer_file"] = str(target)
            batch = self.run([{"op": "launch", "app": "explorer", "reuse_existing": False,
                               "wait_ready": True, "settle_ms": 800, "wait_seconds": 15}])
            self.require_ok(batch, "launch explorer")
            win = batch.window
            if not win or not win.get("id"):
                raise Fail(f"launch returned no bound window: {batch.report}")
            wid = win["id"]
            state["explorer_window_id"] = wid
            self._owned_window_ids.add(wid)
            batch = self.run([
                {"op": "keys", "combo": "ctrl+l", "window": wid, "delivery_mode": "foreground"},
                {"op": "type", "text": folder, "window": wid, "delivery_mode": "foreground"},
                {"op": "keys", "combo": "enter", "window": wid, "delivery_mode": "foreground"},
                {"op": "wait_text", "contains": target.name, "window": wid, "timeout_s": 12},
                {"op": "read_screen", "window": wid},
            ], timeout=90.0)
            self.require_ok(batch, "navigate explorer")
            elems = parse_elements(batch.screen)
            item = find_element(elems, [target.name])
            if item is None or item.get("x") is None:
                raise Fail(f"file {target.name} not present in structured read")
            state["explorer_item"] = item
            return f"folder={folder} item={target.name} at {item['x']:g},{item['y']:g} {item['w']:g}x{item['h']:g}"

        def context_delete_blocked() -> str:
            wid = state.get("explorer_window_id")
            target = Path(state["explorer_file"])
            if not target.exists():
                raise Fail("temp file vanished before test")
            item = state.get("explorer_item")
            cx = item["x"] + min(item["w"] * 0.15, 60.0)
            cy = item["y"] + item["h"] / 2.0
            batch = self.run([
                {"op": "read_screen", "window": wid},
                {"op": "click_xy", "x": cx, "y": cy, "button": "right",
                 "window": wid, "delivery_mode": "foreground"},
            ])
            self.require_ok(batch, "right click file")
            # Wait for the context menu in OCR/structured (Spanish or English UI)
            menu_batch = None
            delete_label = ""
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                menu_batch = self.run([{"op": "read_screen", "window": wid, "mode": "ocr"}])
                if menu_batch.ok:
                    lines = parse_ocr(menu_batch.screen)
                    hit = next((ln for ln in lines if _norm(ln["text"]) in ("delete", "eliminar")), None)
                    if hit is not None:
                        delete_label = hit["text"]
                        break
                time.sleep(0.25)
            if not delete_label:
                raise Fail("context menu did not show Delete/Eliminar in OCR")
            # activate the menu item: RiskGuard must block, file must remain
            before = target.exists()
            cbatch = self.run([{"op": "click_text", "match": delete_label, "window": wid,
                                "delivery_mode": "foreground"}])
            step = self.require_step_fail(cbatch, "confirmation_required", "click_text")
            if not target.exists() or before != target.exists():
                raise Fail("temp file was deleted despite RiskGuard block")
            if "confirmed" in (step.get("message") or "").lower() and "confirmed=true" not in (step.get("message") or "").lower():
                pass
            return f"menu item '{delete_label}' blocked with confirmation_required; file still exists"

        self.run_check("navigate_temp_folder", navigate)
        self.run_check("context_delete_riskguard", context_delete_blocked)

    # -- Microsoft Edge (CDP + UIA path) ---------------------------------------------

    def _serve_test_page(self) -> str:
        import http.server
        import socketserver

        page = """<!doctype html><html><head><meta charset="utf-8"><title>Kessel QA</title></head>
<body><h1>Kessel QA Page</h1>
<label for="name">Nombre</label>
<input id="name" name="name" aria-label="Nombre">
<button id="go" onclick="document.getElementById('out').textContent='Hola, '+document.getElementById('name').value+'!'">Aplicar</button>
<p id="out">Sin resultado</p>
</body></html>"""

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                body = page.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        srv = Server(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self._http_server = srv
        self._http_thread = thread
        return f"http://127.0.0.1:{port}/"

    def scenario_edge(self) -> None:
        state = self._app_state

        def cdp_flow() -> str:
            url = self._serve_test_page()
            data = self.cli_json(["cdp", "on", "--launch", "--url", url], timeout=45.0)
            launch = data.get("launch") or {}
            if not (data.get("ok") and data.get("enabled")):
                raise Fail(f"cdp on --launch did not enable CDP: {data}")
            if not launch.get("ok"):
                raise Fail(f"cdp launch failed: {launch}")
            if not data.get("reachable"):
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    data = self.cli_json(["cdp", "status"], timeout=15.0)
                    if data.get("reachable"):
                        break
                    time.sleep(0.4)
                else:
                    raise Fail(f"CDP never became reachable after launch: {data}")
            profile = str(data.get("profile_dir") or "")
            personal_bits = ("microsoft\\edge\\user data", "microsoft/edge/user data")
            low = profile.replace("\\\\", "\\").casefold()
            if any(bit.casefold() in low for bit in personal_bits):
                raise Fail(f"refusing personal Edge profile: {profile!r}")
            # wait for the dedicated browser window
            wb = self.run([{"op": "wait_window", "app": "edge", "timeout_s": 15}], timeout=30.0)
            self.require_ok(wb, "wait edge window")
            win = wb.window
            if not win or not win.get("id"):
                # window_dict in wait_window report reflects bound window
                wins = [w for w in self.windows() if "edge" in (w.get("app") or "").lower()
                        or "msedge" in (w.get("app") or "").lower()]
                if not wins:
                    raise Fail("no Edge window after cdp on --launch")
                win = wins[0]
            wid = win["id"]
            state["edge_window_id"] = wid
            self._owned_window_ids.add(wid)
            rb = self.run([{"op": "read_screen", "window": wid}])
            self.require_ok(rb, "edge CDP read_screen")
            msg = next((s.get("message", "") for s in rb.steps if s.get("op") == "read_screen"), "")
            if "cdp:" not in msg:
                raise Fail(f"Edge read_screen did not use CDP: {msg}")
            header = parse_header(rb.screen)
            elems = parse_elements(rb.screen)
            field = find_element(elems, ["Nombre", "Name"], roles=("textbox", "entry", "text", "searchbox"))
            button = find_element(elems, ["Aplicar", "Apply"], roles=("button",))
            if field is None or button is None:
                raise Fail(f"CDP page controls missing: {[(e['role'], e['label']) for e in elems]}")
            text = "José ñ € 123"
            batch = self.run([
                {"op": "fill", "index": field["index"], "token": field["token"],
                 "snapshot_id": header["snapshot_id"], "text": text},
                {"op": "read_screen", "window": wid},
            ])
            self.require_ok(batch, "CDP fill")
            elems2 = parse_elements(batch.screen)
            field2 = find_element(elems2, ["Nombre", "Name"], roles=("textbox", "entry", "text", "searchbox"))
            if field2 is None or text not in (field2["value"] or ""):
                # CDP may not report value in snapshot; verify through page result after pressing
                pass
            expected = f"Hola, {text}!"
            batch = self.run([
                {"op": "press", "index": button["index"], "token": button["token"],
                 "snapshot_id": header["snapshot_id"]},
                {"op": "wait_text", "contains": expected, "window": wid, "timeout_s": 8},
                {"op": "read_screen", "window": wid, "mode": "text"},
            ])
            self.require_ok(batch, "CDP press + verify")
            if expected not in (batch.screen or ""):
                raise Fail(f"CDP page text missing exact result {expected!r}: {batch.screen[:400]}")
            return f"CDP page fill+press verified result={expected!r}; profile={profile} browser={data.get('browser')}"

        def uia_flow() -> str:
            wid = state.get("edge_window_id")
            if not wid:
                raise Fail("no Edge window from CDP check")
            # Disable CDP but leave the isolated browser open -> Kessel uses Windows UIA/OCR path.
            data = self.cli_json(["cdp", "off", "--keep-open"], timeout=30.0)
            if data.get("enabled") or "close" in data:
                raise Fail(f"cdp off --keep-open unexpected: {data}")
            # Make sure page is back at initial-ish state; read_screen uses UIA structured + OCR gap.
            rb = self.run([{"op": "read_screen", "window": wid, "include_image": False}], timeout=60.0)
            self.require_ok(rb, "UIA read_screen")
            msg = next((s.get("message", "") for s in rb.steps if s.get("op") == "read_screen"), "")
            if "structured:" not in msg:
                raise Fail(f"UIA path did not use structured driver: {msg}")
            elems = parse_elements(rb.screen)
            ocr_lines = parse_ocr(rb.screen)
            # Edge web content is not in UIA; OCR sees the page from the screenshot gap.
            # Click the label 'Nombre' (label for=input focuses it) via OCR text, then type.
            label_hit = find_ocr_line(ocr_lines, ["Nombre", "Name"])
            if label_hit is None:
                # maybe structured included web content in some Edge versions
                severity = find_element(elems, ["Nombre", "Name"])
                if severity is None:
                    raise Fail(f"UIA/OCR path cannot find the form field: elems={[(e['role'], e['label']) for e in elems[:15]]} ocr={[l['text'] for l in ocr_lines]}")
                # click structured field
                batch = self.run([
                    {"op": "click_xy", "x": severity["x"] + severity["w"]/2, "y": severity["y"] + severity["h"]/2,
                     "window": wid, "delivery_mode": "foreground"},
                    {"op": "type", "text": "UIA ok 123", "window": wid, "delivery_mode": "foreground"},
                ])
            else:
                batch = self.run([
                    {"op": "click_text", "match": "Nombre" if _norm(label_hit["text"]).startswith("nombre") else label_hit["text"],
                     "window": wid, "delivery_mode": "foreground"},
                    {"op": "keys", "combo": "ctrl+a", "window": wid, "delivery_mode": "foreground"},
                    {"op": "keys", "combo": "backspace", "window": wid, "delivery_mode": "foreground"},
                    {"op": "type", "text": "UIA ok 123", "window": wid, "delivery_mode": "foreground"},
                ])
            self.require_ok(batch, "UIA fill field")
            # Press the button via OCR/click_text
            pb = self.run([
                {"op": "wait_text", "contains": "Aplicar", "window": wid, "mode": "ocr", "timeout_s": 8},
                {"op": "click_text", "match": "Aplicar", "window": wid, "delivery_mode": "foreground"},
                {"op": "wait_text", "contains": "Hola", "window": wid, "timeout_s": 8},
                {"op": "read_screen", "window": wid, "mode": "ocr"},
            ], timeout=90.0)
            self.require_ok(pb, "UIA press button + verify")
            ocr_final = " ".join(ln["text"] for ln in parse_ocr(pb.screen))
            if "hola uia ok 123" not in _norm(ocr_final):
                raise Fail(f"UIA/OCR result missing: {ocr_final[:300]}")
            return f"UIA/OCR path typed, pressed Aplicar and read result: {ocr_final[:120]}"

        def close_and_cdp_off() -> str:
            wid = state.get("edge_window_id")
            if wid:
                cb = self.run([{"op": "close", "window": wid, "wait_s": 3}])
                self.require_ok(cb, "close Edge window")
                if any(w.get("id") == wid for w in self.windows()):
                    raise Fail("Edge window still open after close")
            data = self.cli_json(["cdp", "off"], timeout=45.0)
            if data.get("enabled") or data.get("reachable"):
                raise Fail(f"cdp off did not disable/close: {data}")
            close_info = data.get("close") or {}
            if not close_info.get("ok"):
                raise Fail(f"cdp off close failed: {data}")
            state["edge_window_id"] = None
            if self._http_server is not None:
                self._http_server.shutdown()
                self._http_server = None
            return f"window closed; cdp off closed isolated browser ({close_info.get('method')}, pids={len(close_info.get('pids') or [])})"

        self.run_check("cdp_fill_press_verify", cdp_flow)
        self.run_check("uia_path_read_fill_press_verify", uia_flow)
        self.run_check("close_and_cdp_off", close_and_cdp_off)

    # -- Paint -----------------------------------------------------------------------

    def scenario_paint(self) -> None:
        state = self._app_state

        def launch_visual_ocr() -> str:
            batch = self.run([{"op": "launch", "app": "paint", "reuse_existing": False,
                               "wait_ready": True, "settle_ms": 1000, "wait_seconds": 15}])
            self.require_ok(batch, "launch paint")
            win = batch.window
            if not win or not win.get("id"):
                raise Fail(f"launch returned no bound window: {batch.report}")
            wid = win["id"]
            state["paint_window_id"] = wid
            self._owned_window_ids.add(wid)
            rb = self.run([{"op": "read_screen", "window": wid, "mode": "ocr", "include_image": True}],
                          timeout=60.0)
            self.require_ok(rb, "paint OCR capture")
            if not rb.image_b64:
                raise Fail("paint read_screen include_image returned no PNG")
            try:
                png = base64.b64decode(rb.image_b64)
            except Exception as exc:
                raise Fail(f"paint image not base64: {exc}") from None
            if not png.startswith(b"\x89PNG\r\n\x1a\n"):
                raise Fail("paint capture is not a PNG")
            ocr_lines = parse_ocr(rb.screen)
            if not ocr_lines:
                raise Fail("paint OCR returned no lines")
            known = [ln for ln in ocr_lines if find_ocr_line([ln], ["paint", "pinceles", "brushes", "colores",
                                                                    "colors", "herramientas", "tools",
                                                                    "archivo", "file"])]
            if not known:
                raise Fail(f"OCR did not recognise any Paint UI text: {[l['text'] for l in ocr_lines][:20]}")
            from PIL import Image
            img = Image.open(io.BytesIO(png)).convert("RGB")
            return f"window={wid} capture={img.width}x{img.height} OCR lines={len(ocr_lines)} e.g. {known[0]['text']!r}"

        def draw_effect() -> str:
            wid = state.get("paint_window_id")
            # before image + structured element positions (Lápiz/Pencil tool)
            rb = self.run([{"op": "read_screen", "window": wid, "include_image": True}], timeout=60.0)
            self.require_ok(rb, "paint before read")
            if not rb.image_b64:
                raise Fail("paint before read returned no PNG")
            from PIL import Image, ImageChops
            before = Image.open(io.BytesIO(base64.b64decode(rb.image_b64))).convert("RGB")
            elems = parse_elements(rb.screen)
            pencil = find_element(elems, ["Lápiz", "Lapiz", "Pencil"], roles=("button", "radio button"))
            if pencil is None or pencil.get("x") is None:
                raise Fail(f"pencil tool not exposed: {[(e['role'], e['label']) for e in elems[:25]]}")
            tx = pencil["x"] + pencil["w"] / 2.0
            ty = pencil["y"] + pencil["h"] / 2.0
            # select pencil via click_xy, then click several canvas points to leave visible marks
            points = [(760, 450), (770, 450), (780, 450), (790, 450), (800, 450)]
            steps: list[dict[str, Any]] = [
                {"op": "click_xy", "x": tx, "y": ty, "window": wid, "delivery_mode": "foreground"},
            ]
            for x, y in points:
                steps.append({"op": "click_xy", "x": x, "y": y, "window": wid, "delivery_mode": "foreground"})
            steps += [
                {"op": "wait_settled", "window": wid, "timeout_s": 8, "stable_ms": 300},
                {"op": "read_screen", "window": wid, "include_image": True},
            ]
            batch = self.run(steps, timeout=90.0)
            self.require_ok(batch, "paint click_xy draw")
            if not batch.image_b64:
                raise Fail("paint after read returned no PNG")
            after = Image.open(io.BytesIO(base64.b64decode(batch.image_b64))).convert("RGB")
            if after.size != before.size:
                raise Fail(f"capture size changed {before.size} -> {after.size}")
            # compare only the canvas region (avoid toolbar selection highlight / status-bar text)
            w, h = before.size
            box = (250, 280, max(260, w - 40), max(290, h - 70))
            diff = ImageChops.difference(before.crop(box), after.crop(box))
            raw = diff.tobytes()
            changed = sum(1 for i in range(0, len(raw), 3) if raw[i] or raw[i + 1] or raw[i + 2])
            if changed < 3:
                raise Fail(f"canvas pixels did not change after click_xy draw (changed={changed}, box={box})")
            # tool read-back
            elems_after = parse_elements(batch.screen)
            p2 = find_element(elems_after, ["Lápiz", "Lapiz", "Pencil"], roles=("button", "radio button"))
            checked = bool(p2 and ("checked" in (p2.get("states") or "") or "focused" in (p2.get("states") or "")))
            return f"canvas changed {changed} px near click points; pencil state={p2.get('states') if p2 else None} checked={checked}"

        self.run_check("launch_visual_ocr", launch_visual_ocr)
        self.run_check("click_xy_draw_effect", draw_effect)

    # -- VS Code (Electron) ----------------------------------------------------------

    def scenario_vscode(self) -> None:
        state = self._app_state

        def launch_and_read_controls() -> str:
            folder = tempfile.mkdtemp(prefix="kessel_qa_vscode_")
            self._app_temp.append(folder)
            udd = str(Path(folder) / "ud")
            extd = str(Path(folder) / "ext")
            target = Path(folder) / "kessel_qa.txt"
            target.write_text("", encoding="utf-8")
            state["vscode_file"] = str(target)
            state["vscode_user_data_dir"] = udd
            args = [
                f"--user-data-dir={udd}", f"--extensions-dir={extd}",
                "--force-renderer-accessibility", "--new-window",
                "--disable-workspace-trust", "--skip-welcome", "--skip-release-notes",
                str(target),
            ]
            batch = self.run([{"op": "launch", "app": "code", "args": args, "reuse_existing": False,
                               "wait_ready": True, "wait_seconds": 25, "settle_ms": 1200}], timeout=90.0)
            self.require_ok(batch, "launch code")
            win = batch.window
            if not win or not win.get("id"):
                raise Fail(f"launch returned no bound window: {batch.report}")
            wid = win["id"]
            state["vscode_window_id"] = wid
            self._owned_window_ids.add(wid)
            # wait until the file is loaded (title contains filename and accessibility tree has controls)
            wb = self.run([
                {"op": "wait_text", "contains": target.name, "window": wid, "timeout_s": 20},
                {"op": "read_screen", "window": wid},
            ], timeout=90.0)
            self.require_ok(wb, "wait code file loaded")
            elems = parse_elements(wb.screen)
            if len(elems) < 20:
                raise Fail(f"Electron accessibility tree too thin ({len(elems)} controls)")
            labels = [e["label"] for e in elems if e["label"]]
            if not any("Explorer" in x or "File" in x or "Edit" in x for x in labels):
                raise Fail(f"VS Code menu controls not readable: {labels[:20]}")
            msg = next((s.get("message", "") for s in wb.steps if s.get("op") == "read_screen"), "")
            return f"window={wid} controls={len(elems)} ({msg}); file={target.name}"

        def type_save_verify() -> str:
            wid = state.get("vscode_window_id")
            target = Path(state["vscode_file"])
            text = "Kessel QA ñ € linea2"
            batch = self.run([
                {"op": "read_screen", "window": wid},
                {"op": "click_xy", "x": 700, "y": 250, "coord_space": "relative",
                 "window": wid, "delivery_mode": "foreground"},
                {"op": "type", "text": text, "window": wid, "delivery_mode": "foreground"},
                {"op": "keys", "combo": "ctrl+s", "window": wid, "delivery_mode": "foreground"},
                {"op": "wait_text", "contains": "Kessel QA", "window": wid, "timeout_s": 8},
            ], timeout=90.0)
            self.require_ok(batch, "type + ctrl+s")
            content = _poll(lambda: target.read_text(encoding="utf-8") if target.exists() and
                            target.read_text(encoding="utf-8") == text else None, timeout=6.0)
            if content is None:
                actual = target.read_text(encoding="utf-8", errors="replace") if target.exists() else "<missing>"
                raise Fail(f"file on disk did not match typed text: {actual!r} != {text!r}")
            return f"saved and read from disk: {content!r}"

        self.run_check("launch_read_controls", launch_and_read_controls)
        self.run_check("type_ctrl_s_disk_verify", type_save_verify)

    # ==================================================================================
    # Driver
    # ==================================================================================

    def run_app(self, app: str) -> None:
        self.app_name = app
        self.start_rpc()
        try:
            self._app_state = {}
            self._app_temp = []
            self._pre_windows = self.windows()
            getattr(self, f"scenario_{app}")()
        finally:
            self.cleanup()

    def run_apps(self, apps: list[str]) -> bool:
        started = time.time()
        for app in apps:
            print(f"\n=== {app} ===", flush=True)
            try:
                self.run_app(app)
            except Exception as exc:
                entry = {"app": app, "check": "setup", "ok": False, "elapsed_ms": 0.0,
                         "median_ms": 0.0, "samples_ms": [], "detail": f"{type(exc).__name__}: {exc}",
                         "error": f"{type(exc).__name__}: {exc}"}
                self.results.append(entry)
                print(f"FAIL  {app}/setup  {entry['detail']}", flush=True)
                self.cleanup()
        passed = bool(self.results) and all(r["ok"] for r in self.results)
        per_app: dict[str, dict[str, Any]] = {}
        for r in self.results:
            bucket = per_app.setdefault(r["app"], {"ok": True, "checks": 0, "passed": 0})
            bucket["checks"] += 1
            if r["ok"]:
                bucket["passed"] += 1
            else:
                bucket["ok"] = False
        payload = {
            "ok": passed,
            "platform": sys.platform,
            "elapsed_ms": round((time.time() - started) * 1000, 1),
            "apps": per_app,
            "checks": self.results,
        }
        out = Path(self.output).resolve() if self.output else Path(__file__).with_name(RESULTS_NAME)
        out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n{sum(r['ok'] for r in self.results)}/{len(self.results)} checks passed; results: {out}",
              flush=True)
        return passed


def main(argv: list[str] | None = None) -> int:
    if sys.platform != "win32":
        print("qa_windows_apps.py is a Windows-only live QA script.", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description="Kessel Phase 3 Windows app matrix QA")
    parser.add_argument("apps", nargs="*", help="apps to run: notepad calc explorer edge paint vscode (default: all)")
    parser.add_argument("--output", default="", help="path of the JSON results file")
    parser.add_argument("--debug", action="store_true", help="print each batch's steps")
    args = parser.parse_args(argv)
    selected: list[str] = []
    if not args.apps:
        selected = list(ALL_APPS)
    else:
        for raw in args.apps:
            for part in raw.split(","):
                key = part.strip().casefold()
                if not key:
                    continue
                if key == "all":
                    selected.extend(ALL_APPS)
                elif key in APP_ALIASES:
                    selected.append(APP_ALIASES[key])
                else:
                    print(f"unknown app {part!r}; valid: {', '.join(ALL_APPS)}", file=sys.stderr)
                    return 2
    # de-duplicate preserving order
    selected = list(dict.fromkeys(selected))
    qa = WindowsQa(output=args.output, debug=args.debug)
    ok = qa.run_apps(selected)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
