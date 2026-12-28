"""What a GTK 4 window needs around its walk: the application's cache of nodes to walk from, and afterwards names kept in other objects, one entry per menu button, controls only the
pointer can click, and popovers, which are windows of their own that AT-SPI places at their parent.

``client`` is an :class:`~.atspi.AtspiClient` whose last read filled ``tree``; ``raw`` holds its
``[name, role_id, ext, value, object]``, edited in place."""

from __future__ import annotations

import struct

from .atspi import (
    EDITABLE_ROLES, GLib, ROLE_LABEL, ROLE_NAMES, ROLE_PANEL, ROLE_SCROLL_PANE, STATE_SENSITIVE, A, _left_ms, client_area,
)

ROLE_MENU = 33
TOGGLE, BUTTON, COMBO_BOX = 62, 43, 11
BUTTONS = frozenset({43, 62, 129, 35, 8, 45, 11})
ROWS = frozenset({32, 37})                  # list rows and tabs
MARKS = frozenset({7, 44})                  # check boxes and radio buttons
CLICKS = ("click", "press", "activate", "toggle")
STATE_HAS_POPUP = 1 << (42 - 32)            # in the second word of the state
RELATION_LABELLED_BY = 2


CACHE_SIGNATURE = "a((so)(so)(so)iiassusau)"  # object, application, parent, index, children, ..., role, _, state


def cached(reply: tuple[str, bytes] | None) -> dict:
    """``{object: (role, state, children)}`` from a ``Cache.GetItems`` reply, read from its bytes. GTK 4 fills the
    cache as nodes are asked about, so it may lack some and keep others that are gone: ``children`` is None, ask,
    unless what it has of them sits at exactly the places the node counts. Empty if the reply is not understood."""
    if not reply or reply[0] != CACHE_SIGNATURE or reply[1][:1] != b"l":
        return {}
    data = reply[1]
    base = len(data) - struct.unpack_from("<I", data, 4)[0]  # where the body starts

    def number(at: int) -> tuple[int, int]:
        at = (at + 3) & ~3  # the body starts on a multiple of 8, so aligning in the message is aligning in it
        return struct.unpack_from("<I", data, at)[0], at + 4

    def text(at: int) -> tuple[str, int]:
        size, at = number(at)
        return data[at:at + size].decode("utf-8", "replace"), at + size + 1

    nodes, below = [], {}
    try:
        size, at = number(base)
        at = (at + 7) & ~7
        end = at + size
        while at < end:
            at = (at + 7) & ~7
            refs = []
            for _ in range(3):
                bus, at = text((at + 7) & ~7)
                path, at = text(at)
                refs.append((bus, path))
            index, at = number(at)
            count, at = number(at)
            size, at = number(at)
            at += size  # interfaces
            _, at = text(at)  # name
            role, at = number(at)
            _, at = text(at)  # description
            size, at = number(at)
            state = list(struct.unpack_from(f"<{size // 4}I", data, at))
            at += size
            nodes.append((refs[0], role, state, count))
            below.setdefault(refs[2], []).append((index, refs[0]))
    except struct.error:
        return {}
    out = {}
    for o, role, state, count in nodes:
        kids = sorted(below.get(o, ()))
        whole = [i for i, _ in kids] == list(range(count))
        out[o] = (role, state, [k for _, k in kids] if whole else None)
    return out


def wanted(tree: dict, found: list) -> list:
    """The nodes asked their name and place. GTK 4 is mostly containers and labels: only what may be listed, or a
    label that may name a field or be the spot of a row."""
    fields = any(role in EDITABLE_ROLES for role, _, _ in tree.values())
    rows: set = set()
    for o, (role, _, up) in tree.items():  # parents come before their children
        if role in ROWS or up in rows:
            rows.add(o)

    def asked(o) -> bool:
        if o not in tree:
            return True
        role, _, up = tree[o]
        return role in ROLE_NAMES or role == ROLE_SCROLL_PANE or (role == ROLE_LABEL and (fields or o in rows)) or (
            role == ROLE_PANEL and up in tree and bool(tree[up][1][1] & STATE_HAS_POPUP))

    return [o for o in found if asked(o)]


def finish(client, raw: list, states: dict, boxes: dict, win_ext, popups, window, end: float) -> dict:
    """``{object: element attributes}``; ``boxes``: window extents of every node asked about."""
    _drop_unusable(client, raw, states, win_ext)
    kids: dict = {}
    for o, (_, _, up) in client.tree.items():
        kids.setdefault(up, []).append(o)
    extra: dict = {r[4]: {} for r in raw}
    _name(client, raw, kids, extra, end)
    _merge_menu_buttons(client, raw, extra)
    # No point to click where the popups cannot be listed (Wayland): one could be open over it
    _pointer_only(client, raw, kids, boxes, win_ext, popups is not None, extra, end)
    _place_popovers(client, raw, kids, boxes, win_ext, popups, window, extra, end)
    return extra


