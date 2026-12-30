#!/usr/bin/env python3
"""Kessel installer: pure Python stdlib, no sudo, no network beyond what pip/uv does.

On a terminal it runs an interactive wizard (Auto or Manual, OCR languages, harness picker, optional
Omarchy bar widget) and prints a summary before touching anything. Every flag below also works
non-interactively:

    python3 install.py [--yes] [--manual] [--dry-run] [--harness NAME]... [--ocr-lang ISO3]...
                       [--no-deps] [--with-omarchy-plugin | --no-omarchy-plugin]
                       [--uninstall] [--purge] [--venv-dir PATH] [--bin-dir PATH]
                       [--data-dir PATH] [--config-dir PATH]

Every command it runs is printed first (`$ ...`). Nothing is piped from the network into a shell.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import textwrap
import time
import tomllib
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

from kessel.adapters.omarchy.install import PLUGIN_ID  # noqa: E402
from kessel.cli import setup_cmd  # noqa: E402  (stdlib-only: the same detection `kessel setup` uses)

SYSTEM_PYTHON = "/usr/bin/python3"
LINKS = ("kessel", "kessel-omarchy-install")
# Names printed by `omarchy-default-agent` that map to a differently named Kessel harness.
AGENT_ALIASES = {"agy": "antigravity"}


class Abort(Exception):
    """The user declined or interrupted before anything (more) was changed."""


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Install Kessel into a private venv and wire your harnesses. "
                                            "On a terminal this starts an interactive wizard.")
    p.add_argument("-y", "--yes", action="store_true", help="Auto mode, no prompts")
    p.add_argument("--manual", action="store_true", help="show every command and ask [Y/n] before running it")
    p.add_argument("--dry-run", action="store_true", help="print every planned action, change nothing")
    p.add_argument("--harness", action="append", default=[], choices=setup_cmd.HARNESSES, metavar="NAME",
                   help=f"wire only this harness (repeatable: {', '.join(setup_cmd.HARNESSES)})")
    p.add_argument("--ocr-lang", action="append", default=[], metavar="ISO3",
                   help="extra tesseract-data-<ISO3> package (repeatable; $LANG and eng are automatic)")
    p.add_argument("--no-deps", action="store_true", help="do not install missing system packages")
    plugin = p.add_mutually_exclusive_group()
    plugin.add_argument("--with-omarchy-plugin", dest="plugin", action="store_const", const=True, default=None,
                        help="also install the Omarchy bar widget and Wayland overlay")
    plugin.add_argument("--no-omarchy-plugin", dest="plugin", action="store_const", const=False,
                        help="do not install the Omarchy bar widget")
    p.add_argument("--uninstall", action="store_true",
                   help="Uninstall (Lite): unwire harnesses, remove the bar widget, symlinks and venv; keeps user data and backups")
    p.add_argument("--purge", action="store_true",
                   help="Zero-trace: --uninstall plus ~/.config/kessel, ~/.local/share/kessel (engram.db, "
                        "brave-cdp-profile, src), the overlay socket and Kessel's *.kessel.bak backups (implies --uninstall)")
    p.add_argument("--venv-dir", type=Path, default=Path.home() / ".local/share/kessel/venv", help="(testing)")
    p.add_argument("--bin-dir", type=Path, default=Path.home() / ".local/bin", help="(testing)")
    p.add_argument("--data-dir", type=Path, default=None, help="Kessel data dir (default: $XDG_DATA_HOME/kessel)")
    p.add_argument("--config-dir", type=Path, default=None, help="Kessel config dir (default: $XDG_CONFIG_HOME/kessel)")
    args = p.parse_args(argv)
    if args.purge:
        args.uninstall = True
    resolved: list[str] = []
    bad: list[str] = []
    for lang in args.ocr_lang:
        code = resolve_ocr_lang(lang)
        if code is None:
            bad.append(lang)
        elif code not in resolved:
            resolved.append(code)
    if bad:
        p.error(f"unknown --ocr-lang {', '.join(map(repr, bad))} (try e.g. french, german, spanish, or deu)")
    args.ocr_lang = resolved
    return args


# ---------------------------------------------------------------------------
# Terminal helpers
# ---------------------------------------------------------------------------


def is_tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


BANNER_ROWS: tuple[tuple[str, str], ...] = (
    ("███╗   ███╗", ""),
    ("███║  ███╔╝", ""),
    ("███║ ███╔╝ ", "███████╗███████╗███████╗███████╗██╗"),
    ("███████╔╝  ", "██╔════╝██╔════╝██╔════╝██╔════╝██║"),
    ("███╔═███╗  ", "█████╗  ███████╗███████╗█████╗  ██║"),
    ("███║  ███╗ ", "██╔══╝  ╚════██║╚════██║██╔══╝  ██║"),
    ("███║   ███╗", "███████╗███████║███████║███████╗███████╗"),
    ("╚══╝    ╚═╝", "╚══════╝╚══════╝╚══════╝╚══════╝╚══════╝"),
)


def _omarchy_accent_ansi(env: dict[str, str]) -> str:
    """Return bold truecolor ANSI for Omarchy's active theme `accent`, or fallback cyan."""
    home = Path(env.get("HOME", str(Path.home())))
    state = Path(env.get("XDG_STATE_HOME", str(home / ".local" / "state")))
    cfg = Path(env.get("XDG_CONFIG_HOME", str(home / ".config")))
    for path in (
        state / "omarchy" / "current" / "theme" / "colors.toml",
        cfg / "omarchy" / "current" / "theme" / "colors.toml",
    ):
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
            hx = str(data.get("accent", "")).strip().lstrip("#")
            if len(hx) == 6:
                r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
                return f"\033[1;38;2;{r};{g};{b}m"
        except (OSError, ValueError, tomllib.TOMLDecodeError):
            continue
    return "\033[1;36m"


