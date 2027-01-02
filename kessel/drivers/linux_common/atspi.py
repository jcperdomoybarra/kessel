"""Compositor-independent AT-SPI2 reader over Gio/GLib (``org.a11y.Bus``). State lives on the instance."""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable
from typing import Any

from ...core.engine import APP_UNRESPONSIVE
from ...core.textmatch import normalize_text
from ...core.types import Element, Rect, Snapshot, Window

try:  # pure helpers must stay importable where gi is missing (e.g. the 3.11 venv)
    from gi.repository import Gio, GLib
except (ImportError, ValueError):
    Gio = GLib = None

GLIB_ERRORS: tuple[type[BaseException], ...] = (GLib.Error,) if GLib is not None else ()

A = "org.a11y.atspi."
ROOT = ("org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root")

# AT-SPI role id -> canonical English role (aligned with kessel.core.safety._ACTIONABLE_ROLES)
DOCUMENT_ROLES = {73: "paragraph", 83: "heading"}  # only read inside a word processor's document
ROLE_NAMES: dict[int, str] = {
    43: "button", 88: "link", 7: "checkbox", 79: "entry", 60: "text", 61: "text",
    37: "tab", 11: "combo box", 44: "radio button", 62: "toggle button",
    35: "menu item", 8: "check menu item", 45: "menu item", 129: "button",
    32: "list item", 40: "password text", 17: "text",
    33: "menu",  # a menu-bar or submenu header
    51: "slider", 52: "spin button", 10: "column header", 57: "column header",
    56: "table cell", 91: "tree item", 26: "icon", 13: "desktop icon", 47: "row header", 58: "row header",
}
EDITABLE_ROLES = {79, 60, 61, 40, 17, 52}  # entry, text, text box (GTK4), password, document text, spin
BULK_ROLES = frozenset({56, 91, 26, 13, 47, 58})  # come by the thousand: they only get the room left over
TEXT_NAMED_ROLES = frozenset({26, 13})  # GtkIconView: no accessible name, the caption is in Text
ROLE_LABEL, ROLE_COMBO_BOX = 29, 11
ROLE_LIST_ITEM = 32
VIEW_ITEM_ROLES = BULK_ROLES | {ROLE_LIST_ITEM, 10, 57}  # Qt: SHOWING even when their view is not
ROLE_STATIC = 116             # a run of text of a web page
STATIC_ROLES = frozenset({ROLE_LABEL, ROLE_STATIC})  # shown as read-only "label" elements
STATIC_ROLE_NAMES = {ROLE_LABEL: "label", ROLE_STATIC: "label"}
MAX_STATIC_TEXTS = 20         # static labels/text listed after controls, at most
STATIC_MIN_ROOM = 5           # still keep a few on a window with no controls (a status display)
STATIC_CHARS = 120            # of one static text
# Unlike the older roles, these are also checked for SHOWING when the tree had to be walked (GTK4, Qt)
SHOWN_ONLY_ROLES = BULK_ROLES | {10, 33, 51, 57} | STATIC_ROLES
DESCRIBED_ROLES = frozenset({43, 129, 62, 35, 8, 45})  # buttons and menu items: an icon alone has only a tooltip
ROLE_LINK = 88
SWITCH_ROLES = frozenset({7, 44, 62})      # check box, radio button, toggle button
SWITCH_KINDS = ("switch", "checkbox")      # their ARIA role, as web toolkits tell it
RELATION_LABELLED_BY = 2
ROLE_TABLE = 55
ROLE_TREE, ROLE_TREE_TABLE = 65, 66
ROLE_APPLICATION = 75
MENU_ROLES = frozenset({8, 33, 35, 45})  # may be drawn in a popup: their window coordinates are the popup's
ROLE_POPUP_MENU = 41
ROLE_MENU, ROLE_MENU_BAR = 33, 34
ROLE_FILE_CHOOSER = 19
ROLE_DOCUMENT_TEXT = 94
ROLE_DOCUMENT_FRAME = 82      # browser / web document container
ROLE_DOCUMENT_WEB = 95        # Chromium web document (AT-SPI role id)
ROLE_PARAGRAPH = 73
ROLE_HEADING = 83
PAGE_TEXT_ROLES = frozenset({ROLE_STATIC, ROLE_PARAGRAPH, ROLE_HEADING})
WEB_DOCUMENT_ROLES = frozenset({ROLE_DOCUMENT_WEB, ROLE_DOCUMENT_FRAME})
WEB_TOOLKITS = frozenset({
    "chromium", "chrome", "google chrome", "google-chrome", "brave", "brave-browser",
    "msedge", "microsoft edge", "microsoft-edge", "edge",
})
ROLE_SHEETS = 92  # LibreOffice Calc: the container of its sheet tables
_CALC_ADDR = re.compile(r"^[A-Z]{1,3}[1-9]\d*$")  # Calc names every cell by its coordinate (even blank ones)
ROLE_TABLE_CELL = 56
ROLE_PANEL, ROLE_SCROLL_PANE, ROLE_IMAGE = 39, 49, 27
GTK4_MAX_NODES = 6000          # of a GTK 4 window: it is all containers, a calendar has 2000; BUDGET bounds the time
PARTIAL_NOTE = "partial: the window is too big to read whole; some controls are missing"
ROLE_LIST_ITEM, ROLE_LIST_BOX = 32, 98
ROLE_RADIO = 44
ROLE_TREE_ITEM = 91
ROLE_ROW_ROLES = frozenset({ROLE_LIST_ITEM, ROLE_TREE_ITEM, ROLE_TABLE_CELL, 47, 58})
ROLE_ROW_HOLDERS = frozenset({ROLE_LIST_BOX, ROLE_TABLE, 65, 66})  # list box, table, tree, tree table
MAX_NAMELESS_ROWS = 40     # GTK 3 list box rows named from their labels per read
ROLE_LAYERED_PANE = 30      # GtkIconView
SAMPLE_VIEW_ROLES = frozenset({ROLE_TABLE, ROLE_TREE, ROLE_TREE_TABLE, ROLE_LAYERED_PANE, ROLE_LIST_BOX})
ROLE_SCROLL_BAR = 48
ROLE_WINDOW = 69             # GTK3 context menu: a nameless window beside the real one, holding a menu
DIALOG_ROLES = frozenset({2, 16, 19})  # alert, dialog, file chooser
WINDOW_ROLES = DIALOG_ROLES | {23}  # and frame: another window of the app
FRAME_SLACK = 60            # px a title bar and borders may add to a side of a window
NOWHERE = -(1 << 31)         # extents of a control that is not on screen

CAREFUL_APPS = ("soffice",)  # LibreOffice hangs when asked for the children of a Calc sheet
BUDGET = 1.5                 # seconds at most per control read
MAX_PARAGRAPHS = 40          # of a document's text on screen
PARAGRAPH_CHARS = 300
MAX_LABELS = 200             # labels looked at to name a field that has no name
LABEL_GAP = (150, 24)        # px at most from a field to the label at its left / above it
BLOCK_GAP = 8                 # px at most between the lines of one title and description
SWITCH_LEVELS = 3             # containers up from a switch to the one that holds its label
SWITCH_SIBLINGS = 8           # looked at before it in each
SWITCH_NODES = 40             # of one of those siblings
MAX_PAGE_TEXTS = 500          # runs of text of a page looked at by a text check
PAGE_TEXT_S = 0.3             # and the time that may take
WIDE_NODE = 200              # careful mode never opens nodes with more children than this
STATE_SHOWING = 1 << 25
STATE_HORIZONTAL = 1 << 14
STATE_SELECTED = 1 << 23
STATE_CHECKED = 1 << 4
STATE_PRESSED = 1 << 20
STATE_FOCUSED = 1 << 12
STATE_SENSITIVE = 1 << 24
STATE_MULTI_LINE = 1 << 17
STATE_ACTIVE = 1 << 1
STATE_MODAL = 1 << 16
TITLES_BUDGET = 0.3          # seconds to list the windows of a few applications
SLOW_REST_S = 5.0            # an application that missed it is not asked again for this long
PROBE_S = 0.35               # seconds to look for a huge view before using the sampled walk
PROBE_NODES = 120            # nodes the probe may inspect outside views
SAMPLE_POINTS = 700          # hit-test points at most while sampling one huge view


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def same_title(a: str, b: str) -> bool:
    """Same title, even if one is truncated or carries the app name after it."""
    a, b = (" ".join(x.split()).casefold() for x in (a, b))
    return a == b or (len(a) > 3 and len(b) > 3 and (a in b or b in a or a[:40] == b[:40]))


def same_place(ext, grect, *, anywhere: bool = False) -> bool:
    """Are these AT-SPI screen extents the window at ``grect``, alone or with its title bar and borders?
    ``anywhere``: compare sizes only."""
    (x, y, w, h), (gx, gy, gw, gh) = ext, grect
    if anywhere:
        return all(-2 <= d <= 2 * FRAME_SLACK for d in (w - gw, h - gh))
    return all(-2 <= d <= FRAME_SLACK for d in (gx - x, gy - y, x + w - gx - gw, y + h - gy - gh))


def client_area(grect, csd, size) -> tuple[float, float, float, float, int] | None:
    """``(x, y, w, h, scale)`` of the window without its client side shadow, if ``size`` (an AT-SPI window's) is that
    of this area. GTK 4 counts from there and ``grect`` includes ``csd`` (``_GTK_FRAME_EXTENTS``)."""
    if not (grect and csd and len(csd) == 4 and any(csd) and size[0] > 0 and size[1] > 0):
        return None
    left, right, top, bottom = csd
    w, h = grect[2] - left - right, grect[3] - top - bottom
    scale = round(w / size[0])
    if scale < 1 or abs(w - size[0] * scale) > 2 or abs(h - size[1] * scale) > 2:
        return None
    return grect[0] + left, grect[1] + top, w, h, scale


def state_words(role_id: int, state) -> list[str]:
    """What the state of a control says beyond the usual, as short words."""
    if not state or not any(state) or role_id in STATIC_ROLES:
        return []
    bits, out = state[0], []
    if not bits & STATE_SENSITIVE and role_id not in DOCUMENT_ROLES:
        out.append("disabled")
    if bits & STATE_CHECKED or (role_id == 62 and bits & STATE_PRESSED):
        out.append("checked")
    if bits & STATE_SELECTED:
        out.append("selected")
    if bits & STATE_FOCUSED:
        out.append("focused")
    return out


def nearest_label(field, labels: list, others: list) -> str:
    """Text of the label at the left of a field on its row, else right above it; "" if none is close or another
    control is in between. ``field`` and ``others`` are extents, ``labels`` are ``(text, extents)``."""
    x, y, w, h = field

    def row(ext) -> bool:
        return y <= ext[1] + ext[3] / 2 < y + h

    def column(ext) -> bool:
        return ext[0] < x + w and x < ext[0] + ext[2]

    left = [(x - (e[0] + e[2]), text, e) for text, e in labels if row(e) and -4 <= x - (e[0] + e[2]) <= LABEL_GAP[0]]
    for _, text, e in sorted(left)[:1]:
        if not any(row(o) and e[0] + e[2] <= o[0] + o[2] / 2 < x and o[0] + o[2] <= x + 4 for o in others):
            return text
    above = [(y - (e[1] + e[3]), text, e) for text, e in labels
             if column(e) and -4 <= y - (e[1] + e[3]) <= LABEL_GAP[1]]
    for _, text, e in sorted(above)[:1]:
        if not any(column(o) and e[1] + e[3] <= o[1] + o[3] / 2 < y and o[1] + o[3] <= y + 4 for o in others):
            return text
    return ""


def inside_box(ext, box) -> bool:
    """Is the centre of ``ext`` inside ``box``?"""
    if not (ext and box and len(ext) == 4 and len(box) == 4):
        return False
    return (box[0] <= ext[0] + ext[2] / 2 < box[0] + box[2]
            and box[1] <= ext[1] + ext[3] / 2 < box[1] + box[3])


def nearby_label(box, labels: list, others: list) -> tuple[str, tuple] | None:
    """Closest label beside ``box`` on its row (left or right) or just above it, not across another
    control. ``labels`` are ``(text, extents)``, ``others`` are control extents. ``(text, extents)`` or None."""
    x, y, w, h = box

    def row(ext) -> bool:
        return min(y + h, ext[1] + ext[3]) - max(y, ext[1]) > 0

    def column(ext) -> bool:
        return ext[0] < x + w and x < ext[0] + ext[2]

    best = None
    for text, e in labels:
        if not (text and e and e[2] > 0 and e[3] > 0):
            continue
        lx, ly, lw, lh = e
        if row(e):
            if lx + lw <= x + 4:  # to the left
                gap = max(0.0, x - (lx + lw))
                if gap <= LABEL_GAP[0] and not any(
                        row(o) and lx + lw <= o[0] + o[2] / 2 < x and o[0] + o[2] <= x + 4 for o in others):
                    cand = (0, gap, text, e)
                else:
                    continue
            elif lx >= x + w - 4:  # to the right
                gap = max(0.0, lx - (x + w))
                if gap <= LABEL_GAP[0] and not any(
                        row(o) and x + w <= o[0] + o[2] / 2 < lx and o[0] >= x + w - 4 for o in others):
                    cand = (0, gap, text, e)
                else:
                    continue
            else:  # overlapping/inside the control's box
                cand = (0, 0, text, e)
        elif column(e) and -4 <= y - (ly + lh) <= LABEL_GAP[1]:  # right above
            if any(column(o) and ly + lh <= o[1] + o[3] / 2 < y and o[1] + o[3] <= y + 4 for o in others):
                continue
            cand = (1, max(0.0, y - (ly + lh)), text, e)
        else:
            continue
        if best is None or cand[:2] < best[:2]:
            best = cand
    return (best[2], best[3]) if best else None


def clip(ext, box) -> tuple | None:
    """``ext`` cut to ``box``, None if its centre is outside it."""
    (x, y, w, h), (bx, by, bw, bh) = ext, box
    if not (bx <= x + w / 2 < bx + bw and by <= y + h / 2 < by + bh):
        return None
    left, top = max(x, bx), max(y, by)
    return left, top, min(x + w, bx + bw) - left, min(y + h, by + bh) - top