def _popped(client) -> set:
    """The nodes inside a popover."""
    out: set = set()
    for o, (role, _, up) in client.tree.items():  # parents come before their children
        if up in out or role == ROLE_MENU or (
                role == ROLE_PANEL and up in client.tree and client.tree[up][1][1] & STATE_HAS_POPUP):
            out.add(o)
    return out


def _drop_unusable(client, raw: list, states: dict, win_ext) -> None:
    """A control with no name of its own that is disabled or out of the window is noise: a calendar keeps hundreds
    of them around the month on screen. Popover controls count from elsewhere, so they are not judged by place."""
    popped = _popped(client)

    def usable(r) -> bool:
        if r[0] or r[4] not in client.tree or r[1] not in BUTTONS | ROWS | MARKS:
            return True
        state = states.get(r[4])
        if state and not state[0] & STATE_SENSITIVE:
            return False
        ext = r[2]
        return r[4] in popped or not (ext and win_ext) or _covers(
            (0, 0, win_ext[2], win_ext[3]), ext[0] + ext[2] / 2, ext[1] + ext[3] / 2)

    raw[:] = [r for r in raw if usable(r)]


def _inside(client, kids: dict, top):
    """The nodes below ``top`` in reading order, not entering another control."""
    for o in kids.get(top, ()):
        yield o
        if client.tree[o][0] not in ROLE_NAMES:
            yield from _inside(client, kids, o)


def texts_of(client, objs: list, end: float) -> list[str]:
    """What each label says: its name, else its text."""
    names = client.many([(o, *client.prop("Name")) for o in objs], ms=_left_ms(end))
    out = [str(n[0] or "").strip() if n else "" for n in names]
    bare = [i for i, t in enumerate(out) if not t]
    for i, text in zip(bare, client._texts([objs[i] for i in bare], end)):
        out[i] = text.strip()
    return out


def joined(texts: list[str]) -> str:
    return " ".join(" ".join(texts).split())[:120]


def _name(client, raw: list, kids: dict, extra: dict, end: float) -> None:
    """A menu item points at its label; a list row only contains its labels. Without either it is listed unnamed."""
    bare = [r for r in raw if not r[0] and r[1] in BUTTONS | ROWS | MARKS and r[4] in client.tree]
    if not bare:
        return
    rels = client._ask([r[4] for r in bare], A + "Accessible", "GetRelationSet", end=end)
    refs = {}
    for r in bare:
        got = rels.get(r[4])
        refs[r[4]] = [tuple(t) for kind, ts in (got[0] if got else []) if kind == RELATION_LABELLED_BY for t in ts]
        if not refs[r[4]]:
            refs[r[4]] = [o for o in _inside(client, kids, r[4]) if client.tree[o][0] == ROLE_LABEL]
    asked = list(dict.fromkeys(o for here in refs.values() for o in here))
    said = dict(zip(asked, texts_of(client, asked, end)))
    for r in bare:
        r[0] = joined([said[o] for o in refs[r[4]]])
        if r[0]:
            extra[r[4]].update(label_from="content", label_refs=refs[r[4]])
        else:
            extra[r[4]]["unnamed"] = True


def _merge_menu_buttons(client, raw: list, extra: dict) -> None:
    """GtkMenuButton and GtkDropDown are a control without an action around a toggle that has it: keep the toggle,
    where the outer one is (GTK 4 adds the inner margin twice)."""
    by_obj = {r[4]: r for r in raw}
    gone = set()
    for r in raw:
        up = client.tree.get(r[4], (None, None, None))[2]
        outer = by_obj.get(up)
        if r[1] != TOGGLE or outer is None or outer[1] not in (BUTTON, COMBO_BOX):
            continue
        if not client.tree[up][1][1] & STATE_HAS_POPUP:
            continue
        r[2] = outer[2]
        if not r[0] and outer[0]:
            r[0] = outer[0]
            extra[r[4]] = {**extra[up], "label_from": extra[up].get("label_from", "content"),
                           "label_refs": extra[up].get("label_refs", [up])}
        extra[r[4]]["opens_menu"] = True
        gone.add(up)
    raw[:] = [r for r in raw if r[4] not in gone]


def _covers(box, x: float, y: float) -> bool:
    return bool(box) and box[0] <= x < box[0] + box[2] and box[1] <= y < box[1] + box[3]