def _accent(env: dict[str, str]) -> str:
    return _omarchy_accent_ansi(env) if (sys.stdout.isatty() and not env.get("NO_COLOR")) else ""


def print_banner(env: dict[str, str]) -> None:
    use_color = sys.stdout.isatty() and not env.get("NO_COLOR")
    accent = _accent(env)
    bold = "\033[1m" if use_color else ""
    dim = "\033[2m" if use_color else ""
    reset = "\033[0m" if use_color else ""
    print()
    for big_k, rest in BANNER_ROWS:
        print(f"  {accent}{big_k}{reset}{bold}{rest}{reset}")
    print(f"             {dim}━━━ structured-first · 0 MB idle · v1.0.1 ━━━{reset}\n")


def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError as exc:
        raise Abort from exc


def confirm(prompt: str, default: bool = True) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    while True:
        answer = ask(f"{prompt} {hint} ").lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("  Please answer y or n.")


def make_context(env: dict[str, str]) -> setup_cmd.Context:
    home = Path(env.get("HOME") or Path.home())
    xdg = env.get("XDG_CONFIG_HOME")
    return setup_cmd.Context(
        home=home, config_home=Path(xdg) if xdg else home / ".config", env=env,
        which=lambda name: shutil.which(name),
        run=lambda *a, **k: subprocess.run(*a, **k),
    )


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------


def omarchy_default_agent(ctx: setup_cmd.Context) -> str | None:
    """The Omarchy default agent as a Kessel harness name, or None when unset/unknown/not on Omarchy."""
    name = ""
    if ctx.which("omarchy-default-agent"):
        try:
            res = ctx.run(["omarchy-default-agent"], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=False)
            name = (res.stdout or "").strip()
        except OSError:
            name = ""
    if not name:
        name = ctx.env.get("OMARCHY_DEFAULT_AGENT", "").strip()
    if not name:
        try:
            name = (ctx.config_home / "omarchy" / "defaults" / "agent").read_text(encoding="utf-8").strip()
        except OSError:
            name = ""
    name = AGENT_ALIASES.get(name, name)
    return name if name in setup_cmd.HARNESSES else None


def on_omarchy(ctx: setup_cmd.Context) -> bool:
    return bool(ctx.which("omarchy"))


# ---------------------------------------------------------------------------
# Wizard
# ---------------------------------------------------------------------------


@dataclass
class Plan:
    manual: bool = False
    ocr_langs: list[str] | None = None
    harnesses: list[str] | None = None  # None: let `kessel setup` wire every detected harness
    plugin: bool = False


