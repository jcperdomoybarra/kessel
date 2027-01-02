"""Structural safety: stale-element rejection, risk policy and input fence."""

from __future__ import annotations

import base64
import hashlib
import re
import unicodedata
import uuid
from collections import OrderedDict
from typing import Any, Callable, Iterable, Literal

from .types import Element, Snapshot


class KesselSafetyError(Exception):
    """Base class for safety violations."""


class StaleElementError(KesselSafetyError):
    """The referenced element is unknown, outdated or changed."""


class ConfirmationRequiredError(KesselSafetyError):
    """A risky action was attempted without confirmation."""


class InputInterruptedError(KesselSafetyError):
    """The input fence aborted the action (e.g. the user took over)."""


class ForegroundRequiredError(KesselSafetyError):
    """The action only works with foreground delivery."""


def compute_element_token(snapshot_id: str, index: int, role: str, label: str) -> str:
    """Deterministic 16-hex-char token binding an element to its snapshot."""
    raw = "\x1f".join((snapshot_id, str(index), role, label)).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def token_matches(given: str, expected: str) -> bool:
    """Accept the canonical 16-hex token or its compact base64 display prefix (>=3 chars)."""
    if given == expected:
        return True
    if (not isinstance(given, str) or not isinstance(expected, str)
            or len(expected) != 16 or not all(c in "0123456789abcdef" for c in expected)):
        return False
    full_b64 = base64.urlsafe_b64encode(bytes.fromhex(expected)).decode("ascii").rstrip("=")
    if 3 <= len(given) <= len(full_b64) and full_b64.startswith(given):
        return True
    # Also accept the 11-char base64 form decoded back to the exact 16 hex chars.
    if len(given) == 11:
        try:
            raw = base64.urlsafe_b64decode(given + "=")
        except Exception:
            return False
        return len(raw) == 8 and raw.hex() == expected
    return False


class SnapshotStore:
    """Keeps the most recent snapshots so element references can be validated."""

    MAX_SNAPSHOTS = 8

    def __init__(self) -> None:
        self._snapshots: OrderedDict[str, Snapshot] = OrderedDict()
        self.latest_snapshot_id: str | None = None

    def register(self, snapshot: Snapshot) -> Snapshot:
        if not snapshot.snapshot_id:
            snapshot.snapshot_id = uuid.uuid4().hex[:12]
        for i, element in enumerate(snapshot.elements):
            element.index = i
            element.token = compute_element_token(
                snapshot.snapshot_id, i, element.role, element.label
            )
        self._snapshots[snapshot.snapshot_id] = snapshot
        self._snapshots.move_to_end(snapshot.snapshot_id)
        while len(self._snapshots) > self.MAX_SNAPSHOTS:
            self._snapshots.popitem(last=False)
        self.latest_snapshot_id = snapshot.snapshot_id
        return snapshot

    def get(self, snapshot_id: str) -> Snapshot | None:
        return self._snapshots.get(snapshot_id)

    def resolve(
        self,
        index: int,
        *,
        token: str | None = None,
        snapshot_id: str | None = None,
    ) -> tuple[Snapshot, Element]:
        sid = snapshot_id or self.latest_snapshot_id
        if sid is None:
            raise StaleElementError("No snapshot available; inspect a window first.")
        snapshot = self._snapshots.get(sid)
        if snapshot is None:
            raise StaleElementError(f"Snapshot {sid} is no longer available.")
        if not isinstance(index, int) or not 0 <= index < len(snapshot.elements):
            raise StaleElementError(f"Element {index} does not exist in snapshot {sid}.")
        element = snapshot.elements[index]
        if token is not None and not token_matches(token, element.token):
            raise StaleElementError(
                f"Element {index} token does not match snapshot {sid}; re-inspect."
            )
        return snapshot, element


