#!/usr/bin/env python3
"""Deterministic live smoke gate for Kessel on Omarchy (Hyprland). Zero LLM calls, ~15-20 s.

    python3 tests/e2e/smoke_omarchy.py

Drives the real engine, CDP and the isolated Brave through ``kessel`` itself, so it needs a live Hyprland
session, ``hyprctl``, Brave, ``omacalc`` and ``omawrite``. Prints a human summary on stderr and one JSON
document on stdout; exits 0 only when every check passed. Whatever it spawns is closed in ``finally``, and
a personal Brave (any process that is not the isolated ``brave-cdp-profile``) is never touched.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from kessel.adapters.mcp.runner import MtpRunner  # noqa: E402
from kessel.adapters.mcp.server import _load_perception  # noqa: E402
from kessel.cli.stdio_server import load_driver  # noqa: E402
from kessel.core import cdp as cdp_mod  # noqa: E402
from kessel.core.engine import KesselEngine  # noqa: E402

START_URL = "https://en.wikipedia.org"
SITES = ("https://en.wikipedia.org/wiki/Linux", "https://github.com")
NARROW = (720, 780)
UNICODE_TEXT = "Café Español — 42×7=294"
GENERIC_LABELS = {"", "button", "link", "icon", "image", "svg", "menu", "toggle", "generic"}
MIN_LABELLED_RATIO = 0.9  # share of DOM buttons that must carry a meaningful label
RISKY = re.compile(r"log ?in|sign|regist|create|account|delete|buy|pay|donat|subscri|download|install", re.I)
DISCARD_LABELS = ("Discard", "Don't Save", "Close without saving", "Cerrar sin guardar", "Descartar", "No guardar")


class Fail(Exception):
    """A check failed; the message is the reason."""


# -- helpers ----------------------------------------------------------------------------------------------


def run_cli(*args: str, timeout: float = 30.0) -> dict[str, Any]:
    """``kessel <args> --json`` from this checkout; returns the parsed JSON (or ``{"ok": False, ...}``)."""
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.run([sys.executable, "-m", "kessel.cli.main", *args, "--json"], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=timeout)
    try:
        return json.loads(proc.stdout)
    except ValueError:
        return {"ok": False, "message": (proc.stdout + proc.stderr).strip()[:300]}


def hyprctl(*args: str) -> Any:
    out = subprocess.run(["hyprctl", *args], capture_output=True, text=True, timeout=5).stdout
    return json.loads(out) if "-j" in args else out


def hypr_client(address: str) -> dict[str, Any]:
    return next((c for c in hyprctl("clients", "-j") if c.get("address") == address), {})


def hypr_dispatch(lua_expr: str, *legacy: str) -> str:
    """Run a Hyprland 0.57+ Lua dispatcher, falling back to legacy string syntax on older Hyprland."""
    out = hyprctl("dispatch", lua_expr).strip()
    if out.lower() != "ok" and legacy:
        out = hyprctl("dispatch", *legacy).strip()
    return out


def hypr_resize(address: str, w: int, h: int) -> None:
    addr = f'"address:{address}"'
    if not hypr_client(address).get("floating"):
        hypr_dispatch(f'hl.dsp.window.float({{action="toggle", window={addr}}})',
                      "togglefloating", f"address:{address}")
        time.sleep(0.2)
    hypr_dispatch(f"hl.dsp.window.resize({{x={w}, y={h}, window={addr}}})",
                  "resizewindowpixel", f"exact {w} {h},address:{address}")
    time.sleep(0.8)


def proc_pids(match: Callable[[str], bool]) -> set[int]:
    pids = set()
    for d in Path("/proc").iterdir():
        if d.name.isdigit() and int(d.name) != os.getpid():
            try:
                cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if match(cmd):
                pids.add(int(d.name))
    return pids


def personal_brave_pids(profile: Path | str) -> set[int]:
    """Main personal Brave browser process(es): Chromium recycles renderer/utility children, so those never count.

    Anything that mentions the isolated profile anywhere (crashpad handler ``--database=<profile>/Crash Reports``,
    helpers), any ``--type=`` child, and any executable that is not ``brave``/``brave-browser`` is excluded.
    """
    profile_s = str(profile)

    def is_main(cmd: str) -> bool:
        if profile_s in cmd or "brave-cdp-profile" in cmd or "--type=" in cmd:
            return False
        exe = os.path.basename(cmd.strip().split(" ", 1)[0])
        return exe in ("brave", "brave-browser")

    return proc_pids(is_main)


class _Deadline:
    """Raise TimeoutError if the block runs longer than ``seconds`` (main thread, SIGALRM)."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    def _fire(self, *_: Any) -> None:
        raise TimeoutError(f"teardown step exceeded {self.seconds}s")

    def __enter__(self) -> None:
        self._old = signal.signal(signal.SIGALRM, self._fire)
        signal.setitimer(signal.ITIMER_REAL, self.seconds)

    def __exit__(self, *exc: Any) -> None:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, self._old)


