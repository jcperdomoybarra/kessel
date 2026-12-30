# Drivers & Desktop Support Matrix

Kessel separates desktop-environment specifics into small drivers; the Linux drivers share `kessel/drivers/linux_common/` (AT-SPI2 reader, MPRIS media client, PNG/SoM helpers, and ephemeral `/dev/uinput` devices).

**Support status:** only **Hyprland (Omarchy)** and **XFCE / X11 (Linux Mint)** (including `Xvnc + XFCE`) are live-tested and supported today. **Windows 11** (`windows_uia`) is **experimental** (manual install from a clone). **KDE Plasma (Wayland)** and **GNOME (Wayland)** are **planned / in the backlog** (live QA pending).

---

## Support Matrix

| Desktop / Environment | Driver | Windowing | Structured UI | Visual Capture | Input Fallback | Status |
|---|---|---|---|---|---|---|
| **Hyprland / Omarchy** | `hyprland_atspi` | Hyprland UNIX socket (`hyprctl` fallback) | AT-SPI2 | `grim` (in-memory) | Wayland virtual keyboard (`wtype` fallback) + `wl-copy` + ephemeral `/dev/uinput` | **Tested & supported** — live QA verified (E2E + stress test) |
| **XFCE / X11 (Linux Mint)** — also covers Hermes Bot Screen (`Xvnc + XFCE`); same driver targets other X11 desktops (Cinnamon, MATE, i3, Openbox), not individually live-tested | `x11_atspi` | `ctypes` `libX11.so.6` (EWMH/ICCCM + RandR) | AT-SPI2 | `XGetImage` (in-memory, zero temp files) | `ctypes` `libXtst.so.6` + ephemeral X11 clipboard | **Tested & supported** — live QA verified on XFCE / X11 and Hermes Bot Screen |
| **KDE Plasma Wayland (KWin 6)** | `kde_wayland` | Ephemeral KWin D-Bus scripts (`org.kde.KWin /Scripting`) | AT-SPI2 | `spectacle -b -n` | Ephemeral `/dev/uinput` (`EV_ABS` + keyboard) + `wl-copy` | **Planned (backlog)** — live QA pending |
| **GNOME Wayland (Mutter)** | `gnome_wayland` | AT-SPI2 windows (zero-setup) or optional `window-calls` D-Bus extension | AT-SPI2 | `gnome-screenshot` / Shell D-Bus | Ephemeral `/dev/uinput` (`EV_ABS` + keyboard) + `wl-copy` | **Planned (backlog)** — live QA pending |
| **Windows 11 (Win32 + UI Automation)** | `windows_uia` | Win32 (`user32`/`gdi32`/`dwmapi`, per-monitor DPI aware) | UI Automation via optional `comtypes` | GDI `BitBlt` (in-memory PNG) + optional Pillow SoM | UI Automation patterns (background) + Win32 `SendInput` (foreground) | **Experimental** — manual install; live QA on Windows 11 |

---

## 1. Hyprland / Omarchy (`hyprland_atspi`) — *Tested & Supported*

- **Required packages:** `python-gobject` (`gi`), `at-spi2-core`, `wtype`, `wl-clipboard` (`wl-copy`/`wl-paste`), `grim`, `systemd` (`busctl`).
- **Optional packages:** `python-pillow` (Set-of-Marks labels and 1:1 logical downscaling on fractional-scale monitors), read/write access to `/dev/uinput` (`input` group or udev rule) for visual `click_xy`/`scroll`.
- **Keyboard:** types with the active Hyprland layout through `zwp_virtual_keyboard_v1` (needs `libxkbcommon`, a Hyprland dependency); `wtype` is only the fallback. Emoji typed into Chromium-based apps arrive as another character (Chromium limit).
- **Accessibility env:** set `ACCESSIBILITY_ENABLED=1` in `~/.config/environment.d/91-kessel.conf` (and log out/in) so Chromium/Brave and Electron apps expose AT-SPI2 trees.
- **Notes:** lists windows across **all** workspaces including `special:scratchpad`, detects occlusion by active special workspaces or floating windows, and maps AT-SPI2 rects accurately across fractional-scale multi-monitor layouts.

---

## 2. XFCE / X11 — Linux Mint (`x11_atspi`) — *Tested & Supported*

Live QA verified on **XFCE / X11 (Linux Mint)** and on **Hermes Bot Screen** (`Xvnc + XFCE`, section 3). The same driver also targets other standard X11 desktops (Cinnamon, MATE, GNOME X11, KDE X11, i3, Openbox), but those have not been individually live-tested. It works with **zero external X11 CLI dependencies** (no `xdotool`, `wmctrl`, `scrot`, `xclip`, or `xsel` required).