def choose_mode() -> bool:
    """Returns True for Manual."""
    print("\nStep 1/4 - Mode")
    print("  [1] Auto (recommended): venv, symlinks, missing Arch packages, harnesses, `kessel doctor`")
    print("  [2] Manual (step-by-step): see the exact command before every step and confirm each one")
    while True:
        answer = ask("Choose [1/2] (Enter = 1): ")
        if answer in ("", "1"):
            return False
        if answer == "2":
            return True
        print("  Please enter 1 or 2.")


# Natural-language names (English, Spanish, native) and ISO-639-1 codes -> tesseract-data-<code>
OCR_LANG_NAMES: dict[str, str] = {
    "english": "eng", "ingles": "eng", "en": "eng",
    "spanish": "spa", "espanol": "spa", "castellano": "spa", "es": "spa",
    "german": "deu", "aleman": "deu", "deutsch": "deu", "de": "deu",
    "french": "fra", "frances": "fra", "francais": "fra", "fr": "fra",
    "portuguese": "por", "portugues": "por", "pt": "por",
    "italian": "ita", "italiano": "ita", "it": "ita",
    "dutch": "nld", "holandes": "nld", "neerlandes": "nld", "nederlands": "nld", "nl": "nld",
    "polish": "pol", "polaco": "pol", "polski": "pol", "pl": "pol",
    "russian": "rus", "ruso": "rus", "ru": "rus",
    "japanese": "jpn", "japones": "jpn", "ja": "jpn",
    "korean": "kor", "coreano": "kor", "ko": "kor",
    "chinese": "chi_sim", "chino": "chi_sim", "zh": "chi_sim",
    "mandarin": "chi_sim", "cantonese": "chi_tra",
    "arabic": "ara", "arabe": "ara", "ar": "ara",
    "turkish": "tur", "turco": "tur", "tr": "tur",
    "swedish": "swe", "sueco": "swe", "svenska": "swe", "sv": "swe",
    "norwegian": "nor", "noruego": "nor", "norsk": "nor", "no": "nor", "nb": "nor",
    "danish": "dan", "danes": "dan", "dansk": "dan", "da": "dan",
    "finnish": "fin", "finlandes": "fin", "suomi": "fin", "fi": "fin",
    "czech": "ces", "checo": "ces", "cestina": "ces", "cs": "ces",
    "ukrainian": "ukr", "ucraniano": "ukr", "uk": "ukr",
    "catalan": "cat", "catala": "cat", "ca": "cat",
    "galician": "glg", "gallego": "glg", "galego": "glg", "gl": "glg",
    "basque": "eus", "euskera": "eus", "vasco": "eus", "eu": "eus",
    "greek": "ell", "griego": "ell", "el": "ell",
    "hebrew": "heb", "hebreo": "heb", "he": "heb",
    "hindi": "hin", "hi": "hin",
    "vietnamese": "vie", "vietnamita": "vie", "vi": "vie",
    "thai": "tha", "tailandes": "tha", "th": "tha",
    "indonesian": "ind", "indonesio": "ind", "id": "ind",
    "romanian": "ron", "rumano": "ron", "ro": "ron",
    "hungarian": "hun", "hungaro": "hun", "magyar": "hun", "hu": "hun",
}


def resolve_ocr_lang(raw: str) -> str | None:
    """Resolve a natural language name ('german', 'alemán'), 2-letter code ('de'), or tesseract code ('deu')."""
    norm = unicodedata.normalize("NFKD", raw.strip().lower())
    norm = "".join(ch for ch in norm if not unicodedata.combining(ch))
    if norm in OCR_LANG_NAMES:
        return OCR_LANG_NAMES[norm]
    if setup_cmd.OCR_LANG_RE.fullmatch(norm):
        return norm
    return None