def adjacent_label(box, texts: list) -> str:
    """The first of ``texts`` (``(text, extents)``, in document order) on the row of ``box``, else right above
    it: a row's title comes before its description."""
    x, y, w, h = box
    left = [(text, e) for text, e in texts if e[0] < x + w]
    row = [text for text, e in left if e[1] < y + h and y < e[1] + e[3]]
    above = [text for text, e in left if -4 <= y - (e[1] + e[3]) <= LABEL_GAP[1]]
    if not (row or above):
        return ""
    first = next(i for i, (text, _) in enumerate(texts) if text == (row or above)[0])
    while first:  # a long description may be all the switch is level with: its title sits right on top
        (_, up), (_, down) = texts[first - 1], texts[first]
        if not (-4 <= down[1] - (up[1] + up[3]) <= BLOCK_GAP and abs(down[0] - up[0]) <= 4):
            break
        first -= 1
    return texts[first][0]


def should_walk_carefully(app_name: str, heavy_apps: set[str]) -> bool:
    name = (app_name or "").casefold()
    return name.startswith(CAREFUL_APPS) or app_name in heavy_apps


def canonical_role(role_id: int) -> str | None:
    return ROLE_NAMES.get(role_id)


def parse_atspi_id(window_id: str) -> tuple[str, str] | None:
    """``"atspi:<bus>:<path>"`` (bus names hold colons, e.g. ``:1.23``) -> ``(bus, path)``."""
    if not isinstance(window_id, str) or not window_id.startswith("atspi:"):
        return None
    bus, sep, path = window_id[len("atspi:"):].partition(":/")
    if not sep or not bus:
        return None
    return bus, "/" + path


def default_map_atspi_rect(ctrl_ext, win_ext, window: Window | None = None) -> Rect | None:
    """Window-relative AT-SPI extents -> :class:`Rect`, anchored on ``window.rect.global_rect`` if known.

    Rescales by window size / AT-SPI window size (Chromium/Electron internal scale) when plausible.
    Without a global window rect the result is window-relative and carries no ``global_rect``.
    """
    if not ctrl_ext or len(ctrl_ext) != 4:
        return None
    cx, cy, cw, ch = (float(v) for v in ctrl_ext)
    if cw <= 0 or ch <= 0:
        return None
    wx, wy, sx, sy = 0.0, 0.0, 1.0, 1.0
    grect = window.rect.global_rect if window is not None and window.rect else None
    if win_ext and len(win_ext) == 4:
        wx, wy, ww, wh = (float(v) for v in win_ext)
        if grect and ww > 0 and wh > 0 and grect[2] > 0 and grect[3] > 0:
            rx, ry = grect[2] / ww, grect[3] / wh
            if 0.25 <= rx <= 4.0 and 0.25 <= ry <= 4.0:
                sx, sy = rx, ry
    x, y, w, h = (cx - wx) * sx, (cy - wy) * sy, cw * sx, ch * sy
    if not grect:
        return Rect(x, y, w, h)
    gx, gy = grect[0] + x, grect[1] + y
    return Rect(gx, gy, w, h, window.rect.monitor, (gx, gy, w, h))


def _timed_out(e) -> bool:
    return any(
        e.matches(domain, code)
        for domain, code in (
            (Gio.io_error_quark(), Gio.IOErrorEnum.TIMED_OUT),
            (Gio.dbus_error_quark(), Gio.DBusError.NO_REPLY),
            (Gio.dbus_error_quark(), Gio.DBusError.TIMEOUT),
            (Gio.dbus_error_quark(), Gio.DBusError.TIMED_OUT),
        )
    )


def _left_ms(end: float) -> int:
    return max(50, int(1000 * (end - time.perf_counter())))


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


MapRect = Callable[[Any, Any], Rect | None]


