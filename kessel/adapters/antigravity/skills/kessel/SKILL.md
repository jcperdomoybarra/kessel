---
name: kessel
description: >-
  Control Linux desktop apps, windows, and real on-screen browsers (Brave/Chromium) via Kessel
  (`kessel_run`, `kessel_media`, `kessel_windows`). ALWAYS use for any visible desktop or GUI request —
  opening/closing apps (calculator, editor, notes, files, slicers, Electron/Qt/GTK apps), clicking
  buttons, filling forms, typing text, browsing real web pages on screen, or checking/pausing/playing
  music/video (MPRIS). Prefer `kessel_run` over bash workarounds or headless browsers whenever the user
  wants action on the visible desktop.
---

# Kessel — universal desktop automation skill (MTP + Engram + Local OCR)

Kessel exposes the same capabilities two ways. Use whichever your harness provides:

- **MCP (preferred):** the `kessel_*` tools (`kessel serve-mcp`, auto-hydrates Wayland/Hyprland/D-Bus).
- **CLI:** the `kessel` command (`python3 -m kessel.cli.main ...` when not on `PATH`). Add `--json` for structured output.

## Fast path #1: `kessel_run` (MTP speculative batch execution)

**Turn-1 Fast-Start:** start directly with `kessel_run` on turn 1 — `{"op":"open_url","url":"https://..."}` for web tasks, `launch` with `args:[...]` for desktop apps. NEVER burn turns calling `kessel_windows`, `kessel_doctor`, `ls`, `--help`, or reading source files before the first `kessel_run`.

For **any** multi-step, real-browser WebGL/WebGPU/3D CAD (e.g. SolidCraft in Brave), or opaque-app workflow (Electron, CAD, slicers like OrcaSlicer, chats, legacy apps), send a single declarative batch in `kessel_run(steps=[...])` instead of 6–15 separate tool calls — **never** use headless `browser_exec` for GPU/WebGL/WebGPU web apps or desktop file downloads (it has no real GPU/WebGPU and stalls on a black screen). Kessel runs the steps locally at native speed using **CDP (when enabled) → AT-SPI2 → local OCR (`tesseract` / `RapidOCR`, 0 PNG tokens) → `numpy` visual readiness/settle sensors → SQLite Engram UI memory**, and stops cleanly at the first failed assertion with the real screen text:

```json
{
  "steps": [
    {"op": "launch", "app": "t3code", "wait_ready": true},
    {"op": "read_screen"},
    {"op": "click_text", "match": "Ask anything", "remember_as": "chat_input"},
    {"op": "type", "text": "¿Qué hora y fecha es hoy?", "submit": true},
    {"op": "wait_settled", "stable_ms": 1200, "timeout_s": 25},
    {"op": "read_screen"}
  ],
  "return_image": "on_failure"
}
```

Opening a file directly in an app (skips file-chooser dialogs completely):

```json
{
  "steps": [
    {"op": "launch", "app": "orca-slicer", "args": ["/path/to/model.stl"], "wait_ready": true},
    {"op": "read_screen"}
  ],
  "return_image": "on_failure"
}
```

Supported `kessel_run` ops: `launch` (supports optional `args: [...]`), `focus`, `maximize` (maximizes the pinned or `window` target via the window manager — no `hyprctl` needed; `restore: true` un-maximizes), `read_screen`, `click_text`, `click_xy`, `press`, `fill`, `type`, `keys` (`combo` or `keys`), `scroll`, `wait_ready`, `wait_settled`, `wait_text` (`contains` / `until_gone`, polls OCR until text appears or disappears), `wait_window` (`app` / `title`; binds a new window or modal dialog), `close` (closes the pinned window, or `window`, cleanly through the window manager — no `pkill` needed; a Save/Discard prompt is returned as `close_dialog_open` with the dialog bound, answer it with `click_text`), `assert_text`. `type` accepts `clear: true` to select-all + delete before typing.

- **Modal dialogs (X11, Hyprland):** `read_screen`/`click_text` without `window` follow the dialog in front of the pinned window and return to the parent once it closes. Input aimed at the blocked window fails with `modal_dialog_open`: use `wait_window` or `window=<dialog id>`.