def choose_ocr_langs(ctx: setup_cmd.Context) -> list[str]:
    print("\nStep 2/4 - OCR languages")
    detected = setup_cmd.detect_ocr_lang(ctx.env)
    base = f"{detected} + eng" if detected and detected != "eng" else "eng"
    print(f"  Detected from $LANG: {base} (packages tesseract-data-<code>)")
    while True:
        raw = ask("  Additional languages, e.g. `french, german, japanese` (Enter = keep defaults): ")
        tokens = raw.replace(",", " ").split()
        langs: list[str] = []
        bad: list[str] = []
        for tok in tokens:
            code = resolve_ocr_lang(tok)
            if code is None:
                bad.append(tok)
            elif code not in langs:
                langs.append(code)
        if not bad:
            if langs:
                print(f"  -> {', '.join(f'tesseract-data-{c}' for c in langs)}")
            return langs
        print(f"  Unknown language(s): {', '.join(bad)} (try e.g. french, german, spanish, or a tesseract code like deu)")


def choose_harnesses(ctx: setup_cmd.Context) -> list[str]:
    print("\nStep 3/4 - Agent harnesses")
    found = setup_cmd.detect_harnesses(ctx)
    if not found:
        print("  No supported harness detected (claude, opencode, codex, antigravity, hermes); skipping.")
        return []
    default = omarchy_default_agent(ctx)
    default = default if default in found else None
    for i, name in enumerate(found, 1):
        print(f"  [{i}] {name}{' (Omarchy default)' if name == default else ''}")
    hint = f"Enter = {default}, " if default else "Enter = all, "
    while True:
        answer = ask(f"  Install on: {hint}`all`, numbers like `1,2`, or `none`: ").lower()
        if not answer:
            return [default] if default else list(found)
        if answer == "all":
            return list(found)
        if answer == "none":
            return []
        picks = answer.replace(",", " ").split()
        if all(x.isdigit() and 1 <= int(x) <= len(found) for x in picks):
            return [found[int(x) - 1] for x in dict.fromkeys(picks)]
        print(f"  Please enter `all`, `none`, or numbers between 1 and {len(found)}.")


def _ansi(code: str, env: dict[str, str]) -> str:
    return code if (sys.stdout.isatty() and not env.get("NO_COLOR")) else ""


def confirm_badge(label: str, value: str, env: dict[str, str]) -> None:
    """Brief animated check on a real TTY; plain single line when piped/tested."""
    accent = _accent(env)
    bold = _ansi("\033[1m", env)
    dim = _ansi("\033[2m", env)
    reset = _ansi("\033[0m", env)
    if sys.stdout.isatty():
        for frame in ("⠋", "⠙", "⠸"):
            sys.stdout.write(f"\r  {accent}{frame}{reset} {dim}{label}:{reset} {bold}{value}{reset}")
            sys.stdout.flush()
            time.sleep(0.035)
        sys.stdout.write(f"\r  {accent}✓{reset} {dim}{label}:{reset} {bold}{value}{reset}\n")
        sys.stdout.flush()
    else:
        print(f"  ✓ {label}: {value}")


def summarize(args, plan: Plan, ctx: setup_cmd.Context) -> None:
    langs = setup_cmd.wanted_packages(ctx.env, plan.ocr_langs or [])
    cols = max(56, min(shutil.get_terminal_size((88, 24)).columns, 100))
    accent = _accent(ctx.env)
    bold = _ansi("\033[1m", ctx.env)
    dim = _ansi("\033[2m", ctx.env)
    reset = _ansi("\033[0m", ctx.env)

    label_w = 12  # fits "Bar widget:" (11) + 1 space
    inner_w = cols - 4  # between "│ " and " │"
    val_w = max(24, inner_w - label_w)

    rows: list[tuple[str, list[str]]] = [
        ("Mode", ["Manual (confirm every step)" if plan.manual else "Auto"]),
        ("Venv", [str(args.venv_dir)]),
        ("Symlinks", [str(args.bin_dir / n) for n in LINKS]),
        ("Packages", ["skipped (--no-deps)"] if args.no_deps else [
            f"missing ones of {', '.join(langs)} via `omarchy pkg add` (Omarchy only)"
        ]),
        ("Harnesses", ["every detected one"] if plan.harnesses is None else [
            f"{', '.join(plan.harnesses) or 'none'} (configs backed up as <file>.kessel.bak)"
        ]),
        ("Bar widget", ["yes (kessel-omarchy-install)" if plan.plugin else "no"]),
    ]

    wrapped_rows: list[tuple[str, list[str]]] = []
    for label, parts in rows:
        lines: list[str] = []
        for part in parts:
            lines.extend(textwrap.wrap(part, width=val_w, break_long_words=False, break_on_hyphens=False) or [part])
        wrapped_rows.append((label, lines))

    # Expand box width if an unbroken path exceeds val_w so the right border stays perfectly straight.
    max_val = max((len(line) for _, lines in wrapped_rows for line in lines), default=0)
    if max_val > val_w:
        val_w = max_val
        inner_w = label_w + val_w
        cols = inner_w + 4

    title = " Summary - nothing has been changed yet "
    right_rule = max(1, cols - 3 - len(title))
    print(f"\n{accent}╭─{reset}{bold}{title}{reset}{accent}{'─' * right_rule}╮{reset}")
    for label, lines in wrapped_rows:
        tag = f"{label + ':':<{label_w}}"
        for idx, line in enumerate(lines):
            pad = " " * (val_w - len(line))
            if idx == 0:
                print(f"{accent}│{reset} {dim}{tag}{reset}{line}{pad} {accent}│{reset}")
            else:
                print(f"{accent}│{reset} {' ' * label_w}{line}{pad} {accent}│{reset}")
        if sys.stdout.isatty():
            sys.stdout.flush()
            time.sleep(0.035)
    print(f"{accent}╰{'─' * (cols - 2)}╯{reset}")


