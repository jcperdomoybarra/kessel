"""``kessel setup``: wire ``kessel serve-mcp`` and the Kessel skill into the installed agent harnesses.

Pure standard library. It only ever touches files under ``$HOME`` / ``$XDG_CONFIG_HOME``:

* an MCP entry in the config of every detected harness (``claude``, ``opencode``, ``codex``,
  ``antigravity``, ``hermes``) and ``SKILL.md`` in its skills directory;
* on Omarchy, the optional official Arch packages (``omarchy pkg add``), but only with ``--install-deps``
  or an explicit ``[y/N]`` answer on a terminal, never in ``--dry-run``.

Every modified config is backed up first (``<file>.kessel.bak``) and written atomically; everything the
user already had in it is kept. ``--uninstall`` removes only what this command added.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TextIO

HARNESSES = ("claude", "opencode", "codex", "antigravity", "hermes")
SERVER_NAME = "kessel"
# Lean surface: four tools keep the harness prompt small and the tool choice unambiguous for voice prompts.
LEAN_TOOLS = "kessel_run,kessel_windows,kessel_media,kessel_doctor"
SERVER_COMMAND = ["kessel", "serve-mcp", "--tools", LEAN_TOOLS]
SKILL_SOURCE = Path(__file__).resolve().parents[1] / "adapters" / "antigravity" / "skills" / "kessel" / "SKILL.md"

BASE_PACKAGES = ("python-gobject", "python-pillow", "python-numpy", "tesseract", "tesseract-data-eng")
OCR_LANG_RE = re.compile(r"^[a-z]{2,4}(_[a-z]{3,4})?$")
# ISO-639-1 prefix of $LANG -> tesseract language code (tesseract-data-<code> on Arch).
LANG_TO_TESSERACT = {
    "es": "spa", "fr": "fra", "de": "deu", "pt": "por", "it": "ita", "nl": "nld", "pl": "pol",
    "ru": "rus", "ja": "jpn", "ko": "kor", "zh": "chi_sim", "sv": "swe", "da": "dan", "fi": "fin",
    "no": "nor", "nb": "nor", "nn": "nor", "cs": "ces", "tr": "tur", "uk": "ukr", "ca": "cat",
    "gl": "glg", "eu": "eus", "ar": "ara", "bg": "bul", "el": "ell", "he": "heb", "hi": "hin",
    "hr": "hrv", "hu": "hun", "id": "ind", "is": "isl", "lt": "lit", "lv": "lav", "ro": "ron",
    "sk": "slk", "sl": "slv", "sr": "srp", "th": "tha", "vi": "vie", "et": "est", "fa": "fas",
}

MARK_BEGIN = "# >>> kessel (managed by `kessel setup`) >>>"
MARK_END = "# <<< kessel <<<"

EXIT_OK, EXIT_ERROR = 0, 1

WINDOWS_TESSERACT_WINGET = "winget install UB-Mannheim.TesseractOCR"
WINDOWS_VCREDIST_WINGET = "winget install Microsoft.VCRedist.2015+.x64"
WINDOWS_PIP_EXTRA = 'pip install -e ".[windows]"'
TESSDATA_FAST_URL = "https://github.com/tesseract-ocr/tessdata_fast/raw/main/{lang}.traineddata"


def is_windows(platform: str | None = None) -> bool:
    plat = str(sys.platform if platform is None else platform).lower()
    return plat in ("win32", "nt", "windows") or plat.startswith("win")


def env_value(env: dict[str, str], key: str) -> str:
    """Case-insensitive environment lookup (Windows keys such as ``ProgramFiles`` vary in case)."""
    if key in env:
        return str(env.get(key) or "")
    wanted = key.casefold()
    for name, value in env.items():
        if str(name).casefold() == wanted:
            return str(value or "")
    return ""


class SetupError(Exception):
    """A precondition failed for one harness; its files are left untouched."""


@dataclass
class Context:
    home: Path
    config_home: Path
    env: dict[str, str]
    which: Callable[[str], str | None] = shutil.which
    run: Callable[..., Any] = subprocess.run
    input_fn: Callable[[str], str] = input
    is_tty: Callable[[], bool] = lambda: sys.stdin.isatty() and sys.stdout.isatty()
    out: TextIO = field(default_factory=lambda: sys.stdout)
    err: TextIO = field(default_factory=lambda: sys.stderr)
    platform: str = field(default_factory=lambda: sys.platform)
    executable: Path = field(default_factory=lambda: Path(sys.executable))

    @classmethod
    def from_env(cls) -> Context:
        env = dict(os.environ)
        if is_windows(sys.platform):
            home = Path(env_value(env, "USERPROFILE") or env_value(env, "HOME") or Path.home())
        else:
            home = Path(env.get("HOME") or Path.home())
        xdg = env.get("XDG_CONFIG_HOME")
        return cls(home=home, config_home=Path(xdg) if xdg else home / ".config", env=env,
                   platform=sys.platform, executable=Path(sys.executable))

    def say(self, text: str = "") -> None:
        print(text, file=self.out)


@dataclass
class Change:
    """One file to write (``new`` bytes) or delete (``new is None``)."""

    path: Path
    new: bytes | None
    note: str
    mode: int = 0o644
    prune_dir: bool = False  # delete: remove the parent directory afterwards if it is empty
    backup: bool = True  # keep a ``.kessel.bak`` of an existing file (not for regenerable caches)


# ---------------------------------------------------------------------------
# Safe file operations
# ---------------------------------------------------------------------------


def backup_path(path: Path) -> Path:
    first = path.with_name(path.name + ".kessel.bak")
    if not first.exists():
        return first
    return path.with_name(f"{path.name}.kessel.bak.{time.strftime('%Y%m%d%H%M%S')}")


def atomic_write(path: Path, data: bytes, mode: int = 0o644) -> None:
    """Temp file in the target directory + ``os.replace``; a symlinked file is written through."""
    real = Path(os.path.realpath(path))
    real.parent.mkdir(parents=True, exist_ok=True)
    if real.exists():
        mode = real.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(dir=real.parent, prefix=f".{real.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def apply_change(change: Change) -> Path | None:
    """Apply one change, backing up an existing file first. Returns the backup path, if any."""
    real = Path(os.path.realpath(change.path))
    backup = None
    if real.is_file() and change.backup:
        backup = backup_path(real)
        shutil.copy2(real, backup)
    if change.new is None:
        real.unlink(missing_ok=True)
        if change.prune_dir:
            try:
                real.parent.rmdir()
            except OSError:
                pass
    else:
        atomic_write(change.path, change.new, change.mode)
    return backup


def _read(path: Path) -> str | None:
    try:
        return Path(os.path.realpath(path)).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise SetupError(f"cannot read {path}: {exc}") from exc


# ---------------------------------------------------------------------------
# Config editors (text in, text out). ``None`` means "nothing to change".
# ---------------------------------------------------------------------------


def _load_json(path: Path, text: str | None) -> dict:
    if text is None or not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise SetupError(f"{path} is not valid JSON ({exc}); left untouched") from exc
    if not isinstance(data, dict):
        raise SetupError(f"{path} is not a JSON object; left untouched")
    return data


def _dump_json(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def edit_json(path: Path, text: str | None, section: str, entry: dict, *, uninstall: bool,
              defaults: dict | None = None) -> str | None:
    data = _load_json(path, text)
    servers = data.get(section)
    if servers is not None and not isinstance(servers, dict):
        raise SetupError(f"{path}: '{section}' is not an object; left untouched")
    if uninstall:
        if not servers or SERVER_NAME not in servers:
            return None
        del servers[SERVER_NAME]
        return _dump_json(data)
    if servers is not None and servers.get(SERVER_NAME) == entry:
        return None
    if text is None or not text.strip():
        data.update(defaults or {})
    if servers is None:
        servers = data[section] = {}
    servers[SERVER_NAME] = entry
    return _dump_json(data)


def _block_re() -> re.Pattern[str]:
    return re.compile(rf"^[ \t]*{re.escape(MARK_BEGIN)}\n.*?^[ \t]*{re.escape(MARK_END)}\n?", re.S | re.M)


def edit_toml(path: Path, text: str | None, *, uninstall: bool,
              command: Sequence[str] = SERVER_COMMAND) -> str | None:
    cmd = list(command)
    text = text or ""
    if text.strip():
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise SetupError(f"{path} is not valid TOML ({exc}); left untouched") from exc
    else:
        data = {}
    managed = _block_re().search(text)
    if uninstall:
        if not managed:
            return None
        rest = _block_re().sub("", text, count=1).rstrip("\n")
        return rest + "\n" if rest.strip() else ""
    block = (f"{MARK_BEGIN}\n[mcp_servers.{SERVER_NAME}]\ncommand = {json.dumps(cmd[0])}\n"
             f"args = {json.dumps(cmd[1:])}\n{MARK_END}\n")
    if managed:
        return None if managed.group(0) == block else _block_re().sub(lambda _m: block, text, count=1)
    servers = data.get("mcp_servers")
    if servers is not None and not isinstance(servers, dict):
        raise SetupError(f"{path}: 'mcp_servers' is not a table; left untouched")
    if servers and SERVER_NAME in servers:
        return None  # configured by hand: respected
    new = (text.rstrip("\n") + "\n\n" if text.strip() else "") + block
    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError as exc:
        raise SetupError(f"{path}: cannot add the Kessel table cleanly ({exc}); left untouched") from exc
    return new


def _yaml_section(lines: list[str]) -> tuple[int, int] | None:
    """(index of ``mcp_servers:``, end index exclusive of its block)."""
    for i, line in enumerate(lines):
        if re.match(r"^mcp_servers:\s*(#.*)?$", line):
            end = i + 1
            while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t#" or lines[end].startswith("- ")):
                end += 1
            return i, end
        if line.startswith("mcp_servers:"):
            raise SetupError("mcp_servers is written inline in the Hermes config; add Kessel to it by hand")
    return None


def edit_yaml(path: Path, text: str | None, *, uninstall: bool,
              command: Sequence[str] = SERVER_COMMAND) -> str | None:
    cmd = list(command)
    cmd_scalar = cmd[0] if cmd[0] == SERVER_COMMAND[0] else json.dumps(cmd[0])
    text = text or ""
    managed = _block_re().search(text)
    if uninstall:
        if not managed:
            return None
        out = _block_re().sub("", text, count=1)
        return out if out.strip() else ""
    lines = text.splitlines(keepends=True)
    section = _yaml_section([ln.rstrip("\n") for ln in lines])
    indent = "  "
    if section:
        for ln in lines[section[0] + 1:section[1]]:
            if ln.strip() and not ln.lstrip().startswith("#"):
                indent = ln[:len(ln) - len(ln.lstrip())] or "  "
                break
    block = (f"{indent}{MARK_BEGIN}\n{indent}{SERVER_NAME}:\n{indent}  command: {cmd_scalar}\n"
             f"{indent}  args: [{', '.join(json.dumps(a) for a in cmd[1:])}]\n{indent}{MARK_END}\n")
    if managed:
        return None if managed.group(0) == block else _block_re().sub(lambda _m: block, text, count=1)
    if section:
        body = lines[section[0] + 1:section[1]]
        if any(re.match(rf"^[ \t]+{SERVER_NAME}:", ln) for ln in body):
            return None  # configured by hand: respected
        head = lines[:section[0] + 1]
        if head and not head[-1].endswith("\n"):
            head[-1] += "\n"
        return "".join(head) + block + "".join(lines[section[0] + 1:])
    return (text.rstrip("\n") + "\n\n" if text.strip() else "") + "mcp_servers:\n" + block


# ---------------------------------------------------------------------------
# Harnesses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Harness:
    name: str
    binary: str
    root: Path  # config directory whose presence means "installed"
    config: Path
    skills: Path


def server_command(ctx: Context) -> list[str]:
    """The command harnesses run: the venv ``Scripts\\kessel.exe`` on Windows, ``kessel`` elsewhere."""
    if is_windows(ctx.platform):
        return [str(Path(ctx.executable).parent / "kessel.exe"), *SERVER_COMMAND[1:]]
    return list(SERVER_COMMAND)


def harness_table(ctx: Context) -> dict[str, Harness]:
    home, cfg, env = ctx.home, ctx.config_home, ctx.env
    codex = Path(env_value(env, "CODEX_HOME")) if env_value(env, "CODEX_HOME") else home / ".codex"
    hermes = Path(env_value(env, "HERMES_HOME")) if env_value(env, "HERMES_HOME") else home / ".hermes"
    if is_windows(ctx.platform):
        # Verified on Windows 11: OpenCode keeps config in ~/.config/opencode (`opencode debug paths`),
        # Claude Code in %USERPROFILE%\.claude + \.claude.json (or %CLAUDE_CONFIG_DIR%), Codex in
        # ~/.codex, Antigravity in ~/.gemini/config and Hermes in ~/.hermes.
        custom_claude = env_value(env, "CLAUDE_CONFIG_DIR")
        claude_dir = Path(custom_claude) if custom_claude else home / ".claude"
        claude_cfg = claude_dir / ".claude.json" if custom_claude else home / ".claude.json"
        opencode = cfg / "opencode"  # XDG_CONFIG_HOME if set, else ~/.config/opencode (verified on Windows)
        gemini = home / ".gemini"
        return {
            "claude": Harness("claude", "claude", claude_dir, claude_cfg, claude_dir / "skills"),
            "opencode": Harness("opencode", "opencode", opencode, opencode / "opencode.json",
                                opencode / "skills"),
            "codex": Harness("codex", "codex", codex, codex / "config.toml", codex / "skills"),
            "antigravity": Harness("antigravity", "antigravity", gemini, gemini / "config" / "mcp_config.json",
                                   gemini / "config" / "skills"),
            "hermes": Harness("hermes", "hermes", hermes, hermes / "config.yaml", hermes / "skills"),
        }
    return {
        "claude": Harness("claude", "claude", home / ".claude", home / ".claude.json", home / ".claude" / "skills"),
        "opencode": Harness("opencode", "opencode", cfg / "opencode", cfg / "opencode" / "opencode.json",
                            cfg / "opencode" / "skills"),
        "codex": Harness("codex", "codex", codex, codex / "config.toml", codex / "skills"),
        "antigravity": Harness("antigravity", "antigravity", home / ".gemini", home / ".gemini" / "config" / "mcp_config.json",
                               home / ".gemini" / "config" / "skills"),
        "hermes": Harness("hermes", "hermes", hermes, hermes / "config.yaml", hermes / "skills"),
    }


def detect_harnesses(ctx: Context) -> list[str]:
    return [n for n, h in harness_table(ctx).items() if h.root.is_dir() or ctx.which(h.binary)]


def _is_ours_skill(text: str) -> bool:
    head = text.split("---", 2)
    return len(head) >= 3 and re.search(r"^name:\s*kessel\s*$", head[1], re.M) is not None


def plan_skill(h: Harness, skill: bytes, *, uninstall: bool) -> list[Change]:
    folder = h.skills / SERVER_NAME
    dest = folder / "SKILL.md"
    if folder.is_symlink():
        return []  # a user symlink (to a checkout): writing through it would edit the repo
    if uninstall:
        if not dest.is_file():
            return []
        if not _is_ours_skill(_read(dest) or ""):
            raise SetupError(f"{dest} is not the Kessel skill; left untouched")
        return [Change(dest, None, "remove the Kessel skill", prune_dir=True)]
    if dest.is_file() and dest.read_bytes() == skill:
        return []
    if dest.exists() and not _is_ours_skill(_read(dest) or ""):
        raise SetupError(f"{dest} exists and is not the Kessel skill; left untouched")
    return [Change(dest, skill, "update the Kessel skill" if dest.exists() else "install the Kessel skill")]


def plan_mcp(h: Harness, *, uninstall: bool, command: Sequence[str] = SERVER_COMMAND) -> list[Change]:
    cmd = list(command)
    path = h.config
    mode = 0o600
    if h.name == "opencode" and not path.exists() and path.with_suffix(".jsonc").exists():
        raise SetupError(f"{path.with_suffix('.jsonc')} has comments; add Kessel to it by hand")
    text = _read(path)
    if h.name == "claude":
        new = edit_json(path, text, "mcpServers", {"type": "stdio", "command": cmd[0],
                                                    "args": cmd[1:], "env": {}}, uninstall=uninstall)
    elif h.name == "antigravity":
        new = edit_json(path, text, "mcpServers", {"command": cmd[0], "args": cmd[1:]},
                        uninstall=uninstall)
    elif h.name == "opencode":
        new = edit_json(path, text, "mcp", {"type": "local", "command": cmd, "enabled": True},
                        uninstall=uninstall, defaults={"$schema": "https://opencode.ai/config.json"})
    elif h.name == "codex":
        new = edit_toml(path, text, uninstall=uninstall, command=cmd)
    else:
        new = edit_yaml(path, text, uninstall=uninstall, command=cmd)
    if new is None or new == text:
        return []
    verb = "remove" if uninstall else ("update" if text else "create")
    return [Change(path, new.encode("utf-8"), f"{verb} the Kessel MCP entry", mode=mode)]


def plan_stale_cache(h: Harness) -> list[Change]:
    """Hermes caches each MCP server's tool schemas; drop it so a changed Kessel schema is re-read."""
    if h.name != "hermes":
        return []
    cache = h.root / "cache" / "mcp_schema_cache.json"
    if not cache.is_file():
        return []
    return [Change(cache, None, "remove the stale MCP schema cache", backup=False)]