def _pointer_only(client, raw: list, kids: dict, boxes: dict, win_ext, can_click: bool, extra: dict,
                  end: float) -> None:
    """Check boxes and list rows have no click action: mark them, with the point of them a click may go to."""
    asked = [r for r in raw if r[1] in ROWS | MARKS and r[4] in client.tree]
    counts = client._ask([r[4] for r in asked], *client.prop("NActions", A + "Action"), end=end)
    calls = [(r[4], A + "Action", "GetName", GLib.Variant("(i)", (i,)))
             for r in asked for i in range(min(int(counts[r[4]][0]) if counts.get(r[4]) else 0, 8))]
    clicks = {c[0] for c, got in zip(calls, client.many(calls, ms=_left_ms(end)))
              if got and str(got[0]).rsplit(".", 1)[-1] in CLICKS}
    popped = _popped(client)
    for r in asked:
        o, ext = r[4], r[2]
        if o in clicks:
            continue
        extra[o].update(pointer_only=True, extents=ext)
        if not can_click or not ext or ext[2] <= 0 or ext[3] <= 0:
            continue
        below = list(_inside(client, kids, o))
        covered = [boxes.get(c) for c in below if client.tree[c][0] in ROLE_NAMES]
        spots = [ext, *(boxes[c] for c in below if client.tree[c][0] == ROLE_LABEL and boxes.get(c))]
        views, up = [], client.tree[o][2]
        while up in client.tree:  # scrolled out of a view: the click would land on something else
            if client.tree[up][0] == ROLE_SCROLL_PANE and boxes.get(up):
                views.append(boxes[up])
            up = client.tree[up][2]
        if win_ext and o not in popped:
            views.append((0, 0, win_ext[2], win_ext[3]))
        for x, y in ((b[0] + b[2] / 2, b[1] + b[3] / 2) for b in spots):
            if not any(_covers(b, x, y) for b in covered) and all(_covers(v, x, y) for v in views):
                extra[o]["click_at"] = ((x - ext[0]) / ext[2], (y - ext[1]) / ext[3])
                break


def _popover_roots(client, boxes: dict) -> list:
    return [o for o, (role, _, up) in client.tree.items() if up is not None and boxes.get(o) and (
        role == ROLE_MENU
        or (role == ROLE_PANEL and up in client.tree and client.tree[up][1][1] & STATE_HAS_POPUP))]


def _place_popovers(client, raw: list, kids: dict, boxes: dict, win_ext, popups, window, extra: dict,
                    end: float) -> None:
    """A popover's controls count from the popover's parent widget, not from where it was drawn. With its X window
    (same size) they are put where it is; without one (Wayland) they get no rect, never a wrong one."""
    roots = _popover_roots(client, boxes)
    if not roots and popups is None:
        return
    wins = list(popups()) if popups is not None else []
    grect = window.rect.global_rect if window.rect else None
    base = None
    if wins and grect and win_ext:
        base = client_area(grect, client.csd, win_ext[2:])
        if base is None and abs(grect[2] - win_ext[2]) <= 2 and abs(grect[3] - win_ext[3]) <= 2:
            base = (*grect, 1)

    def fits(o, win) -> bool:
        return o in boxes and abs(win[2] - boxes[o][2] * base[4]) <= 2 and abs(win[3] - boxes[o][3] * base[4]) <= 2

    if base:  # a popover that hangs from a widget without a menu: same size, and it is a GtkPopover
        for win in (w for w in wins if not any(fits(o, w) for o in roots)):
            if missing := [o for o, (role, _, up) in client.tree.items()
                           if role == ROLE_PANEL and up is not None and o not in boxes]:
                got = client._ask(missing, A + "Component", "GetExtents", GLib.Variant("(u)", (1,)), end=end)
                boxes.update({o: g[0] for o, g in got.items() if g})
            like = [o for o, (role, _, up) in client.tree.items()
                    if role == ROLE_PANEL and up is not None and boxes.get(o) and fits(o, win)]
            names = client._ask(like, A + "Action", "GetName", GLib.Variant("(i)", (0,)), end=end)
            roots += [o for o in like if names.get(o) and names[o][0] == "default.activate"][:1]
    by_obj = {r[4]: r for r in raw}
    for root in roots:
        at = next((w for w in wins if base and fits(root, w)), None)
        rx, ry = boxes[root][:2]
        below, todo = [], [root]
        while todo:
            o = todo.pop()
            below.append(o)
            todo += kids.get(o, ())
        for r in (by_obj[o] for o in below if o in by_obj):
            extra[r[4]]["popup"] = True
            if at and r[2]:
                x, y, w, h = r[2]
                r[2] = ((at[0] - base[0]) / base[4] + x - rx, (at[1] - base[1]) / base[4] + y - ry, w, h)
            else:
                r[2] = None