def run_wizard(args, ctx: setup_cmd.Context) -> Plan:
    print("Kessel installer - pure Python stdlib; every command is shown before it runs.")
    print("Press Ctrl+C at any time to abort.")
    manual = args.manual or choose_mode()
    if not args.manual:
        confirm_badge("Mode", "Manual (step-by-step)" if manual else "Auto", ctx.env)
    if args.no_deps or args.ocr_lang:
        langs = list(args.ocr_lang)
    else:
        langs = choose_ocr_langs(ctx)
        detected = setup_cmd.detect_ocr_lang(ctx.env)
        shown = [c for c in dict.fromkeys([*([] if not detected else [detected]), "eng", *langs])]
        confirm_badge("OCR", ", ".join(shown), ctx.env)
    harnesses = args.harness if args.harness else choose_harnesses(ctx)
    if not args.harness:
        confirm_badge("Harnesses", ", ".join(harnesses) or "none", ctx.env)
    plugin = args.plugin
    if plugin is None:
        plugin = False
        if on_omarchy(ctx):
            print("\nStep 4/4 - Omarchy bar widget")
            plugin = confirm("  Also install the Omarchy bar widget + passive Wayland overlay "
                             "(kessel-omarchy-install)?", default=False)
            confirm_badge("Bar widget", "yes" if plugin else "no", ctx.env)
    plan = Plan(manual=manual, ocr_langs=langs, harnesses=harnesses, plugin=plugin)
    summarize(args, plan, ctx)
    if not confirm("\nProceed?"):
        raise Abort
    return plan


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


@dataclass
class Step:
    label: str
    shown: str
    fn: Callable[[], None] | None = None  # None: informational only


def cmd_step(label: str, cmd: list[str], *, quiet_stdin: bool = False) -> Step:
    kwargs = {"stdin": subprocess.DEVNULL} if quiet_stdin else {}
    return Step(label, " ".join(cmd), lambda: subprocess.run(cmd, check=True, **kwargs))


def link_step(venv: Path, bin_dir: Path, name: str) -> Step:
    src, dst = venv / "bin" / name, bin_dir / name

    def link() -> None:
        bin_dir.mkdir(parents=True, exist_ok=True)
        dst.unlink(missing_ok=True)
        dst.symlink_to(src)

    return Step(f"Symlink {name}", f"mkdir -p {bin_dir} && ln -sf {src} {dst}", link)


def remove_step(label: str, path: Path, *, tree: bool = False) -> Step:
    def remove() -> None:
        if tree:
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)

    return Step(label, f"rm {'-r ' if tree else ''}{path}", remove)


def data_dir_of(args, ctx: setup_cmd.Context) -> Path:
    xdg = ctx.env.get("XDG_DATA_HOME")
    return args.data_dir or (Path(xdg) if xdg else ctx.home / ".local" / "share") / "kessel"