class AtspiClient:
    screen_coords = False  # True when AT-SPI screen extents are the real screen's (X11, not Wayland)
    timeouts = 0  # calls of ``many`` that got no reply, ever: ``timed_out`` only covers the last batch

    def __init__(self) -> None:
        self.bus = None
        self.heavy: set[str] = set()      # apps that timed out once: walked carefully from then on
        self.gave_up: set[str] = set()    # apps that timed out in this operation: not asked again
        self.bus_app: dict[str, str] = {}  # D-Bus name -> AT-SPI app name
        self._pids: dict[str, int] = {}
        self._resting: dict[str, float] = {}  # D-Bus name -> when window_titles may ask it again
        self._pid_pass: tuple[int, bool] | None = None  # windows(): only the apps of this PID, or all but them
        self.timed_out = False
        self.walked = False  # the last _collect walked the tree: nothing filtered by state
        self.bulk_cut = False  # the last _collect hit its cap of cells / icons
        self.doc_text: set = set()  # what the last read found inside a document
        self.cell_of: dict = {}  # cell -> its table or the cell it is inside of, where the last read knows it
        self._cell_labels: dict = {}  # Calc cell -> label from its text or value when it has no name
        self._cell_text_named: set = set()  # of those, the ones whose label came from Text
        self.up: dict = {}  # object -> parent, where the last read found it out
        self.origin = None  # where the window is, if the last read took its controls' places from the screen (Qt)
        self.csd = None  # _GTK_FRAME_EXTENTS of the window being read, where the driver knows them
        self.tree: dict = {}  # GTK 4 only: object -> (role, state, parent) of the nodes of the last read
        self.cut = False  # the last GTK 4 walk ran out of time or nodes
        self._known_roles: dict = {}  # objects whose role/state was read by a walk in this read
        self._known_states: dict = {}
        self._boxes: dict = {}  # extents already read this operation (window coordinates)
        self._wide_views: set = set()  # closed nodes with more children than WIDE_NODE
        self._window = None  # the window object of the current read
        self._toolkits: dict[str, tuple[str, str]] = {}  # D-Bus name -> (toolkit, version)
        self._gtk4_apps: dict[str, bool] = {}  # D-Bus name -> is it a GTK 4 application
        self._not_web: set[tuple[str, int]] = set()  # (window id, pid) with no page text to read

    # -- connection --------------------------------------------------------
    def _connect(self) -> None:
        if self.bus is not None:
            return
        if Gio is None:
            raise RuntimeError("PyGObject (gi) is not available")
        got = Gio.bus_get_sync(Gio.BusType.SESSION).call_sync(
            "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress",
            None, None, 0, 2000, None,
        )
        flags = (
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        )
        self.bus = Gio.DBusConnection.new_for_address_sync(got.unpack()[0], flags, None, None)

    def is_available(self) -> tuple[bool, str]:
        if Gio is None:
            return False, "PyGObject (gi) not importable"
        try:
            self._connect()
            n = len(self.call(ROOT, A + "Accessible", "GetChildren", ms=1000)[0])
        except Exception as e:  # GLib.Error, RuntimeError
            return False, f"AT-SPI bus unreachable: {e}"
        return True, f"AT-SPI bus ok ({n} apps)"

    # -- D-Bus primitives --------------------------------------------------
    def call(self, o, iface, method, args=None, ms=3000):
        self._connect()
        return self.bus.call_sync(o[0], o[1], iface, method, args, None, 0, ms, None).unpack()

    def many(self, calls, ms=3000):
        """All calls at once; replies in order, ``None`` where one failed."""
        self._connect()
        out, left, loop = [None] * len(calls), [len(calls)], GLib.MainLoop()
        self.timed_out = False
        if not calls:
            return out

        def done(bus, res, i):
            try:
                out[i] = bus.call_finish(res).unpack()
            except GLib.Error as e:
                if _timed_out(e):
                    self.timed_out = True
                    self.timeouts += 1
            left[0] -= 1
            if not left[0]:
                loop.quit()

        for i, (o, iface, method, args) in enumerate(calls):
            self.bus.call(o[0], o[1], iface, method, args, None, 0, ms, None, done, i)
        loop.run()
        return out

    @staticmethod
    def prop(name, iface=A + "Accessible"):
        return "org.freedesktop.DBus.Properties", "Get", GLib.Variant("(ss)", (iface, name))

    def _pid_of(self, bus_name: str) -> int | None:
        if bus_name in self._pids:
            return self._pids[bus_name]
        try:
            pid = self.bus.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                "GetConnectionUnixProcessID", GLib.Variant("(s)", (bus_name,)), None, 0, 1000, None,
            ).unpack()[0]
        except GLib.Error:
            return None
        self._pids[bus_name] = int(pid)
        return int(pid)

    def pid_of(self, bus_name: str) -> int | None:
        """PID owning an AT-SPI bus name (cached)."""
        self._connect()
        return self._pid_of(bus_name)

    # -- windows -----------------------------------------------------------
    def windows(self) -> list[tuple[str, str, tuple[str, str]]]:
        """``[(app, title, (bus_name, object_path))]`` for every readable window."""
        self._connect()
        apps = [tuple(o) for o in self.call(ROOT, A + "Accessible", "GetChildren")[0]]
        apps = [o for o in apps if self.bus_app.get(o[0]) not in self.gave_up]
        if self._pid_pass:  # the bus daemon tells the PID, so a hung application is not waited for
            pid, wanted = self._pid_pass
            apps = [o for o in apps if (self._pid_of(o[0]) == pid) is wanted]
        ms = int(1000 * BUDGET)
        kids = self.many([(o, A + "Accessible", "GetChildren", None) for o in apps], ms=ms)
        pairs = [(a, tuple(w)) for a, k in zip(apps, kids) if k for w in k[0]]
        names = self.many([(o, *self.prop("Name")) for p in pairs for o in p], ms=ms)
        for i, (a, _) in enumerate(pairs):
            if names[2 * i]:
                self.bus_app[a[0]] = names[2 * i][0]
        return [
            (names[2 * i][0], names[2 * i + 1][0], w)
            for i, (_, w) in enumerate(pairs)
            if names[2 * i] and names[2 * i + 1]
        ]

    def window_titles(self, pids: set[int]) -> dict[int, list[tuple[str, bool]]]:
        """``{pid: [(title, modal)]}`` of the showing windows of these processes; one that cannot be read is absent."""
        try:
            self._connect()
        except (RuntimeError, *GLIB_ERRORS):
            return {}
        now = time.perf_counter()
        end = now + TITLES_BUDGET
        got = self.many([(ROOT, A + "Accessible", "GetChildren", None)], ms=_left_ms(end))
        apps = [tuple(o) for o in got[0][0]] if got[0] else []
        apps = [o for o in apps if self._pid_of(o[0]) in pids and self._resting.get(o[0], 0) <= now]
        kids = self.many([(o, A + "Accessible", "GetChildren", None) for o in apps], ms=_left_ms(end))
        self._resting.update({a[0]: now + SLOW_REST_S for a, k in zip(apps, kids) if not k})
        wins = [tuple(w) for k in kids if k for w in k[0]]
        got = self.many([c for w in wins for c in ((w, *self.prop("Name")), (w, A + "Accessible", "GetState", None))],
                        ms=_left_ms(end))
        out: dict[int, list[tuple[str, bool]]] = {}
        for i, w in enumerate(wins):
            name, state = got[2 * i: 2 * i + 2]
            if name and state and state[0][0] & STATE_SHOWING:
                out.setdefault(self._pid_of(w[0]), []).append((name[0], bool(state[0][0] & STATE_MODAL)))
        return out

    def find_window(self, window: Window) -> tuple[str, str] | None:
        """AT-SPI object of a window: direct ``atspi:<bus>:<path>`` id, then PID + title, then PID + place on
        screen, then title alone (only where no window has that PID)."""
        direct = self._direct_ref(window.id)
        if direct is not None:
            return direct
        title = window.title or ""
        if not title and not window.pid:
            return None
        wins, same_pid = [], []
        if window.pid:
            wins = self._windows_pass(window.pid, True)
            same_pid = [w for w in wins if self._pid_of(w[2][0]) == window.pid]
        if not same_pid and title:
            wins = self._windows_pass(window.pid, False) if window.pid else self.windows()
        # With a PID match only that process's windows are candidates: never mix two browser windows.
        if same_pid:
            named = [w for _, t, w in same_pid if t and t == title] or [
                w for _, t, w in same_pid if t and title and same_title(t, title)]
            if len(named) == 1:
                return named[0]
            return self._pick_window(window, named or [w for _, _, w in same_pid], named=bool(named))
        if not title:
            return None
        low = title.casefold()
        preds = (
            lambda t: t == title,
            lambda t: t.startswith(title[:40]) or title.startswith(t[:40]),
            lambda t: len(t) > 3 and (t.casefold() in low or low in t.casefold()),
        )
        for pred in preds:
            hit = next((w for _, t, w in wins if t and pred(t)), None)
            if hit:
                return hit
        return None

    def _windows_pass(self, pid: int, wanted: bool) -> list:
        self._pid_pass = (pid, wanted)
        try:
            return self.windows()
        finally:
            self._pid_pass = None

    def _pick_window(self, window: Window, wins: list, *, named: bool) -> tuple[str, str] | None:
        """The one of these windows of its process that ``window`` is, where the title does not tell: GTK names an
        untitled message dialog after its kind. None if more than one could be it: the wrong window is worse than
        none. ``named``: they all carry its title, so a place that does not match (scaling) rules nothing out."""
        grect = window.rect.global_rect if window.rect else None
        if not grect and not named:
            return None
        ext_arg = GLib.Variant("(u)", (0,))
        got = self.many([c for w in wins for c in ((w, A + "Accessible", "GetRole", None),
                                                   (w, A + "Accessible", "GetState", None),
                                                   (w, A + "Component", "GetExtents", ext_arg))], ms=1000)
        here, placed, sized = [], [], []
        for i, w in enumerate(wins):
            role, state, ext = got[3 * i: 3 * i + 3]
            if not (role and state and state[0][0] & STATE_SHOWING):
                continue
            modal, active = (bool(state[0][0] & bit) for bit in (STATE_MODAL, STATE_ACTIVE))
            if window.modal and not (modal or role[0] in DIALOG_ROLES):
                continue
            here.append((w, modal, active))
            if grect and ext and same_place(ext[0], grect, anywhere=not self.screen_coords):
                placed.append(here[-1])
            # GTK 4 has no screen position: it says (0, 0) and leaves out the shadow the X11 window has
            elif ext and tuple(ext[0][:2]) == (0, 0) and client_area(grect, self.csd, ext[0][2:]):
                sized.append(here[-1])
        left = placed or sized or (here if named else [])
        if len(left) > 1:
            left = [c for c in left if c[1] == window.modal] or left
        if len(left) > 1:
            left = [c for c in left if c[2] == window.focused]
        return left[0][0] if len(left) == 1 else None

    def _direct_ref(self, window_id: str) -> tuple[str, str] | None:
        """``atspi:<bus>:<path>`` -> ``(bus, path)`` if that object answers on the bus."""
        ref = parse_atspi_id(window_id)
        if ref is None:
            return None
        try:
            self._connect()
            self.call(ref, A + "Accessible", "GetRole", ms=1000)
        except (RuntimeError, *GLIB_ERRORS):
            return None
        return ref

    def list_accessible_windows(self) -> list[Window]:
        """Top-level windows straight from AT-SPI2 (showing or active), ids ``atspi:<bus>:<path>``."""
        wins = self.windows()
        if not wins:
            return []
        ext_arg = GLib.Variant("(u)", (0,))  # screen coordinates
        calls = []
        for _, _, w in wins:
            calls += [(w, A + "Accessible", "GetState", None), (w, A + "Component", "GetExtents", ext_arg)]
        got = self.many(calls, ms=int(1000 * BUDGET))
        out: list[Window] = []
        for i, (app, title, w) in enumerate(wins):
            state, ext = got[2 * i], got[2 * i + 1]
            bits = state[0][0] if state and state[0] else 0
            if not bits & (STATE_ACTIVE | STATE_SHOWING):
                continue
            rect = None
            if ext and len(ext[0]) == 4 and ext[0][2] > 0 and ext[0][3] > 0:
                x, y, ww, hh = (float(v) for v in ext[0])
                rect = Rect(x, y, ww, hh, "", (x, y, ww, hh))
            out.append(
                Window(
                    id=f"atspi:{w[0]}:{w[1]}", pid=self.pid_of(w[0]) or 0, app=app, title=title,
                    focused=bool(bits & STATE_ACTIVE), on_screen=bool(bits & STATE_SHOWING), rect=rect,
                )
            )
        return out

    def app_name(self, obj) -> str:
        bus = obj[0]
        if bus not in self.bus_app:
            try:
                app = tuple(self.call(obj, A + "Accessible", "GetApplication", ms=500)[0])
                self.bus_app[bus] = str(self.call(app, *self.prop("Name"), ms=500)[0])
            except GLib.Error:
                return bus
        return self.bus_app[bus]

    # -- collection --------------------------------------------------------
    def _rule(self, seen: bool, roles=ROLE_NAMES, count: int = 0):
        bits = [0] * 5
        for k in roles:
            bits[k // 32] |= 1 << k % 32
        bits = [b - (1 << 32) if b >= 1 << 31 else b for b in bits]
        visible = [1 << 25 | 1 << 30, 0]  # SHOWING and VISIBLE
        return GLib.Variant(
            "((aiia{ss}iaiiasib)uib)",
            ((visible if seen else [0, 0], 1, {}, 1, bits, 2, [], 1, False), 1, count, True),
        )

    def _give_up(self, app: str) -> list:
        self.heavy.add(app)
        self.gave_up.add(app)
        return []

    def _collect(
        self, obj, app: str, seen: bool, max_nodes: int = 350, *, max_bulk: int = 200
    ) -> list[tuple[str, str]]:
        """Collection.GetMatches on the target window only; BFS over GetChildren for GTK4/Qt."""
        self.walked = self.bulk_cut = False
        self.cut, self.tree = False, {}
        if app in self.gave_up:
            return []
        end = time.perf_counter() + BUDGET
        if should_walk_carefully(app, self.heavy):
            return self._careful(obj, app, end, max_bulk)
        try:
            got = self.call(
                obj, A + "Collection", "GetMatches",
                self._rule(seen, (set(ROLE_NAMES) - BULK_ROLES) | STATIC_ROLES),
                ms=_left_ms(end),
            )
        except GLib.Error as e:
            if _timed_out(e) or time.perf_counter() >= end:
                return self._give_up(app)
        else:
            self._toolkit(obj)  # once per application: Qt's answer needs more care
            return [tuple(o) for o in got[0]] + self._bulk(obj, seen, max_bulk, end)
        self.walked = True
        if self._is_gtk4(obj):
            return self._walk_gtk4(obj, app, end)
        frontier, visited, found = [obj], {obj}, []
        while frontier and len(visited) < max_nodes:
            if time.perf_counter() >= end:  # answers, but is huge: keep what was read
                self.heavy.add(app)
                break
            kids_list = self.many(
                [(o, A + "Accessible", "GetChildren", None) for o in frontier], ms=_left_ms(end)
            )
            if self.timed_out:
                return self._give_up(app)
            nxt = []
            for o, kids in zip(frontier, kids_list):
                for child in kids[0] if kids else []:
                    c = tuple(child)
                    if c not in visited and len(visited) < max_nodes:
                        visited.add(c)
                        self.up[c] = o
                        nxt.append(c)
                        found.append(c)
            frontier = nxt
        return found

    def _toolkit(self, obj) -> tuple[str, str]:
        """``(name, version)`` of the application's toolkit, ``("", "")`` where it does not say."""
        bus = obj[0]
        if bus not in self._toolkits:
            try:
                name, version = (str(self.call((bus, ROOT[1]), *self.prop(n, A + "Application"), ms=500)[0])
                                 for n in ("ToolkitName", "Version"))
            except Exception:  # not an answer about the toolkit: nothing is assumed of it
                return "", ""
            self._toolkits[bus] = (name.casefold(), version)
        return self._toolkits[bus]

    def _toolkit_many(self, obj, end: float) -> tuple[str, str]:
        """The same, through ``many`` so probing never changes what a fake's ``call`` expects."""
        bus = obj[0]
        if bus in self._toolkits:
            return self._toolkits[bus]
        root = (bus, ROOT[1])
        try:
            got = self.many([(root, *self.prop(n, A + "Application")) for n in ("ToolkitName", "Version")],
                            ms=_left_ms(end))
        except Exception:
            return "", ""
        if self.timed_out or len(got) < 2 or not got[0] or not got[1]:
            return "", ""
        try:
            name, version = str(got[0][0]).casefold(), str(got[1][0])
        except (IndexError, TypeError):
            return "", ""
        if not name:
            return "", ""
        self._toolkits[bus] = (name, version)
        return name, version

    def _wide_gtk3_view(self, obj, end: float) -> bool:
        """Is there a GTK 3 view with thousands of rows/icons in this window? A cheap walk of the containers
        outside views, stopping at the first node with more children than ``WIDE_NODE``. Collection.GetMatches
        over such a tree walks every node in the application, which is what makes a huge folder slow."""
        name, version = self._toolkit_many(obj, end)
        if not (name == "gtk" and version.startswith("3")):
            return False
        frontier, seen, probed = [obj], {obj}, 0
        while frontier and probed < PROBE_NODES and time.perf_counter() < end:
            got = self.many(
                [c for o in frontier for c in (
                    (o, *self.prop("ChildCount")),
                    (o, A + "Accessible", "GetRole", None),
                )],
                ms=_left_ms(end),
            )
            if self.timed_out:
                return False
            open_ = []
            for i, o in enumerate(frontier):
                count, role = got[2 * i], got[2 * i + 1]
                probed += 1
                if not count:
                    continue
                try:
                    n = int(count[0])
                except (IndexError, TypeError, ValueError):
                    continue
                if role and role[0] in SAMPLE_VIEW_ROLES:
                    if n > WIDE_NODE:
                        return True
                    continue  # a small view: do not walk its rows just to look for a huge one
                if n > WIDE_NODE:
                    continue  # a wide ordinary container is not a view: do not walk its children either
                if n > 0:
                    open_.append(o)
            if not open_:
                return False
            kids_list = self.many(
                [(o, A + "Accessible", "GetChildren", None) for o in open_], ms=_left_ms(end)
            )
            if self.timed_out:
                return False
            nxt = []
            for reply in kids_list:
                for child in (reply[0] if reply else []) or []:
                    c = tuple(child)
                    if c not in seen:
                        seen.add(c)
                        nxt.append(c)
            frontier = nxt
        return False

    def _is_gtk4(self, obj) -> bool:
        name, version = self._toolkit(obj)
        return name == "gtk" and version.startswith("4")

    def cache_reply(self, bus_name: str, ms: int) -> tuple[str, bytes] | None:
        """``(signature, message bytes)`` of the application's ``Cache.GetItems``, None without one. Kept as
        bytes: unpacking a big reply into Python objects takes several times as long as the call."""
        try:
            self._connect()
            message = Gio.DBusMessage.new_method_call(bus_name, "/org/a11y/atspi/cache", A + "Cache", "GetItems")
            reply, _ = self.bus.send_message_with_reply_sync(message, Gio.DBusSendMessageFlags.NONE, ms, None)
            if reply.get_message_type() != Gio.DBusMessageType.METHOD_RETURN:
                return None
            return reply.get_signature(), bytes(reply.to_blob(Gio.DBusCapabilityFlags.NONE))
        except (AttributeError, RuntimeError, *GLIB_ERRORS):
            return None

    def _walk_gtk4(self, obj, app: str, end: float, max_nodes: int = GTK4_MAX_NODES) -> list[tuple[str, str]]:
        """GTK 4 has no Collection and nests every control in several containers. One level at a time, never
        below a node that is not showing or a leaf (label, image), bounded by time and nodes; what was read is
        kept when they run out. The application's cache answers in one call for the nodes it has; only what
        it does not cover is asked one by one."""
        from .atspi_gtk4 import cached

        frontier, parent, found = [obj], {obj: None}, []
        known = cached(self.cache_reply(obj[0], _left_ms(end)))  # {object: (role, state, children or None)}
        while frontier:
            if time.perf_counter() >= end:
                self.cut = True
                break
            ask = [o for o in frontier if o not in known]
            got = self.many([(o, A + "Accessible", m, None) for o in ask for m in ("GetRole", "GetState")],
                            ms=_left_ms(end))
            late = self.timed_out
            asked = {o: (r[0], s[0], None) for o, r, s in zip(ask, got[::2], got[1::2]) if r and s}
            opened = []
            for o in frontier:
                node = known.get(o) or asked.get(o)
                if not node or (o != obj and not node[1][0] & STATE_SHOWING):
                    continue
                self.tree[o] = (node[0], node[1], parent[o])
                if o != obj:
                    found.append(o)
                if node[0] not in (ROLE_LABEL, ROLE_STATIC, ROLE_IMAGE):
                    opened.append((o, node[2]))
            ask = [o for o, kids in opened if kids is None]
            replies = dict(zip(ask, self.many([(o, A + "Accessible", "GetChildren", None) for o in ask],
                                              ms=_left_ms(end))))
            if late or self.timed_out:
                if time.perf_counter() < end:
                    return self._give_up(app)
                self.cut = True  # the budget ran out in the middle of a level
            frontier = []
            for o, kids in opened:
                if kids is None:
                    kids = [tuple(c) for c in replies[o][0]] if replies[o] else []
                for c in kids:
                    if c in parent:
                        continue
                    if len(parent) > max_nodes:
                        self.cut = True
                        break
                    parent[c] = o
                    frontier.append(c)
        return found

    def _bulk(self, obj, seen: bool, max_bulk: int, end: float) -> list[tuple[str, str]]:
        """Cells and icons, asked apart and capped: GTK3 reports every row of a table as showing, and
        returning 10 000 cells takes a second. A failure only loses them, never the controls above."""
        try:
            got = self.call(
                obj, A + "Collection", "GetMatches", self._rule(seen, BULK_ROLES, max_bulk), ms=_left_ms(end)
            )
        except GLib.Error:
            return []
        self.bulk_cut = len(got[0]) >= max_bulk
        found = [tuple(o) for o in got[0]]
        return self._on_screen_cells(obj, found, max_bulk, end) if seen and self.bulk_cut else found

    def _ask(self, objs, iface, method, args=None, *, end: float) -> dict:
        """The same call on many objects: ``{object: reply}``."""
        return dict(zip(objs, self.many([(o, iface, method, args) for o in objs], ms=_left_ms(end))))

    def _on_screen_cells(self, obj, found: list, max_bulk: int, end: float) -> list:
        """A capped answer holds the first rows, not the ones on screen: ask each table what is under its
        own box and fetch those rows and columns instead. ``found`` is kept where that cannot be told."""
        def parents(objs):
            return {o: tuple(r[0]) for o, r in self._ask(objs, *self.prop("Parent"), end=end).items() if r}

        up = parents(found)
        above = parents(list(dict.fromkeys(up.values())))  # a cell with two renderers is one level deeper
        self.up.update({**up, **above})  # not asked again for the rest of the read
        holders = list(dict.fromkeys([*up.values(), *above.values()]))
        kinds = self._ask(holders, A + "Accessible", "GetInterfaces", end=end)
        tables = [o for o, k in kinds.items() if k and A + "Table" in k[0]]
        if not tables:
            return found
        seen = self._cells_in_view(obj, tables, max_bulk, end)
        if not seen:
            return found
        kept = [o for o in found if not {up.get(o), above.get(up.get(o))} & seen.keys()]
        return kept + self._with_renderers([c for here in seen.values() for c, _ in here], end)

    def _with_renderers(self, cells: list, end: float) -> list:
        inside = self._ask(cells, A + "Accessible", "GetChildren", end=end)
        self.cell_of.update({tuple(k): c for c in cells if inside[c] for k in inside[c][0]})
        return [o for c in cells for o in (c, *(tuple(k) for k in (inside[c][0] if inside[c] else [])))]

    def _cells_in_view(self, obj, tables: list, max_bulk: int, end: float, *, content_only: bool = False) -> dict:
        """``{table: [(cell, (row, column))]}`` under each table's box, by hit testing: no table is ever
        asked for its children. ``content_only`` keeps only cells whose name, text or value is not blank
        (LibreOffice Calc sheets have a cell for every point of the visible grid)."""
        if max_bulk <= 0 or time.perf_counter() >= end:
            return {}
        ext_arg = GLib.Variant("(u)", (1,))
        boxes = self._ask([obj, *tables], A + "Component", "GetExtents", ext_arg, end=end)
        if boxes[obj] and boxes[obj][0] and len(boxes[obj][0]) == 4:
            self._boxes[obj] = tuple(boxes[obj][0])
        win = boxes[obj][0] if boxes[obj] else None

        seen, total = {}, 0
        for table in tables:
            if time.perf_counter() >= end or total >= max_bulk:
                break
            if not boxes[table] or not boxes[table][0] or len(boxes[table][0]) != 4:
                continue
            box = tuple(boxes[table][0])
            if box[2] > 0 and box[3] > 0:
                self._boxes[table] = box
            x, y, w, h = box
            if win:
                x1, y1 = min(x + w, win[0] + win[2]), min(y + h, win[1] + win[3])
                x, y = max(x, win[0]), max(y, win[1])
                w, h = x1 - x, y1 - y
            if w < 4 or h < 4:
                continue

            cache: dict = {}

            def probe(points):
                if not points:
                    return []
                if time.perf_counter() >= end:
                    return [None] * len(points)
                todo = [pt for pt in points if pt not in cache]
                if todo:
                    hits = self.many(
                        [(table, A + "Component", "GetAccessibleAtPoint",
                          GLib.Variant("(iiu)", (px, py, 1))) for px, py in todo],
                        ms=_left_ms(end),
                    )
                    for pt, h in zip(todo, hits):
                        cache[pt] = tuple(h[0]) if h and not h[0][1].endswith("/null") else None
                return [cache[p] for p in points]

            def sparse_hits() -> list:
                """Cells of a sparse viewport where a blank cell is not even hit-tested: find one, take
                its size as the cell pitch, then sample the visible box on that grid."""
                xs = [x + 2, x + w // 2, x + w - 2]
                ys = [y + 2, y + h // 2, y + h - 2]
                refs = []
                for ref in probe([(px, py) for py in ys for px in xs]):
                    if ref and ref not in refs:
                        refs.append(ref)
                if not refs:
                    xs = [*range(x + 2, max(x + 3, x + w - 2), 16), x + w - 2]
                    ys = [*range(y + 2, max(y + 3, y + h - 2), 16), y + h - 2]
                    pts = [(px, py) for py in ys for px in xs]
                    if len(pts) > SAMPLE_POINTS:
                        factor = (len(pts) / SAMPLE_POINTS) ** 0.5
                        step = max(16, int(16 * factor))
                        xs = [*range(x + 2, max(x + 3, x + w - 2), step), x + w - 2]
                        ys = [*range(y + 2, max(y + 3, y + h - 2), step), y + h - 2]
                        pts = [(px, py) for py in ys for px in xs]
                    for ref in probe(pts):
                        if ref and ref not in refs:
                            refs.append(ref)
                if not refs or time.perf_counter() >= end:
                    return refs
                ext = self._ask([refs[0]], A + "Component", "GetExtents", ext_arg, end=end).get(refs[0])
                if ext and ext[0] and len(ext[0]) == 4 and ext[0][2] > 0 and ext[0][3] > 0:
                    sx = max(8, int(ext[0][2] * 0.8))
                    sy = max(8, int(ext[0][3] * 0.8))
                    xs = [*range(x + 2, max(x + 3, x + w - 2), sx), x + w - 2]
                    ys = [*range(y + 2, max(y + 3, y + h - 2), sy), y + h - 2]
                    pts = [(px, py) for py in ys for px in xs]
                    if len(pts) > SAMPLE_POINTS:
                        factor = (len(pts) / SAMPLE_POINTS) ** 0.5
                        xs = xs[:: max(1, round(factor))]
                        ys = ys[:: max(1, round(factor))]
                        pts = [(px, py) for py in ys for px in xs]
                    for ref in probe(pts):
                        if ref and ref not in refs:
                            refs.append(ref)
                return refs

            # Vertical: find the top and bottom visible rows.
            v_points = [(x + 2, yy) for yy in [y + 1, y + (h // 4), y + (h // 2), y + (3 * h // 4), y + h - 2]]
            v_hits = probe(v_points)
            sparse = False
            if not any(v_hits):
                if content_only:
                    refs = sparse_hits()
                    if not refs:
                        continue
                    cols_hits = [(y, ref) for ref in refs]
                    sparse = True
                else:
                    dense_y = [*range(y + 1, y + h - 2, 8), y + h - 2]
                    v_points = [(x + 2, yy) for yy in dense_y]
                    v_hits = probe(v_points)
                    if not any(v_hits):
                        continue
                    cols_hits = [(yy, ref) for (px, yy), ref in zip(v_points, v_hits) if ref]
            else:
                first_i = next(i for i, h in enumerate(v_hits) if h)
                last_i = max(i for i, h in enumerate(v_hits) if h)
                top_hi = v_points[first_i][1]
                if first_i > 0:
                    lo_y, hi_y = v_points[first_i - 1][1], v_points[first_i][1]
                    while hi_y - lo_y > 1:
                        mid = (lo_y + hi_y) // 2
                        if probe([(x + 2, mid)])[0]:
                            hi_y = mid
                        else:
                            lo_y = mid
                    top_hi = hi_y
                bot_lo = v_points[last_i][1]
                if last_i < len(v_points) - 1:
                    lo_y, hi_y = v_points[last_i][1], v_points[last_i + 1][1]
                    while hi_y - lo_y > 1:
                        mid = (lo_y + hi_y) // 2
                        if probe([(x + 2, mid)])[0]:
                            lo_y = mid
                        else:
                            hi_y = mid
                    bot_lo = lo_y
                cols_hits = [(yy, ref) for yy, ref in zip((top_hi, bot_lo),
                                                          probe([(x + 2, top_hi), (x + 2, bot_lo)])) if ref]
            if not cols_hits:
                continue
            if not sparse:
                probe_y = cols_hits[0][0]

                # Horizontal: find the leftmost and rightmost visible columns on a visible row.
                h_points = [(xx, probe_y) for xx in [x + 2, x + (w // 4), x + (w // 2), x + (3 * w // 4), x + w - 2]]
                h_hits = probe(h_points)
                if any(h_hits):
                    first_i = next(i for i, h in enumerate(h_hits) if h)
                    last_i = max(i for i, h in enumerate(h_hits) if h)
                    left_hi = h_points[first_i][0]
                    if first_i > 0:
                        lo_x, hi_x = h_points[first_i - 1][0], h_points[first_i][0]
                        while hi_x - lo_x > 1:
                            mid = (lo_x + hi_x) // 2
                            if probe([(mid, probe_y)])[0]:
                                hi_x = mid
                            else:
                                lo_x = mid
                        left_hi = hi_x
                    right_lo = h_points[last_i][0]
                    if last_i < len(h_points) - 1:
                        lo_x, hi_x = h_points[last_i][0], h_points[last_i + 1][0]
                        while hi_x - lo_x > 1:
                            mid = (lo_x + hi_x) // 2
                            if probe([(mid, probe_y)])[0]:
                                lo_x = mid
                            else:
                                hi_x = mid
                        right_lo = lo_x
                    for px in (left_hi, right_lo):
                        ref = probe([(px, probe_y)])[0]
                        if ref:
                            cols_hits.append((probe_y, ref))
                else:
                    dense_x = [*range(x + 2, x + w - 2, 16), x + w - 2]
                    h_points = [(xx, probe_y) for xx in dense_x]
                    h_hits = probe(h_points)
                    for (px, py), ref in zip(h_points, h_hits):
                        if ref:
                            cols_hits.append((py, ref))

            refs = list(dict.fromkeys(ref for _, ref in cols_hits))
            if not refs or time.perf_counter() >= end:
                break
            where = self._ask(refs, *self.prop("Position", A + "TableCell"), end=end)
            hit_cells = {}
            for ref, w_rc in where.items():
                if w_rc:
                    hit_cells[(w_rc[0][0], w_rc[0][1])] = ref
            if not hit_cells:
                continue
            rows = [rc[0] for rc in hit_cells]
            cols = [rc[1] for rc in hit_cells]
            wanted = [(r, c) for r in range(min(rows), max(rows) + 1) for c in range(min(cols), max(cols) + 1)]
            here = []
            if content_only:
                # Blank cells are not kept, so they must neither count against max_bulk nor hide the
                # populated ones after them. Bounded by end and a few times max_bulk of candidates.
                wanted = wanted[: max_bulk * 4]
                step = max(1, min(100, max_bulk))
                for start in range(0, len(wanted), step):
                    if total + len(here) >= max_bulk or time.perf_counter() >= end:
                        break
                    chunk = wanted[start:start + step]
                    missing = [rc for rc in chunk if rc not in hit_cells]
                    if missing and time.perf_counter() < end:
                        got = self.many(
                            [(table, A + "Table", "GetAccessibleAt", GLib.Variant("(ii)", rc)) for rc in missing],
                            ms=_left_ms(end))
                        for g, rc in zip(got, missing):
                            if g and not g[0][1].endswith("/null"):
                                hit_cells[rc] = tuple(g[0])
                    cand = [(hit_cells[rc], rc) for rc in chunk if rc in hit_cells]
                    if cand:
                        known = {c for c, _ in here}
                        here += [item for item in self._populated_cells(cand, end) if item[0] not in known]
                here = here[: max(0, max_bulk - total)]
            else:
                wanted = wanted[: max(0, max_bulk - total)]
                missing = [rc for rc in wanted if rc not in hit_cells]
                if missing and time.perf_counter() < end:
                    got = self.many(
                        [(table, A + "Table", "GetAccessibleAt", GLib.Variant("(ii)", rc)) for rc in missing],
                        ms=_left_ms(end))
                    for g, rc in zip(got, missing):
                        if g and not g[0][1].endswith("/null"):
                            hit_cells[rc] = tuple(g[0])
                here = [(hit_cells[rc], rc) for rc in wanted if rc in hit_cells]
            if here:
                seen[table] = here
                self.cell_of.update({c: table for c, _ in here})
                total += len(here)
        return seen

    def _populated_cells(self, cells: list, end: float) -> list:
        """The cells among ``cells`` whose accessible name, text or value is not blank. LibreOffice Calc
        names every cell by its coordinate (``A1``, ``D1``) even when empty, so a bare coordinate is kept
        only if its Text or Value is non-empty, and formatted as ``A1: content``."""
        objs = list(dict.fromkeys(c for c, _ in cells))
        if not objs:
            return []
        keep: set = set()
        addr_of: dict = {}
        if time.perf_counter() < end:
            names = self._ask(objs, *self.prop("Name"), end=end)
            for o, r in names.items():
                name = str(r[0] or "").strip() if r else ""
                if not name:
                    continue
                if _CALC_ADDR.match(name):
                    addr_of[o] = name
                else:
                    keep.add(o)
        bare = [o for o in objs if o not in keep]
        if bare and time.perf_counter() < end:
            try:
                texts = self._texts(bare, end)
            except Exception:
                texts = [""] * len(bare)
            for o, text in zip(bare, texts):
                text = " ".join(str(text or "").split())
                if text:
                    keep.add(o)
                    self._cell_labels[o] = (f"{addr_of[o]}: {text}" if o in addr_of else text)[:120]
                    self._cell_text_named.add(o)
        bare = [o for o in objs if o not in keep]
        if bare and time.perf_counter() < end:
            try:
                vals = self._ask(bare, *self.prop("CurrentValue", A + "Value"), end=end)
            except Exception:
                vals = {}
            for o, v in vals.items():
                if not (v and v[0] is not None):
                    continue
                # LibreOffice Calc reports CurrentValue=0.0 for completely blank cells (a real "0" has Text="0").
                if o in addr_of and v[0] == 0:
                    continue
                val = str(v[0]).strip()
                if val:
                    keep.add(o)
                    self._cell_labels[o] = (f"{addr_of[o]}: {val}" if o in addr_of else val)[:120]
        return [(c, rc) for c, rc in cells if c in keep]

    def _sample_view(self, obj, view, max_bulk: int, end: float) -> list:
        """Items of a huge icon view or list box on screen, by hit testing inside its box. No child list is
        asked for: on GTK 3 that would build all 20 000 items."""
        boxes = self._ask([obj, view], A + "Component", "GetExtents", GLib.Variant("(u)", (1,)), end=end)
        win = boxes[obj][0] if boxes[obj] else None
        box = boxes[view][0] if boxes[view] else None
        if not box or len(box) != 4:
            return []
        if box[2] > 0 and box[3] > 0:
            self._boxes[view] = tuple(box)
        x, y, w, h = box
        if win:
            x1, y1 = min(x + w, win[0] + win[2]), min(y + h, win[1] + win[3])
            x, y = max(x, win[0]), max(y, win[1])
            w, h = x1 - x, y1 - y
        if w < 4 or h < 4 or max_bulk <= 0:
            return []

        def hit(points) -> list:
            got = self.many(
                [(view, A + "Component", "GetAccessibleAtPoint", GLib.Variant("(iiu)", (px, py, 1)))
                 for px, py in points], ms=_left_ms(end))
            out = []
            for reply in got:
                if not reply or reply[0][1].endswith("/null"):
                    continue
                ref = tuple(reply[0])
                if ref != view and ref not in out:
                    out.append(ref)
            return out

        first = hit([(x + 2, y + 2), (x + w // 2, y + h // 2), (x + w - 2, y + 2),
                     (x + 2, y + h - 2), (x + w - 2, y + h - 2)])
        if not first:
            return []
        if len(first) >= max_bulk:
            self.up.update({o: view for o in first[:max_bulk]})
            return first[:max_bulk]
        ext = self._ask([first[0]], A + "Component", "GetExtents", GLib.Variant("(u)", (1,)), end=end)
        item = ext.get(first[0])
        if item and item[0] and item[0][2] > 0 and item[0][3] > 0:
            sx = max(12, int(item[0][2] * 0.8))
            sy = max(12, int(item[0][3] * 0.8))
        else:
            sx = sy = 32
        xs = [*range(x + 2, max(x + 3, x + w - 2), sx), x + w - 2]
        ys = [*range(y + 2, max(y + 3, y + h - 2), sy), y + h - 2]
        points = [(px, py) for py in ys for px in xs]
        if len(points) > SAMPLE_POINTS:  # an unknown tiny item: keep the budget bounded by widening the grid
            factor = (len(points) / SAMPLE_POINTS) ** 0.5
            xs = xs[:: max(1, round(factor))]
            ys = ys[:: max(1, round(factor))]
            points = [(px, py) for py in ys for px in xs]
        items = list(first)
        for ref in hit(points):
            if ref not in items:
                items.append(ref)
            if len(items) >= max_bulk:
                break
        self.up.update({o: view for o in items})
        return items[:max_bulk]

    def _calc_cells(self, obj, closed: list, max_bulk: int, end: float) -> list:
        """Visible populated cells of LibreOffice Calc sheets, by viewport hit testing only. Never asks a
        sheet for its children or its matches, and leaves tables inside a Writer document alone."""

        def in_sheets(o) -> bool:
            seen = set()
            while o not in seen:
                seen.add(o)
                up = self.up.get(o)
                if up is None:
                    return False
                if up in self.doc_text:
                    return False
                if self._known_roles.get(up) == ROLE_SHEETS:
                    return True
                o = up
            return False

        tables = [o for o in dict.fromkeys(closed)
                  if self._known_roles.get(o) == ROLE_TABLE and o not in self.doc_text and in_sheets(o)]
        if not tables or time.perf_counter() >= end:
            return []
        seen = self._cells_in_view(obj, tables, max_bulk, end, content_only=True)
        if not seen:
            return []
        if time.perf_counter() < end:
            try:
                sizes = self.many(
                    [(t, *self.prop(n, A + "Table")) for t in seen for n in ("NRows", "NColumns")],
                    ms=_left_ms(end),
                )
            except Exception:
                sizes = []
            for t, rows, cols in zip(seen, sizes[::2], sizes[1::2]):
                if rows and cols and rows[0] * cols[0] > len(seen.get(t, ())):
                    self.bulk_cut = True  # there is more than the cells on screen
        else:
            self.bulk_cut = True
        return [c for here in seen.values() for c, _ in here]

    def _closed_tables(self, obj, closed: list, max_bulk: int, end: float) -> list:
        """What the careful walk did not open, where it is a table: its column headers and the cells on
        screen, both asked for one by one. Huge icon views and list boxes are sampled the same way."""
        if not closed:
            return []
        kinds = self._ask(closed, A + "Accessible", "GetInterfaces", end=end)
        tables = [o for o, k in kinds.items() if k and A + "Table" in k[0]]
        views = [o for o in dict.fromkeys(closed)
                 if o not in tables and self._known_roles.get(o) in SAMPLE_VIEW_ROLES]
        seen = self._cells_in_view(obj, tables, max_bulk, end) if tables else {}
        total = sum(len(here) for here in seen.values())
        if tables:
            sizes = self.many(
                [(t, *self.prop(n, A + "Table")) for t in tables for n in ("NRows", "NColumns")], ms=_left_ms(end)
            )
            for t, rows, cols in zip(tables, sizes[::2], sizes[1::2]):
                if rows and cols and rows[0] * cols[0] > len(seen.get(t, ())):
                    self.bulk_cut = True  # there is more than what was read
        heads = self.many(
            [(t, A + "Table", "GetColumnHeader", GLib.Variant("(i)", (c,)))
             for t, here in seen.items() for c in sorted({rc[1] for _, rc in here})],
            ms=_left_ms(end),
        ) if seen else []
        head_objs = [tuple(h[0]) for h in heads if h and not h[0][1].endswith("/null")]
        # Map each requested column header back to its table (in the same order as ``heads``).
        columns = [(t, c) for t, here in seen.items() for c in sorted({rc[1] for _, rc in here})]
        head_parent = {tuple(h[0]): t for h, (t, _) in zip(heads, columns) if h and not h[0][1].endswith("/null")}
        states = self._ask(head_objs, A + "Accessible", "GetState", end=end) if head_objs else {}
        self._known_states.update({h: st[0] for h, st in states.items() if st})
        found = [h for h in head_objs if states[h] and states[h][0][0] & STATE_SHOWING]
        self.up.update({h: head_parent[h] for h in found if h in head_parent})
        sampled = []
        for view in views:
            items = self._sample_view(obj, view, max(0, max_bulk - total), end)
            if items:
                sampled += items
                total += len(items)
            if view in self._wide_views:
                self.bulk_cut = True
        return found + self._with_renderers([c for here in seen.values() for c, _ in here], end) + sampled

    def _careful(
        self, obj, app: str, end: float, max_bulk: int, max_nodes: int = 700
    ) -> list[tuple[str, str]]:
        """Check child count, role and SHOWING before descending; never lists the children of tables, wide
        or hidden nodes. A table is read by hit testing instead, except in CAREFUL_APPS outside their file
        dialogs (GTK's own): there only Calc sheets outside a Writer document are hit-tested, for populated
        cells only. Those apps publish some 700 items of closed menus, which are not opened either."""
        frontier, visited, found, hidden, closed = [obj], {obj}, [], set(), []
        office = app.casefold().startswith(CAREFUL_APPS)
        parent, bars, file_dialog = {}, [], False
        while frontier and len(visited) < max_nodes and time.perf_counter() < end:
            got = self.many(
                [
                    c
                    for o in frontier
                    for c in (
                        (o, *self.prop("ChildCount")),
                        (o, A + "Accessible", "GetRole", None),
                        (o, A + "Accessible", "GetState", None),
                    )
                ],
                ms=_left_ms(end),
            )
            if self.timed_out:
                return self._give_up(app)
            open_ = []
            for i, o in enumerate(frontier):
                n, role, state = got[3 * i: 3 * i + 3]
                if not (n and role and state):
                    continue
                self._known_roles[o] = role[0]
                self._known_states[o] = state[0]
                if o == obj:
                    file_dialog = role[0] == ROLE_FILE_CHOOSER
                if role[0] == ROLE_MENU_BAR:
                    bars.append(o)
                in_doc = role[0] == ROLE_DOCUMENT_TEXT or o in self.doc_text
                if o != obj and not state[0][0] & STATE_SHOWING:
                    hidden.add(o)
                elif office and role[0] == ROLE_MENU and not state[0][0] & STATE_SELECTED:
                    continue  # a closed menu
                elif 0 < n[0] <= WIDE_NODE and (role[0] != ROLE_TABLE or in_doc):
                    open_.append(o)
                    if in_doc:
                        self.doc_text.add(o)
                elif n[0] > 0:
                    closed.append(o)
                    if n[0] > WIDE_NODE:
                        self._wide_views.add(o)
            kids_list = self.many(
                [(o, A + "Accessible", "GetChildren", None) for o in open_], ms=_left_ms(end)
            )
            if self.timed_out:
                return self._give_up(app)
            frontier = []
            for o, kids in zip(open_, kids_list):
                for child in kids[0] if kids else []:
                    c = tuple(child)
                    if c not in visited and len(visited) < max_nodes:
                        visited.add(c)
                        frontier.append(c)
                        found.append(c)
                        parent[c] = o
                        if o in self.doc_text:
                            self.doc_text.add(c)
        if frontier:
            self.cut = True  # out of time or nodes with a level left unread
        hidden.update(frontier)  # out of time or of nodes: the last level never had its state checked
        self.up.update(parent)
        if office and len(bars) > 1:
            hidden |= self._ghost_bar(bars, parent, end)
        found = [o for o in found if o not in hidden]
        if office and not file_dialog:  # a sheet is only hit-tested for populated cells, never walked
            return found + self._calc_cells(obj, closed, max_bulk, end)
        return found + self._closed_tables(obj, closed, max_bulk, end)

    def _ghost_bar(self, bars: list, parent: dict, end: float) -> set:
        """What hangs from a menu bar without a height, where another bar has one: LibreOffice publishes its own
        beside the GTK one on screen, with the same menus a few pixels off."""
        boxes = self._ask(bars, A + "Component", "GetExtents", GLib.Variant("(u)", (1,)), end=end)
        flat = {o for o, b in boxes.items() if b and b[0][3] <= 0}
        if not flat or not any(b and b[0][3] > 0 for b in boxes.values()):
            return set()
        for o, up in parent.items():  # parents come before their children
            if up in flat:
                flat.add(o)
        return flat

    def _popups(self, obj, window: Window) -> list[tuple[str, str]]:
        """Open menus of the window's application that hang beside the window, not inside it."""
        end = time.perf_counter() + BUDGET
        root = (obj[0], ROOT[1])
        got = self.many([(root, A + "Accessible", "GetChildren", None)], ms=_left_ms(end))
        if self.timed_out:  # not even its windows: the read after this would only wait as long again
            return self._give_up(self.app_name(obj))
        others = [tuple(o) for o in got[0][0] if tuple(o) != obj] if got[0] else []
        if not others:
            return []
        tops = [obj, *others]
        ext_arg = GLib.Variant("(u)", (0,))
        got = self.many(
            [c for o in tops for c in (
                (o, A + "Accessible", "GetRole", None),
                (o, A + "Accessible", "GetState", None),
                (o, A + "Component", "GetExtents", ext_arg),
                (o, A + "Accessible", "GetChildren", None),
            )],
            ms=_left_ms(end),
        )
        box = got[2][0] if got[2] else None
        popups, other_window = [], False
        for i, o in enumerate(others, 1):
            role, state, ext, kids = got[4 * i: 4 * i + 4]
            if not (role and state and state[0][0] & STATE_SHOWING):
                continue
            is_menu = role[0] == ROLE_POPUP_MENU
            if role[0] == ROLE_WINDOW and kids:
                inner = self.many([(tuple(k), A + "Accessible", "GetRole", None) for k in kids[0]], ms=_left_ms(end))
                is_menu = any(r and r[0] in (33, ROLE_POPUP_MENU) for r in inner)
            if not is_menu:
                other_window = other_window or role[0] in WINDOW_ROLES
                continue
            if self.screen_coords and box and ext:  # a context menu opens at the pointer, over its window
                (x, y, w, h), (bx, by, bw, bh) = ext[0], box
                if not (x < bx + bw and bx < x + w and y < by + bh and by < y + h):
                    continue
            popups.append(o)
        # Nothing says whose menu it is: with several windows only the focused one may claim it.
        return popups if not other_window or window.focused else []

    def _on_window(self, raw: list, obj, win_ext, popup: set, end: float) -> None:
        """Re-express menu controls in the window's coordinates, from where they are on screen.
        Without real screen coordinates, a control in a popup of its own gets no rect at all."""
        check = [r for r in raw if r[1] in MENU_ROLES or r[4] in popup]
        if not check:
            return
        if not (self.screen_coords and win_ext):
            for r in check:
                if r[4] in popup:
                    r[2] = None
            return
        ext_arg = GLib.Variant("(u)", (0,))
        got = self.many([(o, A + "Component", "GetExtents", ext_arg) for o in [obj, *(r[4] for r in check)]],
                        ms=_left_ms(end))
        for r, scr in zip(check, got[1:]):
            if got[0] and scr and scr[0][0] != NOWHERE:
                x, y, w, h = scr[0]
                r[2] = (x - got[0][0][0] + win_ext[0], y - got[0][0][1] + win_ext[1], w, h)
            elif r[4] in popup:
                r[2] = None

    # -- inspect -----------------------------------------------------------
    def inspect_window_mapped(
        self,
        window: Window,
        *,
        map_rect: MapRect | None = None,
        seen_only: bool = True,
        max_elements: int = 200,
        csd: tuple[int, ...] | None = None,
        popups: Callable[[], list] | None = None,
    ) -> Snapshot:
        """Read a window's controls; ``map_rect(ctrl_ext, win_ext)`` converts extents to a :class:`Rect`.
        ``csd``: the window's ``_GTK_FRAME_EXTENTS``; ``popups``: the X rects of its application's popup windows,
        asked for only by GTK 4."""
        if map_rect is None:
            def map_rect(ctrl_ext, win_ext):
                return default_map_atspi_rect(ctrl_ext, win_ext, window)

        snap = Snapshot(snapshot_id=uuid.uuid4().hex[:12], window=window, mode="ax")
        try:
            self._connect()
            self.gave_up.clear()
            self.doc_text, self.cell_of, self.up, self.origin = set(), {}, {}, None
            self._cell_labels, self._cell_text_named = {}, set()
            self._known_roles, self._known_states = {}, {}
            self._boxes, self._wide_views, self._window = {}, set(), None
            self.csd = csd
            obj = self.find_window(window)
            self._window = obj
        except Exception as e:  # GLib.Error (e.g. NameHasNoOwner on Registry), RuntimeError
            snap.note = f"AT-SPI bus unreachable: {e}"
            return snap
        if obj is None:
            snap.note = "window not found in the AT-SPI tree"
            return snap
        app = self.app_name(obj)
        inside, walked, bulk_cut, tree, cut = [], False, False, {}, False
        for menu in self._popups(obj, window):  # listed first: an open menu is what can be acted on
            inside += self._collect(menu, app, seen_only, max_bulk=max_elements)
            walked, bulk_cut = walked or self.walked, bulk_cut or self.bulk_cut
            tree, cut = {**tree, **self.tree}, cut or self.cut
        sampled = (
            seen_only and not should_walk_carefully(app, self.heavy)
            and self._wide_gtk3_view(obj, time.perf_counter() + PROBE_S)
        )
        if sampled:
            # Huge GTK 3 folder views: walking the window's handful of containers and hit-testing the view
            # is far cheaper than Collection.GetMatches, which traverses all 20 000 rows in the application.
            self.walked, self.bulk_cut, self.cut, self.tree = False, False, False, {}
            found = self._careful(obj, app, time.perf_counter() + BUDGET, max_elements)
        else:
            found = self._collect(obj, app, seen_only, max_bulk=max_elements)
        self.walked, self.bulk_cut = walked or self.walked, bulk_cut or self.bulk_cut
        self.tree, self.cut = {**tree, **self.tree}, cut or self.cut
        popup, found = set(inside), inside + found
        if app in self.gave_up:
            snap.note = f"{app} did not answer within {BUDGET}s; skipped"
            return snap
        snap.truncated = self.bulk_cut or self.cut
        if not found:
            # A cut walk read nothing because it ran out of time or nodes, not because the app exposed nothing.
            snap.note = PARTIAL_NOTE if self.cut else "no controls exposed by AT-SPI"
            return snap

        end = time.perf_counter() + BUDGET
        if self.cut:
            snap.note = PARTIAL_NOTE
        if self.tree:
            from . import atspi_gtk4
            found = atspi_gtk4.wanted(self.tree, found)
        # Qt counts window coordinates from the dock a control is in: go by the screen, where that is real
        qt = self._toolkits.get(obj[0], ("",))[0] == "qt"  # asked while collecting
        by_screen = qt and self.screen_coords
        ext_arg = GLib.Variant("(u)", (0 if by_screen else 1,))
        known_roles = {**self._known_roles, **{o: v[0] for o, v in self.tree.items()}}
        calls = []
        for o in found:
            role = known_roles.get(o)
            if role is None or role in ROLE_NAMES or role in DOCUMENT_ROLES or role in STATIC_ROLES:
                calls.append((o, *self.prop("Name")))
            if role is None:
                calls.append((o, A + "Accessible", "GetRole", None))
            calls.append((o, A + "Component", "GetExtents", ext_arg))
        calls.append((obj, A + "Component", "GetExtents", ext_arg))
        rest = iter(self.many(calls, ms=_left_ms(end)))
        got = []
        for o in found:
            role = known_roles.get(o)
            if role is None or role in ROLE_NAMES or role in DOCUMENT_ROLES or role in STATIC_ROLES:
                name_r = next(rest)
            else:
                name_r = ("",)
            role_r = (role,) if role is not None else next(rest)
            got += [name_r, role_r, next(rest)]
        got.append(next(rest))
        if self.timed_out:
            self._give_up(app)
        win_ext = got[-1][0] if got[-1] else None
        placed = True
        if by_screen:
            placed = win_ext is not None  # without it these are not window coordinates
            if win_ext:
                self.origin, win_ext = win_ext[:2], (0, 0, *win_ext[2:])

        boxes = {o: got[3 * i + 2][0] for i, o in enumerate(found) if got[3 * i + 2]} if self.tree else {}
        raw, labels = [], []  # raw: [name, role_id, ext, value, object]
        for i, o in enumerate(found):
            name_r, role_r, ext_r = got[3 * i: 3 * i + 3]
            ext = self._placed(ext_r[0]) if ext_r and placed else None
            if ext and len(ext) == 4 and ext[2] > 0 and ext[3] > 0:
                self._boxes[o] = tuple(ext)
            if name_r and role_r and role_r[0] in STATIC_ROLES and ext:
                labels.append((str(name_r[0] or "").strip(), ext, o))
            in_doc = o in self.doc_text
            if not (name_r and role_r):
                continue
            rid = role_r[0]
            if rid in STATIC_ROLES:
                if not str(name_r[0] or "").strip():
                    continue
            elif rid not in ROLE_NAMES and not (in_doc and rid in DOCUMENT_ROLES):
                continue
            if in_doc and rid in BULK_ROLES:  # the cells of a text table: their paragraphs say it all
                continue
            label = self._cell_labels.get(o) or str(name_r[0] or "").strip()[:120]
            raw.append([label, rid, ext, "", o])

        if seen_only:
            raw = [r for r in raw if not self._nowhere(r)]
            if self.walked:
                raw = self._drop_hidden(raw, end)
        combo_items: dict = {}
        known: dict = {}  # states already read
        if qt:
            raw, combo_items, known = self._qt_items(raw, win_ext, popup, seen_only, end)
        if seen_only:
            raw = self._drop_scrolled_out(raw, win_ext, end)
        # only now: a table brings many cells that are dropped
        states = {**known, **self._states([r[4] for r in raw if r[4] not in known], end)}
        captioned = self._name_from_text(raw, end) | (self._cell_text_named & {r[4] for r in raw})
        whole = self.walked or should_walk_carefully(app, self.heavy) or bool(self._wide_views)  # labels already read
        named = self._name_unnamed(raw, states, obj, labels if (whole or labels) else None, end)
        extra: dict = {} if self.tree else self._name_rows(raw, states, end, obj)
        named.update(self._name_switches(raw, end, extra, obj))
        if self.tree:
            extra = atspi_gtk4.finish(self, raw, states, boxes, win_ext, popups, window, end)
        raw = [r for r in raw if r[0] or r[1] in EDITABLE_ROLES or r[1] in DOCUMENT_ROLES
               or extra.get(r[4], {}).get("unnamed") and r[2] and r[2][2] > 0 and r[2][3] > 0]
        raw = self._read_paragraphs(raw, snap, end)
        static_raw = [r for r in raw if r[1] in STATIC_ROLES and r[0]]
        raw = [r for r in raw if r[1] not in STATIC_ROLES]

        def is_bulk(r) -> bool:
            return r[1] in BULK_ROLES or not r[0] and extra.get(r[4], {}).get("unnamed", False)

        plain = sum(not is_bulk(r) for r in raw)
        room = {True: max(0, max_elements - plain), False: max_elements}  # keyed by "is bulk"
        kept = []
        for r in raw:  # tree order; bulk roles never crowd out buttons
            bulk = is_bulk(r)
            if room[bulk] > 0:
                room[bulk] -= 1
                kept.append(r)
        snap.truncated = snap.truncated or len(kept) < len(raw)
        self._read_values(kept, end)
        raw = kept + self._static_texts(static_raw, kept, extra, states, win_ext, popup, max_elements)
        if not self.tree and self.origin is None:  # GTK 4 has no screen coordinates to go by; Qt's are done
            self._on_window(raw, obj, win_ext, popup, end)

        for name, role_id, ext, value, o in raw:
            rect = None
            if ext and len(ext) == 4 and ext[2] > 0 and ext[3] > 0:
                rect = map_rect(ext, win_ext)
            # No rect is fine: DoAction(0) works without coordinates.
            snap.elements.append(
                Element(
                    index=len(snap.elements) + 1,
                    role=ROLE_NAMES.get(role_id) or STATIC_ROLE_NAMES.get(role_id) or DOCUMENT_ROLES[role_id],
                    label=name,
                    value=value,
                    rect=rect,
                    native_ref=tuple(o),
                    attributes={"atspi_role_id": role_id, "editable": role_id in EDITABLE_ROLES},
                )
            )
            if o in captioned:
                snap.elements[-1].attributes["label_from_text"] = True
            if o in named:
                snap.elements[-1].attributes["label_from"] = named[o]
            if o in popup:
                snap.elements[-1].attributes["popup"] = True
            if words := state_words(role_id, states.get(o)):
                snap.elements[-1].attributes["states"] = words
            snap.elements[-1].attributes.update(extra.get(o, {}))
            snap.elements[-1].attributes.update(combo_items.get(o, {}))
        if win_ext and len(win_ext) == 4:
            snap.width, snap.height = int(win_ext[2]), int(win_ext[3])
        if app in self.gave_up:
            snap.note = f"{app} answered slowly; result may be partial"
        return snap

    @staticmethod
    def _nowhere(r: list) -> bool:
        """Extents that say it is not on screen: a closed menu, a cell of a column that is not drawn. Any other
        control without a size may still be pressed by its action."""
        ext = r[2]
        return bool(ext) and (NOWHERE in ext[:2] or (r[1] in BULK_ROLES and (ext[2] <= 0 or ext[3] <= 0)))

    def _static_texts(self, static: list, kept: list, extra: dict, states: dict, win_ext,
                      popup: set, max_elements: int) -> list:
        """Visible read-only labels/text that add information: after the controls, capped and deduplicated.
        Labels already used to name a control, duplicates of a control's label/value and repeated texts are
        skipped, so a page of prose or a form's field labels never drowns the actionable controls or the
        token budget."""
        if not static:
            return []
        room = max(0, max_elements - len(kept))
        if not room:
            return []
        used = {o for attrs in extra.values() for o in (attrs.get("label_refs") or ())}
        seen = set()
        for r in kept:
            for text in (r[0], r[3]):
                if text:
                    seen.add(normalize_text(text))
        cap = min(MAX_STATIC_TEXTS, max(STATIC_MIN_ROOM, len(kept) // 2), room)
        out = []
        for r in static:
            if len(out) >= cap:
                break
            o, ext = r[4], r[2]
            if o in used:
                continue
            text = " ".join(str(r[0] or "").split())[:STATIC_CHARS].strip()
            if not text:
                continue
            if o in states and states[o] and not states[o][0] & STATE_SHOWING:
                continue
            if not ext or len(ext) != 4:
                continue
            x, y, w, h = ext
            if w <= 0 or h <= 0 or NOWHERE in ext[:2]:
                continue
            if win_ext and len(win_ext) == 4 and o not in popup:
                if not (0 <= x + w / 2 < win_ext[2] and 0 <= y + h / 2 < win_ext[3]):
                    continue
            norm = normalize_text(text)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            r[0] = text
            out.append(r)
        return out

    def _states(self, objs: list, end: float) -> dict:
        objs = list(dict.fromkeys(objs))
        known = {o: self._known_states[o] for o in objs if o in self._known_states}
        missing = [o for o in objs if o not in self._known_states]
        if missing:
            read = {o: st[0] for o, st in
                    self._ask(missing, A + "Accessible", "GetState", end=end).items() if st}
            self._known_states.update(read)
            known.update(read)
        return known

    def _drop_hidden(self, raw: list, end: float) -> list:
        states = self._states([r[4] for r in raw if r[1] in SHOWN_ONLY_ROLES], end)
        return [r for r in raw if r[4] not in states or states[r[4]][0] & STATE_SHOWING]

    def _placed(self, ext):
        """``ext`` as read, or in the window's coordinates where it was read from the screen (see ``origin``)."""
        if self.origin is None or NOWHERE in ext[:2]:
            return ext
        return ext[0] - self.origin[0], ext[1] - self.origin[1], ext[2], ext[3]

    def _qt_items(self, raw: list, win_ext, popup: set, seen: bool, end: float) -> tuple[list, dict, dict]:
        """Qt says SHOWING of what is not on screen: the items of a view that is not (the list of a closed combo
        box) and the controls of a dock behind another tab, which it parks outside the window. Both are dropped
        where ``seen``. Returns the controls kept, ``{object: attributes}`` of the items of combo box lists and
        the states read."""
        def parents(objs) -> dict:
            self.up.update({o: self.cell_of[o] for o in objs if o in self.cell_of})
            new = [o for o in objs if o not in self.up]  # a walked tree or the hit test has them
            got = self._ask(new, *self.prop("Parent"), end=end)
            self.up.update({o: tuple(p[0]) for o, p in got.items() if p and p[0]})
            return {o: self.up[o] for o in objs if o in self.up}

        view_of = parents([r[4] for r in raw if r[1] in VIEW_ITEM_ROLES])
        views = list(dict.fromkeys(view_of.values()))
        lists = list(dict.fromkeys(view_of[r[4]] for r in raw if r[1] == ROLE_LIST_ITEM and r[4] in view_of))
        combos = [r[4] for r in raw if r[1] == ROLE_COMBO_BOX]
        screen = GLib.Variant("(u)", (0,))
        # one round trip, with the controls' own states in it: they are needed later anyway. Not those of list
        # items beside a combo box: most of them are dropped here
        objs = list(dict.fromkeys([*views, *(r[4] for r in raw if not (combos and r[1] == ROLE_LIST_ITEM))]))
        got = self.many([(o, A + "Accessible", "GetState", None) for o in objs]
                        + [(c, A + "Accessible", "GetChildren", None) for c in combos]
                        + [(v, A + "Component", "GetExtents", screen) for v in lists], ms=_left_ms(end))
        states = {o: st[0] for o, st in zip(objs, got) if st}
        kids, boxes = got[len(objs):len(objs) + len(combos)], dict(zip(lists, got[len(objs) + len(combos):]))
        of_combos = {tuple(k) for g in kids if g for k in g[0]}  # the list each combo box opens
        kept, items = [], {}
        for r in raw:
            view = view_of.get(r[4])
            state, box = states.get(view), boxes.get(view)
            shown = not state or bool(state[0] & STATE_SHOWING)
            in_combo = view in of_combos
            if in_combo:
                items[r[4]] = {"view": view}
            if in_combo and shown and self.origin is not None and box and r[2] and r[2][2] > 0:
                # an open list is a window of its own, over the edge of this one; the action of an item only
                # highlights it, so the pointer picks it
                part = clip(r[2], self._placed(box[0]))
                if part:
                    x, y, w, h = r[2]
                    items[r[4]].update(popup=True, pointer_only=True, click_at=(0.5, 0.5), extents_type=0,
                                       extents=(x + self.origin[0], y + self.origin[1], w, h))
                    r[2] = part
                shown = bool(part)
            elif shown and self.origin is not None and win_ext and r[1] not in MENU_ROLES and r[4] not in popup \
                    and r[2] and r[2][2] > 0 and r[2][3] > 0:
                x, y, w, h = r[2]
                shown = x < win_ext[2] and y < win_ext[3] and x + w > 0 and y + h > 0
            if shown or not seen:
                kept.append(r)
        return kept, items, states

    def _drop_scrolled_out(self, raw: list, win_ext, end: float) -> list:
        """Cells and icons whose centre is outside their table / icon view (or the window) are scrolled away,
        whatever their state says: a click there would hit something else. Column headers cover rows too."""
        heads = [r for r in raw if r[1] in (10, 57)]
        cells = [r for r in raw if r[1] in BULK_ROLES]
        if not cells:
            return raw
        known = self.cell_of
        asked = self._ask([r[4] for r in cells + heads if r[4] not in known and r[4] not in self.up],
                          *self.prop("Parent"), end=end)
        parent = {**self.up, **known, **{o: tuple(p[0]) for o, p in asked.items() if p and p[0]}}
        holders = list(dict.fromkeys(parent[r[4]] for r in cells + heads if r[4] in parent))
        new = [o for o in holders if o not in known]
        unplaced = [o for o in new if o not in self.up]
        ext_arg = GLib.Variant("(u)", (1 if self.origin is None else 0,))
        missing_boxes = [o for o in holders if o not in self._boxes]
        missing_roles = [o for o in new if o not in self._known_roles]
        got = self.many([(o, A + "Component", "GetExtents", ext_arg) for o in missing_boxes]
                        + [(o, A + "Accessible", "GetRole", None) for o in missing_roles]
                        + [(o, *self.prop("Parent")) for o in unplaced], ms=_left_ms(end))
        ext_replies = got[:len(missing_boxes)]
        kind_replies = got[len(missing_boxes):len(missing_boxes) + len(missing_roles)]
        up_replies = got[len(missing_boxes) + len(missing_roles):]
        for o, g in zip(missing_boxes, ext_replies):
            if g and g[0] and len(g[0]) == 4 and g[0][2] > 0 and g[0][3] > 0:
                self._boxes[o] = tuple(self._placed(g[0]))
        boxes = {o: self._boxes[o] for o in holders if o in self._boxes}
        roles = {**dict.fromkeys(known, ROLE_TABLE_CELL),
                 **{o: self._known_roles[o] for o in new if o in self._known_roles},
                 **{o: g[0] for o, g in zip(missing_roles, kind_replies) if g}}
        above = {**known, **{o: self.up[o] for o in new if o in self.up},
                 **{o: tuple(g[0]) for o, g in zip(unplaced, up_replies) if g and g[0]}}
        # A column with an icon and a text: the cell read sits in a nameless cell, and that one in the table
        table_of = {o: above[o] for o in holders if roles.get(o) == ROLE_TABLE_CELL and o in above}
        more = [o for o in dict.fromkeys(table_of.values()) if o not in boxes]
        if more:
            asked = self._ask(more, A + "Component", "GetExtents", ext_arg, end=end)
            for o, g in asked.items():
                if g and g[0] and len(g[0]) == 4 and g[0][2] > 0 and g[0][3] > 0:
                    self._boxes[o] = tuple(self._placed(g[0]))
            boxes.update({o: self._boxes[o] for o in more if o in self._boxes})
        for view in (o for o in holders if roles.get(o) == ROLE_LAYERED_PANE and o in boxes and o in above):
            icons = [r for r in cells if parent.get(r[4]) == view and r[2] and r[2][0] != NOWHERE]
            self._unscroll_icons(icons, boxes[view], above[view], end)
        top = {}  # table -> bottom edge of its column headers
        for r in heads:
            if r[2] and r[4] in parent:
                top[parent[r[4]]] = max(top.get(parent[r[4]], r[2][1]), r[2][1] + r[2][3])

        def seen(r) -> bool:
            if r[1] not in BULK_ROLES or not r[2]:
                return True
            x, y = r[2][0] + r[2][2] / 2, r[2][1] + r[2][3] / 2
            holder = parent.get(r[4])
            table = table_of.get(holder)
            if y < max((top[o] for o in (holder, table) if o in top), default=y):
                return False
            return all(bx <= x < bx + bw and by <= y < by + bh for bx, by, bw, bh in (
                b for b in (boxes.get(holder), boxes.get(table), win_ext) if b and b[2] > 0))

        return [r for r in raw if seen(r)]

    def _unscroll_icons(self, icons: list, box, pane, end: float) -> None:
        """GtkIconView (GTK 3) leaves the scroll out of its items' extents, though it counts it for SHOWING.
        Take it from the scroll bars beside the view; no rect at all where it is not clear whether to."""
        kids = self.many([(pane, A + "Accessible", "GetChildren", None)], ms=_left_ms(end))[0]
        bars = [tuple(k) for k in kids[0]] if kids and len(kids[0]) <= 8 else []
        got = self.many([c for o in bars for c in ((o, A + "Accessible", "GetRole", None),
                                                   (o, A + "Accessible", "GetState", None),
                                                   (o, *self.prop("CurrentValue", A + "Value")))], ms=_left_ms(end))
        for role, state, value in zip(got[::3], got[1::3], got[2::3]):
            if not (icons and role and role[0] == ROLE_SCROLL_BAR and state):
                continue
            axis = 0 if state[0][0] & STATE_HORIZONTAL else 1
            shift = self._icon_shift(icons, box, axis, value[0] if value else None, end)
            for r in icons:
                if shift is None:
                    r[2] = None
                elif shift:
                    r[2] = tuple(v - shift if i == axis else v for i, v in enumerate(r[2]))
            if shift is None:
                return

    def _icon_shift(self, icons: list, box, axis: int, scroll, end: float) -> int | None:
        """What to take from these showing icons' extents for a view scrolled by ``scroll``: all of it, 0 if they
        already count it, None if neither fits."""
        if not scroll:
            return None if scroll is None else 0
        at = [(r[2][axis] - box[axis], r[2][axis + 2]) for r in icons]
        first, size = min(at)
        if first < 0:  # only a position that counts the scroll can be before the view's edge
            return 0
        as_is = all(pos < box[axis + 2] for pos, _ in at)
        moved = all(-length < pos - scroll < box[axis + 2] for pos, length in at)
        if as_is and moved:  # scrolled by little: the first icon keeps its place, or its row is already gone
            top = icons[at.index((first, size))][4]
            index = self.many([(top, A + "Accessible", "GetIndexInParent", None)], ms=_left_ms(end))[0]
            moved = first >= min(length for _, length in at) / 2 or bool(index and index[0] == 0)
        return round(scroll) if moved else 0 if as_is else None

    def _texts(self, objs: list, end: float, limit: int = 120) -> list[str]:
        """First ``limit`` characters of each object's Text interface ("" without one), in parallel."""
        out = [""] * len(objs)
        if not objs or time.perf_counter() >= end:
            return out
        lens = self.many([(o, *self.prop("CharacterCount", A + "Text")) for o in objs], ms=_left_ms(end))
        reads, idxs = [], []
        for i, ln in enumerate(lens):
            cnt = int(ln[0]) if ln and ln[0] else 0
            if cnt > 0:
                reads.append((objs[i], A + "Text", "GetText", GLib.Variant("(ii)", (0, min(cnt, limit)))))
                idxs.append(i)
        if reads and time.perf_counter() < end:
            for i, val in zip(idxs, self.many(reads, ms=_left_ms(end))):
                if val and val[0]:
                    out[i] = str(val[0])
        return out

    def _read_paragraphs(self, raw: list, snap: Snapshot, end: float) -> list:
        """The text of the document's paragraphs as their value: a label is what ``click_text`` presses. Empty
        ones and those past the cap are dropped."""
        paras = [r for r in raw if r[1] in DOCUMENT_ROLES]
        for r, text in zip(paras, self._texts([r[4] for r in paras], end, PARAGRAPH_CHARS + 1)):
            r[3] = " ".join(text[:PARAGRAPH_CHARS].split()) + ("…" if len(text) > PARAGRAPH_CHARS else "")
        full = [r[4] for r in paras if r[3]]
        snap.truncated = snap.truncated or len(full) > MAX_PARAGRAPHS
        kept = set(full[:MAX_PARAGRAPHS])
        return [r for r in raw if r[1] not in DOCUMENT_ROLES or r[4] in kept]

    def _name_from_text(self, raw: list, end: float) -> set:
        """Fill the empty name of icon-view items from their text; returns the objects named so."""
        bare = [r for r in raw if not r[0] and r[1] in TEXT_NAMED_ROLES]
        for r, text in zip(bare, self._texts([r[4] for r in bare], end)):
            r[0] = text.strip()
        return {r[4] for r in bare if r[0]}

    def _name_unnamed(self, raw: list, states: dict, obj, labels: list | None, end: float) -> dict:
        """Name the fields and buttons that have no name of their own; ``{object: where the label came from}``.
        A field: the label it points to (or its combo box does), its description, the label beside it. A button
        or menu item: its description. ``labels``: ``(text, extents, object)``, None to ask for them if needed."""
        bare = [r for r in raw if not r[0] and r[1] in EDITABLE_ROLES | DESCRIBED_ROLES]
        if not bare:
            return {}
        told = self._ask([r[4] for r in bare], *self.prop("Description"), end=end)
        fields = [r for r in bare if r[1] in EDITABLE_ROLES]
        source = {}

        def give(r, text, where: str) -> None:
            text = str(text or "").strip()[:120]
            if text and not r[0]:
                r[0], source[r[4]] = text, where

        if fields:
            got = self.many([c for r in fields for c in (
                (r[4], A + "Accessible", "GetRelationSet", None), (r[4], *self.prop("Parent")),
                (r[4], A + "Accessible", "GetAttributes", None))], ms=_left_ms(end))
            ups = {r[4]: tuple(p[0]) for r, p in zip(fields, got[1::3]) if p and p[0]}
            boxes = {r[4] for r in raw if r[1] == ROLE_COMBO_BOX}
            boxes |= {o for o, k in self._ask([o for o in dict.fromkeys(ups.values()) if o not in boxes],
                                              A + "Accessible", "GetRole", end=end).items()
                      if k and k[0] == ROLE_COMBO_BOX}
            rels = {r[4]: g for r, g in zip(fields, got[::3])}
            rels.update(self._ask([o for o in dict.fromkeys(ups.values()) if o in boxes],
                                  A + "Accessible", "GetRelationSet", end=end))
            by = {o: tuple(targets[0]) for o, g in rels.items() if g
                  for kind, targets in g[0] if kind == RELATION_LABELLED_BY and targets}
            names = self._ask(list(dict.fromkeys(by.values())), *self.prop("Name"), end=end)
            for r, attrs in zip(fields, got[2::3]):
                name = names.get(by.get(r[4]) or by.get(ups.get(r[4])))
                give(r, name[0] if name else "", "label")
                give(r, (attrs[0] if attrs else {}).get("placeholder-text"), "placeholder")
        for r in bare:
            give(r, told[r[4]][0] if told[r[4]] else "", "description")
        left = [r for r in fields if not r[0] and r[2] and r[2][2] > 0
                and not (r[4] in states and states[r[4]][0] & STATE_MULTI_LINE)]
        if not left:
            return source
        if labels is None:
            labels = self._labels(obj, end)
        else:  # a walked tree has the hidden ones too
            shown = self._states([o for _, _, o in labels], end)
            labels = [la for la in labels if la[2] in shown and shown[la[2]][0] & STATE_SHOWING]
        near = [(text, e) for text, e, _ in labels if text and e[2] > 0]
        for r in left:
            give(r, nearest_label(r[2], near, [o[2] for o in raw if o is not r and o[2] and o[2][2] > 0]), "beside")
        return source

    def _names_labelled_by(self, objs: list, end: float) -> dict:
        """``{object: label_object}`` of the first LABELLED_BY relation of each object that has one."""
        if not objs:
            return {}
        try:
            got = self._ask(objs, A + "Accessible", "GetRelationSet", end=end)
        except Exception:  # a control that cannot answer loses only its borrowed name
            return {}
        by = {}
        for o, reply in got.items():
            try:
                rels = reply[0]
            except (TypeError, IndexError, KeyError):
                continue
            for item in rels or ():
                try:
                    kind, targets = item
                except (TypeError, ValueError):
                    continue
                if kind == RELATION_LABELLED_BY and targets:
                    try:
                        by[o] = tuple(targets[0])
                    except (TypeError, ValueError):
                        pass
                    break
        return by

    def _object_texts(self, objs: list, end: float) -> dict:
        """Accessible name of each object, else its Text; ``{object: text}``."""
        objs = list(dict.fromkeys(objs))
        if not objs:
            return {}
        try:
            got = self._ask(objs, *self.prop("Name"), end=end)
        except Exception:
            got = {}
        out = {o: str(v[0] or "").strip() if v else "" for o, v in got.items()}
        bare = [o for o in objs if not out.get(o)]
        if bare:
            for o, text in zip(bare, self._texts(bare, end)):
                out[o] = str(text or "").strip()
        return out

    def _name_rows(self, raw: list, states: dict, end: float, obj=None) -> dict:
        """Name nameless rows and cells (GTK 3 list box rows, tree/table rows) from a label they point to,
        the labels inside and beside them, or their content, so the pointer can click rows with no action."""
        def inside(box, ext) -> bool:
            x, y = ext[0] + ext[2] / 2, ext[1] + ext[3] / 2
            return box[0] <= x < box[0] + box[2] and box[1] <= y < box[1] + box[3]

        def squeeze(texts) -> str:
            text = texts if isinstance(texts, str) else " ".join(str(t or "") for t in texts)
            return " ".join(text.split())[:120]

        named_children = {self.cell_of.get(r[4]) for r in raw if r[0] and r[4] in self.cell_of}
        rows = [r for r in raw if not r[0] and r[1] in ROLE_ROW_ROLES and r[2] and r[2][2] > 0
                and r[2][3] > 0 and r[4] in states and states[r[4]][0] & STATE_SHOWING
                and r[4] not in named_children][:MAX_NAMELESS_ROWS]
        if not rows:
            return {}
        known_up = {r[4]: self.up.get(r[4]) or self.cell_of.get(r[4]) for r in rows}
        missing = [r[4] for r in rows if not known_up.get(r[4])]
        if missing:
            asked = self._ask(missing, *self.prop("Parent"), end=end)
            for o, p in asked.items():
                if p and p[0]:
                    known_up[o] = tuple(p[0])
        ups = {o: p for o, p in known_up.items() if p}
        parents = list(dict.fromkeys(ups.values()))
        roles = {p: self._known_roles[p] for p in parents if p in self._known_roles}
        missing_roles = [p for p in parents if p not in roles]
        if missing_roles:
            roles.update(self._ask(missing_roles, A + "Accessible", "GetRole", end=end))
        holders = {o for o, role in roles.items() if role and role[0] in ROLE_ROW_HOLDERS}
        labels_by_holder: dict = {}
        for holder in holders:
            try:
                labels_by_holder[holder] = self._labels(holder, end)
            except Exception:
                labels_by_holder[holder] = []
        raw_labels = [(r[0], r[2], r[4]) for r in raw
                      if r[1] in STATIC_ROLES and r[0] and r[2] and r[2][2] > 0 and r[2][3] > 0]
        window_labels: list | None = None

        def from_window() -> list:
            nonlocal window_labels
            if window_labels is None:
                # GetMatches on a window that holds a huge view would walk every row again.
                if obj is None or self._wide_views:
                    window_labels = []
                else:
                    try:
                        window_labels = self._labels(obj, end)
                    except Exception:
                        window_labels = []
            return window_labels

        # what a control of its own says (a button in the row) is not the row's name; labels are text, not controls
        own = [r[2] for r in raw if r[0] and r[1] not in STATIC_ROLES
               and r[2] and r[2][2] > 0]
        out = {}

        def usable(text, ext) -> bool:
            return bool(text and ext and ext[2] > 0 and ext[3] > 0 and not any(inside(b, ext) for b in own))

        def label_row(r, text, refs, click_ext=None, where="content") -> bool:
            text = squeeze(text)
            if not text:
                return False
            r[0] = text
            attrs = {"label_from": where, "row_text": True}
            if refs:
                attrs["label_refs"] = list(dict.fromkeys(o for o in refs if o))
            if r[1] == ROLE_LIST_ITEM:  # a GTK list row has no action: click where its text is
                attrs.update(pointer_only=True, extents=r[2])
                (x, y, w, h), (lx, ly, lw, lh) = r[2], click_ext or r[2]
                attrs["click_at"] = ((lx + lw / 2 - x) / w, (ly + lh / 2 - y) / h)
            out[r[4]] = attrs
            return True

        remaining = []
        for r in rows:
            holder = ups.get(r[4])
            allowed = holder in holders if r[1] == ROLE_LIST_ITEM else True
            here = []
            if holder in holders:
                here = [la for la in labels_by_holder.get(holder, [])
                        if usable(la[0], la[1]) and inside(r[2], la[1])]
            if not here:
                here = [la for la in raw_labels if usable(la[0], la[1]) and inside(r[2], la[1])]
            if not here and allowed:
                others = [*own, *(o[2] for o in raw if o[4] != r[4] and o[1] in ROLE_ROW_ROLES
                                   and o[2] and o[2][2] > 0)]
                cand = [la for la in labels_by_holder.get(holder, []) if usable(la[0], la[1])]
                cand += [la for la in raw_labels if usable(la[0], la[1]) and la not in cand]
                if not cand:
                    cand = [la for la in from_window() if usable(la[0], la[1])]
                cand = [la for la in cand if not any(inside(b, la[1]) for b in others if b != r[2])]
                hit = nearby_label(r[2], [(t, e) for t, e, _ in cand],
                                   [b for b in others if b != r[2]])
                if hit:
                    text, ext = hit
                    o = next((o for t, e, o in cand if t == text and e == ext), None)
                    here = [(text, ext, o)]
            if here and label_row(r, " ".join(t for t, _, _ in here),
                                  [o for _, _, o in here], click_ext=here[0][1]):
                continue
            remaining.append(r)
        if not remaining:
            return out
        # Rows completely without content labels: an explicit LABELLED_BY relation (even outside a list box),
        # then a nearby label beside a row inside a list/table/tree.
        by = self._names_labelled_by([r[4] for r in remaining], end)
        targets = list(dict.fromkeys(by.values()))
        said = self._object_texts(targets, end) if targets else {}
        still = []
        for r in remaining:
            target = by.get(r[4])
            text = said.get(target, "") if target else ""
            if text and label_row(r, text, [target], where="label"):
                continue
            still.append(r)
        labels = [la for la in raw_labels if usable(la[0], la[1])]
        for r in still:
            if r[1] == ROLE_LIST_ITEM and ups.get(r[4]) not in holders:
                continue  # a GTK list item outside a list box is not guessed from nearby text
            here = labels or [la for la in from_window() if usable(la[0], la[1])]
            hit = nearby_label(r[2], [(t, e) for t, e, _ in here], [b for b in own if b != r[2]])
            if hit:
                text2, ext = hit
                o = next((o for t, e, o in here if t == text2 and e == ext), None)
                label_row(r, text2, [o] if o else [], click_ext=ext, where="beside")
        return out

    def _name_switches(self, raw: list, end: float, extra: dict | None = None, obj=None) -> dict:
        """Name check boxes and radio buttons, and web switches with no name of their own, from the label
        they point to, a label inside or beside them, or the text before them in the tree (the web input is
        often 1x1). ``{object: where the label came from}``; ``extra`` receives label refs and placement."""
        bare = [r for r in raw if not r[0] and r[1] in SWITCH_ROLES and r[2]]
        if not bare:
            return {}
        source = {}

        def give(r, text, where, refs=()) -> None:
            text = " ".join(str(text or "").split())[:120]
            if not text or r[0]:
                return
            r[0] = text
            source[r[4]] = where
            if extra is not None:
                attrs = extra.setdefault(r[4], {})
                attrs["label_from"] = where
                if refs:
                    attrs["label_refs"] = list(dict.fromkeys(o for o in refs if o))

        by = self._names_labelled_by([r[4] for r in bare], end)
        if by:
            targets = list(dict.fromkeys(by.values()))
            said = self._object_texts(targets, end)
            for r in bare:
                target = by.get(r[4])
                if target and said.get(target):
                    give(r, said[target], "label", [target])
        remaining = [r for r in bare if not r[0]]
        if not remaining:
            return source
        # Only a role that says it is a switch/checkbox (a toggle button may be any icon button) is taken
        # from its siblings in the tree; native check boxes and radio buttons are unambiguous roles.
        attr_objs = [r[4] for r in remaining if r[1] == 62]
        attrs = self._ask(attr_objs, A + "Accessible", "GetAttributes", end=end) if attr_objs else {}
        allowed: set = set()
        for r in remaining:
            if r[1] == 62:
                if attrs.get(r[4]) and attrs[r[4]][0].get("xml-roles") in SWITCH_KINDS:
                    allowed.add(r[4])
            else:
                allowed.add(r[4])
        ext_arg = GLib.Variant("(u)", (1,))
        for r in remaining:
            if r[4] not in allowed:
                continue
            node, box = r[4], r[2]
            for _ in range(SWITCH_LEVELS):
                try:
                    up = self.many([(node, *self.prop("Parent"))], ms=_left_ms(end))[0]
                    if not up or not up[0]:
                        break
                    parent = tuple(up[0])
                    kids, ext = self.many([(parent, A + "Accessible", "GetChildren", None),
                                           (parent, A + "Component", "GetExtents", ext_arg)], ms=_left_ms(end))
                except Exception:
                    break
                kids = [tuple(k) for k in kids[0]] if kids and kids[0] else []
                if node not in kids:
                    break
                if ext and ext[0] and min(box[2], box[3]) <= 2 < min(ext[0][2], ext[0][3]):
                    box = ext[0]
                at = kids.index(node)
                texts, stop = self._texts_before(kids[:at], end)
                name = adjacent_label(box, texts)
                if not name and texts:
                    hit = nearby_label(box, texts, [])
                    name = hit[0] if hit else ""
                if not name:
                    after = self._texts_after(kids[at + 1:], end)
                    hit = nearby_label(box, after, [])
                    name = hit[0] if hit else ""
                if name:
                    r[0], r[2], source[r[4]] = name[:120], box, "beside"
                    if extra is not None:
                        extra.setdefault(r[4], {})["label_from"] = "beside"
                if name or stop:
                    break
                node = parent
        # Child/sibling labels not found by the tree walk: use role LABEL objects in the parent, or in the read.
        still = [r for r in bare if not r[0] and r[4] in allowed]
        if not still:
            return source
        raw_labels = [(r[0], r[2], r[4]) for r in raw
                      if r[1] in STATIC_ROLES and r[0] and r[2] and r[2][2] > 0 and r[2][3] > 0]
        own = [r[2] for r in raw if r[0] and r[1] not in STATIC_ROLES
               and r[2] and r[2][2] > 0]
        try:
            ups = self._ask([r[4] for r in still], *self.prop("Parent"), end=end)
        except Exception:
            ups = {}
        ups = {o: tuple(p[0]) for o, p in ups.items() if p and p[0]}
        by_parent: dict = {}
        for parent in dict.fromkeys(ups.values()):
            try:
                by_parent[parent] = self._labels(parent, end)
            except Exception:
                by_parent[parent] = []
        window_labels: list | None = None
        for r in still:
            cand = [la for la in raw_labels if not any(
                inside_box(la[1], other) for other in own if other != r[2])]
            for la in by_parent.get(ups.get(r[4]), []):
                if la[0] and la[1] and not any(inside_box(la[1], other) for other in own if other != r[2]):
                    if not any(la[0] == c[0] and la[1] == c[1] for c in cand):
                        cand.append(la)
            if not cand and obj is not None:
                if window_labels is None:
                    try:
                        window_labels = self._labels(obj, end)
                    except Exception:
                        window_labels = []
                cand = [la for la in window_labels if la[0] and la[1] and not any(
                    inside_box(la[1], other) for other in own if other != r[2])]
            hit = nearby_label(r[2], [(t, e) for t, e, _ in cand],
                               [o for o in own if o != r[2]])
            if hit:
                text, ext = hit
                o = next((o for t, e, o in cand if t == text and e == ext), None)
                give(r, text, "beside", [o] if o else [])
        return source

    def _texts_before(self, siblings: list, end: float) -> tuple[list, bool]:
        """``(text, extents)`` of the showing text in ``siblings``, back to the nearest one holding a control;
        True if one does. Links are part of a text."""
        return self._texts_from(siblings, end, reverse=True)

    def _texts_after(self, siblings: list, end: float) -> list:
        """Like ``_texts_before``, for the siblings after a control (a check box's label to its right)."""
        return self._texts_from(siblings, end, reverse=False)[0]

    def _texts_from(self, siblings: list, end: float, *, reverse: bool) -> tuple[list, bool]:
        found: list = []
        seq = list(reversed(siblings[-SWITCH_SIBLINGS:])) if reverse else list(siblings[:SWITCH_SIBLINGS])
        for top in seq:
            frontier, texts, seen = [top], [], 0
            while frontier and seen < SWITCH_NODES:
                seen += len(frontier)
                got = self.many([c for o in frontier for c in (
                    (o, A + "Accessible", "GetRole", None), (o, A + "Accessible", "GetState", None),
                    (o, *self.prop("Name")), (o, A + "Component", "GetExtents", GLib.Variant("(u)", (1,))),
                    (o, A + "Accessible", "GetChildren", None))], ms=_left_ms(end))
                below = []
                for i in range(len(frontier)):
                    role, state, name, ext, kids = got[5 * i: 5 * i + 5]
                    if not (role and state and state[0][0] & STATE_SHOWING):
                        continue
                    if role[0] in ROLE_NAMES and role[0] != ROLE_LINK:
                        return found, True
                    if role[0] in (ROLE_STATIC, ROLE_LABEL):
                        if name and ext and str(name[0]).strip():
                            texts.append((str(name[0]).strip(), ext[0]))
                    elif kids:
                        below += [tuple(k) for k in kids[0]]
                frontier = below
            if reverse:
                found = texts + found
            else:
                found.extend(texts)
        return found, False

    def _page_matches(self, obj, roles, end: float) -> list:
        """Objects matching ``roles`` under ``obj`` (best effort: [] when the collection query fails)."""
        got = self.call(obj, A + "Collection", "GetMatches", self._rule(True, roles, MAX_PAGE_TEXTS),
                        ms=_left_ms(end))
        return [tuple(o) for o in got[0]] if got and got[0] else []

    def page_texts(self, window: Window) -> list[str]:
        """The visible runs of text of a web page in ``window``, which the control read leaves out; [] in other
        applications, which are asked only once.

        Chromium-family browsers expose the page as a DOCUMENT_WEB / DOCUMENT_FRAME subtree with paragraph,
        heading and static-text children. They are read without touching the page or enabling renderer
        accessibility; non-browser apps are rejected after the single cached toolkit probe.
        """
        ident = (window.id, window.pid)
        if ident in self._not_web:
            return []
        end = time.perf_counter() + PAGE_TEXT_S
        try:
            self._connect()
            obj = self.find_window(window)
            if obj is None:
                return []
            toolkit = self.call((obj[0], ROOT[1]), *self.prop("ToolkitName", A + "Application"), ms=_left_ms(end))
            tool = str(toolkit[0]).strip().casefold() if toolkit else ""
            if tool not in WEB_TOOLKITS:
                self._not_web.add(ident)
                return []
            # Prefer the web document subtree when the browser exposes it; fall back to the window itself.
            docs = self._page_matches(obj, WEB_DOCUMENT_ROLES, end)
            seen_objs: set = set()
            objs: list = []
            for container in docs:
                for o in self._page_matches(container, PAGE_TEXT_ROLES, end):
                    if o not in seen_objs:
                        seen_objs.add(o)
                        objs.append(o)
            if not objs:
                for o in self._page_matches(obj, PAGE_TEXT_ROLES, end):
                    if o not in seen_objs:
                        seen_objs.add(o)
                        objs.append(o)
            if not objs:
                return []
            ext_arg = GLib.Variant("(u)", (1,))
            got = self.many([*(c for o in objs for c in ((o, *self.prop("Name")),
                                                         (o, A + "Component", "GetExtents", ext_arg))),
                             (obj, A + "Component", "GetExtents", ext_arg)], ms=_left_ms(end))
        except (RuntimeError, *GLIB_ERRORS):
            return []
        if not got[-1]:
            return []
        wx, wy, ww, wh = got[-1][0]
        texts = []
        seen_texts: set = set()
        for name, ext in zip(got[:-1:2], got[1:-1:2]):
            if name and ext:
                x, y, w, h = ext[0]  # 1x1: text for screen readers only
                if w > 1 and h > 1 and x < wx + ww and wx < x + w and y < wy + wh and wy < y + h:
                    text = str(name[0]).strip()
                    key = (text, (x, y, w, h))
                    if text and key not in seen_texts:
                        seen_texts.add(key)
                        texts.append(text)
        return texts

    def _labels(self, obj, end: float) -> list:
        """``(text, extents, object)`` of the labels showing in a window that was not walked."""
        if obj in self._wide_views or (self._wide_views and obj == self._window):
            return []
        try:
            got = self.call(obj, A + "Collection", "GetMatches", self._rule(True, STATIC_ROLES, MAX_LABELS),
                            ms=_left_ms(end))
        except GLib.Error:
            return []
        objs = [tuple(o) for o in got[0]]
        ext_arg = GLib.Variant("(u)", (1,))
        got = self.many([c for o in objs for c in ((o, *self.prop("Name")),
                                                   (o, A + "Component", "GetExtents", ext_arg))], ms=_left_ms(end))
        return [(str(n[0] or "").strip(), e[0], o) for o, n, e in zip(objs, got[::2], got[1::2]) if n and e]

    def _read_values(self, raw: list, end: float) -> None:
        """Current text of editable controls (CharacterCount, then GetText), in parallel."""
        edit = [r for r in raw if r[1] in EDITABLE_ROLES]
        for r, text in zip(edit, self._texts([r[4] for r in edit], end)):
            r[3] = text

    # -- freshness ---------------------------------------------------------
    def verify_fresh(self, element: Element) -> tuple[bool, str]:
        """``(False, APP_UNRESPONSIVE)`` if any read got no reply: what is missing then says nothing about
        the element."""
        before = self.timeouts
        try:
            result = self._compare(element)
        except GLIB_ERRORS as e:
            if not _timed_out(e):
                raise
            return False, APP_UNRESPONSIVE
        return (False, APP_UNRESPONSIVE) if self.timeouts != before else result

    def _compare(self, element: Element) -> tuple[bool, str]:
        ref = element.native_ref
        if not ref or len(ref) != 2:
            return False, "element has no AT-SPI reference"
        try:
            self._connect()
            got = self.many(
                [(ref, *self.prop("Name")), (ref, A + "Accessible", "GetRole", None)], ms=1000
            )
        except (RuntimeError, *GLIB_ERRORS) as e:
            return False, f"AT-SPI unavailable: {e}"
        if not (got[0] and got[1]):
            return False, "object no longer exists"
        if element.attributes.get("popup"):  # the objects of a closed menu live on, and would still act
            state = self.many([(ref, A + "Accessible", "GetState", None)], ms=1000)[0]
            if not (state and state[0][0] & STATE_SHOWING):
                return False, "the menu was closed"
        if view := element.attributes.get("view"):  # Qt: the items of a closed combo box still say SHOWING
            state = self.many([(view, A + "Accessible", "GetState", None)], ms=1000)[0]
            if not (state and state[0][0] & STATE_SHOWING):
                return False, "its list is closed"
        name = str(got[0][0] or "").strip()[:120]
        if not name and element.attributes.get("label_from_text"):
            name = self._texts([ref], time.perf_counter() + 1)[0].strip()
        source = element.attributes.get("label_from")
        if not name and (refs := element.attributes.get("label_refs")):  # a list reuses its rows: read them again
            from .atspi_gtk4 import joined, texts_of
            name = joined(texts_of(self, list(refs), time.perf_counter() + 1))
        elif not name and source == "description":
            told = self.many([(ref, *self.prop("Description"))], ms=1000)[0]
            name = str(told[0] or "").strip()[:120] if told else ""
        elif not name and source:  # borrowed from another object: this one still has no name
            name = element.label
        role_id = got[1][0]
        want_role = element.attributes.get("atspi_role_id")
        if want_role is not None and role_id != want_role:
            return False, f"role changed ({want_role} -> {role_id})"
        if name != element.label:
            return False, f"name changed ({element.label!r} -> {name!r})"
        if element.attributes.get("pointer_only"):  # clicked by where it is: it must still be there
            ext_type = GLib.Variant("(u)", (element.attributes.get("extents_type", 1),))
            now = self.many([(ref, A + "Component", "GetExtents", ext_type)], ms=1000)[0]
            was = element.attributes.get("extents")
            if not (now and was and tuple(now[0]) == tuple(was)):
                return False, "it moved"
        return True, ""
