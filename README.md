# Kessel

**Give your coding agent real hands on Omarchy (Hyprland), XFCE and Windows 11 (experimental). Computer use for any MCP harness, structured first, pixels last, zero daemon.**

![Status: Work in Progress](https://img.shields.io/badge/status-work%20in%20progress-yellow)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Tested: Omarchy & XFCE](https://img.shields.io/badge/tested-Omarchy%20%28Hyprland%29%20%7C%20XFCE%20%28X11%29-orange)
[![GitHub Sponsors](https://img.shields.io/badge/Sponsor-GitHub-ea4aaa?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/jcperdomoybarra)
[![Ko-fi](https://img.shields.io/badge/Support-Ko--fi-FF5E5B?logo=ko-fi&logoColor=white)](https://ko-fi.com/jcperdomoybarra)

<!-- TODO: drop 15-20s English hero demo GIF here once recorded:
![Kessel 20-second demo](docs/assets/demo.gif)
-->

> [!NOTE]
> **Work in Progress:** Kessel is under active development. Live-tested and supported today on **Omarchy (Hyprland)** and **Linux Mint (XFCE / X11)**. **Windows 11** is experimental (see Platform support). Other desktops and operating systems are in the backlog.

Kessel is a standalone **computer-use MCP server** (desktop and browser automation) for **Claude Code, OpenCode, Codex, Antigravity, and Hermes**. Instead of burning turns in a blind screenshot loop, it reads the accessibility tree (AT-SPI2), the browser DOM and page text (isolated CDP), and local OCR, runs whole multi-step batches locally, and exits when done (**`0 MB` idle RAM**, no daemon).

Pair it with **Superwhisper** on Omarchy for real voice-to-desktop control: speak the task, your agent plans it, Kessel drives the apps. Looking for an open, harness-agnostic alternative to Skydive on Omarchy? *Working on it.*

```bash
git clone --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py
```

---

## Why Kessel

One `kessel_run` call replaces a slow screenshot loop, and nothing stays resident when your agent is idle.

| | |
|---|---|
| **`0 MB` idle RAM** | No daemons. `kessel serve-mcp` starts on demand with your agent and exits with it. |
| **Batch execution** | `kessel_run` executes 1 to 20 steps locally (`launch`, `maximize`, `click_text`, `fill`, `wait_text`, `wait_settled`…) and stops on the first failure. |
| **Fast web via isolated CDP** | Drives real Chromium/Brave over a loopback port with a dedicated profile: reads controls and page paragraphs in milliseconds, never touching your personal profile. |
| **Local OCR for opaque apps** | 3D slicers, CAD, Electron and canvas apps are read with Tesseract/RapidOCR, speculative settle OCR and per-batch frame caching. |
| **MPRIS media control** | Play/pause/next over D-Bus in ~20 ms, no screenshot, no focus steal. |
| **`RiskGuard`** | Blocks destructive actions (send, post, delete, buy, overwrite, password prompts) unless explicitly confirmed. |
| **Native Wayland & X11 input** | `wlr_virtual_pointer` + virtual keyboard following your XKB layout on Wayland; `libX11`/`libXtst` on X11. No `xdotool`, no `ydotoold`. |

<details>
<summary>More: overlay, bar widgets, tests, voice</summary>

- **Passive `layer-shell` overlay:** highlights each click in real time without taking input or focus.
- **Omarchy and XFCE bar widgets:** toggle CDP and monitor status directly from your panel.
- **Tested:** 1,500+ unit tests plus live Omarchy/Hyprland smoke checks.
- **Voice to desktop:** pair with Superwhisper on Omarchy: speak an instruction, your agent plans it, Kessel runs it.

</details>

## How Kessel compares

Modern agents already ship capable built-in computer-use tools. Kessel's niche is concrete: **one standalone MCP server that gives any agent harness on Omarchy or XFCE the same fast, structured desktop toolkit.**

| | Kessel | Built-in computer-use tools |
|---|---|---|
| **Works with** | Any MCP harness on Omarchy or XFCE: Claude Code, OpenCode, Codex, Antigravity, Hermes | Tied to one agent/harness |
| **Steps per call** | 1 to 20 batched, verified locally | Typically one action per tool call |
| **Idle footprint** | `0 MB`, nothing resident | Depends on the tool |
| **Browser** | Isolated-profile CDP (DOM controls + page text in ~20 ms) | Pixel or accessibility driven |
| **Opaque apps** | Local OCR + `click_text` + speculative settle sensors | Screenshot/vision-driven |
| **Media** | MPRIS over D-Bus | Window + clicks |
| **Safety** | Built-in `RiskGuard` (actions, dialogs & password prompts) | Mostly prompt-level |

## Performance

![Kessel live performance breakdown and architecture](docs/assets/benchmark.svg)

Measured live on Omarchy / Hyprland with **Claude Sonnet 5.6** driving Kessel MCP directly (zero terminal/shell shortcuts, **4/4 PASS**):

| Task | Kessel execution | Total wall-clock (incl. LLM) | Tool calls |
|---|---:|---:|---:|
| Calculator (`42 × 7`) | `4.6 s` | `17.8 s` | `4` |
| 3 Webs → Wikipedia → `omawrite` (CDP) | `14.8 s` | `49.4 s` | `11` |
| Multi-window (`omacalc` + `omawrite`) | `25.2 s` | `63.7 s` | `11` |
| OrcaSlicer 3D (`3DBenchy` + slice) | `35.9 s` | `66.2 s` | `9` |
| **Overall mean** | **`20.1 s`** | **`49.3 s`** | **`8.8`** |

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
| `windows_uia` | **Windows 11**, Win32 + UI Automation | **Experimental** |

On XFCE / Linux Mint, install `python3-gi gir1.2-glib-2.0 at-spi2-core python3-pil python3-venv` and set `ACCESSIBILITY_ENABLED=1` in `~/.xprofile` or `~/.config/environment.d/91-kessel.conf`, then run the same Quick Start command (`kessel doctor` reports anything missing).

### Windows 11 (experimental)

One command in PowerShell. It opens a window that follows your Windows theme and accent colour (English or Spanish), with the same choices as the Omarchy installer: Automatic or Manual, OCR languages, agents, an optional tray icon (isolated browser toggle and click highlight), a summary before anything changes, and uninstall.

```powershell
irm https://raw.githubusercontent.com/jcperdomoybarra/kessel/main/install.ps1 -OutFile $env:TEMP\kessel.ps1; powershell -ep Bypass -File $env:TEMP\kessel.ps1
```

It installs what is missing (Python, Tesseract, VC++ runtime) with `winget`; Git is not needed. Console mode: add `-Yes` (unattended) or `-DryRun`; other flags are `-Manual`, `-Harness NAME`, `-OcrLang french`, `-NoDeps`, `-Tray`, `-Uninstall`, `-Purge`, `-Ref BRANCH`.

<details>
<summary>Manual installation from a clone</summary>


```powershell
winget install Python.Python.3.13
winget install Git.Git
git clone https://github.com/jcperdomoybarra/kessel.git
cd kessel
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[windows]"
winget install UB-Mannheim.TesseractOCR
winget install Microsoft.VCRedist.2015+.x64
.venv\Scripts\kessel.exe setup
.venv\Scripts\kessel.exe doctor
```

</details>

- Manual installs only: copy `spa.traineddata` from [`tesseract-ocr/tessdata_fast`](https://github.com/tesseract-ocr/tessdata_fast/raw/main/spa.traineddata) into `C:\Program Files\Tesseract-OCR\tessdata` (the winget Tesseract package does not include it). `kessel setup` only prints these Windows dependency hints; it does not install them.
- **Limitations:** RapidOCR lacks `ñ` and `€` (use Tesseract with `spa+eng`); elevated (Administrator) windows are not supported unless Kessel runs elevated too; no media control and no virtual desktop management. `launch` starts any program requested by name — including `cmd` or `powershell` — without confirmation, same as on Linux; when a `.cmd`/`.bat` launcher needs `cmd.exe`, arguments/paths with shell metacharacters are rejected instead of escaped.

**Planned (backlog):** KDE Plasma (Wayland), GNOME (Wayland).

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

## Support

If Kessel saves you time:

[![GitHub Sponsors](https://img.shields.io/badge/Sponsor-GitHub-ea4aaa?style=for-the-badge&logo=githubsponsors&logoColor=white)](https://github.com/sponsors/jcperdomoybarra)
[![Ko-fi](https://img.shields.io/badge/Support-Ko--fi-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/jcperdomoybarra)