def keep_installer_copy(args, ctx: setup_cmd.Context) -> Callable[[], None]:
    """Best-effort, silent: the `--purge` fallback when the clone is elsewhere (`kessel uninstall` is the primary route)."""
    src, dst = Path(__file__).resolve(), data_dir_of(args, ctx) / "install.py"

    def copy() -> None:
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src != dst.resolve():
                shutil.copy2(src, dst)
        except OSError:
            pass

    return copy


def with_installer_copy(step: Step, copy: Callable[[], None]) -> Step:
    """Run ``step`` then ``copy`` as one step, so --manual gains no extra prompt."""
    run = step.fn

    def both() -> None:
        if run:
            run()
        copy()

    return Step(step.label, step.shown, both)


def setup_args(harnesses: list[str] | None, *extra: str) -> list[str]:
    cmd = ["setup", *extra]
    for name in harnesses or []:
        cmd += ["--harness", name]
    return cmd


def install_steps(args, plan: Plan, ctx: setup_cmd.Context) -> list[Step]:
    venv, bin_dir = args.venv_dir, args.bin_dir
    python, kessel = venv / "bin" / "python", venv / "bin" / "kessel"
    have_uv = bool(ctx.which("uv"))
    steps: list[Step] = []

    if (venv / "pyvenv.cfg").exists():
        print(f"= reusing venv {venv}")
    elif have_uv:
        steps.append(cmd_step("Create the venv (uv)", ["uv", "venv", "--system-site-packages",
                                                       "--python", SYSTEM_PYTHON, str(venv)]))
    else:
        steps.append(cmd_step("Create the venv (python3 -m venv)",
                              [SYSTEM_PYTHON, "-m", "venv", "--system-site-packages", str(venv)]))
    if have_uv:
        steps.append(cmd_step("Install Kessel into the venv", ["uv", "pip", "install", "--python", str(python), str(REPO)]))
    else:
        steps.append(cmd_step("Install Kessel into the venv", [str(venv / "bin" / "pip"), "install", str(REPO)]))
    steps[-1] = with_installer_copy(steps[-1], keep_installer_copy(args, ctx))
    steps += [link_step(venv, bin_dir, name) for name in LINKS]

    if args.no_deps:
        print("= --no-deps: not installing system packages")
    elif not setup_cmd.is_omarchy(ctx):
        print("= not on Omarchy: not installing system packages (see the README for the list)")
    else:
        wanted = setup_cmd.wanted_packages(ctx.env, plan.ocr_langs or [])
        missing = setup_cmd.missing_packages(ctx, wanted)
        if not missing:
            print("= Omarchy packages: all present")
        elif plan.manual:
            steps += [cmd_step(f"Install package {pkg}", ["omarchy", "pkg", "add", pkg]) for pkg in missing]
        else:
            steps.append(cmd_step("Install missing Arch packages", ["omarchy", "pkg", "add", *missing]))

    # The installer already handled packages; keep `kessel setup` from prompting about them again.
    if plan.harnesses is None:
        steps.append(cmd_step("Wire every detected harness", [str(kessel), *setup_args(None)], quiet_stdin=True))
    elif plan.manual:
        steps += [cmd_step(f"Wire {name} (backup: <file>.kessel.bak)", [str(kessel), *setup_args([name])], quiet_stdin=True)
                  for name in plan.harnesses]
    elif plan.harnesses:
        steps.append(cmd_step("Wire the chosen harnesses (backup: <file>.kessel.bak)",
                              [str(kessel), *setup_args(plan.harnesses)], quiet_stdin=True))

    if plan.plugin:
        steps.append(cmd_step("Install the Omarchy bar widget + Wayland overlay",
                              [str(venv / "bin" / "kessel-omarchy-install")]))
    if args.dry_run:
        print("= dry run: skipping `kessel doctor`")
    else:
        steps.append(cmd_step("Check the install", [str(kessel), "doctor"]))
    return steps