def plan_harness(h: Harness, skill: bytes, *, uninstall: bool,
                 command: Sequence[str] = SERVER_COMMAND) -> list[Change]:
    return (plan_mcp(h, uninstall=uninstall, command=command) + plan_skill(h, skill, uninstall=uninstall)
            + plan_stale_cache(h))


# ---------------------------------------------------------------------------
# Competing browser / desktop automation MCP servers
# ---------------------------------------------------------------------------

COMPETING_NAMES = frozenset({
    "browse", "browser", "browser-use", "browser_use", "browsermcp", "browserbase", "browser-tools", "chrome-devtools",
    "chrome_devtools", "cua-driver", "playwright", "puppeteer", "selenium", "stagehand",
})
COMPETING_COMMAND_RE = re.compile(
    r"playwright|puppeteer|browser[-_]?use|browsermcp|chrome-devtools|cua-driver|browserbase|stagehand|selenium|mcp-chrome",
    re.I)
HARNESSES_DOC = "docs/HARNESSES.md#9-avoid-competing-browser-mcp-servers"


def _mcp_entries(h: Harness, text: str) -> list[tuple[str, str, bool]]:
    """``(server name, command/url text, enabled)`` of every MCP server in a harness config; ``[]`` if unreadable."""
    def from_table(table: Any) -> list[tuple[str, str, bool]]:
        out = []
        for name, cfg in (table.items() if isinstance(table, dict) else ()):
            cfg = cfg if isinstance(cfg, dict) else {}
            cmd = cfg.get("command", "")
            parts = [*(cmd if isinstance(cmd, list) else [cmd]), *(cfg.get("args") or []), cfg.get("url", "")]
            out.append((str(name), " ".join(map(str, parts)), cfg.get("enabled", True) is not False))
        return out

    try:
        if h.name == "codex":
            return from_table(tomllib.loads(text).get("mcp_servers"))
        if h.name == "hermes":
            lines = [ln.rstrip("\n") for ln in text.splitlines()]
            section = _yaml_section(lines)
            body = [ln for ln in lines[section[0] + 1:section[1]] if ln.strip() and not ln.lstrip().startswith("#")] if section else []
            indent = min((len(ln) - len(ln.lstrip()) for ln in body), default=0)
            entries: list[tuple[str, list[str]]] = []
            for ln in body:
                if len(ln) - len(ln.lstrip()) == indent and ln.strip().endswith(":"):
                    entries.append((ln.strip()[:-1].strip("\"'"), []))
                elif entries:
                    entries[-1][1].append(ln.strip())
            return [(name, " ".join(rest), True) for name, rest in entries]
        data = json.loads(text)
        if not isinstance(data, dict):
            return []
        if h.name == "opencode":
            return from_table(data.get("mcp"))
        out = from_table(data.get("mcpServers"))
        for project in (data.get("projects") or {}).values():  # Claude Code keeps per-project servers
            out += from_table(project.get("mcpServers") if isinstance(project, dict) else None)
        return out
    except (ValueError, AttributeError, SetupError):  # unparsable: plan_mcp reports it for the file Kessel edits
        return []


