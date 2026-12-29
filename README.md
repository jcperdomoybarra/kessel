# Kessel

**Desktop and browser automation for LLM agents on Linux. Structured first, pixels last, and no daemon.**

![Status: Work in Progress](https://img.shields.io/badge/status-work%20in%20progress-yellow)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Linux](https://img.shields.io/badge/platform-Linux-lightgrey)
![Wayland + X11](https://img.shields.io/badge/display-Wayland%20%7C%20X11-orange)
![Version 1.0.1](https://img.shields.io/badge/version-1.0.1-informational)

<!-- TODO: drop 15-20s English hero demo GIF here once recorded:
![Kessel 20-second demo](docs/assets/demo.gif)
-->

> [!NOTE]
> **Work in Progress:** Kessel is under active development. Live-tested and supported today on **Hyprland (Omarchy)** and **XFCE / X11 (Linux Mint)**. Other desktops and operating systems are in the backlog.

Kessel is a standalone MCP server that lets **any Linux MCP agent** (Claude Code, OpenCode, Codex, Antigravity, Hermes) drive real desktop apps and browsers. It reads the accessibility tree (AT-SPI2), the browser (CDP DOM + page text) and local OCR before ever sending a screenshot, and executes whole batches of steps locally.

Nothing stays resident: **`0 MB` idle RAM**, no daemons, no mandatory Python dependencies.

```bash
git clone --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py
```

---

## Why Kessel

Structured perception first, pixels last, and nothing left running. One `kessel_run` call replaces a long screenshot loop.

| | |
|---|---|
| **`0 MB` idle RAM** | No daemons. `kessel serve-mcp` starts on demand with your agent and exits with it. |
| **Batch execution** | `kessel_run` executes 1–20 steps locally (`launch`, `maximize`, `click_text`, `fill`, `wait_text`, `wait_settled`…) and stops on the first failure. |
| **Fast web via isolated CDP** | Drives real Chromium/Brave over a loopback port with a dedicated profile — reads controls and page paragraphs in milliseconds, never touching your personal profile. |
| **Local OCR for opaque apps** | 3D slicers, CAD, Electron and canvas apps are read with Tesseract/RapidOCR, speculative settle OCR and per-batch frame caching. |
| **MPRIS media control** | Play/pause/next over D-Bus in ~20 ms, no screenshot, no focus steal. |
| **`RiskGuard`** | Blocks destructive actions (send, post, delete, buy, overwrite, password prompts) unless explicitly confirmed. |
| **Native Wayland & X11 input** | `wlr_virtual_pointer` + virtual keyboard following your XKB layout on Wayland; `libX11`/`libXtst` on X11. No `xdotool`, no `ydotoold`. |

<details>
<summary>More: overlay, bar widgets, tests</summary>

- **Passive `layer-shell` overlay:** highlights each click in real time without taking input or focus.
- **Omarchy and XFCE bar widgets:** toggle CDP and monitor status directly from your panel.
- **Tested:** 1,500+ unit tests plus live Hyprland/Omarchy smoke checks.
- **Voice to desktop:** pair with Superwhisper on Omarchy — speak an instruction, your agent plans it, Kessel runs it.

</details>

## How Kessel compares

Modern agents already ship capable built-in computer-use tools. Kessel's niche is concrete: **one standalone MCP server that gives any Linux MCP agent the same fast, structured desktop toolkit.**

| | Kessel | Built-in computer-use tools |
|---|---|---|
| **Works with** | Any MCP agent on Linux: Claude Code, OpenCode, Codex, Antigravity, Hermes | Tied to one agent/harness |
| **Steps per call** | 1–20 batched, verified locally | Typically one action per tool call |
| **Idle footprint** | `0 MB`, nothing resident | Depends on the tool |
| **Browser** | Isolated-profile CDP (DOM controls + page text in ~20 ms) | Pixel or accessibility driven |
| **Opaque apps** | Local OCR + `click_text` + speculative settle sensors | Screenshot/vision-driven |
| **Media** | MPRIS over D-Bus | Window + clicks |
| **Safety** | Built-in `RiskGuard` (actions, dialogs & password prompts) | Mostly prompt-level |

## Benchmark

![Kessel vs Built-in computer-use benchmark and architecture](docs/assets/benchmark.svg)

Measured on the same ThinkPad (Omarchy / Hyprland) with **Claude Sonnet 5.6**, 4 real desktop & web tasks × 2 counter-balanced rounds (**16/16 PASS**):

| Task | Kessel | Built-in computer-use |
|---|---|---|
| Calculator (`42 × 7`) | `24.7 s · 6.5 calls · 193k tok · $0.047` | `21.4 s · 5.5 calls · 175k tok · $0.088` |
| Multi-window (`omacalc` + `omawrite`) | **`57.5 s · 9.5 calls · 281k tok · $0.107`** | `73.9 s · 18.0 calls · 568k tok · $0.178` |
| 3 Webs → Wikipedia → `omawrite` (CDP) | **`60.1 s · 9.0 calls · 348k tok · $0.171`** *(best: 30.4 s)* | `78.8 s · 10.5 calls · 331k tok · $0.140` |
| OrcaSlicer 3D (`3DBenchy` + slice) | **`76.6 s · 15.5 calls · 591k tok · $0.233`** | `77.6 s · 13.5 calls · 416k tok · $0.191` |
| **Overall mean (8 runs each)** | **`54.7 s · 10.1 calls · 353k tok · $0.140`** | `62.9 s · 11.9 calls · 372k tok · $0.149` |

## Quick Start

One command installs Kessel into a private venv, wires every detected agent harness (Claude Code, OpenCode, Codex, Antigravity, Hermes) and checks your environment:

```bash
git clone --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py
```

On a terminal it opens an interactive wizard with two modes:
- **Auto (recommended):** creates the venv, links `kessel`, installs optional OCR packages (on Omarchy), wires your harnesses and runs `kessel doctor`.
- **Manual:** prints every command and asks `[Y/n]` before running it.

No `curl | bash`, no `sudo`, no `npm`. Prefer to let your agent install it? Pass `--yes` so it runs non-interactively:

```bash
git clone --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py --yes
```

<details>
<summary>Manual step-by-step installation &amp; bar widgets</summary>

```bash
uv venv --system-site-packages --python /usr/bin/python3 ~/.local/share/kessel/venv
uv pip install --python ~/.local/share/kessel/venv/bin/python ~/.local/share/kessel/src
ln -sf ~/.local/share/kessel/venv/bin/kessel ~/.local/bin/kessel
kessel setup
kessel doctor
```

- `--system-site-packages` lets the venv see system `python-gobject` (AT-SPI2). On Linux Mint / Debian / Ubuntu, `install.py` falls back automatically to `python3 -m venv --system-site-packages` + `pip` if `uv` is not installed.
- **Omarchy bar widget + overlay:** `kessel-omarchy-install` (then enable **Kessel CDP** in Omarchy bar settings).
- **XFCE panel widget:** `python -m kessel.adapters.xfce.install --apply` (requires `xfce4-genmon-plugin`).
- **Manual MCP server command:** `kessel serve-mcp` (see [docs/HARNESSES.md](docs/HARNESSES.md)).

</details>

## CLI reference

| Command | Purpose |
|---|---|
| `kessel doctor` | Check the install and report anything missing. |
| `kessel setup [--dry-run] [--harness NAME] [--install-deps] [--uninstall]` | Wire (or unwire) `kessel serve-mcp` and `SKILL.md`. |
| `kessel uninstall [--purge] [--yes] [--dry-run]` | Remove Kessel (Lite) or everything (`--purge`). |
| `kessel cdp on\|off\|status` | Toggle Chrome DevTools Protocol for the isolated browser. |
| `kessel-omarchy-install [--dry-run] [--uninstall]` | Install or remove the Omarchy bar widget and overlay. |

<details>
<summary>All <code>install.py</code> flags &amp; Uninstall details</summary>

| Flag | What it does |
|---|---|
| *(none, on a terminal)* | Interactive wizard (Auto / Manual). |
| `--yes`, `-y` | Auto mode without prompts. |
| `--manual` | Show each command and ask `[Y/n]` before running it. |
| `--dry-run` | Print every planned action; change nothing. |
| `--harness NAME` | Wire only this harness (repeatable: `claude`, `opencode`, `codex`, `antigravity`, `hermes`). |
| `--ocr-lang ISO3` | Extra `tesseract-data-<ISO3>` package (repeatable). |
| `--no-deps` | Do not install OS packages. |
| `--with-omarchy-plugin` / `--no-omarchy-plugin` | Install or skip the Omarchy bar widget + overlay. |
| `--uninstall` | Lite uninstall (keeps user data and backups). |
| `--purge` | Zero-trace uninstall (removes config, `engram.db`, `brave-cdp-profile`, backups and clone under `~/.local/share/kessel`). |

</details>

## Platform support

The driver is autodetected from the session (`KESSEL_DRIVER` or `--driver` forces one).

| Driver | Desktop | Status |
|---|---|---|
| `hyprland_atspi` | **Hyprland (Omarchy)**, Wayland | **Tested & supported** |
| `x11_atspi` | **XFCE / X11 (Linux Mint)** & `Xvnc + XFCE` | **Tested & supported** |

On XFCE / Linux Mint, install `python3-gi gir1.2-glib-2.0 at-spi2-core python3-pil python3-venv` and set `ACCESSIBILITY_ENABLED=1` in `~/.xprofile` or `~/.config/environment.d/91-kessel.conf`, then run the same Quick Start command (`kessel doctor` reports anything missing).

**Planned (backlog):** KDE Plasma (Wayland), GNOME (Wayland), Windows (UI Automation).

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