_RISK_PATTERNS: tuple[str, ...] = (
    "post", "postear", "publicar", "tweet",
    "send", "enviar",
    "delete", "borrar", "eliminar", "remove", "suprimir",
    # going to the trash, never the bare word: that is the folder's name
    "a la papelera", "ala papelera", "a papelera",  # OCR joins "a la"
    "vaciar la papelera", "vaciar papelera",
    "to trash", "to the trash", "to bin", "to the bin", "to rubbish bin", "to the rubbish bin",
    "to wastebasket", "to the wastebasket", "empty trash", "empty the trash", "empty bin", "empty wastebasket",
    "buy", "comprar", "pay", "pagar", "checkout",
    "confirm order", "confirmar compra",
    "submit", "publish", "unsubscribe",
    "transfer", "transferir",
    # losing unsaved work or another file's content, never the bare 'guardar' / 'save' / 'cerrar'
    "cerrar sin guardar", "salir sin guardar", "no guardar", "descartar", "sobrescribir", "sobreescribir",
    "revertir", "close without saving", "quit without saving", "exit without saving",
    "don t save", "dont save", "do not save", "discard", "overwrite", "revert",
    "reemplazar archivo", "replace file",
)

# A whole label that only loses data when it answers an overwrite question: find-and-replace uses it too.
_REPLACE_LABELS = frozenset({"reemplazar", "reemplazar todo", "replace", "replace all"})
_OVERWRITE_QUESTION = re.compile(
    r"ya existe|ya contiene|already (?:exists|contains)|sobre?escri|overwrit|reemplazarl|replace it|replacing it"
    r"|confirmar para reemplazar|confirm to replace")
_FIND_PANEL = re.compile(r"(?:^| )(?:buscar|find|search)(?: |$)")


def _replace_overwrites(dialog: bool, screen: Iterable[str]) -> bool:
    """Would 'Reemplazar' / 'Replace' overwrite something? ``screen``: the window's title and visible texts.

    In a dialog yes, unless it reads as find-and-replace and nothing in it speaks of overwriting (a file
    conflict dialog's buttons alone do not say what they replace: in doubt, ask). Elsewhere (find bar, web
    page, driver that cannot tell dialogs apart) only an overwrite question outside a find panel counts.
    """
    texts = [_normalize(t) for t in screen]
    overwrite = any(_OVERWRITE_QUESTION.search(t) for t in texts)
    find = any(_FIND_PANEL.search(t) for t in texts)
    return (overwrite or not find) if dialog else (overwrite and not find)

# Yes / No buttons say nothing by themselves: the dialog's question decides which answer loses data.
_NO_LABELS = frozenset({"no", "no to all", "no a todo"})
_YES_LABELS = frozenset({"yes", "si", "yes to all", "si a todo"})
# Confirm buttons are benign alone; they say yes to whatever the dialog asks, so only a data-losing question counts.
_CONFIRM_LABELS = frozenset({"ok", "okay", "accept", "aceptar", "de acuerdo"})
# "save" as something asked, never "without saving", "don't save", "sin guardar", "save as"
_SAVE = (r"(?<!without )(?<!sin )(?<!not )(?<!no )(?<!n t )\b(?:save|saving|guardar(?:l[oa]s?)?|grabar)\b"
         r"(?! (?:as|como)\b)")
_SAVE_QUESTION = re.compile(
    _SAVE + r"(?: \w+){0,5}? (?:changes|cambios|modifications|modificaciones|modified|modificad[oa]s?|documents?"
    r"|documentos?|files?|archivos?|ficheros?|forms?|formulario|projects?|proyecto)\b")
_SAVE_VERB = re.compile(_SAVE)
_MODIFIED = re.compile(r"\b(?:modified|modificad[oa]s?|unsaved|has changed|ha cambiado|sin guardar)\b")
_DISCARD_QUESTION = re.compile(
    r"\b(?:discard\w*|descart\w*|revert\w*|without saving|sin guardar"
    r"|(?:lose|lost|perder\w*)(?: \w+){0,4}? (?:changes|cambios)|(?:changes|cambios)(?: \w+){0,4}? (?:lost|perder\w*))\b")
_DELETE_QUESTION = re.compile(
    r"\b(?:delete|deleting|remove|removing|erase|erasing|borrar\w*|eliminar\w*|suprimir\w*|vaciar"
    r"|destroy\w*|destruir\w*|formatear\w*|permanently|permanentemente|empty (?:the )?(?:trash|bin))\b")


