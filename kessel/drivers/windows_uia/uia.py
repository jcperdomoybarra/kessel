"""UI Automation: a lazy ``comtypes`` backend and the platform-neutral mapping to Kessel elements.

``UiaClient`` only talks to a backend object with the public methods of :class:`ComtypesUiaBackend`
(``read_tree``, ``refresh``, ``invoke``...), so tests replace the backend.
"""

from __future__ import annotations

import inspect
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ...core.types import Element, Rect
from .win32 import Monitor

# control type ids
BUTTON, CALENDAR, CHECK_BOX, COMBO_BOX, EDIT, HYPERLINK, IMAGE, LIST_ITEM, LIST, MENU = range(50000, 50010)
MENU_BAR, MENU_ITEM, PROGRESS_BAR, RADIO_BUTTON, SCROLL_BAR, SLIDER, SPINNER, STATUS_BAR = range(50010, 50018)
TAB, TAB_ITEM, TEXT, TOOL_BAR, TOOL_TIP, TREE, TREE_ITEM, CUSTOM, GROUP, THUMB = range(50018, 50028)
DATA_GRID, DATA_ITEM, DOCUMENT, SPLIT_BUTTON, WINDOW, PANE, HEADER, HEADER_ITEM = range(50028, 50036)
TABLE, TITLE_BAR, SEPARATOR = range(50036, 50039)

# control type -> role name (aligned with kessel.core.safety._ACTIONABLE_ROLES)
ROLE_NAMES: dict[int, str] = {
    BUTTON: "button", SPLIT_BUTTON: "button", CHECK_BOX: "check box", RADIO_BUTTON: "radio button",
    HYPERLINK: "link", MENU_ITEM: "menu item", MENU: "menu", TAB_ITEM: "tab", LIST_ITEM: "list item",
    COMBO_BOX: "combo box", TREE_ITEM: "tree item", DATA_ITEM: "table cell", HEADER_ITEM: "column header",
    EDIT: "entry", DOCUMENT: "document text", TEXT: "label", SLIDER: "slider", SPINNER: "spin button",
    IMAGE: "image", CALENDAR: "calendar", LIST: "list", MENU_BAR: "menu bar", PROGRESS_BAR: "progress bar",
    SCROLL_BAR: "scroll bar", STATUS_BAR: "status bar", TAB: "tab list", TOOL_BAR: "tool bar",
    TOOL_TIP: "tool tip", TREE: "tree", CUSTOM: "custom", GROUP: "group", THUMB: "thumb",
    DATA_GRID: "table", WINDOW: "window", PANE: "panel", HEADER: "header", TABLE: "table",
    TITLE_BAR: "title bar", SEPARATOR: "separator",
}
CLICKABLE_ROLES = frozenset({
    "button", "check box", "radio button", "link", "menu item", "menu", "tab", "list item", "combo box",
    "tree item", "table cell", "column header", "icon",
})
TEXT_FIELD_ROLES = frozenset({"entry", "password text", "document text", "combo box", "spin button"})
_LISTED_ROLES = CLICKABLE_ROLES | TEXT_FIELD_ROLES | {"slider"}
PRESS_PATTERNS = frozenset({"invoke", "toggle", "selection_item"})

LABEL_LIMIT, VALUE_LIMIT, NODE_LIMIT, WALK_DEADLINE = 120, 500, 4000, 5.0
MAX_STATIC_LABELS = 20        # read-only Text controls after the actionable controls, at most
STATIC_MIN_ROOM = 5           # still keep a few on a window with no controls (a status display)
MAX_PAGE_TEXTS = 1500         # runs of page text read from a browser document, at most
PAGE_TEXT_CHARS = 120_000     # total characters read from one document
PAGE_TEXT_TYPES = frozenset({TEXT, HYPERLINK})
_STATE_SYSTEM_DEFAULT = 0x100
_CONTAINER_TYPES = frozenset({LIST, TREE, DATA_GRID, TABLE})
_HEADER_PARENT_TYPES = _CONTAINER_TYPES
_TREE_SCOPE_CHILDREN = 2
_TREE_SCOPE_SUBTREE = 4      # UIA TreeScope_Children (also used by FindAll/FindFirstBuildCache)
_OFFSCREEN_RUN_LIMIT = 2      # consecutive offscreen siblings after the viewport -> stop walking

