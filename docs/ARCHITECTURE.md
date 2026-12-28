# Kessel Architecture

Kessel is a **structured-first, deterministic, zero-daemon** computer-use engine for LLM agents. Instead of driving desktops primarily through repeated full-screen screenshots and blind pixel clicks, Kessel reads the native accessibility tree (**AT-SPI2** on Linux) and window-manager metadata first, exposes stable numbered elements with per-snapshot tokens, and falls back to in-memory screenshots + pointer/keyboard input only when an application or desktop does not expose accessible controls.

---

## 1. Three-Layer Design

```
┌─────────────────────────────────────────────────────────────────────────┐
│ Adapters (`kessel/adapters/` + `kessel/cli/`)                           │
│  • One-shot CLI (`kessel <command>`)                                    │
│  • Per-session NDJSON server (`kessel serve-stdio --idle-timeout 60`)   │
│  • MCP stdio server (`kessel serve-mcp`, `kessel/adapters/mcp/`)        │
│  • Hermes Agent provider (`kessel/adapters/hermes/`)                    │
│  • Antigravity plugin + portable skill (`kessel/adapters/antigravity/`) │
└───────────────────────────────────┬─────────────────────────────────────┘
                                    │
┌───────────────────────────────────▼─────────────────────────────────────┐
│ OS-Agnostic Core (`kessel/core/`) — stdlib only, zero OS imports        │
│  • `types.py`   : Window, Rect, Element, Snapshot, ActionResult, Media  │
│  • `driver.py`  : `OSDriver` abstract contract                          │
│  • `safety.py`  : `SnapshotStore`, `RiskGuard`, `check_input_fence`     │
│  • `hooks.py`   : `HookRegistry` (optional overlays / observers)        │
│  • `engine.py`  : `KesselEngine` orchestration + safety pipeline        │
└───────────────────────────────────┬─────────────────────────────────────┘
                                    │
┌───────────────────────────────────▼─────────────────────────────────────┐
│ Platform Drivers (`kessel/drivers/`)                                    │
│  • `linux_common/`    : AT-SPI2, MPRIS, SoM/PNG, ephemeral `/dev/uinput`│
│  • `hyprland_atspi/`  : Hyprland UNIX socket + `grim` + virtual keyboard│
│  • `x11_atspi/`       : `ctypes` `libX11` EWMH + `libXtst` + `XGetImage`│
│  • `kde_wayland/`     : KWin D-Bus scripting + `spectacle` + `uinput`   │
│  • `gnome_wayland/`   : AT-SPI2 + optional `window-calls` + `uinput`    │
└─────────────────────────────────────────────────────────────────────────┘
```

### Strict Dependency Boundary

- **`kessel/core/`** imports **only the Python standard library**. It must never import `gi`, `PIL`, `ctypes` X11 bindings, or OS-specific tooling.
- **`kessel/adapters/hermes/`** imports **only the Python standard library and Hermes's own backend types**. It communicates with the driver over NDJSON stdin/stdout (`kessel serve-stdio`) running on the system Python (`/usr/bin/python3`), keeping Hermes's virtual environment completely decoupled from system `PyGObject` (`gi`) or `Pillow`.

- **`kessel/adapters/mcp/`** is pure stdlib (0 external dependencies: no `mcp`, `pydantic` or `anyio`) plus `kessel.core`. It runs under any system Python, so `gi` stays available to the driver.

---

## 2. Zero-Daemon Lifecycle (`0 MB` Idle RAM)

Kessel never installs a background systemd service or persistent daemon:

- **One-shot CLI:** each invocation runs, performs one operation, and exits immediately.
- **Agent sessions (`serve-stdio`):** the Hermes adapter spawns `kessel serve-stdio --idle-timeout 60` on demand.
  - While the agent is actively working, the single child process keeps `SnapshotStore` tokens warm (sub-millisecond `list_windows`, ~20–30 ms AT-SPI2 `inspect`).
  - After 60 seconds without a request (configurable via `KESSEL_IDLE_TIMEOUT`), `serve-stdio` exits cleanly (`0 MB` RAM in idle).
  - The next tool call transparently respawns `serve-stdio`; stale indices from the previous process fail safely with `stale_element`.
  - When stdin closes or `stop()` is called, the child exits immediately with zero orphan processes.
- **MCP sessions (`serve-mcp`):** MCP harnesses (Antigravity, Claude Code, Codex CLI, OpenCode, Claude Desktop) spawn `kessel serve-mcp` per session. It follows the same lifecycle: it exits immediately when `stdin` closes or after `--idle-timeout` idle seconds, and is respawned on demand. See [Harnesses & MCP Setup](HARNESSES.md).
- **Ephemeral `/dev/uinput`:** on Wayland compositors where virtual pointer/keyboard events are needed, devices are created inside a `with` context manager and destroyed via `UI_DEV_DESTROY` in `finally:` on every call — no `ydotoold` daemon is ever needed.

