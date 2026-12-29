# Kessel

**Desktop and browser automation for LLM agents on Linux. Structured first, pixels last, and no daemon.**

![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Linux](https://img.shields.io/badge/platform-Linux-lightgrey)
![Wayland + X11](https://img.shields.io/badge/display-Wayland%20%7C%20X11-orange)
![Version 1.0.1](https://img.shields.io/badge/version-1.0.1-informational)

Kessel is an MCP server that lets **MCP agents** (Claude Code, OpenCode, Codex, Antigravity, Hermes) drive real desktop apps and browsers. It reads the accessibility tree, the browser (CDP) and local OCR before it ever looks at a screenshot, and runs whole batches of steps locally.

Nothing stays resident: **`0 MB` idle RAM**, no daemons, no mandatory Python dependencies. **Live-tested and supported on Hyprland (Omarchy)** and **XFCE / X11 (Linux Mint)**, including Hermes Bot Screen (`Xvnc + XFCE`). **KDE Plasma (Wayland)**, **GNOME (Wayland)**, and **Windows (UI Automation)** are experimental / in the backlog: code and unit tests exist, live QA is pending.

```bash
git clone --branch v1.0.1 --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py
```

---

## Why Kessel

Structured perception first, pixels last, and nothing left running. One `kessel_run` call replaces a long screenshot loop.

| | |
|---|---|
| **`0 MB` idle RAM** | No daemons. `kessel serve-mcp` starts on demand and exits with the agent. |
| **Batch execution** | `kessel_run` runs 1–20 steps locally (launch, click_text, type, wait_settled…) and stops at the first failure. |
| **Local OCR for opaque apps** | Electron, CAD, slicers and 3D apps get read through Tesseract/RapidOCR, with a per-batch frame cache so identical frames are never OCR'd twice. |
| **Isolated CDP** | Real Chromium/Brave over a loopback port and a dedicated profile; your personal profile is never touched. |
| **MPRIS media control** | Play/pause/next over D-Bus in ~20 ms, no screenshot, no focus steal. |
| **`RiskGuard`** | Send, post, delete, buy and destructive dialogs need explicit confirmation. |
| **Native Wayland input** | `wlr_virtual_pointer` + a virtual keyboard following your XKB layout; `libX11`/`libXtst` on X11. No `xdotool`, no `ydotoold`. |

<details>
<summary>More: overlay, bar widgets, tests</summary>

- **Passive `layer-shell` overlay:** shows each click as it happens; takes no input or focus.
- **Omarchy and XFCE bar widgets:** one-command installers (see Quick Start).
- **Tested:** 1,300+ unit tests, plus 25/25 Omarchy parity checks.
- **Talk to your desktop:** Superwhisper (built into Omarchy) turns voice into a prompt, a terminal agent plans it, Kessel does it.

</details>

## How Kessel compares

Modern agents (including Hermes Agent) already ship capable computer-use tools, often with background input and set-of-marks captures, so this is not "screenshots vs no screenshots". Kessel's niche is narrower and concrete: **a standalone MCP server that gives any Linux MCP agent the same desktop toolkit.**

| | Kessel | Built-in computer-use tools (e.g. Hermes `cua-driver`) |
|---|---|---|
| **Works with** | Any MCP agent on Linux: Claude Code, OpenCode, Codex, Antigravity, Hermes | Tied to one agent/harness |
| **Steps per call** | 1–20 batched, verified locally | Typically one action per tool call |
| **Idle footprint** | `0 MB`, nothing resident | Depends on the tool |
| **Opaque apps** | Local OCR + `click_text` + settle sensors | Screenshot/vision-driven |
| **Browser** | Isolated-profile CDP on a real Chromium/Brave | Pixel or accessibility driven |
| **Media** | MPRIS over D-Bus | Window + clicks |
| **Safety** | Built-in `RiskGuard` | Mostly prompt-level |

<details>
<summary>Where Kessel is not the better choice</summary>

- On our benchmark, Hermes's native tool was **faster on OrcaSlicer** (16.8 s vs 20.6 s).
- The **cost** advantage is modest (~20%), much smaller than the token gap.
- **Live-tested support is Linux-only today:** Hyprland (Omarchy) and XFCE / X11 (Linux Mint). KDE Plasma Wayland, GNOME Wayland, and Windows UI Automation are experimental / in the backlog (code + unit tests, live QA pending).

</details>

## Benchmark: Kessel vs Hermes Agent

Same ThinkPad on Omarchy, cold start, Sonnet, **18/18 runs PASS** on both sides. Kessel used **46% fewer tokens** and **2.8× fewer tool calls**; wall-clock was roughly a wash, and the cost gap was modest (~20%).

Hermes Agent v1.1.2 with native `computer_use` (`cua-driver 0.82.1`) vs Kessel. Means of 2 runs per cell:

| Task | Kessel | Hermes native |
|---|---|---|
| Calculator | `8.5 s · 14.6k tok · 2.0 calls` | `10.8 s · 23.8k tok · 8.0 calls` |
| Wikipedia (no CDP) | `16.8 s · 30.6k tok · 3.0 calls` | `21.9 s · 51.5k tok · 6.5 calls` |
| Wikipedia (**Kessel + CDP**) | `12.5 s · 34.8k tok · 3.0 calls` | (same Hermes run: `21.9 s`) |
| OrcaSlicer | `20.6 s · 39.0k tok · 3.0 calls` | `16.8 s · 83.7k tok · 5.5 calls` |
| Multi-window focus | `10.2 s · 17.9k tok · 2.5 calls` | `13.2 s · 31.5k tok · 9.0 calls` |
| **Overall average** | **`14.1 s · 25.5k tok · 2.6 calls`** | `15.7 s · 47.6k tok · 7.2 calls` |

- **Fastest on web:** Kessel + CDP at `12.5 s` vs `21.9 s`.
- **Hermes was faster on OrcaSlicer:** `16.8 s` vs `20.6 s`, in both rounds.
- **Cost:** `$0.0356` vs `$0.0443` per run (~20% cheaper); on web, Kessel + CDP cost slightly more than native.

<details>
<summary>Methodology and honest caveats</summary>

- **Setup:** `claude-sonnet-5-6`, `--ignore-rules`, no skills, managed dir per run, fresh empty `engram.db` per Kessel run, Kessel at `765da1a`. 4 tasks × 2 rounds (web also has a CDP variant), orders counter-balanced. A first batch was discarded because workspace dispatch silently failed on Hyprland 0.57; every number here is from the clean rerun, with no leftover windows or processes.
- **n = 2 per cell.** There is no statistical power: per-task differences of a few seconds are noise. Token and call counts are more stable than wall-clock.
- **PASS** means the final answer contained the expected string (`294`, `Alan Turing`, `17m48s`). Two end screenshots were checked by eye; not all 18 videos were reviewed.
- **Correctness is saturated** on these easy tasks, so it does not separate the two sides.
- **`tool_describe` turn:** every Kessel run spends one extra call fetching the schema through Hermes' deferred-tool mechanism. That is Hermes' behavior, not Kessel's, but it is inside the measurement. Direct MCP sessions avoid it.
- **Stale Hermes schema cache:** the Kessel runs passed `return_image="always"` on 17 of 17 `kessel_run` calls (1.6 PNGs/run vs native's 2.2, a lower bound) because Hermes served a cached MCP schema from before `765da1a` (`~/.hermes/cache/mcp_schema_cache.json`). Since then `return_image` was removed from the advertised schema, and `kessel setup` clears Hermes' `mcp_schema_cache.json`.
- **Driver binary:** Hermes resolves its bundled `cua-driver 0.82.1` (`~/.hermes/tools/cua-driver-0.82.1-linux-x64`), not any older `cua-driver` binary on `PATH`.
- **Costs:** Kessel's schema fetch and cache writes eat part of the token saving.
- **Native errors:** on OrcaSlicer, native hit `background_unavailable` on `click_xy` and a key press, and once briefly stole foreground. Kessel's one tool error recovered in the next call.
- **Wall-clock** includes process startup, MCP server startup and model latency; a cold prompt cache hits whichever side ran first. `png_count` for native is a lower bound.

</details>

## Quick Start

Install, wire your agents, check the environment.

```bash
git clone --branch v1.0.1 --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py
kessel setup --dry-run   # preview what would be wired; touches nothing
kessel setup             # wire every detected harness
kessel doctor            # check the environment
```

Pinned tag, no `curl | bash`, no AUR, no `npm`. `install.py` is pure stdlib and prints every command before running it. On a terminal it opens an interactive wizard (Auto or Manual mode, OCR languages, harness picker, optional bar widget); Ctrl+C aborts with zero changes.

<details>
<summary>Manual step-by-step installation</summary>

```bash
uv venv --system-site-packages --python /usr/bin/python3 ~/.local/share/kessel/venv
uv pip install --python ~/.local/share/kessel/venv/bin/python git+https://github.com/jcperdomoybarra/kessel@v1.0.1
ln -sf ~/.local/share/kessel/venv/bin/kessel ~/.local/bin/kessel
kessel setup --dry-run
kessel setup
```

- `uv` and `python-gobject` already ship with Omarchy. Optional OCR packages (`python-pillow`, `python-numpy`, `tesseract`, `tesseract-data-<lang>`) are detected by `kessel setup`, which offers `omarchy pkg add`.
- `@v1.0.1` pins an immutable tag. `--system-site-packages` lets the venv see system `python-gobject` (AT-SPI2); `uv tool install` cannot do that. On other distros, `pipx install --system-site-packages git+https://github.com/jcperdomoybarra/kessel@v1.0.1` works too.
- OCR languages: `tesseract-data-eng` is always the base. `kessel setup` reads `$LANG` and accepts a repeatable `--ocr-lang <iso3>` (`kessel setup --ocr-lang spa --ocr-lang deu`).

</details>

<details>
<summary>What <code>kessel setup</code> does</summary>

It is pure standard library. It detects Claude Code, OpenCode, Codex CLI, Antigravity and Hermes (or only those you name with a repeatable `--harness <name>`), adds `kessel serve-mcp` to each MCP config and installs `SKILL.md` in its skills directory. Other settings are kept, every edited file is backed up (`<file>.kessel.bak`) and written atomically, and `kessel setup --uninstall` removes only what it added. For Hermes it also clears the stale `~/.hermes/cache/mcp_schema_cache.json` so schema changes are picked up (previewed under `--dry-run`).

On Omarchy it checks the OCR packages with `omarchy-pkg-missing` and never installs silently: it asks `[y/N]` on a terminal, or you pass `--install-deps`.

</details>

<details>
<summary>Bar widget, overlay and manual MCP setup</summary>

Omarchy (Hyprland / Wayland):

```bash
kessel-omarchy-install              # same as: python -m kessel.adapters.omarchy.install
```

Then add **Kessel CDP** to the bar from the Omarchy settings. Use `--dry-run` to preview and `--uninstall` to remove it.

XFCE panel (needs `xfce4-genmon-plugin`; a dry run until you pass `--apply`):

```bash
python -m kessel.adapters.xfce.install --apply
```

Without `kessel setup`, the server command is `kessel serve-mcp`. For Claude Code:

```bash
claude mcp add --transport stdio kessel -- kessel serve-mcp
```

Antigravity, OpenCode, Codex and Hermes take the same command; see [docs/HARNESSES.md](docs/HARNESSES.md).

Tools: `kessel_run`, `kessel_doctor`, `kessel_windows`, `kessel_launch`, `kessel_focus`, `kessel_move`, `kessel_inspect`, `kessel_capture`, `kessel_press`, `kessel_fill`, `kessel_keys`, `kessel_type`, `kessel_click_xy`, `kessel_scroll`, `kessel_media`. Agents should start with `kessel_run`.

</details>

## CLI and installer options

| Command | Purpose |
|---|---|
| `kessel doctor` | Check the install and report anything missing. |
| `kessel setup [--dry-run] [--harness NAME] [--install-deps] [--uninstall]` | Wire (or unwire) `kessel serve-mcp` and the skill. |
| `kessel uninstall [--purge] [--yes] [--dry-run]` | Remove Kessel (Lite) or everything (`--purge`). |
| `kessel cdp on\|off\|status` | Toggle Chrome DevTools Protocol for browsers. |
| `kessel-omarchy-install [--dry-run] [--uninstall]` | Install or remove the Omarchy bar widget and overlay. |

<details>
<summary>All <code>install.py</code> flags</summary>

With `--yes`, `--dry-run`, `--uninstall`, `--purge` or no terminal (CI, pipes) it never prompts.

| Flag | What it does |
|---|---|
| *(none, on a terminal)* | Interactive wizard. |
| `--yes`, `-y` | Auto mode without prompts. Respects `--harness`, `--ocr-lang`, `--no-deps` and the plugin flags. |
| `--manual` | Show each command and ask `[Y/n]` before running it. |
| `--dry-run` | Print every planned action; change nothing. |
| `--harness NAME` | Wire only this harness (repeatable: `claude`, `opencode`, `codex`, `antigravity`, `hermes`). |
| `--ocr-lang ISO3` | Extra `tesseract-data-<ISO3>` package (repeatable). |
| `--no-deps` | Do not install OS packages. |
| `--with-omarchy-plugin` / `--no-omarchy-plugin` | Install or skip the bar widget + overlay. |
| `--uninstall` | Lite uninstall (keeps your data and backups). |
| `--purge` | Zero-trace uninstall; implies `--uninstall`. |
| `--venv-dir`, `--bin-dir`, `--data-dir`, `--config-dir` | Override locations (testing). `XDG_*` variables are respected. |

```bash
python3 ~/.local/share/kessel/src/install.py --yes --harness opencode --ocr-lang fra --with-omarchy-plugin
python3 ~/.local/share/kessel/src/install.py --dry-run
```

</details>

## Uninstall

`kessel uninstall` works for any install method. **Lite** keeps your data; **`--purge`** leaves nothing behind. Both accept `--dry-run` and `--yes`.

```bash
kessel uninstall            # Lite
kessel uninstall --purge    # zero-trace
```

<details>
<summary>Exactly what Lite and Purge touch</summary>

`install.py --uninstall` / `--purge` do the same and also accept `--manual`; a copy lives at `~/.local/share/kessel/install.py` as a fallback.

**Lite** removes the bar widget, Kessel's harness entries and skill (`kessel setup --uninstall`), the symlinks `~/.local/bin/kessel` and `~/.local/bin/kessel-omarchy-install`, and the venv. It keeps `~/.config/kessel`, `engram.db`, `brave-cdp-profile`, `~/.local/share/kessel/src` and every `*.kessel.bak`.

**Purge** removes all of that plus, in order (data dir last): `$XDG_RUNTIME_DIR/kessel-overlay.sock`; the `<file>.kessel.bak*` backups beside the five harness configs (`~/.claude.json`, `~/.config/opencode/opencode.json`, `~/.codex/config.toml`, `~/.gemini/config/mcp_config.json`, `~/.hermes/config.yaml`; your own configs are never touched); `~/.config/kessel`; and `~/.local/share/kessel`.

- A git clone is deleted only if it lives inside `~/.local/share/kessel`; one elsewhere (`~/Projects/kessel`) is yours to remove.
- OS packages are never removed. To drop the OCR packages: `omarchy pkg drop tesseract tesseract-data-eng` (plus any extra `tesseract-data-<lang>`).

</details>

## 20-second demo: voice to desktop

Hyprland split on Omarchy: a terminal with Claude Code (or OpenCode) on the left, a real app or the isolated Brave on the right, the Omarchy bar on top.

1. Press the **Superwhisper** shortcut and say a multi-step desktop instruction.
2. The agent sends one `kessel_run` batch. The passive Wayland overlay highlights every click in real time, in about 1–2 s and with no PNG sent to the model.
3. The process exits and Kessel is back to `0 MB` idle RAM.

## Platform support

The driver is autodetected from the session. `KESSEL_DRIVER` or `--driver` forces one.

**Tested & supported (live QA verified):**

| Driver | Covers | Status |
|---|---|---|
| `hyprland_atspi` | Hyprland (Omarchy), Wayland | **Tested & supported** — live QA verified |
| `x11_atspi` | XFCE / X11 (Linux Mint), plus **Hermes Bot Screen** (`Xvnc + XFCE`). The same driver also targets other X11 desktops (Cinnamon, MATE, i3, Openbox), but those have not been individually live-tested. | **Tested & supported** — live QA verified on XFCE / X11 and Hermes Bot Screen |

**Experimental / in the backlog (code + unit tests only, live QA pending):**

| Driver | Covers | Status |
|---|---|---|
| `kde_wayland` | KDE Plasma (KWin 6) | Experimental / backlog — unit-tested, live QA pending |
| `gnome_wayland` | GNOME (Mutter) | Experimental / backlog — unit-tested, live QA pending |
| `windows_uia` | Windows (Win32 + UI Automation) | Experimental / backlog — unit-tested, live QA pending; selectable only on Windows |

On XFCE / Linux Mint, install `python3-gi gir1.2-glib-2.0 at-spi2-core python3-pil` and set `ACCESSIBILITY_ENABLED=1` in `~/.xprofile` or `~/.config/environment.d/91-kessel.conf`. `kessel doctor` reports anything that is missing.

## Documentation

- [Product & release strategy](docs/PRODUCT.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Usage & CLI reference](docs/USAGE.md)
- [Harnesses & MCP setup](docs/HARNESSES.md)
- [Drivers & desktop support](docs/DRIVERS.md)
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