# property ids
_P_BOUNDS, _P_CONTROL_TYPE, _P_NAME, _P_HAS_FOCUS, _P_FOCUSABLE, _P_ENABLED = 30001, 30003, 30005, 30008, 30009, 30010
_P_AUTOMATION_ID, _P_CLASS_NAME, _P_HELP_TEXT, _P_PASSWORD, _P_OFFSCREEN = 30011, 30012, 30013, 30019, 30022
_P_TOGGLE_STATE, _P_VALUE, _P_READ_ONLY, _P_SELECTED, _P_LEGACY_STATE = 30086, 30045, 30046, 30079, 30096
_P_SCROLL_AVAILABLE = 30034
_P_HORIZONTAL_VIEW_SIZE, _P_VERTICAL_VIEW_SIZE = 30054, 30056
_P_HORIZONTALLY_SCROLLABLE, _P_VERTICALLY_SCROLLABLE = 30057, 30058
_P_ITEM_CONTAINER_AVAILABLE = 30108
# pattern name -> "is available" property id
_P_AVAILABLE = {
    "expand_collapse": 30028, "invoke": 30031, "scroll_item": 30035, "selection_item": 30036,
    "toggle": 30041, "value": 30043,
}
_PROPERTIES = (
    _P_BOUNDS, _P_CONTROL_TYPE, _P_NAME, _P_HAS_FOCUS, _P_FOCUSABLE, _P_ENABLED, _P_AUTOMATION_ID,
    _P_CLASS_NAME, _P_HELP_TEXT, _P_PASSWORD, _P_OFFSCREEN, _P_TOGGLE_STATE, _P_VALUE, _P_READ_ONLY,
    _P_SELECTED, _P_LEGACY_STATE, _P_SCROLL_AVAILABLE, _P_HORIZONTAL_VIEW_SIZE, _P_VERTICAL_VIEW_SIZE,
    _P_HORIZONTALLY_SCROLLABLE, _P_VERTICALLY_SCROLLABLE, _P_ITEM_CONTAINER_AVAILABLE, *_P_AVAILABLE.values(),
)
# pattern name -> (pattern id, interface)
_PATTERNS = {
    "invoke": (10000, "IUIAutomationInvokePattern"),
    "value": (10002, "IUIAutomationValuePattern"),
    "expand_collapse": (10005, "IUIAutomationExpandCollapsePattern"),
    "selection_item": (10010, "IUIAutomationSelectionItemPattern"),
    "text": (10014, "IUIAutomationTextPattern"),
    "toggle": (10015, "IUIAutomationTogglePattern"),
    "scroll_item": (10017, "IUIAutomationScrollItemPattern"),
}
_HRESULTS = {
    0x80131505: "timeout",  # UIA_E_TIMEOUT
    0x80040201: "gone",  # UIA_E_ELEMENTNOTAVAILABLE
    0x80040200: "disabled",  # UIA_E_ELEMENTNOTENABLED
    0x80040204: "not_supported",  # UIA_E_NOTSUPPORTED
}


class UiaError(Exception):
    """``kind``: ``timeout``, ``gone``, ``disabled``, ``not_supported``, ``unavailable`` or ``failed``."""

    def __init__(self, kind: str, message: str = "") -> None:
        super().__init__(message or kind)
        self.kind = kind


@dataclass
class UiaNode:
    ref: Any
    control_type: int
    name: str = ""
    automation_id: str = ""
    class_name: str = ""
    help_text: str = ""
    value: str = ""
    rect: tuple[float, float, float, float] | None = None  # x, y, w, h in screen pixels
    enabled: bool = True
    offscreen: bool = False
    focused: bool = False
    focusable: bool = False
    password: bool = False
    patterns: frozenset[str] = frozenset()
    toggle_state: int | None = None
    selected: bool | None = None
    read_only: bool = False
    is_default: bool = False
    horizontal_percent: float | None = None  # horizontal axis' content in view, None if not scrollable
    vertical_percent: float | None = None  # vertical axis' content in view, None if not scrollable
    item_container: bool = False  # supports ItemContainerPattern (virtualized list)
    has_header: bool = False  # has a direct HEADER child (column headers)


def _load_comtypes() -> tuple[Any, Any]:
    if sys.platform != "win32":
        raise ImportError(f"UI Automation is Windows only (this is {sys.platform})")
    if "comtypes" not in sys.modules:
        sys.coinit_flags = 0  # multithreaded apartment: elements are used from whichever thread calls next
    import comtypes.client

    module = comtypes.client.GetModule("UIAutomationCore.dll")
    return comtypes.client.CreateObject(module.CUIAutomation, interface=module.IUIAutomation), module


