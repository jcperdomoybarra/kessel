# Design Decisions (ADR Summary)

This file records the **why** behind Kessel's key architectural choices so they remain clear months later.

---

### ADR-01: Zero-Daemon Architecture (`serve-stdio --idle-timeout`)
- **Decision:** Run Kessel as a one-shot CLI or a per-session `serve-stdio` child process that exits automatically after 60 s of inactivity (`0 MB` RAM idle), instead of a resident background daemon or `ydotoold`.
- **Why:** Earlier prototypes (`talaria`) and third-party drivers kept background services/daemons resident in RAM and left orphaned processes or wedged overlays. `serve-stdio` gives sub-2 ms warm calls during active turns and `0 MB` RAM between sessions, with automatic respawn on the next call.

### ADR-02: Structured Accessibility First, Pixels Last
- **Decision:** Prefer AT-SPI2 (`DoAction`, `EditableText.SetTextContents`) and MPRIS D-Bus over screenshots and mouse clicks; attach PNGs only when an app exposes 0 controls, fails AT-SPI2, or is a hybrid UI (`<25%` labeled controls or `<= 8` controls on a large window `>= 400,000 px²`).
- **Why:** In E2E benchmarks against `cua-driver`, structured calls run in ~20–30 ms with zero image tokens, avoid fractional-scaling pointer errors, and work in the background without stealing the user's focus or mouse.

### ADR-03: OS-Agnostic `core/` with Strict Safety Pipeline
- **Decision:** Keep `kessel/core/` 100% Python stdlib with zero OS imports, and enforce `SnapshotStore` token binding, live `verify_element_fresh`, `RiskGuard`, and `input_fence` inside `KesselEngine`.
- **Why:** Every platform driver (Hyprland, X11, KDE Wayland, GNOME Wayland, and future Windows UIA) inherits identical anti-stale, anti-destructive, and human-lease guarantees without reimplementing safety logic.

### ADR-04: Single Capture-Relative Logical Coordinate Space
- **Decision:** Normalize visual captures to `1 PNG px = 1 logical px` and express all element bounds, PNG sizes, and `click`/`scroll` `(x, y)` coordinates relative to the capture's `origin=X,Y`.
- **Why:** Fractional scaling (`1.3333x` on `eDP-1` + `1.0x` on `DP-1`) caused off-by-scale clicks when heuristics tried to guess whether model coordinates were window-relative or global. Always applying `global = origin + pixel` eliminated coordinate drift completely.

### ADR-05: Pure `ctypes` (`libX11` + `libXtst` + `XGetImage`) for X11 Instead of CLI Wrappers
- **Decision:** Build `x11_atspi` directly on `libX11.so.6` and `libXtst.so.6` via Python `ctypes`, including a pure-`libX11` ephemeral clipboard owner and a stdlib `zlib` PNG fallback.
- **Why:** Minimal X11 environments—including Hermes Bot Desktop (`Xvnc + XFCE`) and fresh Linux Mint installs—do not ship `xdotool`, `wmctrl`, `scrot`, or `xclip`, whereas `libX11` and `libXtst` are universally installed. Direct `ctypes` also eliminates subprocess overhead (~3.8 ms typing, ~58 ms capture), gives exact Z-order occlusion via `_NET_CLIENT_LIST_STACKING`, and queries the live X11 keymap so non-US layouts (e.g. Spanish `es` Shift/AltGr) work reliably.

### ADR-06: Non-Fatal `XSetErrorHandler` and `XInitThreads`
- **Decision:** Install a module-pinned non-fatal `XSetErrorHandler` and call `XInitThreads()` when loading `libX11`.
- **Why:** Xlib's default error handler calls `exit(1)` on transient races like `BadWindow` when a window closes mid-query. `XInitThreads()` ensures the short-lived clipboard selection thread can safely open its own `Display*` without corrupting main-thread Xlib calls.

### ADR-07: Hermes Bot Screen Integration Without Modifying `hermes-agent`
- **Decision:** Integrate with Hermes Bot Desktop exclusively inside `kessel/adapters/hermes/` by calling `bots.desktop.runtime.desktop_env()` and stripping `HYPRLAND_INSTANCE_SIGNATURE` when Bot Desktop switches to X11. Do not patch Hermes's `bots/desktop/launcher.sh`.
- **Why:** Keeping Kessel self-contained survives Hermes upgrades cleanly. Because `launcher.sh` intentionally disables AT-SPI2 (`NO_AT_BRIDGE=1`) in its isolated `dbus-run-session`, `x11_atspi` treats `atspi_bus` as optional (`required=False`) and gracefully falls back to fast `XGetImage` + `XTest` on Bot Screen while automatically using full AT-SPI2 on real X11 desktops (e.g. Linux Mint).

