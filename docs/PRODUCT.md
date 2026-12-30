# Kessel — Product & Release Strategy

Single source of truth for Kessel's product positioning, target users, distribution channels, installation standards, and release roadmap.

---

## 1. Product Positioning

**One-line pitch:**
> Give your terminal AI agent (`Claude Code`, `OpenCode`, `Codex CLI`, `Antigravity`, `Hermes`) native Hyprland/Wayland (and X11/XFCE) eyes and hands — **zero daemons, `0 MB` idle RAM, and near-zero screenshots**.

### Target Users & Core Stack
1. **Primary community showcase — Omarchy / Hyprland users:**
   - Already live in terminal agents (`Claude Code`, `OpenCode`, `Codex CLI`, `Antigravity`) and native Wayland tiling.
   - Already have **Superwhisper** built into Omarchy → **Voice-to-Desktop-Action** (`Superwhisper → Claude Code/OpenCode → Kessel → Wayland overlay`).
   - Value clean, auditable, zero-daemon, zero-bloat tools.
2. **Secondary production target — X11 / XFCE & Hermes Bot Screen:**
   - Isolated X11/XFCE displays (`Xvnc + XFCE`) and Linux Mint / X11 desktops via `libX11`/`libXtst` `ctypes` (no `xdotool`/`wmctrl`/`scrot`/`xclip`).

### Key Differentiators
- **Structured-first:** AT-SPI2 + MPRIS + isolated-profile CDP before pixels (~5–240 ms, 0 image tokens).
- **Zero-daemon (`0 MB` idle RAM):** CLI one-shot or `serve-mcp` / `serve-stdio` exiting cleanly on idle.
- **Native Wayland input:** `wlr_virtual_pointer` + native `wl_keyboard` (respects user layout, zero `ydotoold`).
- **Safe by default:** `RiskGuard` blocks destructive actions (delete, send, post, replace, discard) unless explicitly confirmed; isolated CDP browser profile never touches personal browser sessions.
- **Passive Wayland `layer-shell` overlay:** visual feedback showing where the agent clicks/acts in real time (`~0.06 ms` UNIX socket hook) without stealing focus or mouse.

---

## 2. Two-Repo Distribution Strategy (Omarchy Ecosystem)

| Repository | Role | Installation |
|---|---|---|
| **`jcperdomoybarra/kessel`** | Core engine (`kessel` CLI, `serve-mcp`, `kessel setup`, Hermes/Antigravity/XFCE/Omarchy adapters) | Preinstalled `uv` + `python-gobject` (optional OCR/vision packages via `omarchy pkg add`) + one command: `git clone --branch v1.0.0 --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py` (stdlib `install.py`: `uv venv --system-site-packages`, `uv pip install`, `kessel setup --install-deps`; interactive wizard on a TTY; flags `--yes`, `--manual`, `--dry-run`, `--harness`, `--ocr-lang`, `--no-deps`, `--with-omarchy-plugin`/`--no-omarchy-plugin`, `--uninstall`, `--purge`) |
| **`jcperdomoybarra/omarchy-kessel`** *(dedicated public repo for `plugins.omarchy.org`)* | Omarchy bar widget (`kessel-cdp`) + passive Wayland overlay (`manifest.json`, QML, `README.md`, `LICENSE`, `preview.gif` at root) | Native Omarchy marketplace: `omarchy plugin add https://github.com/jcperdomoybarra/omarchy-kessel.git --enable` |