- **Required system libraries (already present on every X11 desktop):** `libX11.so.6` and `libXtst.so.6` (`libXrandr.so.2` optional for multi-monitor geometry).
- **Recommended packages on Linux Mint / Ubuntu / Debian:**
  ```bash
  sudo apt install python3-gi gir1.2-glib-2.0 at-spi2-core python3-pil
  ```
- **Recommended accessibility setup (Linux Mint / XFCE / Cinnamon):**
  - Enable accessibility in `~/.config/environment.d/91-kessel.conf` (or `~/.xprofile` on Mint):
    ```bash
    export ACCESSIBILITY_ENABLED=1
    ```
  - Verify with `python3 -m kessel.cli.main doctor`.
- **How input works:**
  - Structured first: `AT-SPI2 DoAction(0)` for clicks and `EditableText.SetTextContents` for background field fills.
  - Keyboard fallback: queries the server's **live X11 keyboard mapping** (`XGetKeyboardMapping`, supporting Shift and AltGr for non-US layouts like Spanish `es`) via `libXtst`.
  - Unicode & multiline text (e.g., `áéíóúñ¿¡€` on a US layout): uses `xclip`/`xsel` if installed, or Kessel's built-in **ephemeral `libX11` CLIPBOARD owner** (saves prior clipboard, serves `UTF8_STRING` during `Ctrl+V`, then restores prior clipboard in `finally:`).
- **Occlusion detection:** reads `_NET_CLIENT_LIST_STACKING` (bottom-to-top Z-order) and refuses visual capture with `window_occluded` if a visible window above the target covers >50% of its area.

### XFCE panel button for the CDP bridge