def isolated_pids(cfg: cdp_mod.CdpConfig) -> list[int]:
    return cdp_mod.isolated_browser_pids(cfg.profile_dir)


def poll(fn: Callable[[], Any], timeout: float, interval: float = 0.25) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = fn()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(interval)


class Smoke:
    def __init__(self) -> None:
        self.cfg = cdp_mod.load_cdp_config()
        self.engine = KesselEngine(load_driver(None))
        self.runner = MtpRunner(self.engine, perception=_load_perception())
        self.spawned: set[str] = set()  # app names to close in teardown
        self.restore: tuple[str, dict[str, Any]] | None = None  # (address, original hyprland client)

    # -- engine shortcuts

    def windows(self, app: str):
        return [w for w in self.engine.list_windows() if app in w.app.lower() or app in w.title.lower()]

    def batch(self, *steps: dict[str, Any], **kw: Any) -> dict[str, Any]:
        return self.runner.run(list(steps), **kw)

    def brave_window(self):
        pids = set(isolated_pids(self.cfg))
        return next((w for w in self.engine.list_windows()
                     if w.pid in pids and self.engine.cdp.is_browser_window(w)), None)

    def labels(self, wid: str, *, seen_only: bool = True, max_elements: int = 200):
        snap = self.engine.inspect(wid, seen_only=seen_only, max_elements=max_elements, fallback_visual=False)
        if snap.mode != "cdp":
            raise Fail(f"inspect did not use CDP (mode={snap.mode})")
        return snap.elements

    # -- checks

    def cdp_on_launch(self) -> dict[str, Any]:
        out = run_cli("cdp", "on", "--launch", "--url", START_URL)
        if not out.get("ok"):
            raise Fail(f"cdp on --launch failed: {out}")
        status = poll(lambda: (s := run_cli("cdp", "status")) and s["enabled"] and s["reachable"]
                      and s["tabs"] >= 1 and s, 8.0)
        if not status:
            raise Fail("CDP not enabled+reachable with >=1 tab within 8s")
        pids = isolated_pids(self.cfg)
        if not pids:
            raise Fail("isolated_browser_pids found no isolated Brave")
        return {"tabs": status["tabs"], "isolated_pids": pids}

    def responsive_narrow_window(self) -> dict[str, Any]:
        win = poll(self.brave_window, 8.0)
        if win is None:
            raise Fail("no isolated Brave window on screen")
        addr = win.id
        self.restore = (addr, hypr_client(addr))
        report: dict[str, Any] = {}
        for url in SITES:
            self.engine.cdp.navigate(url, wait_ready=True, timeout=8.0)
            time.sleep(1.0)
            if hypr_client(addr)["size"][0] > NARROW[0] + 40:  # 960px tiled + browser zoom can exceed GitHub's 1012px CSS breakpoint
                hypr_resize(addr, *NARROW)
            width = hypr_client(addr)["size"][0]
            if not width < 1000:
                raise Fail(f"{url}: window is {width}px, not narrow")
            report[url] = {"narrow_px": width, **self._labels_and_click(addr, url, width)}
        return report

    def _labels_and_click(self, addr: str, url: str, narrow_px: int) -> dict[str, Any]:
        narrow_visible = self.labels(addr, seen_only=True)
        buttons = [e for e in narrow_visible if e.role == "button"]
        good = [e for e in buttons if e.label.strip().lower() not in GENERIC_LABELS]
        if not buttons or len(good) / len(buttons) < MIN_LABELLED_RATIO:
            bad = [e.label for e in buttons if e not in good][:5]
            raise Fail(f"{url}: {len(good)}/{len(buttons)} buttons meaningfully labelled (blank/generic: {bad})")
        # A control that only exists in the wide layout is the one a narrow window must auto-maximize for.
        # Maximize through the engine (the monitor's own width), so nothing hardcodes a screen size.
        # Wide-only = visible when maximized yet absent from the whole narrow DOM (below-the-fold included).
        narrow_all = {n.label.lower() for n in self.labels(addr, seen_only=False, max_elements=600)}
        narrow_vis_lower = {n.label.lower() for n in narrow_visible}
        if not self.engine.toggle_maximize(addr).ok:
            raise Fail(f"{url}: could not maximize the window")
        time.sleep(1.2)
        try:
            wide_px = hypr_client(addr)["size"][0]
            wide_visible = self.labels(addr, seen_only=True)
        finally:
            self.engine.toggle_maximize(addr)
            time.sleep(1.8)
        if wide_px <= narrow_px:
            raise Fail(f"{url}: maximize did not widen the window ({narrow_px}px -> {wide_px}px)")
        eligible = [e.label for e in wide_visible if e.role in ("link", "button")
                    and 4 <= len(e.label) <= 40 and not RISKY.search(e.label)]
        # Prefer controls absent from the entire narrow DOM (CSS-hidden), else absent from narrow viewport.
        wide_only = ([l for l in eligible if l.lower() not in narrow_all]
                     or [l for l in eligible if l.lower() not in narrow_vis_lower])
        if not wide_only:
            raise Fail(f"{url}: no wide-only control (DOM: {len(narrow_all)} labels at {narrow_px}px, "
                       f"{len(wide_visible)} visible maximized) to exercise auto-maximize")
        maximizes: list[str] = []
        ocr_calls: list[int] = []
        real_max = self.engine.toggle_maximize
        self.engine.toggle_maximize = lambda q: (maximizes.append(str(q)), real_max(q))[1]
        perception, real_ocr = self.runner.perception, {}
        for name in ("ocr_png", "ocr"):  # settle sensors may capture frames; only real OCR is a fallback
            if hasattr(perception, name):
                real_ocr[name] = getattr(perception, name)
                setattr(perception, name, lambda *a, _f=real_ocr[name], **k: (ocr_calls.append(1), _f(*a, **k))[1])
        try:
            res = self.batch({"op": "focus", "window": addr},
                             {"op": "click_text", "match": wide_only[0], "delivery_mode": "background"})
        finally:
            self.engine.toggle_maximize = real_max
            for name, fn in real_ocr.items():
                setattr(perception, name, fn)
        time.sleep(1.0)
        after = hypr_client(addr)
        if not res["ok"]:
            raise Fail(f"{url}: click_text {wide_only[0]!r} failed: {res.get('error_code')} {res['steps'][-1]['message']}")
        if len(maximizes) < 2:
            raise Fail(f"{url}: expected maximize + restore, saw {len(maximizes)} toggle(s)")
        if ocr_calls or "ocr" in res["steps"][-1]["message"].lower():
            raise Fail(f"{url}: click_text fell back to OCR")
        if abs(after["size"][0] - narrow_px) > 16:
            raise Fail(f"{url}: geometry not restored ({after['size']})")
        return {"clicked": wide_only[0], "toggles": len(maximizes), "restored_px": after["size"][0]}

    def cdp_off_close(self) -> dict[str, Any]:
        self._restore_window()
        personal_before = personal_brave_pids(self.cfg.profile_dir)
        out = run_cli("cdp", "off", timeout=40.0)
        if not (out.get("close") or {}).get("closed"):
            raise Fail(f"cdp off did not close the isolated browser: {out.get('close')}")
        left = poll(lambda: not isolated_pids(self.cfg), 5.0)
        if not left or proc_pids(lambda c: "brave-cdp-profile" in c):
            raise Fail("brave-cdp-profile processes remain")
        if out["close"].get("closed") is not True:
            raise Fail(f"close.closed is not True: {out['close']}")
        gone = sorted(pid for pid in personal_before if not Path(f"/proc/{pid}").exists())
        if gone:
            raise Fail(f"main personal Brave process(es) disappeared: {gone}")
        return {"close": out["close"].get("method"), "personal_main_pids": sorted(personal_before),
                "isolated_browser_pids": isolated_pids(self.cfg)}

    def omacalc_and_close(self) -> dict[str, Any]:
        self.spawned.add("omacalc")
        # omacalc exposes its keypad in AT-SPI, but the result lives in a Qt Quick display only OCR can read.
        res = self.batch({"op": "launch", "app": "omacalc"}, {"op": "type", "text": "42*7"},
                         {"op": "keys", "combo": "Return"}, {"op": "wait_settled", "timeout_s": 3.0},
                         {"op": "assert_text", "contains": "294"})
        if not res["ok"]:
            raise Fail(f"launch/type/assert 294 failed: {res.get('error_code')}: {res['steps'][-1]['message']}")
        win = self.runner.ctx.window
        closed = self.batch({"op": "close", "window": win.id})
        if not closed["ok"] or not poll(lambda: not self.windows("omacalc"), 2.0):
            raise Fail(f"native close failed: {closed.get('error_code')}")
        self.spawned.discard("omacalc")
        return {"result": "294", "window": win.id}

    def omawrite_unicode_and_riskguard(self) -> dict[str, Any]:
        self.spawned.add("omawrite")
        # No wait_settled: omawrite's blinking cursor means frames never go pixel-identical.
        res = self.batch({"op": "launch", "app": "omawrite"}, {"op": "type", "text": UNICODE_TEXT, "clear": True})
        if not res["ok"]:
            raise Fail(f"launch/type failed: {res.get('error_code')}: {res['steps'][-1]['message']}")
        time.sleep(0.3)
        win = self.runner.ctx.window
        closed = self.batch({"op": "close", "window": win.id, "wait_s": 2.0})
        code = closed.get("error_code")
        if code != "close_dialog_open":
            raise Fail(f"unsaved work was not protected (close returned {code or 'ok'})")
        if not self.windows("omawrite"):
            raise Fail("omawrite window vanished: unsaved work was lost")
        risky = self.batch({"op": "click_text", "match": "Discard"})  # unconfirmed: RiskGuard must refuse
        if risky.get("error_code") != "confirmation_required":
            raise Fail(f"unconfirmed Discard was not blocked (got {risky.get('error_code') or 'ok'})")
        return {"protected_by": code, "discard_guarded": risky["error_code"]}

    # -- teardown

    def _dismiss(self, app: str) -> None:
        """Discard the save prompt if there is one, then close; SIGTERM/SIGKILL as the last resort. Bounded."""
        deadline = time.monotonic() + 12.0
        for label in DISCARD_LABELS:
            if not self.windows(app) or time.monotonic() > deadline:
                break
            with _Deadline(4.0):
                self.batch({"op": "click_text", "match": label, "confirmed": True, "delivery_mode": "foreground"},
                           stop_on_error=False)
            time.sleep(0.4)
        for win in self.windows(app):
            try:
                with _Deadline(3.0):
                    self.engine.close_window(win.id)
            except Exception as exc:
                print(f"teardown: close {win.id}: {type(exc).__name__}: {exc}", file=sys.stderr)
        if not poll(lambda: not self.windows(app), 2.0):
            for sig in (signal.SIGTERM, signal.SIGKILL):
                for win in self.windows(app):
                    if win.pid and Path(f"/proc/{win.pid}").exists():
                        try:
                            os.kill(win.pid, sig)
                        except ProcessLookupError:
                            pass
                if poll(lambda: not self.windows(app), 2.0):
                    break
        self.spawned.discard(app)

    def _restore_window(self) -> None:
        if self.restore is None:
            return
        addr, orig = self.restore
        self.restore = None
        if not hypr_client(addr):
            return
        if orig.get("floating"):
            hypr_resize(addr, *orig["size"])
        elif hypr_client(addr).get("floating"):
            hypr_dispatch(f'hl.dsp.window.float({{action="toggle", window="address:{addr}"}})',
                          "togglefloating", f"address:{addr}")
            time.sleep(0.5)

    def teardown(self) -> None:
        for step in (self._restore_window, *[lambda a=a: self._dismiss(a) for a in sorted(self.spawned)]):
            try:
                with _Deadline(20.0):
                    step()
            except Exception as exc:  # teardown must run to the end
                print(f"teardown: {type(exc).__name__}: {exc}", file=sys.stderr)
        try:
            with _Deadline(15.0):
                if isolated_pids(self.cfg):
                    cdp_mod.close_cdp_browser(self.cfg)
                    cdp_mod.set_cdp_enabled(False)
        except Exception as exc:
            print(f"teardown: {type(exc).__name__}: {exc}", file=sys.stderr)
            for pid in isolated_pids(self.cfg):  # last resort: only the isolated profile's own pids
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass


def main() -> int:
    smoke = Smoke()
    results: list[dict[str, Any]] = []
    try:
        for name in ("cdp_on_launch", "responsive_narrow_window", "cdp_off_close", "omacalc_and_close",
                     "omawrite_unicode_and_riskguard"):
            t0 = time.monotonic()
            try:
                detail, ok = getattr(smoke, name)(), True
            except Fail as exc:
                detail, ok = str(exc), False
            except Exception as exc:  # an unexpected crash is a failed check, not a skipped one
                detail, ok = f"{type(exc).__name__}: {exc}", False
            results.append({"check": name, "ok": ok, "elapsed_s": round(time.monotonic() - t0, 1), "detail": detail})
            print(f"{'PASS' if ok else 'FAIL'}  {name:<34} {results[-1]['elapsed_s']:>5}s"
                  + ("" if ok else f"  {detail}"), file=sys.stderr)
    finally:
        smoke.teardown()
    passed = all(r["ok"] for r in results)
    print(f"\n{sum(r['ok'] for r in results)}/{len(results)} checks passed", file=sys.stderr)
    print(json.dumps({"ok": passed, "checks": results}, ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