---

## 3. Safety & Verification Pipeline

Every element action (`press`, `fill`) passes through `KesselEngine._prepare_element()` in strict order:

1. **Snapshot & token resolution (`SnapshotStore`):** verifies that `index`, `snapshot_id`, and the element's opaque `token` match a registered snapshot.
2. **Live freshness check (`verify_element_fresh`):** re-reads the element's live AT-SPI2 name and role (~0.5–1 ms) before acting. If the UI mutated underneath, Kessel refuses with `stale_element`.
3. **Semantic risk guard (`RiskGuard`):** checks labels and actions against high-risk patterns (posting, publishing, sending, deleting, buying, paying, submitting forms). In `enforce` mode, risky actions are refused with `code="confirmation_required"` (CLI exit code `2`) unless explicitly confirmed.
4. **Input lease fence (`input_fence`):** before any focus change or input delivery, Kessel calls the host's fence callback (e.g., Hermes Bot Desktop's human-takeover lease). If the human took control, input is aborted immediately.
5. **Delivery-mode escalation (`background` vs `foreground`):**
   - Non-disruptive operations (`AT-SPI2 DoAction`, `EditableText.SetTextContents`, MPRIS D-Bus) run in `background` without stealing focus or moving the mouse.
   - Real keyboard/pointer input (`keys`, `type_text`, `click_xy`, `scroll`, and keyboard fallback for `fill`) **requires `delivery_mode="foreground"`** — otherwise Kessel refuses with `foreground_required` (translated to `background_unavailable` + foreground escalation hint in Hermes).
   - Foreground `fill` never sends blind keystrokes: it requires **verified focus** (AT-SPI2 `STATE_FOCUSED` + active window PID & title match), writes with clipboard save/restore when pasting, and verifies the field via live AT-SPI2 read-back.
   - One exception (X11): Chromium has no `EditableText`, so a `background` `fill` types into its field when that window already is the active one. No window loses or gains the focus; `submit` still needs `foreground`.

---

## 4. Coordinate Space & Visual Fallback

To prevent multi-monitor and fractional-scaling coordinate bugs:

- **One coordinate space for the LLM:** every visual capture returns PNG pixels scaled 1:1 to logical pixels of the captured window (or monitor/screen), with `origin=X,Y` recorded in `snapshot.note`.
- Element bounds exposed to Hermes, PNG coordinates, and `click(x, y)` / `scroll(x, y)` inputs are **all capture-relative logical pixels** (`0..width`, `0..height`). The adapter converts them to global coordinates deterministically as `global = origin + pixel` with no heuristics.
- **Occlusion guard:** before taking a visual capture of a window, Kessel checks whether the window is on an inactive workspace or covered (`>50%` overlap) by another window above it (via Hyprland focus/floating/special-workspace state or X11 `_NET_CLIENT_LIST_STACKING`). If occluded, Kessel returns `window_occluded` instead of photographing the wrong window.
- **Hybrid UI detection:** if an app exposes AT-SPI2 controls that are mostly unlabeled (`<25%` labeled) or exposes `<= 8` controls on a large window (`>= 400,000 px²`, e.g., CAD/slicers like PrusaSlicer), the Hermes adapter automatically attaches a clean screenshot alongside the structured controls.

---

## 5. Linux Driver Autodetection

`kessel.drivers.detect_driver_name(env)` selects the driver deterministically:

1. `KESSEL_DRIVER` env var (or `--driver` CLI flag) — explicit override (`hyprland`, `x11`, `xfce`, `cinnamon`, `mate`, `i3`, `openbox`, `kde`, `plasma`, `kwin`, `gnome`, `mutter`, or full canonical names).
2. `XDG_SESSION_TYPE == "x11"` → `x11_atspi` (covers classic X11 desktops and **Hermes Bot Desktop**, which sets `XDG_SESSION_TYPE=x11` and clears `WAYLAND_DISPLAY`).
3. `HYPRLAND_INSTANCE_SIGNATURE` set → `hyprland_atspi`.
4. `WAYLAND_DISPLAY` set (or `XDG_SESSION_TYPE == "wayland"`):
   - `XDG_CURRENT_DESKTOP` / `DESKTOP_SESSION` contains `kde` or `plasma` → `kde_wayland`
   - contains `gnome`, `ubuntu`, `pop`, or `zorin` → `gnome_wayland`
   - contains `hyprland` → `hyprland_atspi`
   - otherwise `x11_atspi` if `DISPLAY` is set, else `hyprland_atspi`.
5. Fallback (`DISPLAY` set or unset) → `x11_atspi`.