A [`xfce4-genmon-plugin`](https://docs.xfce.org/panel-plugins/xfce4-genmon-plugin/start) button that shows and toggles `kessel cdp` (the XFCE counterpart of the Omarchy bar widget). The label reads `off`, `!` (enabled, browser closed) or the tab count; a left click runs `cdp toggle --launch --json`. Right click stays the panel's own menu, so there is no separate "open browser" action: click twice to switch off and relaunch.

```bash
sudo apt install xfce4-genmon-plugin
cd ~/Projects/kessel                                              # keep the checkout here: the button runs from it
python3 -m kessel.adapters.xfce.install                           # dry-run: prints every file and command
python3 -m kessel.adapters.xfce.install --apply                   # adds the button and restarts xfce4-panel
python3 -m kessel.adapters.xfce.install --uninstall --apply       # removes exactly what --apply added
```

Options: `--period-ms N` (default 3000), `--panel N` (default: the first panel). The installer always targets the login session (`:0`, `/run/user/<uid>/bus`, `~/.config`), so running it from a Bot Screen shell still changes your own panel; `--display`, `--bus-address` and `--config-home` override that. The plugin id is recorded in `~/.config/kessel/xfce-genmon.json`; the plugin's own settings live in `~/.config/xfce4/panel/genmon-<id>.rc`.

---

## 3. Hermes Bot Screen (`Xvnc + XFCE`) — *Tested & Supported*

Hermes Agent launches a per-profile headless XFCE desktop inside TigerVNC (`Xvnc` on `:20`–`:89`) using an isolated `dbus-run-session`.

- **Automatic routing:** Kessel's Hermes adapter applies `bots.desktop.runtime.desktop_env()` when spawning `kessel serve-stdio` and strips `HYPRLAND_INSTANCE_SIGNATURE` whenever Bot Desktop switches the session to X11. No files inside `~/.hermes/hermes-agent/` need to be modified.
- **Why AT-SPI2 shows `[warn]` on Bot Screen:** Hermes's `bots/desktop/launcher.sh` intentionally sets `NO_AT_BRIDGE=1 GTK_A11Y=none` and masks `at-spi-dbus-bus`, and `org.a11y.atspi.Registry` binds to the host systemd user session rather than `dbus-run-session`.
- **Expected behavior & measured latency (reference laptop):**
  - `x11_atspi` treats `atspi_bus` as optional (`required=False`), so `doctor` exits `0`.
  - `inspect` falls back cleanly to `XGetImage` PNG capture (**~58 ms** for an 817×555 window, **~24–64 ms** full 1440×900 screen).
  - `XTest` ASCII typing takes **~3.8 ms**; pure-`libX11` Unicode clipboard paste takes **~7.7 ms**.
  - Host desktop focus, pointer, and clipboard remain completely untouched.

---

## 4. KDE Plasma Wayland (`kde_wayland`) — *Experimental / Backlog (Unit-Tested, Pending Live QA)*

- **Windowing:** runs short ephemeral JavaScript snippets through `org.kde.KWin /Scripting` (`loadScript` → `start` → `unloadScript`), with monitor bounding-box discovery via `kscreen-doctor -j`.
- **Structured UI & media:** shared `linux_common` AT-SPI2 + MPRIS.
- **Visual capture:** `spectacle -b -n -f -o -` cropped in memory to the target window (Pillow).
- **Input:** KWin does not implement `wtype`'s virtual keyboard protocol for unprivileged clients, so Kessel uses ephemeral `/dev/uinput` (`UinputAbsPointer` with `EV_ABS` 0..65535 for absolute mouse positioning + `UinputKeyboard`, plus `wl-copy` paste for Unicode/multiline when available).

---

## 5. GNOME Wayland (`gnome_wayland`) — *Experimental / Backlog (Unit-Tested, Pending Live QA)*

Mutter intentionally restricts external processes from listing or focusing arbitrary windows for security. Kessel handles this cleanly in two modes:

- **Zero-setup mode (no extensions):** enumerates all accessible windows directly from AT-SPI2 (`atspi:<bus>:<path>`), performs `DoAction`, `EditableText`, `GrabFocus`, and MPRIS media control, and uses ephemeral `/dev/uinput` (`EV_ABS` + keyboard) + `gnome-screenshot` when foreground input or screenshots are needed. `move_window` reports `code="extension_required"` clearly.
- **Full mode (with `window-calls` extension):** if the GNOME Shell extension exposing `org.gnome.Shell.Extensions.Windows` is installed, Kessel automatically detects it via D-Bus and gains full opaque-window listing, `Activate` focus, and `MoveToWorkspace` support.
- `kessel --driver gnome doctor` clearly reports which mode is active.

---

## 6. Windows 11 — UI Automation (`windows_uia`) — *Experimental*

The driver ships in the package and is selected automatically on Windows; it is **experimental**. `install.py` is Linux-only, so Windows 11 is installed manually from a clone:

1. Install Python 3.11+ and Git: `winget install Python.Python.3.13` and `winget install Git.Git`.
2. Clone the repository, create a venv and install the Windows extra:
   ```powershell
   git clone https://github.com/jcperdomoybarra/kessel.git
   cd kessel
   python -m venv .venv
   .venv\Scripts\python.exe -m pip install -e ".[windows]"
   ```
3. Install Tesseract with `winget install UB-Mannheim.TesseractOCR` and copy `spa.traineddata` from `tesseract-ocr/tessdata_fast` into `C:\Program Files\Tesseract-OCR\tessdata` (the winget package does not include it).
4. Install the Microsoft VC++ x64 redistributable required by RapidOCR: `winget install Microsoft.VCRedist.2015+.x64`.
5. Run `.venv\Scripts\kessel.exe setup` (wires detected harnesses; only prints the Windows dependency hints) and `.venv\Scripts\kessel.exe doctor`.

- **Windowing:** Win32 `EnumWindows` + DWM cloaked/frame queries (per-monitor DPI aware), shell windows filtered out. `move_window` returns `not_supported` because Windows has no public API to move another app's window between virtual desktops.
- **Structured UI:** UI Automation tree through optional `comtypes` (`pip install comtypes`, included in `.[windows]`); without it `doctor` reports a warning and only windows, input and screenshots work. Background actions use UI Automation patterns (`Invoke`, `Toggle`, `Value`, `SelectionItem`, `ExpandCollapse`).
- **Visual capture:** GDI `BitBlt` into an in-memory PNG, with optional Pillow set-of-marks annotation and occlusion checks.
- **Input:** Win32 `SendInput` for foreground keyboard/mouse (including Unicode input); a locked/secure desktop is reported clearly.
- **Limitations:**
  - RapidOCR's bundled model has no `ñ` or `€`; use Tesseract with `spa+eng`.
  - Elevated (Administrator) windows are not supported unless Kessel runs elevated too (Windows silently blocks input to them).
  - Media control is not implemented (`media_status` is empty, `media_control` returns `not_supported`) and virtual desktops are not managed (`move_window` returns `not_supported`).
  - `launch` can start any program requested by name — including interpreters such as `cmd` or `powershell` — without confirmation, same as on Linux. When a `.cmd`/`.bat` launcher needs `cmd.exe` (no real `.exe` is resolved), paths/arguments containing shell metacharacters (`& | < > ^ % ! "`, CR or LF) are rejected instead of escaped.