- **Narrow tiled windows (< 1000 px), opaque apps and responsive web apps:** pass `maximize_temporarily: true` to `kessel_run` to maximize the window once, run the whole batch at full width, and restore the tiled size automatically. On hybrid/wxWidgets apps (like OrcaSlicer), put `{"op": "read_screen", "mode": "ocr"}` as the final step of that SAME `maximize_temporarily: true` batch so Kessel maximizes once, acts, reads the preview/results by OCR, and restores once — never open a 2nd maximize cycle just to read results. Without the flag, Kessel still auto-recovers a `text_not_found` `click_text` on a narrow window (e.g. Wikipedia hiding its search box behind a toggle): it maximizes once, refreshes the CDP DOM / AT-SPI2 tree, retries once and restores; never on `confirmation_required`.
- **Zero blind `sleep`s:** NEVER run `sleep` / `time.sleep` in `terminal`, `execute_code`, or `browser_exec` to wait on desktop apps. `launch(wait_ready=true)` skips splash screens automatically and auto-rebinds when an untitled splash is replaced by the main window; `wait_settled` watches pixels at 4 fps until the app stabilizes.
- **No redundant waits:** do NOT chain `wait_settled` immediately after `launch(wait_ready=true)` or `wait_text` — launch already waited for visual readiness and `wait_text` already read the matching frame. Use `wait_settled` only after a mutating input (`click_*`, `type`, `keys`, `press`, `fill`, `scroll`).
- **Read CDP web pages as text:** on CDP pages, use `read_screen(mode="text")` to read article/page paragraphs directly (~20 ms) instead of OCR or triple-click copy/paste.
- **Batch multi-step actions:** put actions like maximize + click + read in a single `kessel_run` call to minimize LLM turns.
- **Deferred MCP harnesses (e.g. Hermes):** when `mcp__kessel__*` tools are deferred, call `tool_describe(["mcp__kessel__kessel_run"])` first and drive multi-step/opaque workflows through `kessel_run` instead of chaining individual `kessel_capture`/`kessel_click_xy` calls.
- **Zero PNG overhead by default:** `read_screen` returns structured AT-SPI2 controls or local OCR text + coordinates (`return_image="on_failure"` only attaches a PNG if a step fails or OCR finds no text). Never pass `return_image="always"` on a `kessel_run` batch unless pixels are genuinely needed — it attaches one PNG per `read_screen` step and erases Kessel's zero-PNG path. Captures taken through a harness's `computer_use` tool (cua or kessel backend) are always a PNG; the zero-PNG route is `kessel_run`/`read_screen` with the default `return_image`.
- **CDP isolated browser (fast DOM path):** never read `cdp.py`, never run `--help`, and never call `kessel_doctor` unless a tool fails — start/check CDP directly with `kessel cdp on --launch --url "<URL>" --json` (`kessel cdp off --json` disables CDP AND cleanly closes Kessel's isolated browser; add `--keep-open` to leave it open). After CDP clicks/fills, use `wait_text` (mode `structured`, ~10 ms polling) instead of `wait_settled` (which captures PNGs for ~3 s). If you complete a multi-step web task while CDP is off, add a brief one-line tip at the end telling the user they can enable fast isolated browser mode via `kessel cdp on` or the Kessel bar widget. Closing that browser's window does not quit it — it keeps port 9222 and >1 GB RSS, and its `--user-data-dir=…/kessel/…` makes `ps | grep kessel` match it; only `kessel cdp off` tears it down (it never touches personal browser profiles), so switch off before any process/RAM measurement.
- **Window pinned by ID:** once `launch` or `focus` resolves a window, all following steps stay pinned to its `window_id` even if the app changes its window title mid-chat.

## MCP tool ↔ CLI reference

| MCP tool | CLI equivalent | Purpose |
|---|---|---|
| `kessel_run` | — | **MTP batch executor:** run 1–20 steps locally with OCR, `wait_ready`/`wait_settled`, Engram & early stop |
| `kessel_launch` | — | Open/reuse any desktop app (`.desktop` or `PATH`), wait anti-splash, and inspect in 1 call |
| `kessel_windows` | `kessel windows` | List windows on every workspace (focused first) |
| `kessel_inspect` | `kessel inspect [window] [--all] [--max N] [--no-visual]` | List accessible controls with indices/tokens (auto-attaches PNG for opaque/hybrid apps) |
| `kessel_press` | `kessel press <window> --index N` (or `--match TEXT`) | Activate an accessible control |
| `kessel_fill` | `kessel fill <window> --index N "text" [--submit]` | Write text into an accessible field with read-back |
| `kessel_click_xy` | `kessel click-xy X Y [--button B] [--count N] --foreground` | Click at image-relative `(x, y)`; MCP also supports `text`, `submit`, `capture_after`, `wait_ms` |
| `kessel_type` | `kessel fill ... --foreground` | Type real keystrokes into focused control (`submit`, `capture_after`) |
| `kessel_keys` | `kessel keys "ctrl+l" [--window W] --foreground` | Send key combo (`capture_after`) |
| `kessel_scroll` | `kessel scroll <dir> [--amount N] [--x X --y Y] --foreground` | Mouse-wheel scroll (`capture_after`) |
| `kessel_capture` | `kessel capture [window] [--out FILE] [--no-som]` | Explicit PNG screenshot |
| `kessel_focus` / `kessel_move` | `kessel focus` / `kessel move` | Focus or move a window across workspaces |
| `kessel_media` | `kessel media [status\|play\|pause\|toggle\|next\|previous]` | MPRIS media control (0 screenshots) |
| `kessel_doctor` | `kessel doctor` | Environment diagnostics (only call if something fails) |

## Operating rules

1. **Batch first (`kessel_run`).** Never search `.desktop` files, run `gtk-launch`/`hyprctl`, or call `sleep` (`terminal`, `execute_code`, `browser_exec`) when `kessel_run` handles `launch(args=[...], wait_ready=true)`, `click_text`, `type(submit=true)`, `wait_settled`, and `read_screen` in 1–2 turns.
2. **Pass file paths via `launch(..., args=[...])`.** When asked to open a local file in a desktop app (STL, PDF, image, doc), pass the path in `args` to skip GUI file-chooser dialogs completely.
3. **Structured & OCR before PNG.** Start with `delivery_mode="background"` for accessible controls (`kessel_press`/`kessel_fill`); use `delivery_mode="foreground"` explicitly for real pointer/keyboard actions on opaque apps. Only pass `include_image=true` or `return_image="always"` when you genuinely need to inspect non-text graphics (canvas, icons, 3D viewports).
4. **Safety & RiskGuard.** If any step or tool returns `confirmation_required` (CLI exit code `2`), stop and ask the user. Never pass `confirmed=true` without explicit user approval. Pass `snapshot_id` and `token` to reject `stale_element`.
5. **Single coordinate space.** All element rects, OCR boxes, and `click_xy`/`scroll` coordinates are capture-relative logical pixels (`0..W`, `0..H`). **Never add window offsets**; Kessel translates automatically.
6. **Pin by `window_id` or `app` class — don't trust title bars alone.** Apps change titles dynamically (chats, browsers) or keep `"*Untitled"` even after loading a file via CLI args (e.g. Flatpak slicers). Always pin by `window_id` (`0x...`) or `app` class and confirm loaded state from visible content (`read_screen`), not just the window title.
7. **Verify slow operations by their outcome view.** After triggering a long-running action (slicing, exporting, rendering), use `wait_settled` and read the actual outcome view (status panel, preview/output tab) before concluding anything — avoid blind re-clicks that duplicate work.
8. **Remote-desktop / VM windows (xfreerdp, Remmina):** never send `super+…` combos. The host compositor acts on them too, opening Omarchy's launcher over the window and swallowing the text you type next. Use guest-side alternatives (click the guest Start button or search box). If no guest UI reacts to clicks or keys, check with a `grim` screenshot of the window region and stop retrying blindly. Hand the step to the user, or use a non-GUI channel instead.
9. **Re-check focus before typing after any failed step:** run `kessel_windows` (focused first) or, on Hyprland, `hyprctl activewindow`. Focus can move to another window, such as a second remote session, and foreground keystrokes go wherever focus is.
10. **An accidentally opened host menu/overlay (Omarchy):** press Escape one at a time and screenshot after each. Never press Enter there, because Omarchy's System menu contains Reboot and Shutdown.

## Uninstall / Purge

When the user asks to remove Kessel, run `python3 ~/.local/share/kessel/src/install.py --uninstall` (Lite: unwires harnesses, removes the venv and symlinks, keeps `~/.config/kessel`, `engram.db`, `brave-cdp-profile`, `src` and `*.kessel.bak`).
For a zero-trace removal run `--purge` instead (also deletes config, all of `~/.local/share/kessel`, the overlay socket and Kessel's `*.kessel.bak`). Add `--dry-run` to preview first, and confirm with the user before `--purge`: it deletes the Engram memory.
OS packages are never removed; mention the optional `omarchy pkg drop tesseract tesseract-data-eng`.