def competing_browser_mcps(h: Harness, text: str | None = None) -> list[str]:
    """Enabled browser/desktop-automation MCP servers other than Kessel in this harness's config."""
    text = _read(h.config) if text is None else text
    found = []
    for name, command, enabled in _mcp_entries(h, text or ""):
        if enabled and name != SERVER_NAME and name not in found and (
                name.casefold() in COMPETING_NAMES or COMPETING_COMMAND_RE.search(command)):
            found.append(name)
    return found


def competing_warning(harness: str, servers: Sequence[str]) -> str:
    return (f"{harness}: warning: competing browser/desktop MCP server(s) configured: {', '.join(servers)}. "
            f"They can make the model pick the wrong tool or fight Kessel over browser state. Disable them "
            f"(OpenCode: \"enabled\": false under mcp.<name>; elsewhere remove the entry) and keep `kessel`. "
            f"See {HARNESSES_DOC}")


# ---------------------------------------------------------------------------
# Omarchy dependencies
# ---------------------------------------------------------------------------


def detect_ocr_lang(env: dict[str, str]) -> str | None:
    lang = env.get("LANG", "")
    code = re.split(r"[_.@-]", lang, maxsplit=1)[0].lower()
    if code == "zh" and re.match(r"zh[_-](tw|hk|mo)", lang.lower()):
        return "chi_tra"
    return LANG_TO_TESSERACT.get(code)