### ADR-08: Ephemeral `/dev/uinput` (`EV_ABS` + `EV_KEY`) for KWin & Mutter Wayland
- **Decision:** Use `/dev/uinput` with absolute coordinates (`ABS_X`/`ABS_Y` 0..65535, `INPUT_PROP_DIRECT`) and a virtual keyboard in `kde_wayland` and `gnome_wayland`.
- **Why:** Neither KWin nor Mutter exposes `hyprctl dispatch movecursor` or unprivileged `wtype` virtual keyboards. An ephemeral `EV_ABS` tablet device positions the cursor accurately across the desktop bounding box without requiring compositor plugins or interactive RemoteDesktop portal dialogs on every session.

### ADR-09: GNOME Wayland Works Without Extensions First, Enhances with `window-calls`
- **Decision:** Default `gnome_wayland` to enumerating accessible windows via AT-SPI2 (`atspi:<bus>:<path>`) and automatically upgrade to D-Bus `org.gnome.Shell.Extensions.Windows` (`window-calls`) when present.
- **Why:** Mutter intentionally blocks external window listing/focus for security. Using AT-SPI2 gives useful structured control out of the box without forcing users to install GNOME Shell extensions, while seamlessly unlocking full opaque-window support when `window-calls` is installed.

### ADR-10: Pure-Stdlib MCP Stdio Server and Portable Agent Skill
- **Decision:** Implement `kessel serve-mcp` (`kessel/adapters/mcp/`) as a hand-written JSON-RPC 2.0 MCP server over NDJSON stdio using only the Python standard library and `kessel.core` — no `mcp`, `pydantic` or `anyio`. Ship a single portable `SKILL.md` (in `kessel/adapters/antigravity/`) that works through the `kessel_*` MCP tools or the `kessel` CLI.
- **Why:** Reading AT-SPI2 needs `PyGObject` (`gi`), which is normally available only to the system Python. An MCP SDK would force a virtualenv that cannot see `gi`, or pull in heavy dependencies. A stdlib-only server runs under any system Python with `gi`, in any harness (Antigravity, Claude Code, Codex CLI, OpenCode, Claude Desktop), without installing Hermes. It keeps the zero-daemon lifecycle (exit on `stdin` close or idle timeout) and the same `KesselEngine` safety pipeline. One skill with an MCP↔CLI mapping avoids per-harness prompt forks.

### ADR-11: Own Virtual Keyboard with the User's Layout on Hyprland
- **Decision:** `hyprland_atspi` types through a persistent `zwp_virtual_keyboard_v1` client (`linux_common/wl_keyboard.py`, stdlib sockets + `ctypes` `libxkbcommon`) that uploads the active XKB layout and presses real keycodes. Characters the layout lacks go on Japanese/Korean and other rarely present keys that Chromium knows; never F13-F24. `wtype` remains the fallback.
- **Why:** `wtype` creates a new keyboard with a throwaway keymap (keycodes 1, 2, 3...) per call. GTK3 apps received Home, End, BackSpace and Ctrl+A but ignored them (0/11 in live QA) while Kessel reported success, and keymap switches through `fcitx5` could repeat letters. F13-F24 carry compositor shortcuts (push-to-talk, menus), Chromium drops keycodes missing from its table, and `fcitx5` only notices a new keymap when it comes with a new keyboard.

### ADR-12: Under `KESSEL_DISPLAY_TARGET=bot`, One Pinned Child per Screen
- **Decision:** `serve-mcp` in `bot` mode is a router (`kessel/adapters/mcp/screens.py`) that opens no display, D-Bus connection or driver. It checks the Bot Screen on every call and forwards the call to a child pinned to it; if the screen is off it answers `bot_screen_off`. The human's desktop needs `screen="user"` on that very call and uses another child. Apps opened on the Bot Screen use its own XDG profile, and a CDP browser is driven only if its process owns a window on that screen. Other modes keep the single process.
- **Why:** With the screen off, GLib fell back to `$XDG_RUNTIME_DIR/bus` and Kessel listed (and could have acted on) the human's windows. Neither that bus nor an X connection can be changed inside a live process: GLib keeps the first one, and libX11 ends the process when its server stops. A debugging port and a Chrome profile are also shared between screens, so both could lead back to the human's desktop.
