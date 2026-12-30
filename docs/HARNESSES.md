# Harnesses & MCP Setup

Kessel runs in any agent harness that speaks the **Model Context Protocol (MCP)** over stdio, or that can run shell commands. This guide gives copy-paste setups for Antigravity, Claude Code, Codex CLI, OpenCode, Claude Desktop and Hermes.

---

## 1. Overview & Two Ways to Launch `kessel serve-mcp`

`kessel serve-mcp` is a pure-stdlib MCP server (JSON-RPC 2.0, one JSON object per line on stdin/stdout). It exposes 13 tools: `kessel_doctor`, `kessel_windows`, `kessel_focus`, `kessel_move`, `kessel_inspect`, `kessel_capture`, `kessel_press`, `kessel_fill`, `kessel_keys`, `kessel_type`, `kessel_click_xy`, `kessel_scroll`, `kessel_media`.

### Option A: installed package

```bash
uv venv --system-site-packages --python /usr/bin/python3 ~/.local/share/kessel/venv
uv pip install --python ~/.local/share/kessel/venv/bin/python /path/to/kessel   # add -e for an editable install
ln -sf ~/.local/share/kessel/venv/bin/kessel ~/.local/bin/kessel
# other distros: pipx install --system-site-packages /path/to/kessel
kessel serve-mcp
```

Harness config then uses `command: "kessel"`, `args: ["serve-mcp"]`.

### Option B: straight from a cloned checkout (no install)

```bash
PYTHONPATH=/path/to/kessel /usr/bin/python3 -m kessel.cli.main serve-mcp
```

Harness config uses `command: "/usr/bin/python3"`, `args: ["-m", "kessel.cli.main", "serve-mcp"]` and `env: {"PYTHONPATH": "/path/to/kessel"}`.

> **Use the system Python on Linux.** AT-SPI2 access needs `PyGObject` (`gi`), which distributions ship for `/usr/bin/python3` (e.g. `python3-gi`). Isolated virtualenvs (and `uv tool` / `pipx` environments without `--system-site-packages`) usually do not see it, which silently degrades Kessel to visual-only fallback.

The portable Agent Skill (`kessel/adapters/antigravity/skills/kessel/SKILL.md`) teaches the model how to use the `kessel_*` tools, or the `kessel` CLI in shell-only harnesses.

---

## 2. Antigravity

### Plugin bundle (recommended)

The bundle at `kessel/adapters/antigravity/` ships `plugin.json`, `mcp_config.json` and `skills/kessel/SKILL.md` together:

```bash
mkdir -p ~/.gemini/config/plugins
ln -s /path/to/kessel/kessel/adapters/antigravity ~/.gemini/config/plugins/kessel
```

The bundled `mcp_config.json` runs `kessel serve-mcp`, so `kessel` must be on `PATH` (Option A). For a plain checkout, use the standalone setup below.

### Standalone `~/.gemini/config/mcp_config.json`

Checkout, no install:

```json
{
  "mcpServers": {
    "kessel": {
      "command": "/usr/bin/python3",
      "args": ["-m", "kessel.cli.main", "serve-mcp"],
      "env": { "PYTHONPATH": "/path/to/kessel" }
    }
  }
}
```

`kessel` on `PATH`:

```json
{
  "mcpServers": {
    "kessel": {
      "command": "kessel",
      "args": ["serve-mcp"]
    }
  }
}
```

Enable or disable the plugin under **Customizations**, then confirm that the 13 `kessel_*` tools appear under **MCP Servers**.

---

## 3. Claude Code

```bash
# Checkout, no install
claude mcp add --transport stdio kessel -e PYTHONPATH=/path/to/kessel -- \
  /usr/bin/python3 -m kessel.cli.main serve-mcp

# Installed package
claude mcp add --transport stdio kessel -- kessel serve-mcp
```

Project-shareable `.mcp.json` at the repository root:

```json
{
  "mcpServers": {
    "kessel": {
      "command": "/usr/bin/python3",
      "args": ["-m", "kessel.cli.main", "serve-mcp"],
      "env": { "PYTHONPATH": "/path/to/kessel" }
    }
  }
}
```

Optional portable skill:

```bash
mkdir -p ~/.claude/skills
ln -s /path/to/kessel/kessel/adapters/antigravity/skills/kessel ~/.claude/skills/kessel
```

---

## 4. Codex CLI

In `~/.codex/config.toml`:

```toml
[mcp_servers.kessel]
command = "/usr/bin/python3"
args = ["-m", "kessel.cli.main", "serve-mcp"]
env = { PYTHONPATH = "/path/to/kessel" }
```

With an installed package: `command = "kessel"` and `args = ["serve-mcp"]`.

Optional portable skill, in either location:

```bash
ln -s /path/to/kessel/kessel/adapters/antigravity/skills/kessel ~/.codex/skills/kessel
# or
ln -s /path/to/kessel/kessel/adapters/antigravity/skills/kessel ~/.agents/skills/kessel
```

---

## 5. OpenCode

