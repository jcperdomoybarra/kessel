# Kessel

**Desktop and browser automation for LLM agents on Linux. Structured first, pixels last, and no daemon.**

![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Linux](https://img.shields.io/badge/platform-Linux-lightgrey)
![Wayland + X11](https://img.shields.io/badge/display-Wayland%20%7C%20X11-orange)
![Version 1.0.1](https://img.shields.io/badge/version-1.0.1-informational)

Kessel reads the accessibility tree (AT-SPI2), the browser (CDP) and local OCR before it looks at a screenshot. It hands your agent stable, token-bound elements and runs whole batches of steps locally. It is built for **Omarchy (Hyprland / Wayland)** and for **XFCE / Hermes Bot Screen**, and it has no mandatory Python dependencies.

**Talk to your desktop:** Superwhisper (built into Omarchy) turns your voice into a prompt, a terminal agent (`Claude Code` / `OpenCode`) plans it, Kessel does it, and a passive Wayland overlay shows each click as it happens. Nothing stays resident: **`0 MB` idle RAM**, no daemons, almost no screenshots.

```bash
git clone --branch v1.0.1 --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py
```

---

## Why Kessel

| | |
|---|---|
| **0 daemons, 0 MB idle RAM** | It runs on demand. The MCP server (`kessel serve-mcp`) and the CLI start when called and leave nothing running in the background. |
| **Native Wayland input** | On Hyprland/Omarchy it uses `wlr_virtual_pointer` and a virtual keyboard that follows your real XKB layout. X11 and XFCE use `libX11`/`libXtst` through `ctypes`, so `xdotool` is not needed. |
| **`kessel_run`: MTP batch + local OCR + Engram** | One MCP call runs 1–20 steps locally: launch, open_url, click_text, type, keys, wait_settled, wait_text and more. It uses local OCR, visual settle sensors and Engram UI memory, and it stops early on failure. The agent only falls back to pixels when the structured path fails. |
| **Isolated-profile CDP bridge** | It automates a real Chromium/Brave through a loopback-only debugging port and a dedicated profile. Your personal browser profile is never touched. |
| **Passive `layer-shell` overlay** | A Wayland overlay shows what Kessel is doing. It does not take input or focus. |
| **Omarchy and XFCE bar widgets** | Each has a one-command installer (see Quick Start). |
| **Safety (`RiskGuard`)** | High-risk actions (send, post, delete, buy, pay…) and destructive dialogs need explicit confirmation. |
| **MCP stdio server** | It works with Antigravity, Claude Code, OpenCode, Codex and Hermes. |
| **Tested** | 1,231 unit tests, plus 25/25 Omarchy parity checks. |

## How Kessel compares

| | Kessel | Screenshot-loop / CUA agents |
|---|---|---|
| **Perception** | AT-SPI2, isolated CDP, MPRIS, local OCR & Engram; screenshots only on fallback | Full-screen PNG sent to the model on every step |
| **Execution** | 1–20 local steps per `kessel_run` call with `wait_settled` & early stop | One action → screenshot → LLM round-trip per step |
| **Idle footprint** | 0 daemons, `0 MB` idle RAM | Resident background daemon / server |
| **Wayland / Hyprland input** | Native `wlr_virtual_pointer` + virtual keyboard (real XKB layout, no `ydotoold`) | Typically X11-first or requires `ydotoold` / elevated input daemons |
| **Browser automation** | Real Chromium/Brave via isolated loopback CDP (personal profile untouched) | Pixel clicking on the live browser, or headless-only |
| **Media control** | Direct D-Bus MPRIS (~20 ms, 0 screenshots, no focus steal) | Switch window, screenshot, click controls |
| **Safety** | Built-in `RiskGuard` blocks destructive actions & dialogs until confirmed | Prompt-only guardrails |

### Benchmark on Omarchy / Hyprland

Same ThinkPad running Omarchy (Hyprland / Wayland), same agent harness (`Hermes CLI --oneshot`), same model (`deepseek-v4.1-flash` via `opencode-go`), 3 real desktop tasks with target apps pre-opened outside the timer. `terminal` was disabled in both passes to prevent CLI shortcuts (`-t kessel` vs `-t computer_use` using `cua-driver 0.82.1`), with a hard `120 s` cap per task, a single round and zero retries. The table reports relative reductions rather than raw harness seconds, because `hermes --oneshot` includes cold boot and deferred-tool discovery overhead (`tool_describe`); direct MCP sessions (e.g. OpenCode / Claude Code) avoid that overhead.

| Task | Outcome (Kessel vs CUA) | Screenshots (PNGs) | Total tokens | Tool calls | Wall-clock time |
|---|---|---|---|---|---|
| T1 — Native calculator (omacalc: 42 × 7) | PASS vs FAIL (timeout) | `-100%` (`0` vs `11`) | `-93%` | `-67%` | `-83%` |
| T2 — Real browser (Brave Wikipedia search) | PASS vs FAIL (timeout) | `-88%` (`1` vs `8`) | `-67%` | `-40%` | `-83%` |
| T3 — Opaque 3D app (OrcaSlicer) + MPRIS pause | PASS vs FAIL (timeout) | `-92%` (`1` vs `12`) | `-91%` | `-47%` | `-79%` |
| **Total (3 tasks)** | **`3/3` vs `0/3`** | **`≥ -94%` (`2` vs `31`)** | **`≥ -88%` (`8×` fewer)** | **`≥ -53%`** | **`≥ -82%`** |

- **Why `cua-driver 0.82.1` timed out on Hyprland:** in all three passes it returned `foreground_unavailable (unsupported_operation): production Hyprland input plugin is unavailable`, looping on screenshots until the `120 s` cap (so all reductions above are conservative lower bounds) and leaving 6 embedded `cua-driver` processes (`~404 MB` RSS) resident after exit, versus `0` extra idle processes (`0 MB` idle RAM) for Kessel.
- **Broader E2E verification:** also verified 7/7 live on Omarchy (OpenCode + `deepseek-v4.1-flash`) across isolated-profile Brave CDP, native GTK with Unicode and PNG clipboard preservation, Qt, Electron, opaque 3D OrcaSlicer via local OCR + `wait_settled`, D-Bus MPRIS, and `RiskGuard` destructive-dialog blocks.

## Quick Start

**1. Install (Omarchy)**

```bash
git clone --branch v1.0.1 --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py
```

Pinned `v1.0.1`, no `curl | bash`, no AUR, no `npm`. `install.py` is pure stdlib and prints every command before it runs. On a terminal it launches an **interactive wizard**:

1. **Mode**: `Auto (recommended)` builds the venv, links `kessel` into `~/.local/bin`, installs missing official Arch packages with `omarchy pkg add`, wires your harnesses (with `.kessel.bak` backups) and runs `kessel doctor`. `Manual` shows the exact command before each step (venv, pip install, each symlink, each missing package one by one, each harness, the bar widget) and asks `[Y/n]`.
2. **OCR languages**: your `$LANG` language plus `eng`, and any extra ISO-639-2 codes you type (`fra, deu`).
3. **Harness picker**: detects Claude Code, OpenCode, Codex, Antigravity and Hermes and highlights the Omarchy default agent. Press Enter for the default, or type `all`, numbers like `1,2`, or `none`.
4. **Omarchy bar widget + Wayland overlay** (optional, Omarchy only).

It then prints a summary and asks `Proceed? [Y/n]`. Ctrl+C aborts with zero changes.

<details>
<summary>Prefer manual step-by-step installation?</summary>

```bash
uv venv --system-site-packages --python /usr/bin/python3 ~/.local/share/kessel/venv
uv pip install --python ~/.local/share/kessel/venv/bin/python git+https://github.com/jcperdomoybarra/kessel@v1.0.1
ln -sf ~/.local/share/kessel/venv/bin/kessel ~/.local/bin/kessel
kessel setup --dry-run
kessel setup
```

</details>

`uv` and `python-gobject` already ship with Omarchy, so there is nothing to install first. The optional OCR/vision packages (`python-pillow`, `python-numpy`, `tesseract`, `tesseract-data-<lang>`) are detected by `kessel setup` (step 2), which offers to install them with `omarchy pkg add`. To add them up front: `omarchy pkg add python-pillow python-numpy tesseract tesseract-data-eng`.

No AUR, no `npm`, no `curl | bash`: system packages come from the official Arch repositories through `omarchy pkg add`.

- `@v1.0.1` pins an immutable tag, as the Omarchy Security Baseline asks, so you install exactly the code you reviewed.
- `--system-site-packages` with `/usr/bin/python3` lets the venv see the system `python-gobject` (AT-SPI2 needs it). `uv tool install` cannot do this, which is why the venv is created by hand. On other distros, `pipx install --system-site-packages git+https://github.com/jcperdomoybarra/kessel@v1.0.1` works too.
- OCR languages: `tesseract-data-eng` is always the base. For another language add its package, for example `omarchy pkg add tesseract-data-spa`, or let `kessel setup` do it: it reads `$LANG` (`es_*` → `tesseract-data-spa`, `fr_*` → `tesseract-data-fra`, `de_*` → `tesseract-data-deu`…) and accepts a repeatable `--ocr-lang <iso3>` (`kessel setup --ocr-lang spa --ocr-lang deu`).

**2. Wire your harnesses with `kessel setup`**

```bash
kessel setup --dry-run     # print exactly what would change; touches nothing
kessel setup               # wire every detected harness
```

`kessel setup` is pure Python standard library. It detects Claude Code, OpenCode, Codex CLI, Antigravity and Hermes (or only the ones you name with a repeatable `--harness <name>`), adds `kessel serve-mcp` to each MCP config and installs Kessel's `SKILL.md` in its skills directory. Your other settings and servers are kept, every file it edits is backed up first (`<file>.kessel.bak`) and written atomically, and `kessel setup --uninstall` removes only what it added (also with `--dry-run`).

On Omarchy it also checks the packages above with `omarchy-pkg-missing`. It never installs anything silently: it asks `[y/N]` on a terminal, or you pass `--install-deps`. Nothing is installed in `--dry-run`.

**3. Add the bar widget and overlay**

Omarchy (Hyprland / Wayland):

```bash
kessel-omarchy-install              # same as: python -m kessel.adapters.omarchy.install
```

Then add **Kessel CDP** to the bar from the Omarchy settings. Use `--dry-run` to preview and `--uninstall` to remove it.

XFCE panel (needs `xfce4-genmon-plugin`; it is a dry run until you pass `--apply`):

```bash
python -m kessel.adapters.xfce.install --apply
```

**Manual MCP setup (if you skip `kessel setup`)**

The server command is `kessel serve-mcp`. For Claude Code:

```bash
claude mcp add --transport stdio kessel -- kessel serve-mcp
```

Antigravity, OpenCode, Codex and Hermes take the same command in their MCP config. See [docs/HARNESSES.md](docs/HARNESSES.md) for each one.

The tools are `kessel_run`, `kessel_doctor`, `kessel_windows`, `kessel_launch`, `kessel_focus`, `kessel_move`, `kessel_inspect`, `kessel_capture`, `kessel_press`, `kessel_fill`, `kessel_keys`, `kessel_type`, `kessel_click_xy`, `kessel_scroll` and `kessel_media`. Agents should start with `kessel_run`.

**4. Check the environment**

```bash
kessel doctor
```

## Installer options & auxiliary commands

`install.py` flags work from any terminal. With `--yes`, `--dry-run`, `--uninstall`, `--purge` or no terminal (CI, pipes) it never prompts.

| Flag | What it does |
|---|---|
| *(none, on a terminal)* | Interactive wizard (Auto/Manual, OCR languages, harness picker, optional bar widget). |
| `--yes`, `-y` | Auto mode without prompts. Respects `--harness`, `--ocr-lang`, `--no-deps` and the plugin flags. Without `--harness`, wires every detected harness. |
| `--manual` | Show each command and ask `[Y/n]` before running it. |
| `--dry-run` | Print every planned action; change nothing. |
| `--harness NAME` | Wire only this harness (repeatable: `claude`, `opencode`, `codex`, `antigravity`, `hermes`). Skips the harness prompt. |
| `--ocr-lang ISO3` | Extra `tesseract-data-<ISO3>` package (repeatable). `$LANG` and `eng` are automatic. |
| `--no-deps` | Do not install OS packages. |
| `--with-omarchy-plugin` / `--no-omarchy-plugin` | Install or skip the Omarchy bar widget + overlay (default: ask on a terminal, skip otherwise). |
| `--uninstall` | **Uninstall (Lite):** `kessel setup --uninstall`, remove the bar widget if installed, then the symlinks and the venv. Keeps your data and backups. |
| `--purge` | **Purge (zero-trace):** everything `--uninstall` does, plus config, data, overlay socket and Kessel's backups (see below). Implies `--uninstall`. |
| `--venv-dir`, `--bin-dir`, `--data-dir`, `--config-dir` | Override the locations (for testing). `XDG_DATA_HOME`, `XDG_CONFIG_HOME` and `XDG_RUNTIME_DIR` are respected. |

```bash
python3 ~/.local/share/kessel/src/install.py --yes --harness opencode --ocr-lang fra --with-omarchy-plugin
python3 ~/.local/share/kessel/src/install.py --dry-run
kessel uninstall            # works for any install method; see "Uninstall" below
```

| Command | Purpose |
|---|---|
| `kessel doctor` | Check the install and report anything missing. |
| `kessel setup [--dry-run] [--harness NAME] [--install-deps] [--uninstall]` | Wire (or unwire) `kessel serve-mcp` and the skill in your harnesses. |
| `kessel uninstall [--purge] [--yes] [--dry-run]` | Remove Kessel (Lite) or everything (`--purge`), from any install method. |
| `kessel cdp on\|off\|status` | Toggle Chrome DevTools Protocol for browsers. |
| `kessel-omarchy-install [--dry-run] [--uninstall]` | Install or remove the Omarchy bar widget and passive Wayland overlay. |

## Uninstall (Lite vs Purge)

Use `kessel uninstall`. It works however you installed Kessel (the installer, an editable clone such as `~/Projects/kessel`, a wheel) and does not need `install.py` on disk. Both modes accept `--dry-run` (print every planned removal, change nothing) and `--yes` (skip the confirmation; required without a terminal). `install.py --uninstall` / `--purge` do the same and also accept `--manual`; the installer keeps a copy at `~/.local/share/kessel/install.py` as a fallback.

**Uninstall (Lite)** keeps your data:

```bash
kessel uninstall
```

- Removes: the Omarchy bar widget (if installed), Kessel's entries and skill in your harnesses (`kessel setup --uninstall`), the symlinks `~/.local/bin/kessel` and `~/.local/bin/kessel-omarchy-install`, and the venv `~/.local/share/kessel/venv`.
- Keeps: `~/.config/kessel`, `~/.local/share/kessel/engram.db`, `~/.local/share/kessel/brave-cdp-profile`, `~/.local/share/kessel/src` and every `*.kessel.bak` backup.

**Purge (zero-trace)** leaves nothing of Kessel behind:

```bash
kessel uninstall --purge
```

- A git clone is only deleted if it lives inside `~/.local/share/kessel`; a clone elsewhere (`~/Projects/kessel`) is yours to remove.
- Removes everything Lite removes, plus (in this order, data dir last so it works even when run from `~/.local/share/kessel/src`):
  - `$XDG_RUNTIME_DIR/kessel-overlay.sock`
  - the `<file>.kessel.bak*` backups next to the five harness configs Kessel edits (`~/.claude.json`, `~/.config/opencode/opencode.json`, `~/.codex/config.toml`, `~/.gemini/config/mcp_config.json`, `~/.hermes/config.yaml`). Your own configs are never touched.
  - `~/.config/kessel` (`$XDG_CONFIG_HOME/kessel`)
  - `~/.local/share/kessel` (`$XDG_DATA_HOME/kessel`: `engram.db`, `brave-cdp-profile`, `venv`, `src`)
- Never removes OS packages. To also drop the optional OCR packages (only if nothing else uses them): `omarchy pkg drop tesseract tesseract-data-eng` (plus any extra `tesseract-data-<lang>` you added).

## 20-second demo: voice to desktop

Hyprland split on Omarchy: a terminal with Claude Code (or OpenCode) on the left, a real app or the isolated Brave on the right, the Omarchy bar on top.

1. Press the **Superwhisper** shortcut and say a multi-step desktop instruction.
2. The agent sends one `kessel_run` batch. The passive Wayland overlay highlights every click in real time, in about 1–2 s and with no PNG sent to the model.
3. The process exits and Kessel is back to `0 MB` idle RAM.

## Supported desktops

The driver is autodetected from the session. `KESSEL_DRIVER` or `--driver` forces one.

| Driver | Covers | Status |
|---|---|---|
| `hyprland_atspi` | Omarchy / Hyprland (Wayland) | Live QA verified |
| `x11_atspi` | XFCE, Cinnamon, MATE, i3, Openbox and other X11 desktops, plus **Hermes Bot Screen** (`Xvnc + XFCE`) | Live QA verified |
| `kde_wayland` | KDE Plasma (KWin 6) | Unit-tested, live QA pending |
| `gnome_wayland` | GNOME (Mutter) | Unit-tested, live QA pending |

On XFCE, install `python3-gi gir1.2-glib-2.0 at-spi2-core python3-pil` and set `ACCESSIBILITY_ENABLED=1` in `~/.xprofile`. `kessel doctor` reports anything that is missing.

## Documentation

- [Product & release strategy](docs/PRODUCT.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Usage & CLI reference](docs/USAGE.md)
- [Harnesses & MCP setup](docs/HARNESSES.md)
- [Linux drivers & setup](docs/DRIVERS.md)
- [Design decisions](docs/DECISIONS.md)

## Development

Python 3.11 or newer, with no mandatory third-party dependencies.

```bash
python -m unittest discover -s tests/unit
```

## License

[MIT](LICENSE)

---

<sub>If Kessel saves you time: [GitHub Sponsors](https://github.com/sponsors/jcperdomoybarra) · [Ko-fi](https://ko-fi.com/jcperdomoybarra)</sub>