def is_answer(label: str) -> bool:
    """A bare Yes / No button, judged by the question it answers."""
    return _normalize(label) in _NO_LABELS | _YES_LABELS | _CONFIRM_LABELS


def judged_by_screen(label: str) -> bool:
    """A button that only the question around it can tell to be risky: an answer, or a Replace."""
    return _normalize(label) in _NO_LABELS | _YES_LABELS | _REPLACE_LABELS


def _answer_loses_data(label: str, screen: Iterable[str]) -> str:
    """Why answering the dialog whose texts are ``screen`` with ``label`` loses data, or ``""``."""
    text = " ".join(filter(None, (_normalize(t) for t in screen)))
    if not text:
        if label in _CONFIRM_LABELS:
            return ""  # an 'OK' is not asked about for want of a question, only for a data-losing one
        return "an answer in a dialog whose question cannot be read"
    saving = bool(_SAVE_QUESTION.search(text) or (_MODIFIED.search(text) and _SAVE_VERB.search(text)))
    if label in _NO_LABELS:
        return "'no' to a save changes question" if saving else ""
    kind = "confirming" if label in _CONFIRM_LABELS else "'yes' to"
    if _OVERWRITE_QUESTION.search(text) or _DELETE_QUESTION.search(text) or (
            not saving and _DISCARD_QUESTION.search(text)):
        return f"{kind} losing data"
    return ""


def activation_key(combo: str) -> str:
    """``"enter"`` / ``"space"`` when ``combo`` activates a control of a dialog, else ``""``."""
    *mods, key = [part.strip().casefold() for part in combo.split("+")]
    if key in ("return", "enter", "kp_enter", "iso_enter"):
        return "enter"
    return "space" if key in ("space", "kp_space") and set(mods) <= {"shift"} else ""


_ACTIONABLE_ROLES = frozenset(
    {
        "button", "push button", "push_button", "toggle button", "toggle_button",
        "link", "menu item", "menu_item", "check menu item", "radio button",
        "check box", "checkbox", "tab", "list item", "combo box", "default button",
        "menu", "radio menu item", "table cell", "tree item", "icon", "desktop icon",
        "column header", "row header",
    }
)