In `opencode.json`:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "kessel": {
      "type": "local",
      "command": ["/usr/bin/python3", "-m", "kessel.cli.main", "serve-mcp"],
      "environment": { "PYTHONPATH": "/path/to/kessel" },
      "enabled": true
    }
  }
}
```

With an installed package: `"command": ["kessel", "serve-mcp"]`.

---

## 6. Claude Desktop

Linux: `~/.config/Claude/claude_desktop_config.json`. Windows (experimental): `%APPDATA%\Claude\claude_desktop_config.json`.

```json
{
  "mcpServers": {
    "kessel": {
      "command": "/usr/bin/python3",
      "args": ["-m", "kessel.cli.main", "serve-mcp"],
      "env": { "PYTHONPATH": "/path/to/kessel" }
    }
  }
}
```

Restart Claude Desktop after editing.

---

## 7. Hermes Agent

Hermes uses the native `ComputerUseProvider` adapter in `kessel/adapters/hermes/`. It talks to `kessel serve-stdio` and gets Bot Screen routing and the human-takeover `input_fence` automatically. Setup is in [Usage](USAGE.md#4-hermes-agent-integration). Hermes could also consume `kessel serve-mcp` as a generic MCP server, but the native adapter is preferred.

---

## 8. Security, Lifecycle & Flags Reference

| Flag / variable | Meaning |
|---|---|
| `--risk-mode enforce\|delegated\|off` | `enforce` (default) makes `RiskGuard` refuse risky actions (post, send, delete, buy, pay...) with `confirmation_required` until the user confirms. Keep it on in every harness: harness-level tool approval cannot tell that a particular button is destructive. Use `delegated` only if the harness has its own reliable approval gate. |
| `--driver <name>` / `KESSEL_DRIVER` | Force a driver (`x11`, `hyprland`, `kde`, `gnome`, ...) instead of autodetection. |
| `KESSEL_DISPLAY_TARGET=auto\|bot\|host` | Which screen `serve-mcp` hydrates when the harness strips DISPLAY/Wayland vars (Hermes `mcp_servers`): `auto` = Bot Screen while it runs and no Wayland session, else host X11 `:0`; `bot` = Bot Screen only, checked on every call (`bot_screen_off` while it is down), plus an explicit `screen="user"` argument for the human's desktop; `host` = never the Bot Screen. |
| `--idle-timeout SECS` | Exit after `SECS` without requests (default `0`: no timeout). |

The server always exits immediately when `stdin` closes, so an idle harness holds `0 MB` of RAM; the next tool call respawns it, and stale indices fail safely with `stale_element`.

Example with flags: `kessel serve-mcp --risk-mode enforce --idle-timeout 300`.

---

## 9. Avoid Competing Browser MCP Servers

Give the model **one** browser/desktop tool. When Kessel sits next to another browser MCP, the model may pick the wrong one for a given step, and the two fight over browser state: different tabs, different profiles, a page one tool navigated away from under the other. Typical offenders: OpenCode's `browse`, `playwright`, `puppeteer`, `browser-use`, `chrome-devtools`, `browserbase`, `stagehand`, `cua-driver`.

`kessel setup` detects these (by server name, or by a Playwright/Puppeteer/DevTools-style command or package) in every harness it inspects. It prints a warning and keeps going; with `--json` it reports them under `competing_browser_mcps`. It never edits servers it did not add.

**OpenCode `browse` vs `kessel`.** In `~/.config/opencode/opencode.json`, disable the competitor and keep Kessel:

```json
{
  "mcp": {
    "browse": { "enabled": false },
    "kessel": { "type": "local", "command": ["kessel", "serve-mcp"], "enabled": true }
  }
}
```

Remove the `browse` entry entirely if you do not need it. Other harnesses: delete the entry (`claude mcp remove <name>`, the `[mcp_servers.<name>]` table in Codex, the `mcpServers.<name>` key elsewhere). Kessel already drives a real Brave through CDP (`kessel cdp on --launch`), so a second browser server adds nothing.

---

## 10. Voice & Low-Latency Recommendations

Voice control (Superwhisper → agent → desktop) is dominated by model round-trips, so every extra turn is felt.

- **Call MCP tools directly; do not wrap them in the shell.** A `kessel_run` call is one turn. `bash` → `kessel ...` adds a tool hop, quoting problems and a cold Python start per call.
- **Keep the tool surface lean.** `kessel setup` wires `kessel_run`, `kessel_windows`, `kessel_media` and `kessel_doctor`; do not add the full 13-tool surface for voice.
- **Avoid `effort: high` with `bash` on DeepSeek.** In practice that combination makes the model deliberate at length and then reach for `bash` wrappers instead of the MCP tool, which costs seconds per command. Use a low or default effort, keep `kessel` as the only desktop tool, and put multi-step intents into one `kessel_run(steps=[...])`.
- **Prefer fast, tool-calling-reliable models for voice** (a Sonnet/Haiku-class or equivalent fast model) and keep the heavy reasoning models for planning, not for "open the browser and play music".
- **One harness session, warm.** Re-using a running OpenCode/Claude Code session avoids the startup cost on every utterance.

---

## 11. Windows 11 (Experimental)

Windows 11 support is **experimental** (manual install from a clone; see the README). The `windows_uia` driver plugs into the same core, so `kessel serve-mcp` and the portable `SKILL.md` work on Windows PCs directly from Antigravity, Claude Code, Codex CLI, OpenCode or Claude Desktop. `kessel setup` wires detected harnesses using the venv's `Scripts\kessel.exe` command (for example `.venv\Scripts\kessel.exe serve-mcp`) and writes configs under `%USERPROFILE%` (OpenCode under `~/.config/opencode`).