class ComtypesUiaBackend:
    """UI Automation through ``comtypes``; ``loader`` returns ``(IUIAutomation, typelib module)``."""

    def __init__(self, loader: Callable[[], tuple[Any, Any]] | None = None) -> None:
        self._loader = loader or _load_comtypes
        self._loaded: tuple[Any, Any, Any] | None = None  # (automation, module, cache request)
        self._sentinel: Any = None  # IUIAutomation.ReservedNotSupportedValue
        self.error = ""

    @property
    def available(self) -> bool:
        try:
            self._load()
        except UiaError:
            return False
        return True

    def _load(self) -> tuple[Any, Any, Any]:
        if self._loaded is None:
            try:
                automation, module = self._loader()
                cache = automation.CreateCacheRequest()
                for prop in _PROPERTIES:
                    cache.AddProperty(prop)
            except Exception as e:  # ImportError, OSError, COMError: all mean "no UI Automation here"
                self.error = str(e) or type(e).__name__
                raise UiaError("unavailable", self.error) from e
            try:
                self._sentinel = getattr(automation, "ReservedNotSupportedValue", None)
            except Exception:
                self._sentinel = None
            self._loaded = automation, module, cache
        return self._loaded

    def _call(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except UiaError:
            raise
        except Exception as e:  # comtypes.COMError carries a signed ``hresult``
            hresult = getattr(e, "hresult", None)
            kind = _HRESULTS.get(hresult & 0xFFFFFFFF, "failed") if isinstance(hresult, int) else "failed"
            raise UiaError(kind, str(e) or kind) from e

    def _is_not_supported(self, value: Any) -> bool:
        sentinel = self._sentinel
        if sentinel is None or value is None:
            return False
        if value is sentinel:
            return True
        try:
            if value == sentinel:
                return True
        except Exception:
            pass
        try:
            import ctypes
            return ctypes.cast(value, ctypes.c_void_p).value == ctypes.cast(sentinel, ctypes.c_void_p).value
        except Exception:
            return False

    def _clean(self, value: Any, default: Any = None) -> Any:
        return default if self._is_not_supported(value) else value

    # -- reading -----------------------------------------------------------
    def _node(self, element: Any) -> UiaNode:
        raw_get = element.GetCachedPropertyValue

        def get(prop: int) -> Any:
            return self._clean(raw_get(prop))

        patterns = frozenset(name for name, prop in _P_AVAILABLE.items() if get(prop) is True)
        control_type = int(get(_P_CONTROL_TYPE) or 0)
        password = bool(get(_P_PASSWORD))
        box = get(_P_BOUNDS)
        rect = None
        if box is not None and len(box) == 4 and box[2] > 0 and box[3] > 0:
            rect = tuple(float(v) for v in box)
        value = get(_P_VALUE) if "value" in patterns and not password else ""
        toggle = get(_P_TOGGLE_STATE) if "toggle" in patterns else None
        legacy = get(_P_LEGACY_STATE)
        horizontal_percent = vertical_percent = None
        if get(_P_SCROLL_AVAILABLE) is True:
            size = get(_P_VERTICAL_VIEW_SIZE) if get(_P_VERTICALLY_SCROLLABLE) is True else None
            if isinstance(size, (int, float)) and not isinstance(size, bool):
                vertical_percent = float(size)
            size = get(_P_HORIZONTAL_VIEW_SIZE) if get(_P_HORIZONTALLY_SCROLLABLE) is True else None
            if isinstance(size, (int, float)) and not isinstance(size, bool):
                horizontal_percent = float(size)
        return UiaNode(
            ref=element, control_type=control_type, name=str(get(_P_NAME) or ""),
            automation_id=str(get(_P_AUTOMATION_ID) or ""), class_name=str(get(_P_CLASS_NAME) or ""),
            help_text=str(get(_P_HELP_TEXT) or ""), value=value if isinstance(value, str) else "",
            rect=rect, enabled=bool(get(_P_ENABLED)), offscreen=bool(get(_P_OFFSCREEN)),
            focused=bool(get(_P_HAS_FOCUS)), focusable=bool(get(_P_FOCUSABLE)), password=password,
            patterns=patterns, toggle_state=toggle if isinstance(toggle, int) else None,
            selected=bool(get(_P_SELECTED)) if "selection_item" in patterns else None,
            read_only=bool(get(_P_READ_ONLY)) if "value" in patterns else False,
            is_default=isinstance(legacy, int) and bool(legacy & _STATE_SYSTEM_DEFAULT),
            horizontal_percent=horizontal_percent, vertical_percent=vertical_percent,
            item_container=bool(get(_P_ITEM_CONTAINER_AVAILABLE)),
        )

    @staticmethod
    def _bulk_container(node: UiaNode) -> bool:
        """A list/tree/table or a virtualized container whose children are worth bulk-filtering."""
        return node.control_type in _CONTAINER_TYPES or node.item_container

    @staticmethod
    def _scrollable_container(node: UiaNode) -> bool:
        """A container whose offscreen flag does not mean its children are offscreen too."""
        return (
            node.item_container
            or node.vertical_percent is not None
            or node.horizontal_percent is not None
        )

    def _try_condition(self, automation: Any, prop: int, value: Any) -> Any:
        try:
            create = automation.CreatePropertyCondition
            return self._call(lambda: create(prop, value))
        except (AttributeError, TypeError, UiaError):
            return None

    def _find_all_scope(
        self, element: Any, scope: int, cache: Any, condition: Any, limit: int | None = None
    ) -> tuple[list[Any], int] | None:
        """One UIA call for matching elements in ``scope``, or None when FindAll is unavailable."""
        try:
            find = element.FindAllBuildCache
        except AttributeError:
            return None
        try:
            found = self._call(lambda: find(scope, condition, cache))
            if found is None:
                return [], 0

            def length() -> int:
                for attr in ("Length", "length"):
                    value = getattr(found, attr, None)
                    if value is not None:
                        return int(value() if callable(value) else value)
                raise TypeError("no Length on element array")

            count = self._call(length)
            take = count if limit is None or count <= limit else limit
            children = []
            for i in range(take):
                child = self._call(lambda i=i: found.GetElement(i))
                if child:
                    children.append(child)
            return children, count
        except UiaError as e:
            if e.kind == "timeout":
                raise
            return None
        except (AttributeError, TypeError):
            return None

    def _find_all_children(
        self, element: Any, cache: Any, condition: Any, limit: int | None = None
    ) -> tuple[list[Any], int] | None:
        """One UIA call for the matching direct children, or None when FindAll is unavailable."""
        return self._find_all_scope(element, _TREE_SCOPE_CHILDREN, cache, condition, limit)

    def _try_subtree_visible_condition(self, automation: Any) -> Any:
        """AndCondition(ControlViewCondition, IsOffscreen=False) for a 1-call visible subtree read."""
        try:
            ctrl = automation.ControlViewCondition
            create_prop = automation.CreatePropertyCondition
            create_and = automation.CreateAndCondition
            if ctrl is None:
                return None
            vis = self._call(lambda: create_prop(_P_OFFSCREEN, False))
            if vis is None:
                return None
            return self._call(lambda: create_and(ctrl, vis))
        except (AttributeError, TypeError, UiaError):
            return None

    def _has_hidden_child(self, element: Any, cache: Any, condition: Any) -> bool:
        if condition is None:
            return False
        try:
            find = element.FindFirstBuildCache
        except AttributeError:
            return False
        try:
            return bool(self._call(lambda: find(_TREE_SCOPE_CHILDREN, condition, cache)))
        except UiaError as e:
            if e.kind == "timeout":
                raise
            return False
        except (AttributeError, TypeError):
            return False

    def _probe_headers(self, children: list[Any], node: UiaNode) -> None:
        for child in children:
            if node.has_header:
                break
            try:  # a transient COM error probing this child must not lose the subtree
                if self._clean(self._call(lambda: child.GetCachedPropertyValue(_P_CONTROL_TYPE))) == HEADER:
                    node.has_header = True
            except UiaError:
                pass

    def read_tree(
        self,
        hwnd: int,
        max_nodes: int = NODE_LIMIT,
        *,
        seen_only: bool = False,
        max_elements: int | None = None,
    ) -> tuple[list[UiaNode], bool]:
        """Control view of a window in document order (the window first) and whether it was cut short.

        With ``seen_only=True`` offscreen subtrees are not walked and huge list/table/tree containers
        fetch only their on-screen children (via ``FindAllBuildCache`` when available, else a
        viewport-bounded walker loop).  The defaults keep the full read used by dialogs and tests.
        """
        automation, _, cache = self._load()
        root = self._call(lambda: automation.ElementFromHandleBuildCache(hwnd, cache))
        walker = self._call(lambda: automation.ControlViewWalker)
        nodes: list[UiaNode] = []
        stack, truncated = [root], False
        deadline = time.monotonic() + WALK_DEADLINE
        if seen_only and max_elements is not None:
            node_budget = min(max_nodes, max(1, int(max_elements)) + MAX_STATIC_LABELS + 32)
        else:
            node_budget = max_nodes
        # Fast 1-COM-call path for visible reads: avoids walking hundreds of chrome/list nodes over IPC.
        if seen_only and (sub_cond := self._try_subtree_visible_condition(automation)) is not None:
            sub_res = self._find_all_scope(root, _TREE_SCOPE_SUBTREE, cache, sub_cond, max(0, node_budget - 1))
            if sub_res is not None and sub_res[0]:
                found_els, total = sub_res
                root_node = self._call(lambda: self._node(root))
                sub_nodes: list[UiaNode] = [root_node]
                sub_truncated = total > len(found_els)
                last_container: UiaNode | None = (
                    root_node if root_node.control_type in _HEADER_PARENT_TYPES or root_node.item_container else None
                )
                for el in found_els:
                    if time.monotonic() > deadline:
                        sub_truncated = True
                        break
                    try:
                        n = self._call(lambda el=el: self._node(el))
                    except UiaError as e:
                        if e.kind == "timeout":
                            raise
                        continue
                    sub_nodes.append(n)
                    if n.control_type == HEADER and last_container is not None:
                        last_container.has_header = True
                    elif n.control_type in _HEADER_PARENT_TYPES or n.item_container:
                        last_container = n
                if any(
                    (n.vertical_percent is not None and n.vertical_percent < 99.9)
                    or (not n.has_header and n.horizontal_percent is not None and n.horizontal_percent < 99.9)
                    for n in sub_nodes
                ):
                    sub_truncated = True
                return sub_nodes, sub_truncated
        visible_condition = hidden_condition = None
        conditions_ready = False
        while stack:
            if len(nodes) >= node_budget or time.monotonic() > deadline:
                truncated = True
                break
            element = stack.pop()
            try:
                node = self._call(lambda: self._node(element))
                nodes.append(node)
                if seen_only and node.offscreen and not self._scrollable_container(node):
                    continue  # its subtree cannot be on-screen; skip all those COM calls
                children = []
                bulk = seen_only and self._bulk_container(node)
                if bulk:
                    if not conditions_ready:
                        visible_condition = self._try_condition(automation, _P_OFFSCREEN, False)
                        hidden_condition = self._try_condition(automation, _P_OFFSCREEN, True)
                        conditions_ready = True
                    if visible_condition is not None:
                        cap = (
                            max(1, int(max_elements)) + MAX_STATIC_LABELS
                            if max_elements is not None else node_budget
                        )
                        result = self._find_all_children(element, cache, visible_condition, min(cap, node_budget))
                        if result is not None and result[0]:
                            children, total = result
                            if total > len(children):
                                truncated = True
                            self._probe_headers(children, node)
                            scroll_truncated = (
                                (node.vertical_percent is not None and node.vertical_percent < 99.9)
                                or (not node.has_header and node.horizontal_percent is not None
                                    and node.horizontal_percent < 99.9)
                            )
                            if scroll_truncated or self._has_hidden_child(element, cache, hidden_condition):
                                truncated = True
                            stack.extend(reversed(children))
                            continue
                probe_header = node.control_type in _HEADER_PARENT_TYPES or node.item_container
                offscreen_run = 0
                seen_visible = False
                visible_cap = (
                    max(1, int(max_elements)) + MAX_STATIC_LABELS
                    if seen_only and bulk and max_elements is not None else None
                )
                visible_collected = 0
                child = self._call(lambda: walker.GetFirstChildElementBuildCache(element, cache))
                while child:  # a NULL COM pointer is falsy
                    child_type = None
                    if probe_header and not node.has_header:
                        try:  # a transient COM error probing this child must not lose the subtree
                            child_type = self._clean(
                                self._call(lambda: child.GetCachedPropertyValue(_P_CONTROL_TYPE)))
                            if child_type == HEADER:
                                node.has_header = True
                        except UiaError:
                            child_type = None
                    children.append(child)
                    if bulk and child_type != HEADER:
                        try:
                            offscreen = bool(self._clean(
                                self._call(lambda: child.GetCachedPropertyValue(_P_OFFSCREEN))))
                        except UiaError:
                            offscreen = False
                        if offscreen:
                            if seen_visible:
                                offscreen_run += 1
                                if offscreen_run >= _OFFSCREEN_RUN_LIMIT:
                                    truncated = True
                                    break  # past the visible viewport band
                        else:
                            seen_visible = True
                            offscreen_run = 0
                            visible_collected += 1
                            if visible_cap is not None and visible_collected >= visible_cap:
                                truncated = True
                                break
                    if len(children) >= node_budget or time.monotonic() > deadline:
                        truncated = True
                        break
                    child = self._call(lambda: walker.GetNextSiblingElementBuildCache(child, cache))
                stack.extend(reversed(children))
            except UiaError as e:
                if element is root or e.kind == "timeout":
                    raise
        return nodes, truncated

    def refresh(self, ref: Any) -> UiaNode | None:
        """The element as it is now, or ``None`` if it no longer exists."""
        cache = self._load()[2]
        try:
            return self._call(lambda: self._node(ref.BuildUpdatedCache(cache)))
        except UiaError as e:
            if e.kind == "gone":
                return None
            raise

    # -- patterns ----------------------------------------------------------
    def _pattern(self, ref: Any, name: str) -> Any:
        module = self._load()[1]
        pattern_id, interface = _PATTERNS[name]
        unknown = self._call(lambda: ref.GetCurrentPattern(pattern_id))
        if not unknown:
            raise UiaError("not_supported", f"the control has no {name} pattern")
        return self._call(lambda: unknown.QueryInterface(getattr(module, interface)))

    def invoke(self, ref: Any) -> None:
        pattern = self._pattern(ref, "invoke")
        self._call(pattern.Invoke)

    def toggle(self, ref: Any) -> None:
        pattern = self._pattern(ref, "toggle")
        self._call(pattern.Toggle)

    def select(self, ref: Any) -> None:
        pattern = self._pattern(ref, "selection_item")
        self._call(pattern.Select)

    def expand_collapse(self, ref: Any) -> None:
        pattern = self._pattern(ref, "expand_collapse")
        collapsed = self._call(lambda: pattern.CurrentExpandCollapseState) == 0
        self._call(pattern.Expand if collapsed else pattern.Collapse)

    def scroll_into_view(self, ref: Any) -> None:
        pattern = self._pattern(ref, "scroll_item")
        self._call(pattern.ScrollIntoView)

    def set_value(self, ref: Any, text: str) -> None:
        pattern = self._pattern(ref, "value")
        self._call(lambda: pattern.SetValue(text))

    def get_value(self, ref: Any) -> str:
        """Text of a field through ValuePattern, else TextPattern; never of a password."""
        if self._clean(self._call(lambda: ref.GetCurrentPropertyValue(_P_PASSWORD))):
            raise UiaError("not_supported", "password fields are not read")
        try:
            pattern = self._pattern(ref, "value")
            value = self._clean(self._call(lambda: pattern.CurrentValue))
            return str(value or "")
        except UiaError as e:
            if e.kind != "not_supported":
                raise
        return self.read_text(ref)

    def read_text(self, ref: Any) -> str:
        """The text of a control through TextPattern (all of it for a browser document)."""
        document = self._pattern(ref, "text")
        return self._call(lambda: str(document.DocumentRange.GetText(-1) or ""))

    def set_focus(self, ref: Any) -> None:
        self._call(ref.SetFocus)

    def has_focus(self, ref: Any) -> bool:
        return bool(self._clean(self._call(lambda: ref.GetCurrentPropertyValue(_P_HAS_FOCUS))))


def to_rect(box: tuple[float, float, float, float], monitors: list[Monitor]) -> Rect:
    """Screen ``(x, y, w, h)`` -> monitor-relative :class:`Rect` that keeps the screen box."""
    x, y, w, h = box
    cx, cy = x + w / 2, y + h / 2
    monitor = next((m for m in monitors if m.x <= cx < m.x + m.w and m.y <= cy < m.y + m.h), None)
    monitor = monitor or next((m for m in monitors if m.primary), None)
    ox, oy, name = (monitor.x, monitor.y, monitor.name) if monitor else (0, 0, "")
    return Rect(x - ox, y - oy, w, h, monitor=name, global_rect=(x, y, w, h))


def role_of(node: UiaNode) -> str:
    """Role name; a generic control that can be pressed becomes ``button`` so RiskGuard judges it."""
    role = ROLE_NAMES.get(node.control_type, "custom")
    if role in CLICKABLE_ROLES or node.control_type in (EDIT, DOCUMENT):
        return role
    focusable = node.focusable and (
        node.control_type in (CUSTOM, IMAGE) or (node.control_type in (PANE, GROUP, TEXT) and bool(node.name))
    )
    if node.patterns & PRESS_PATTERNS or focusable:
        return "icon" if node.control_type == IMAGE else "button"
    return role


class UiaClient:
    def __init__(self, backend: Any = None) -> None:
        self.backend = backend or ComtypesUiaBackend()

    @property
    def available(self) -> bool:
        return self.backend.available

    @property
    def error(self) -> str:
        return self.backend.error

    def _read_tree(
        self, hwnd: int, *, seen_only: bool, max_elements: int
    ) -> tuple[list[UiaNode], bool]:
        """Call a backend's ``read_tree`` passing the new hints only when it accepts them."""
        read_tree = self.backend.read_tree
        try:
            parameters = inspect.signature(read_tree).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        kwargs: dict[str, Any] = {}
        if accepts_kwargs or "seen_only" in parameters:
            kwargs["seen_only"] = seen_only
        if accepts_kwargs or "max_elements" in parameters:
            kwargs["max_elements"] = max_elements
        return read_tree(hwnd, **kwargs)

    def inspect(
        self, hwnd: int, window_id: str, monitors: list[Monitor], *, seen_only: bool = True, max_elements: int = 200
    ) -> tuple[list[Element], bool, list[tuple[str, float]]]:
        nodes, truncated = self._read_tree(hwnd, seen_only=seen_only, max_elements=max_elements)
        scrolled: list[tuple[str, float]] = []
        for node in nodes[1:]:
            if node.control_type not in (LIST, TREE, DATA_GRID, TABLE):
                continue
            sizes = [node.vertical_percent]
            if not node.has_header:  # column headers: horizontal scrolling hides columns, not items
                sizes.append(node.horizontal_percent)
            sizes = [size for size in sizes if size is not None]
            percent = min(sizes) if sizes else None
            if percent is None or percent >= 99.9:
                continue
            if seen_only and (node.offscreen or node.rect is None):
                continue
            if not (seen_only or node.item_container):
                continue
            scrolled.append((" ".join(node.name.split()), percent))
        elements: list[Element] = []
        static: list[tuple[UiaNode, str]] = []
        cut = False
        for node in nodes[1:]:  # the first node is the window itself
            role = role_of(node)
            name = " ".join(node.name.split())
            if role not in _LISTED_ROLES and not (role == "label" and name):
                continue
            if node.control_type == MENU and not node.patterns & (PRESS_PATTERNS | {"expand_collapse"}):
                continue  # an open menu's container, not something to press
            if seen_only and (node.offscreen or node.rect is None):
                continue
            if role == "label":
                static.append((node, name))
                continue
            if len(elements) >= max_elements:
                cut = True
                continue
            elements.append(self._element(len(elements) + 1, node, role, window_id, monitors))
        seen = {" ".join((e.label or "").split()).casefold() for e in elements}
        seen |= {" ".join((e.value or "").split()).casefold() for e in elements}
        room = max(0, max_elements - len(elements))
        cap = min(MAX_STATIC_LABELS, max(STATIC_MIN_ROOM, len(elements) // 2), room)
        added = 0
        for node, name in static:
            if added >= cap:
                break
            norm = " ".join(name.split()).casefold()
            if not norm or norm in seen:
                continue
            seen.add(norm)
            elements.append(self._element(len(elements) + 1, node, "label", window_id, monitors))
            added += 1
        return elements, truncated or cut, scrolled

    def _element(
        self, index: int, node: UiaNode, role: str, window_id: str, monitors: list[Monitor]
    ) -> Element:
        if node.password:
            role = "password text"
        label = " ".join((node.name.strip() or node.help_text).split())[:LABEL_LIMIT]
        states = [word for word, on in (
            ("disabled", not node.enabled), ("checked", node.toggle_state == 1),
            ("selected", bool(node.selected)), ("focused", node.focused),
        ) if on]
        attributes: dict[str, Any] = {
            "window_id": window_id, "control_type": node.control_type, "name": node.name,
            "patterns": sorted(node.patterns),
        }
        if node.automation_id:
            attributes["automation_id"] = node.automation_id
        if node.class_name:
            attributes["class_name"] = node.class_name
        if states:
            attributes["states"] = states
        if not label:
            attributes["unnamed"] = True
        if node.control_type in (EDIT, DOCUMENT, COMBO_BOX) and "value" in node.patterns and not node.read_only:
            attributes["editable"] = True
        return Element(
            index=index, role=role, label=label, value="" if node.password else node.value[:VALUE_LIMIT],
            rect=to_rect(node.rect, monitors) if node.rect else None, native_ref=node.ref, attributes=attributes,
        )

    def verify_fresh(self, element: Element) -> tuple[bool, str]:
        if element.native_ref is None:
            return False, "the element has no UI Automation reference"
        try:
            node = self.backend.refresh(element.native_ref)
        except UiaError as e:
            return False, f"the control could not be read ({e})"
        if node is None:
            return False, "the control no longer exists"
        if node.control_type != element.attributes.get("control_type"):
            return False, "its role changed"
        if node.name != element.attributes.get("name"):
            return False, f"its name changed to {node.name!r}"
        return True, ""

    def _document_text(self, node: UiaNode) -> str:
        """Text of a Document node through TextPattern (or a backend's get_value fallback)."""
        for name in ("read_text", "get_text", "get_value"):
            fn = getattr(self.backend, name, None)
            if not callable(fn):
                continue
            try:
                text = fn(node.ref)
            except Exception:
                continue
            if isinstance(text, str) and text.strip():
                return text
        if isinstance(node.value, str) and node.value.strip():
            return node.value
        return ""

    @staticmethod
    def _in_bounds(rect: tuple[float, float, float, float], bounds: tuple[float, float, float, float]) -> bool:
        x, y, w, h = rect
        bx, by, bw, bh = bounds
        return w > 1 and h > 1 and x < bx + bw and bx < x + w and y < by + bh and by < y + h

    def page_texts(self, hwnd: int, *, bounds: tuple[float, float, float, float] | None = None) -> list[str]:
        """Visible page text exposed by a browser's Document node, without CDP or OCR.

        Chromium, Edge and Brave on Windows expose a DOCUMENT (control type 50030) node even without a
        debugging connection. Its TextPattern answers with the page text; when a backend cannot read the
        pattern, the visible Text/Hyperlink children of the document subtree are used instead.
        """
        try:
            nodes, _ = self.backend.read_tree(hwnd)
        except Exception:  # page text is optional: a failed UIA read just means none
            return []
        docs = [i for i, node in enumerate(nodes) if node.control_type == DOCUMENT]
        if not docs:
            return []
        out: list[str] = []
        seen: set[str] = set()

        def add(text: str) -> None:
            norm = " ".join(str(text).split())
            if len(norm) > PAGE_TEXT_CHARS:
                norm = norm[:PAGE_TEXT_CHARS].rstrip()
            if norm and norm not in seen:
                seen.add(norm)
                out.append(norm)

        for di, start in enumerate(docs):
            doc = nodes[start]
            if doc.offscreen:
                continue
            end = docs[di + 1] if di + 1 < len(docs) else len(nodes)
            text = self._document_text(doc)
            if text:
                for line in text.splitlines():
                    add(line)
                    if len(out) >= MAX_PAGE_TEXTS:
                        return out
                continue
            for child in nodes[start + 1:end]:
                if child.control_type not in PAGE_TEXT_TYPES or child.offscreen:
                    continue
                if child.rect is not None:
                    if bounds is not None and not self._in_bounds(child.rect, bounds):
                        continue
                    if child.rect[2] <= 1 or child.rect[3] <= 1:
                        continue
                add(child.name)
                if len(out) >= MAX_PAGE_TEXTS:
                    return out
        return out

    def read_dialog(self, hwnd: int) -> tuple[list[tuple[str, bool, bool]], bool, list[str]] | None:
        """``([(label, focused, default) of each button], something has the focus, texts)``; None if unreadable."""
        try:
            nodes, truncated = self.backend.read_tree(hwnd)
        except UiaError:
            return None
        if not nodes or truncated:
            return None
        buttons, texts, focused = [], [], False
        for node in nodes[1:]:
            if node.offscreen:
                continue
            focused = focused or node.focused
            label = " ".join((node.name or node.help_text).split())
            if node.control_type in (BUTTON, SPLIT_BUTTON):
                buttons.append((label, node.focused, node.is_default))
            elif node.control_type == TEXT and label:
                texts.append(label)
        return buttons, focused, texts