def _normalize(text: str) -> str:
    """Lowercase, strip accents and punctuation, collapse whitespace."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", stripped).split())


_COMPILED = tuple(
    (p, re.compile("(?:^| )" + re.escape(p) + "(?: |$)")) for p in _RISK_PATTERNS
)
_CLEAR_ID_WORDS = frozenset({"clear", "button", "btn", "bt", "key"})


class RiskGuard:
    """Hybrid risk policy.

    ``enforce``: block risky actions until confirmed. ``delegated``: the caller
    (agent runtime) owns confirmation. ``off``: no checks.

    Matching is on whole words of the normalized label, so ``Homero`` or
    ``Customize Sidebar`` never match. Any button containing the whole word
    ``post`` (e.g. ``Programar post``) is deliberately blocked: it is safer to
    ask once than to publish by mistake.
    """

    def __init__(self, mode: Literal["enforce", "delegated", "off"] = "enforce") -> None:
        if mode not in ("enforce", "delegated", "off"):
            raise ValueError(f"Invalid risk mode: {mode!r}")
        self.mode = mode

    @staticmethod
    def only_clears(element: Element) -> bool:
        """A localized 'Borrar' that is really a clear control: the developer id says only clear."""
        if _normalize(element.label) != "borrar":
            return False
        raw = str(element.attributes.get("automation_id") or "")
        spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", raw)
        words = [word.casefold() for word in re.split(r"[^A-Za-z0-9]+", spaced) if word]
        return words.count("clear") == 1 and all(word in _CLEAR_ID_WORDS for word in words)

    def is_risky(self, element: Element, *, submit: bool = False, dialog: bool | None = None,
                 screen: Iterable[str] = ()) -> tuple[bool, str]:
        """Return ``(risky, pattern)``. Non-actionable roles only count if ``submit``.

        ``dialog`` (is the control in a dialog window?) and ``screen`` (that window's texts) describe where
        the control was found; without ``dialog`` a bare 'Reemplazar' / 'Replace' cannot be judged.
        """
        if not submit and _normalize(element.role) not in _ACTIONABLE_ROLES:
            return False, ""
        label = _normalize(element.label)
        # a trash icon without a name or tooltip looks like any other: ask. A menu button only opens its menu.
        if not label and element.attributes.get("unnamed") and not element.attributes.get("opens_menu"):
            return True, "a control without a name, what it does cannot be read"
        for pattern, regex in _COMPILED:
            if regex.search(label):
                if dialog is not True and self.only_clears(element):
                    continue
                return True, pattern
        if dialog and is_answer(label) and (why := _answer_loses_data(label, screen)):
            return True, why
        if dialog is not None and label in _REPLACE_LABELS and _replace_overwrites(dialog, screen):
            return True, "replace in an overwrite question"
        return False, ""

    def check_activation(
        self,
        key: str,
        buttons: Iterable[tuple[str, bool, bool]],
        *,
        focused: bool,
        screen: Iterable[str],
        from_field: bool = False,
        known_only: bool = False,
    ) -> str:
        """Why pressing ``key`` (see ``activation_key``) in a dialog needs confirmation, or ``""``.

        ``buttons``: ``(label, has the focus, is the default)``; ``focused``: something in the dialog has the
        focus; ``screen``: its title and texts. ``from_field``: the key is pressed in a text field, whatever has
        the focus now. ``known_only``: say nothing unless the button it activates is known.
        """
        if self.mode != "enforce":
            return ""
        buttons = list(buttons)
        screen = [*screen, *(label for label, _, _ in buttons)]

        def risky(label: str) -> str:
            return self.is_risky(Element(0, "button", label), dialog=True, screen=screen)[1]

        target = None if from_field else next((label for label, has, _ in buttons if has), None)
        if target is None and key == "space" and (focused or from_field):
            return ""  # typed into the field, or toggles what has the focus
        if target is None and key == "enter":
            target = next((label for label, _, default in buttons if default), None)
        if target is not None:
            pattern = risky(target)
            return f"would activate '{target}', which looks risky (matched '{pattern}')" if pattern else ""
        if known_only:
            return ""
        if (label := next((b[0] for b in buttons if risky(b[0])), None)) is not None:
            return f"may activate '{label}' (which button it goes to cannot be read), which looks risky"
        text = " ".join(_normalize(t) for t in screen)
        if _OVERWRITE_QUESTION.search(text) or _DELETE_QUESTION.search(text):
            return "may answer a question about losing data (which button it goes to cannot be read)"
        return ""

    def check(
        self,
        element: Element,
        *,
        confirmed: bool = False,
        action: str = "press",
        submit: bool = False,
        dialog: bool | None = None,
        screen: Iterable[str] = (),
    ) -> tuple[bool, str]:
        """Return ``(allowed, reason)``."""
        if self.mode != "enforce":
            return True, ""
        risky, pattern = self.is_risky(element, submit=submit, dialog=dialog, screen=screen)
        if risky and not confirmed:
            return False, (
                f"'{element.label}' looks risky (matched '{pattern}'). "
                "Ask the user and retry with confirmed=True."
            )
        return True, ""


def confirmation_token(window_id: Any, title: str, target: str) -> str:
    """Short deterministic fingerprint of what a confirmation approved: the window, its title/URL and the target.

    Echoed back with ``confirmed=true`` so a retry fails with ``target_changed`` if the window moved on meanwhile.
    """
    parts = ("" if window_id is None else str(window_id), " ".join((title or "").lower().split()),
             " ".join((target or "").lower().split()))
    return hashlib.blake2b("\x1f".join(parts).encode("utf-8"), digest_size=6).hexdigest()


def check_input_fence(fence: Callable[[], None] | None) -> None:
    """Run the fence; any exception becomes :class:`InputInterruptedError`."""
    if fence is None:
        return
    try:
        fence()
    except Exception as exc:
        raise InputInterruptedError(str(exc) or "Input interrupted.") from exc
