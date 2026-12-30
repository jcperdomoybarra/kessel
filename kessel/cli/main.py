"""One-shot CLI over :class:`KesselEngine`.

Exit codes: ``0`` ok, ``2`` confirmation required (blocked by RiskGuard), ``1`` any other error.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from typing import Any

from kessel import __version__
from kessel.core.engine import KesselEngine
from kessel.core.types import ActionResult, Element, Rect, Snapshot

EXIT_OK, EXIT_ERROR, EXIT_CONFIRM = 0, 1, 2
MEDIA_ACTIONS = ("status", "play", "pause", "toggle", "next", "previous")
CDP_ACTIONS = ("status", "on", "off", "toggle", "launch")
PREFERRED_PRESS_ROLES = {"button", "link"}


class UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    # argparse exits with 2 on bad usage, which would read as "confirmation required".
    def error(self, message: str):
        raise UsageError(f"{self.prog}: {message}")


DRIVER_HELP = (
    "driver to use: hyprland, x11, kde, gnome (or an alias/canonical name); serve-stdio and serve-mcp "
    "also accept MODULE:FACTORY (default: autodetect from the session, or $KESSEL_DRIVER)"
)


def build_parser() -> argparse.ArgumentParser:
    # --json works before or after the subcommand; SUPPRESS keeps the global value if absent.
    common = _Parser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="structured JSON output")
    common.add_argument("--driver", default=argparse.SUPPRESS, metavar="NAME", help=DRIVER_HELP)

    p = _Parser(prog="kessel", description="Structured-first computer use for LLM agents.")
    p.add_argument("--json", action="store_true", default=False, help="structured JSON output")
    p.add_argument("--driver", default=None, metavar="NAME", help=DRIVER_HELP)
    p.add_argument("-V", "--version", action="version", version=f"kessel {__version__}")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    sub.add_parser("doctor", parents=[common], help="check the environment")
    sub.add_parser("windows", parents=[common], help="list windows on every workspace")

    s = sub.add_parser("move", parents=[common], help="move a window to a workspace")
    s.add_argument("window")
    s.add_argument("workspace")
    s.add_argument("--follow", action="store_true", help="follow the window to the workspace")

    s = sub.add_parser("focus", parents=[common], help="focus a window")
    s.add_argument("window")

    s = sub.add_parser("inspect", parents=[common], help="list the controls of a window")
    s.add_argument("window", nargs="?")
    s.add_argument("--all", action="store_true", help="include controls not on screen")
    s.add_argument("--max", type=int, default=200, metavar="N", help="maximum elements")
    s.add_argument("--no-visual", action="store_true", help="never fall back to a visual capture")

    for name, help_ in (("press", "activate a control"), ("fill", "write into a field")):
        s = sub.add_parser(name, parents=[common], help=help_)
        s.add_argument("window")
        target = s.add_mutually_exclusive_group(required=True)
        target.add_argument("--index", type=int, metavar="N")
        target.add_argument("--match", metavar="TEXT", help="case-insensitive label substring")
        if name == "fill":
            s.add_argument("text")
            s.add_argument("--submit", action="store_true", help="press Enter after writing")
        s.add_argument("--all", action="store_true", help="include controls not on screen")
        s.add_argument("--confirmed", action="store_true", help="the user confirmed a risky action")
        s.add_argument("--foreground", action="store_true", help="allow real keystrokes/focus changes")

    s = sub.add_parser("keys", parents=[common], help="send a key combo (foreground only)")
    s.add_argument("combo")
    s.add_argument("--window", help="focus this window first (with --foreground)")
    s.add_argument("--foreground", action="store_true", help="allow real keystrokes")
    s.add_argument("--confirmed", action="store_true", help="the user confirmed a risky action")

    s = sub.add_parser("capture", parents=[common], help="PNG of a window or the focused monitor")
    s.add_argument("window", nargs="?")
    s.add_argument("--out", metavar="FILE", help="write the PNG here")
    s.add_argument("--no-som", action="store_true", help="no numbered control labels")

    s = sub.add_parser("click-xy", parents=[common], help="click at global coordinates (foreground)")
    s.add_argument("x", type=float)
    s.add_argument("y", type=float)
    s.add_argument("--button", choices=("left", "right", "middle"), default="left")
    s.add_argument("--count", type=int, default=1, metavar="N")
    s.add_argument("--foreground", action="store_true", help="allow moving the real pointer")

    s = sub.add_parser("scroll", parents=[common], help="mouse wheel (foreground)")
    s.add_argument("direction", choices=("up", "down", "left", "right"))
    s.add_argument("--amount", type=int, default=3, metavar="N")
    s.add_argument("--x", type=float)
    s.add_argument("--y", type=float)
    s.add_argument("--foreground", action="store_true", help="allow moving the real pointer")

    s = sub.add_parser("media", parents=[common], help="MPRIS media status and control")
    s.add_argument("action", nargs="?", default="status", choices=MEDIA_ACTIONS)
    s.add_argument("--player")

    s = sub.add_parser("cdp", parents=[common], help="Chrome DevTools Protocol toggle for browsers (no driver needed)")
    s.add_argument("action", nargs="?", default="status", choices=CDP_ACTIONS)
    s.add_argument("--launch", action="store_true", help="also launch the dedicated browser (on/toggle)")
    s.add_argument("--url", help="URL to open when launching")
    s.add_argument("--keep-open", action="store_true", help="off/toggle: disable CDP but leave the isolated browser open")
    s.add_argument("--port", type=int, metavar="PORT", help="remote debugging port (loopback only)")
    s.add_argument("--browser", metavar="NAME", help="brave, chromium, chrome or an executable name")
    s.add_argument("--profile-dir", metavar="DIR", help="dedicated browser profile directory")

    s = sub.add_parser("serve-stdio", parents=[common], help="per-session NDJSON server on stdin/stdout (agent adapters)")
    s.add_argument("--risk-mode", choices=("enforce", "delegated", "off"), default="enforce")
    s.add_argument("--idle-timeout", type=float, default=0.0, metavar="SECS",
                   help="exit after SECS without a request (<= 0: never)")

    s = sub.add_parser("serve-mcp", parents=[common], help="Model Context Protocol server on stdin/stdout")
    s.add_argument("--risk-mode", choices=("enforce", "delegated", "off"), default="enforce")
    s.add_argument("--idle-timeout", type=float, default=0.0, metavar="SECS",
                   help="exit after SECS without a request (<= 0: until stdin closes)")
    s.add_argument("--tools", default=None, metavar="NAMES",
                   help="comma-separated allowlist of MCP tool names to expose (default: all)")

    s = sub.add_parser("setup", parents=[common], help="wire serve-mcp and the skill into your agent harnesses")
    from kessel.cli.setup_cmd import add_arguments as add_setup_arguments

    add_setup_arguments(s)

    s = sub.add_parser("uninstall", parents=[common], help="remove Kessel from any install method (--purge: zero-trace)")
    from kessel.cli.uninstall_cmd import add_arguments as add_uninstall_arguments

    add_uninstall_arguments(s)
    return p


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _emit_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False))


def _exit_code(res: ActionResult) -> int:
    if res.ok:
        return EXIT_OK
    return EXIT_CONFIRM if res.code == "confirmation_required" else EXIT_ERROR


def _report(res: ActionResult, as_json: bool) -> int:
    if as_json:
        _emit_json(res.to_dict())
    elif res.ok:
        extra = ", ".join(
            f"{k}={v}" for k, v in (("path", res.path), ("effect", res.effect)) if v
        )
        print(f"ok: {res.message or res.action}" + (f" ({extra})" if extra else ""))
    else:
        print(f"error [{res.code or 'failed'}]: {res.message or res.action}", file=sys.stderr)
    return _exit_code(res)


def _fail(action: str, code: str, message: str, as_json: bool) -> int:
    return _report(ActionResult(ok=False, action=action, code=code, message=message), as_json)


def _fmt_rect(rect: Rect | None) -> str:
    if rect is None:
        return "-"
    mon = f"@{rect.monitor}" if rect.monitor else ""
    return f"{rect.x:g},{rect.y:g} {rect.w:g}x{rect.h:g}{mon}"


def _print_snapshot(snap: Snapshot) -> None:
    win = snap.window
    head = f"snapshot_id: {snap.snapshot_id}  mode: {snap.mode}"
    if win:
        head += f"  window: {win.app} — {win.title} ({win.id})"
    print(head)
    if snap.note:
        print(f"note: {snap.note}")
    for e in snap.elements:
        print(f"[{e.index}] {e.role} | {e.label} | {e.value} | {_fmt_rect(e.rect)}")
    if snap.truncated:
        print(f"(truncated: {snap.truncated_hint})" if snap.truncated_hint
              else "(truncated: raise --max to see more)")


# ---------------------------------------------------------------------------
# Element selection
# ---------------------------------------------------------------------------


def select_element(
    elements: list[Element], *, index: int | None = None, match: str | None = None,
    action: str = "press",
) -> tuple[Element | None, str, str]:
    """Return ``(element, error_code, error_message)``.

    ``--match`` is a case-insensitive label substring. Among several hits an exact label
    wins (buttons/links first for press, editable fields first for fill); otherwise ambiguous.
    """
    if index is not None:
        hit = next((e for e in elements if e.index == index), None)
        if hit is None:
            return None, "element_not_found", f"No element with index {index}."
        return hit, "", ""
    needle = (match or "").casefold().strip()
    if not needle:
        return None, "element_not_found", "Empty --match text."
    hits = [e for e in elements if needle in e.label.casefold()]
    if action == "fill" and any(e.attributes.get("editable") for e in hits):
        hits = [e for e in hits if e.attributes.get("editable")]
    if not hits:
        return None, "element_not_found", f"No element label contains {match!r}."
    if len(hits) == 1:
        return hits[0], "", ""
    exact = [e for e in hits if e.label.casefold().strip() == needle]
    if action == "press":
        exact.sort(key=lambda e: e.role not in PREFERRED_PRESS_ROLES)  # stable: keeps tree order
    if exact:
        return exact[0], "", ""
    listing = "; ".join(f"[{e.index}] {e.role} '{e.label}'" for e in hits[:10])
    return None, "ambiguous_match", f"{len(hits)} elements match {match!r}: {listing}. Use --index."


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _cmd_doctor(engine: KesselEngine, args) -> int:
    checks = engine.doctor()
    ok = all(c.ok for c in checks if c.required)
    if args.json:
        _emit_json({"ok": ok, "checks": [c.to_dict() for c in checks]})
    else:
        from kessel.common.doctor import format_doctor

        print(format_doctor(checks))
    return EXIT_OK if ok else EXIT_ERROR


def _cmd_windows(engine: KesselEngine, args) -> int:
    windows = engine.list_windows()
    if args.json:
        _emit_json([w.to_dict() for w in windows])
        return EXIT_OK
    for w in windows:
        mark = "*" if w.focused else " "
        print(f"{mark} ws:{w.workspace:<10} {w.app:<20} pid:{w.pid:<8} {w.title}  [{w.id}]")
    return EXIT_OK


def _cmd_inspect(engine: KesselEngine, args) -> int:
    query = args.window
    if query is not None:
        window = engine.resolve_window(query)
        if window is None:
            return _fail("inspect", "window_not_found", f"No window matches '{query}'.", args.json)
        query = window.id
    snap = engine.inspect(
        query, seen_only=not args.all, max_elements=args.max, fallback_visual=not args.no_visual
    )
    if args.json:
        _emit_json(snap.to_dict())
    else:
        _print_snapshot(snap)
    return EXIT_OK


def _cmd_element(engine: KesselEngine, args) -> int:
    action = args.command
    window = engine.resolve_window(args.window)
    if window is None:  # never fall through to the focused window
        return _fail(action, "window_not_found", f"No window matches '{args.window}'.", args.json)
    snap = engine.inspect(window.id, seen_only=not args.all, fallback_visual=False)
    element, code, message = select_element(
        snap.elements, index=args.index, match=args.match, action=action
    )
    if element is None:
        return _fail(action, code, message, args.json)
    mode = "foreground" if args.foreground else "background"
    if action == "press":
        res = engine.press(
            element.index, token=element.token, snapshot_id=snap.snapshot_id,
            confirmed=args.confirmed, delivery_mode=mode,
        )
    else:
        res = engine.fill(
            element.index, args.text, token=element.token, snapshot_id=snap.snapshot_id,
            submit=args.submit, confirmed=args.confirmed, delivery_mode=mode,
        )
    res.data.setdefault("element", {
        "index": element.index, "role": element.role, "label": element.label,
        "snapshot_id": snap.snapshot_id,
    })
    return _report(res, args.json)


def _cmd_keys(engine: KesselEngine, args) -> int:
    mode = "foreground" if args.foreground else "background"
    if args.window and args.foreground:
        res = engine.focus_window(args.window)
        if not res.ok:
            return _report(res, args.json)
    return _report(engine.keys(args.combo, delivery_mode=mode, confirmed=args.confirmed), args.json)


def _cmd_capture(engine: KesselEngine, args) -> int:
    window = None
    if args.window is not None:
        window = engine.resolve_window(args.window)
        if window is None:
            return _fail("capture", "window_not_found", f"No window matches '{args.window}'.", args.json)
    snap = engine.capture_visual(window.id if window else None, annotate_som=not args.no_som)
    if not snap.image_b64:
        return _fail("capture", "capture_failed", snap.note or "no image captured", args.json)
    png = base64.b64decode(snap.image_b64)
    data = snap.to_dict()
    if args.out:
        try:
            with open(args.out, "wb") as f:
                f.write(png)
        except OSError as e:
            return _fail("capture", "write_failed", f"Cannot write {args.out}: {e}", args.json)
        data["image_b64"] = None  # saved to disk, no need to repeat it
        data["saved_to"] = args.out
    data["png_bytes"] = len(png)
    if args.json:
        _emit_json(data)
    else:
        _print_snapshot(snap)
        print(f"png: {len(png)} bytes, {snap.width}x{snap.height}"
              + (f", saved to {args.out}" if args.out else " (use --out FILE or --json for the data)"))
    return EXIT_OK


def _cmd_click_xy(engine: KesselEngine, args) -> int:
    mode = "foreground" if args.foreground else "background"
    res = engine.click_xy(args.x, args.y, button=args.button, click_count=args.count, delivery_mode=mode)
    return _report(res, args.json)


def _cmd_scroll(engine: KesselEngine, args) -> int:
    mode = "foreground" if args.foreground else "background"
    if (args.x is None) != (args.y is None):
        return _fail("scroll", "usage", "--x and --y must be given together.", args.json)
    res = engine.scroll(args.direction, args.amount, x=args.x, y=args.y, delivery_mode=mode)
    return _report(res, args.json)


def _cmd_media(engine: KesselEngine, args) -> int:
    if args.action != "status":
        return _report(engine.media_control(args.action, args.player), args.json)
    states = engine.media_status()
    if args.player:
        low = args.player.casefold()
        states = [s for s in states if low in s.player.casefold()]
    if args.json:
        _emit_json([s.to_dict() for s in states])
    elif not states:
        print("no MPRIS players")
    else:
        for s in states:
            print(f"{s.player}: {s.status}" + (f" — {s.title}" if s.title else ""))
    return EXIT_OK


def _cdp_error(message: str, as_json: bool) -> int:
    if as_json:
        _emit_json({"ok": False, "code": "cdp_error", "message": message})
    else:
        print(f"error [cdp_error]: {message}", file=sys.stderr)
    return EXIT_ERROR


def _cmd_cdp(args) -> int:
    """Runs before any driver exists: a config read/write plus, at most, one HTTP probe."""
    from kessel.core import cdp as cdp_mod

    action, out = args.action, {}
    try:
        try:
            cfg = cdp_mod.load_cdp_config()
        except cdp_mod.CdpError:
            if action not in ("on", "off", "toggle"):
                raise
            cfg = cdp_mod.CdpConfig()  # a rejected config is replaced by a safe one when the user rewrites it
        overrides = args.port is not None or args.browser or args.profile_dir
        if args.port is not None:
            cfg.port = args.port
        if args.browser:
            cfg.browser = args.browser
        if args.profile_dir:
            cfg.profile_dir = str(cdp_mod.validate_profile_dir(args.profile_dir))
        if overrides:
            cdp_mod._validate_port(cfg.port)
        if action == "on":
            cfg.enabled = True
        elif action == "off":
            cfg.enabled = False
        elif action == "toggle":
            cfg.enabled = not cfg.enabled
        persist = action in ("on", "off", "toggle") or (action == "launch" and overrides)
        if persist:
            cdp_mod.save_cdp_config(cfg)
        if action in ("off", "toggle") and not cfg.enabled and not args.keep_open:
            out["close"] = cdp_mod.close_cdp_browser(cfg)
        should_launch = action == "launch" or (args.launch and action in ("on", "toggle") and cfg.enabled)
        if should_launch:
            out["launch"] = cdp_mod.launch_cdp_browser(cfg, url=args.url)
        client = cdp_mod.CdpClient(config=cfg)
        status = client.status(probe_when_disabled=action == "launch")
    except cdp_mod.CdpError as e:  # includes CdpSecurityError
        return _cdp_error(str(e), args.json)
    launch, close = out.get("launch"), out.get("close")
    ok = (launch is None or bool(launch.get("ok"))) and (close is None or bool(close.get("ok")))
    if args.json:
        _emit_json({"ok": ok, **status, **({"launch": launch} if launch else {}), **({"close": close} if close else {})})
    else:
        state = "enabled" if status["enabled"] else "disabled"
        reach = f"reachable, {status['tabs']} tabs" if status["reachable"] else "not reachable"
        print(f"cdp: {state} ({status['host']}:{status['port']}, {reach}; browser={status['browser']})")
        if launch:
            if launch.get("ok"):
                print("launch: already running" if launch.get("already_running")
                      else f"launch: started {launch.get('browser')} (pid={launch.get('pid', '?')})")
            else:
                print(f"error [{launch.get('code', 'launch_failed')}]: {launch.get('message', '')}", file=sys.stderr)
        if close:
            if close.get("closed"):
                print(f"close: isolated browser closed ({close.get('method')})")
            elif close.get("ok"):
                print("close: isolated browser was not running")
            else:
                print(f"error [close_failed]: isolated browser still running (pids {close.get('remaining')})",
                      file=sys.stderr)
    return EXIT_OK if ok else EXIT_ERROR


COMMANDS = {
    "doctor": _cmd_doctor,
    "windows": _cmd_windows,
    "move": lambda e, a: _report(e.move_window(a.window, a.workspace, follow=a.follow), a.json),
    "focus": lambda e, a: _report(e.focus_window(a.window), a.json),
    "inspect": _cmd_inspect,
    "press": _cmd_element,
    "fill": _cmd_element,
    "keys": _cmd_keys,
    "capture": _cmd_capture,
    "click-xy": _cmd_click_xy,
    "scroll": _cmd_scroll,
    "media": _cmd_media,
}


def _default_engine(driver_spec: str | None = None) -> KesselEngine:
    from kessel.cli.stdio_server import load_driver

    return KesselEngine(load_driver(driver_spec))


def main(argv: list[str] | None = None, *, engine: KesselEngine | None = None) -> int:
    from kessel.cli.stdio_server import configure_utf8_stdio

    configure_utf8_stdio()
    argv = sys.argv[1:] if argv is None else argv
    try:
        args = build_parser().parse_args(argv)
    except UsageError as e:
        print(e, file=sys.stderr)
        return EXIT_ERROR
    except SystemExit as e:  # --help / --version
        return e.code if isinstance(e.code, int) else EXIT_OK
    try:
        if args.command == "cdp":
            return _cmd_cdp(args)
        if args.command == "setup":
            from kessel.cli.setup_cmd import run_setup

            return run_setup(args)
        if args.command == "uninstall":
            from kessel.cli.uninstall_cmd import run_uninstall

            return run_uninstall(args)
        if args.command == "serve-stdio":
            from kessel.cli.stdio_server import serve

            return serve(engine=engine, risk_mode=args.risk_mode, driver_spec=args.driver,
                         idle_timeout=args.idle_timeout)
        if args.command == "serve-mcp":
            from kessel.adapters.mcp.server import serve as serve_mcp

            kwargs: dict[str, Any] = dict(engine=engine, risk_mode=args.risk_mode,
                                          driver_spec=args.driver, idle_timeout=args.idle_timeout)
            if args.tools:
                kwargs["allowed_tools"] = [t.strip() for t in args.tools.split(",") if t.strip()]
            return serve_mcp(**kwargs)
        return COMMANDS[args.command](engine or _default_engine(args.driver), args)
    except Exception as e:  # one-shot CLI: report, never dump a traceback at an agent
        return _fail(args.command, "error", f"{type(e).__name__}: {e}", args.json)


if __name__ == "__main__":
    sys.exit(main())