def wanted_packages(env: dict[str, str], extra_langs: Sequence[str]) -> list[str]:
    packages = list(BASE_PACKAGES)
    langs = ([detect_ocr_lang(env)] if detect_ocr_lang(env) else []) + list(extra_langs)
    for lang in langs:
        pkg = f"tesseract-data-{lang}"
        if pkg not in packages:
            packages.append(pkg)
    return packages


def is_omarchy(ctx: Context) -> bool:
    return bool(ctx.which("omarchy-pkg-missing") and ctx.which("omarchy"))


def missing_packages(ctx: Context, packages: Sequence[str]) -> list[str]:
    """``omarchy-pkg-missing`` exits 0 when any named package is missing, so ask one at a time."""
    missing = []
    for pkg in packages:
        res = ctx.run(["omarchy-pkg-missing", pkg], capture_output=True, text=True,
                      encoding="utf-8", errors="replace", check=False)
        if res.returncode == 0:
            missing.append(pkg)
    return missing


def windows_dependency_hints(env: dict[str, str], extra_langs: Sequence[str]) -> list[str]:
    detected = detect_ocr_lang(env)
    langs = list(dict.fromkeys(([detected] if detected else []) + list(extra_langs)))
    langs = [lang for lang in langs if lang != "eng"]
    if "spa" not in langs:
        langs.append("spa")  # winget's UB-Mannheim package never ships spa.traineddata
    program_files = env_value(env, "PROGRAMFILES") or r"C:\Program Files"
    tessdata = program_files.rstrip("\\/") + r"\Tesseract-OCR\tessdata"
    lines = [
        "Windows dependencies (not installed automatically):",
        f"  Python extra: {WINDOWS_PIP_EXTRA}  (comtypes, Pillow, numpy, rapidocr-onnxruntime)",
        f"  Tesseract OCR: {WINDOWS_TESSERACT_WINGET}",
        f"  RapidOCR (rapidocr-onnxruntime) needs the Microsoft VC++ x64 redistributable: {WINDOWS_VCREDIST_WINGET}",
        "  Tesseract extra language data is not installed by winget's UB-Mannheim package; "
        "download the tessdata_fast file into the tessdata folder:",
    ]
    for lang in langs:
        lines.append(f"    {tessdata}\\{lang}.traineddata <- {TESSDATA_FAST_URL.format(lang=lang)}")
    return lines


