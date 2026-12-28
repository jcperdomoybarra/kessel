# Kessel Usage & CLI Reference

Kessel can be used directly from the shell as a **one-shot CLI**, as a **long-lived per-session NDJSON server** (`serve-stdio`), or as the **`computer_use` backend for Hermes Agent**.

---

## 1. Environment Check (`doctor`)

Always start by checking your environment:

```bash
python3 -m kessel.cli.main doctor
# Or if installed on PATH:
kessel doctor
# Force a specific driver:
kessel --driver x11 doctor
kessel doctor --json
```

`doctor` is read-only and never modifies system configuration. Exit code `0` means all required checks for the active driver passed (`warn` entries are optional capabilities such as Pillow or AT-SPI2 on Hermes Bot Screen).

---

## 2. One-Shot CLI Commands

Every command supports `--json` (before or after the subcommand) and `--driver <name|module:factory>`.

### Window Management

```bash
kessel windows                              # List windows across all workspaces (incl. scratchpad)
kessel focus brave                          # Focus window matching id, pid, app, or title substring
kessel move brave 2                         # Move window to workspace 2
kessel move brave 2 --follow                # Move window and switch to workspace 2
```

### Structured Inspection & Safe Actions

```bash
kessel inspect                              # Inspect focused window (falls back to visual if opaque)
kessel inspect brave --max 100              # Inspect specific window, cap at 100 elements
kessel inspect brave --no-visual            # AT-SPI2 only (never take a screenshot)
kessel inspect brave --all                  # Include off-screen controls

kessel press brave --index 5                # Activate control #5 in background (AT-SPI2 DoAction)
kessel press brave --match "Search"         # Activate control matching label substring
kessel press brave --match "Post" --confirmed   # Explicitly confirm a RiskGuard-blocked action

kessel fill omawrite --index 2 "Hello"      # Fill via background EditableText + read-back
kessel fill brave --match "Search" "kessel" --foreground --submit
```

### Raw Input & Visual Fallback (Foreground Only)

```bash
kessel capture                              # Capture focused window / monitor PNG
kessel capture brave --out /tmp/brave.png   # Save PNG with Set-of-Marks labels
kessel capture brave --no-som --out shot.png

kessel keys "ctrl+l" --window brave --foreground
kessel click-xy 640 360 --foreground
kessel click-xy 640 360 --button right --count 1 --foreground
kessel scroll down --amount 5 --x 640 --y 360 --foreground
```

### MPRIS Media Control (Background, Zero Screenshots)

```bash
kessel media status
kessel media pause --player brave
kessel media play
kessel media toggle
kessel media next
kessel media previous
```

### Exit Codes

| Exit code | Meaning |
|---|---|
| `0` | Action succeeded |
| `1` | Error (usage error, window not found, stale element, `foreground_required`, driver error) |
| `2` | Blocked by `RiskGuard` (`confirmation_required`) — retry with `--confirmed` only after user approval |

---

## 3. Agent NDJSON Server (`serve-stdio`)

Used by agent adapters to keep snapshot tokens warm within a session while keeping `0 MB` RAM when idle:

```bash
python3 -m kessel.cli.main serve-stdio --risk-mode enforce --idle-timeout 60
```

Options:
- `--risk-mode {enforce,delegated,off}`: `enforce` blocks risky actions unless `confirmed=true`; `delegated` trusts the parent runtime's approval gate; `off` disables RiskGuard.
- `--idle-timeout SECS`: exit automatically after `SECS` with no requests (`<= 0` disables auto-exit).
- `--driver NAME_OR_SPEC`: short alias (`x11`, `hyprland`, `kde`, `gnome`) or `module.path:factory`.

Protocol (one JSON object per line):

```json
{"id": 1, "method": "ping", "params": {}}
{"id": 1, "ok": true, "result": {"version": "1.0.0", "driver": "x11_atspi", "risk_mode": "enforce"}}
```