def uninstall_steps(args, ctx: setup_cmd.Context) -> list[Step]:
    venv, bin_dir = args.venv_dir, args.bin_dir
    kessel = venv / "bin" / "kessel"
    plugin_bin = venv / "bin" / "kessel-omarchy-install"
    plugin_dir = ctx.config_home / "omarchy" / "plugins" / PLUGIN_ID
    steps: list[Step] = []
    if plugin_dir.exists() and (plugin_bin.exists() or args.dry_run):
        steps.append(cmd_step("Remove the Omarchy bar widget", [str(plugin_bin), "--uninstall"]))
    if kessel.exists() or args.dry_run:
        steps.append(cmd_step("Unwire harnesses", [str(kessel), "setup", "--uninstall"], quiet_stdin=True))
    steps += [remove_step(f"Remove symlink {name}", bin_dir / name) for name in LINKS]
    steps.append(remove_step("Remove the venv", venv, tree=True))
    return steps


def purge_steps(args, ctx: setup_cmd.Context) -> list[Step]:
    """Everything Lite keeps. The data dir goes last: it may contain this very script (src/install.py)."""
    env = ctx.env
    data_dir = data_dir_of(args, ctx)
    config_dir = args.config_dir or ctx.config_home / "kessel"
    for path in (data_dir, config_dir):
        if path.resolve() in (Path("/"), ctx.home.resolve(), *ctx.home.resolve().parents):
            raise SystemExit(f"error: refusing to purge {path}")
    steps: list[Step] = []
    runtime = env.get("XDG_RUNTIME_DIR")
    if runtime:
        steps.append(remove_step("Remove the stale overlay socket", Path(runtime) / "kessel-overlay.sock"))
    for h in setup_cmd.harness_table(ctx).values():
        for bak in sorted(h.config.parent.glob(h.config.name + ".kessel.bak*")):
            steps.append(remove_step(f"Remove {h.name} backup", bak))
    steps.append(remove_step("Remove the Kessel config", config_dir, tree=True))
    steps.append(remove_step("Remove the Kessel data (engram.db, brave-cdp-profile, venv, src)", data_dir, tree=True))
    return steps


def execute(steps: list[Step], *, dry_run: bool, manual: bool) -> None:
    total = len(steps)
    for i, step in enumerate(steps, 1):
        print(f"\n[{i}/{total}] {step.label}")
        print(f"  $ {step.shown}")
        if dry_run:
            continue
        if manual and not confirm("  Run this step?"):
            print("  skipped")
            continue
        if step.fn:
            step.fn()
    if dry_run:
        print("\nDry run: nothing was changed.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv=None, env: dict[str, str] | None = None) -> int:
    args = parse_args(argv)
    ctx = make_context(dict(os.environ if env is None else env))
    interactive = is_tty() and not (args.yes or args.dry_run or args.uninstall)
    print_banner(ctx.env)
    try:
        if args.uninstall:
            steps = uninstall_steps(args, ctx)
            if args.purge:
                steps += purge_steps(args, ctx)
            execute(steps, dry_run=args.dry_run, manual=args.manual)
            if args.purge:
                ocr = " ".join(p for p in setup_cmd.wanted_packages(ctx.env, []) if p.startswith("tesseract"))
                print("\nPurged: no Kessel files remain. OS packages were never touched; to also drop the optional OCR "
                      f"packages (only if nothing else uses them):\n  omarchy pkg drop {ocr}")
            else:
                print("\nKept your data (~/.config/kessel, engram.db, brave-cdp-profile, src) and *.kessel.bak "
                      "backups; run with --purge to remove everything.")
            return 0
        if interactive:
            plan = run_wizard(args, ctx)
        else:
            plan = Plan(manual=args.manual, ocr_langs=list(args.ocr_lang), plugin=bool(args.plugin),
                        harnesses=list(args.harness) or None)
        execute(install_steps(args, plan, ctx), dry_run=args.dry_run, manual=plan.manual)
        if not args.dry_run:
            print("\nTip: for fast, isolated browser automation (0 screenshots, personal tabs untouched), "
                  "click the Kessel icon in your Omarchy bar or run `kessel cdp on`.")
    except (KeyboardInterrupt, Abort):
        print("\nAborted.", file=sys.stderr)
        return 130
    except subprocess.CalledProcessError as exc:
        print(f"error: command failed with exit code {exc.returncode}", file=sys.stderr)
        return exc.returncode or 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