def handle_deps_windows(ctx: Context, extra_langs: Sequence[str]) -> int:
    for line in windows_dependency_hints(ctx.env, extra_langs):
        ctx.say(line)
    return EXIT_OK


def handle_deps(ctx: Context, extra_langs: Sequence[str], *, dry_run: bool, install: bool) -> int:
    if is_windows(ctx.platform):
        return handle_deps_windows(ctx, extra_langs)
    if not is_omarchy(ctx):
        return EXIT_OK
    packages = wanted_packages(ctx.env, extra_langs)
    missing = missing_packages(ctx, packages)
    if not missing:
        ctx.say("Omarchy packages: all present.")
        return EXIT_OK
    cmd = ["omarchy", "pkg", "add", *missing]
    ctx.say(f"Omarchy packages missing: {' '.join(missing)}")
    if dry_run:
        ctx.say(f"  would run (only with --install-deps or after a [y/N] confirmation): {' '.join(cmd)}")
        return EXIT_OK
    if not install:
        if not ctx.is_tty():
            ctx.say(f"  not installed (no terminal to confirm). Run: {' '.join(cmd)}  (or re-run with --install-deps)")
            return EXIT_OK
        try:
            answer = ctx.input_fn(f"Install them now with `{' '.join(cmd)}`? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            ctx.say(f"  skipped. Run later: {' '.join(cmd)}")
            return EXIT_OK
    res = ctx.run(cmd, check=False)
    if res.returncode != 0:
        print(f"error: `{' '.join(cmd)}` failed (exit {res.returncode})", file=ctx.err)
        return EXIT_ERROR
    return EXIT_OK


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def add_arguments(p) -> None:
    install_help = ("print the Windows dependency hints (winget/pip); nothing is installed automatically"
                    if is_windows() else
                    "on Omarchy, run `omarchy pkg add` for the missing packages without asking")
    lang_help = ("extra Tesseract language code, e.g. spa (repeatable)"
                 if is_windows() else
                 "extra tesseract-data-<ISO3> package (repeatable; $LANG is autodetected)")
    p.add_argument("--harness", action="append", choices=HARNESSES, metavar="NAME",
                   help=f"harness to wire, repeatable ({', '.join(HARNESSES)}); default: every detected one")
    p.add_argument("--dry-run", action="store_true", help="print the planned changes, change nothing")
    p.add_argument("--uninstall", action="store_true", help="remove only Kessel's MCP entry and skill")
    p.add_argument("--install-deps", action="store_true", help=install_help)
    p.add_argument("--ocr-lang", action="append", default=[], metavar="ISO3", help=lang_help)
    p.add_argument("--no-deps", action="store_true", help="skip the system dependency check and hints")


def run_setup(args, ctx: Context | None = None) -> int:
    ctx = ctx or Context.from_env()
    bad = [lang for lang in args.ocr_lang if not OCR_LANG_RE.fullmatch(lang)]
    if bad:
        print(f"error: invalid --ocr-lang {', '.join(map(repr, bad))} (expected e.g. spa, deu, chi_sim)", file=ctx.err)
        return EXIT_ERROR
    try:
        skill = SKILL_SOURCE.read_bytes()
    except OSError as exc:
        print(f"error: cannot read the Kessel skill: {exc}", file=ctx.err)
        return EXIT_ERROR

    as_json = bool(getattr(args, "json", False))
    json_out = ctx.out
    if as_json:  # the stream ``ctx.out`` (stdout) carries the JSON document only
        ctx = replace(ctx, out=ctx.err)
    table = harness_table(ctx)
    command = server_command(ctx)
    names = list(dict.fromkeys(args.harness)) if args.harness else detect_harnesses(ctx)
    prefix = "[dry-run] " if args.dry_run else ""
    status = EXIT_OK
    conflicts: dict[str, list[str]] = {}
    if not names:
        ctx.say("No supported harness detected (claude, opencode, codex, antigravity, hermes).")
    for name in names:
        h = table[name]
        if not args.uninstall:
            try:
                found = competing_browser_mcps(h)
            except SetupError:
                found = []
            if found:
                conflicts[name] = found
                print(competing_warning(name, found), file=ctx.err)
        try:
            changes = plan_harness(h, skill, uninstall=args.uninstall, command=command)
        except SetupError as exc:
            print(f"{name}: error: {exc}", file=ctx.err)
            status = EXIT_ERROR
            continue
        if not changes:
            ctx.say(f"{name}: nothing to {'remove' if args.uninstall else 'change'}.")
            continue
        for change in changes:
            ctx.say(f"{prefix}{name}: {change.note}: {change.path}")
            if args.dry_run:
                continue
            try:
                backup = apply_change(change)
            except OSError as exc:
                print(f"{name}: error: {change.path}: {exc}", file=ctx.err)
                status = EXIT_ERROR
                break
            if backup:
                ctx.say(f"  backup: {backup}")

    if not args.uninstall and not getattr(args, "no_deps", False):
        status = max(status, handle_deps(ctx, args.ocr_lang, dry_run=args.dry_run, install=args.install_deps))
    if args.dry_run:
        ctx.say("Dry run: nothing was changed.")
    if as_json:
        print(json.dumps({"ok": status == EXIT_OK, "competing_browser_mcps": conflicts,
                          "warnings": [competing_warning(n, s) for n, s in conflicts.items()]}, ensure_ascii=False),
              file=json_out)
    return status