### Quick Start (Omarchy)
```bash
git clone --branch v1.0.0 --depth 1 https://github.com/jcperdomoybarra/kessel.git ~/.local/share/kessel/src && python3 ~/.local/share/kessel/src/install.py
```
Pinned tag, no `curl | bash`, no AUR, no `npm`. Missing official Arch packages are installed via `omarchy pkg add`, detected harnesses are wired with backups. On a terminal it runs an interactive wizard: **Auto** (recommended) or **Manual** (every command shown with `[Y/n]` before it runs), OCR languages (`$LANG` + `eng` + extras), a harness picker that highlights the Omarchy default agent (`omarchy-default-agent`), and an optional Omarchy bar widget + Wayland overlay, followed by a summary and `Proceed? [Y/n]` (Ctrl+C aborts with zero changes). Non-interactive flags: `--yes`, `--manual`, `--dry-run`, `--harness`, `--ocr-lang`, `--no-deps`, `--with-omarchy-plugin`/`--no-omarchy-plugin`, `--uninstall`, `--purge`. Removal has two tiers: Lite `--uninstall` (unwires harnesses, removes bar widget, symlinks and venv; keeps config, Engram, Brave profile, `src` and `.kessel.bak` backups) and zero-trace `--purge` (also removes config, the whole data dir, overlay socket and Kessel's backups; never OS packages, prints an optional `omarchy pkg drop` hint). Both support `--dry-run` and `--manual`. Auxiliary commands: `kessel doctor`, `kessel setup`, `kessel cdp on|off|status`, `kessel-omarchy-install` (full table in the README, "Installer options & auxiliary commands"). The manual `uv venv` / `uv pip install` / `kessel setup --dry-run` steps stay documented in the README.

### Security & Installation Principles (Non-Negotiable)
- **No `npm`, no `curl | bash`, no AUR, no hidden remote scripts.**
- System dependencies on Omarchy come strictly from official Arch/Omarchy repos via `omarchy pkg add` (never AUR), checked first with `omarchy-pkg-missing` (zero `sudo` if already installed).
- `kessel setup` is pure Python stdlib:
  - `--dry-run` shows exact planned changes without touching disk.
  - Automatic backups + atomic writes before modifying any harness config.
  - Clean `--uninstall` (Lite) and zero-trace `--purge` in `install.py`.
  - Never installs system packages silently; prompts explicitly (`[y/N]`) or requires `--install-deps`.
  - **Configurable OCR language:** autodetects `$LANG` (`es_*` → `tesseract-data-spa`, `fr_*` → `tesseract-data-fra`, `de_*` → `tesseract-data-deu`, etc., with `tesseract-data-eng` as base) and accepts repeatable `--ocr-lang <iso3>`.
- **Omarchy Plugin Marketplace (`SECURITY.md`) compliance** for the dedicated plugin repo:
  - Pin external references to immutable tags/commits (`@v1.0.0` or PyPI).
  - No `install`/`setup` shell scripts or `sudo` calls inside the plugin repo (state explicitly *"No sudo or pkexec is required"*).
  - Runtime sockets/PIDs strictly under `$XDG_RUNTIME_DIR` (never `/tmp`).
  - Include an animated `preview.gif` at root (auto-plays on card hover in `plugins.omarchy.org`).

---

## 3. Licensing & Funding

- **License:** `MIT` (clean, standard in Omarchy & MCP tooling).
- **Funding:** Global account-level [`jcperdomoybarra/.github/.github/FUNDING.yml`](https://github.com/jcperdomoybarra/.github/blob/main/.github/FUNDING.yml) (`github: [jcperdomoybarra]` + `ko_fi: jcperdomoybarra`) — automatically enables the native GitHub **Sponsor** button across all public repos, plus one discreet line at the bottom of `README.md`.

---

## 4. Launch Demo Concept (20 Seconds)

Hyprland split-screen tiling on Omarchy:
- **Left pane:** Terminal with **Claude Code** (or **OpenCode**).
- **Right pane:** Real desktop app / isolated Brave + Omarchy bar visible at top.
- **Flow:**
  1. Trigger **Superwhisper** and speak a multi-step desktop instruction to Claude Code.
  2. Claude Code runs a single `kessel_run` batch; the **passive Wayland overlay** highlights each click in real time (~1–2 s total, zero PNGs sent to the LLM).
  3. Show process exit / `0 MB` idle RAM.

---

## 5. Release Roadmap

### `v1.0.0` — Omarchy + XFCE/Bot Screen Release (Code Freeze)
- [x] Core engine + Omarchy Hyprland/Wayland + X11/XFCE Bot Screen + 1,231 unit tests + 25/25 Omarchy parity.
- [x] `RiskGuard` destructive dialog confirmation fix (task 41 security gap).
- [x] Omarchy adapter packaged in `kessel/adapters/omarchy/`.
- [x] `v1.0.0` version bump, `MIT` license, public repo hygiene (private URLs/notes removed).
- [x] Safe `kessel setup` (stdlib, `--dry-run`, backups, `--uninstall`, `omarchy pkg add` opt-in, locale-aware `--ocr-lang`).
- [x] Final `README.md` (pinned install, Superwhisper + terminal agent pitch, 20 s demo script).
- [x] `git tag v1.0.0`.

### Post-`v1.0.0` — Omarchy Marketplace Listing
- [ ] Publish dedicated `jcperdomoybarra/omarchy-kessel` plugin repo (`manifest.json`, QML, `LICENSE`, `README.md`, `preview.gif`) and submit to `omacom/omarchy-plugin-marketplace`.
- [ ] Record 20 s demo GIF/video and share with the Omarchy community.

### `v1.1` — Real-World Polish & Speed (Deferred)
- [ ] Tune visual fallback latencies (`wait_visual_settled` `stable_ms` / OCR miss path) without introducing flakiness.
- [ ] Split large modules (`runner.py`, `atspi.py`) into focused submodules.
- [ ] Remaining minor quirks from `BACKLOG.md` (34, 38, 40, 41) only as encountered in real daily use.
- [ ] Optional PyPI publication (`uv pip install kessel` into the system-site venv).

### `v2.0` — Future Expansion (Deferred)
- [ ] KDE Plasma & GNOME Wayland live QA (drivers already unit-tested).
- [x] Windows 11 UI Automation driver (`drivers/windows_uia/`) — experimental, manual install from a clone.