Supported methods: `ping`, `doctor`, `list_windows`, `move_window`, `focus_window`, `inspect`, `capture_visual`, `press`, `fill`, `keys`, `type_text`, `click_xy`, `scroll`, `media_status`, `media_control`, `shutdown`.

---

## 4. Hermes Agent Integration

1. Symlink the adapter into Hermes's user plugins directory:

```bash
ln -s /path/to/kessel/kessel/adapters/hermes ~/.hermes/plugins/kessel
```

2. Select `kessel` in `~/.hermes/config.yaml`:

```yaml
computer_use:
  backend: kessel
```

3. Verify with Hermes's doctor command:

```bash
hermes computer-use doctor
```

When **Hermes Bot Desktop** (`Xvnc + XFCE`) is running, Kessel automatically inherits `bots.desktop.runtime.desktop_env()`, switches to `x11_atspi` on the bot's private display (e.g. `:20`), respects Hermes's human-takeover `input_fence`, and leaves the host desktop's mouse, focus, and clipboard untouched. When Bot Desktop stops, Kessel automatically returns to the host desktop driver.

---

## MCP Stdio Server (`serve-mcp`)

`kessel serve-mcp` speaks the Model Context Protocol (JSON-RPC 2.0, one JSON object per line on stdin/stdout) so any MCP harness can drive Kessel:

```bash
kessel serve-mcp --risk-mode enforce --idle-timeout 300
# From a checkout:
PYTHONPATH=/path/to/kessel /usr/bin/python3 -m kessel.cli.main serve-mcp
```

Flags: `--risk-mode {enforce,delegated,off}` (default `enforce`), `--idle-timeout SECS` (default `0`, no timeout), `--driver NAME_OR_SPEC`. The process exits when `stdin` closes.

Tools: `kessel_doctor`, `kessel_windows`, `kessel_focus`, `kessel_move`, `kessel_inspect`, `kessel_capture`, `kessel_press`, `kessel_fill`, `kessel_keys`, `kessel_type`, `kessel_click_xy`, `kessel_scroll`, `kessel_media`. Refused actions (`stale_element`, `confirmation_required`, `foreground_required`) come back as normal results with `isError: true`.

Per-harness setup (Antigravity, Claude Code, Codex CLI, OpenCode, Claude Desktop, Hermes) and the portable skill are in [Harnesses & MCP Setup](HARNESSES.md).

---

## 5. Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `KESSEL_DRIVER` | auto-detected | Force driver (`hyprland`, `x11`, `xfce`, `cinnamon`, `mate`, `kde`, `gnome`, or canonical name) |
| `KESSEL_DISPLAY_TARGET` | `auto` | Screen for `serve-mcp` when the harness strips the session env: `auto` (explicit DISPLAY/Wayland kept; else running Hermes Bot Screen; else host X11 seat `:0`), `bot` (Bot Screen only: checked on every call, `bot_screen_off` while it is down, found again when it starts; tools gain `screen="user"` to act on the human's desktop when they ask for it; the Hermes `computer_use` backend obeys it too), `host` (never the Bot Screen) |
| `KESSEL_PYTHON` | `/usr/bin/python3` | Python interpreter used by the Hermes adapter to launch `serve-stdio` |
| `KESSEL_BIN` | — | Optional path to a `kessel` executable instead of `python -m kessel.cli.main` |
| `KESSEL_RISK_MODE` | `enforce` (`delegated` if YOLO) | Override RiskGuard mode (`enforce`, `delegated`, `off`) |
| `KESSEL_OCR_LANGS` | `spa` (else `eng`) | Tesseract languages for local OCR, e.g. `spa+eng` (slower); the ones not installed are ignored |
| `KESSEL_IDLE_TIMEOUT` | `60` | Idle seconds before `serve-stdio` exits (`0` = stay alive for the full session) |
| `ACCESSIBILITY_ENABLED` | `1` (recommended) | Enables AT-SPI2 exposure in Chromium/Electron/GTK apps |
