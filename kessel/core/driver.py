"""Abstract contract every platform driver must implement."""

from __future__ import annotations

from abc import ABC, abstractmethod

from .types import (
    ActionResult,
    DoctorCheck,
    Element,
    MediaState,
    Snapshot,
    Window,
)


class OSDriver(ABC):
    """Platform backend consumed by :class:`kessel.core.engine.KesselEngine`."""

    name: str = "abstract"
    reports_modal: bool = False  # True when list_windows fills Window.modal / Window.transient_for
    close_prompt_before_close: bool = False  # True when close inspects for an in-window save prompt first

    @abstractmethod
    def doctor(self) -> list[DoctorCheck]: ...

    @abstractmethod
    def list_windows(self) -> list[Window]: ...

    @abstractmethod
    def move_window(
        self, window_id: str, workspace: str, *, follow: bool = False
    ) -> ActionResult: ...

    @abstractmethod
    def focus_window(self, window_id: str) -> ActionResult: ...

    @abstractmethod
    def inspect(
        self,
        window: Window | None = None,
        *,
        seen_only: bool = True,
        max_elements: int = 200,
    ) -> Snapshot: ...

    @abstractmethod
    def capture_visual(
        self, window: Window | None = None, *, annotate_som: bool = True
    ) -> Snapshot: ...

    @abstractmethod
    def press(
        self, element: Element, *, delivery_mode: str = "background"
    ) -> ActionResult: ...

    @abstractmethod
    def fill(
        self,
        element: Element,
        text: str,
        *,
        submit: bool = False,
        delivery_mode: str = "background",
    ) -> ActionResult: ...

    @abstractmethod
    def keys(self, combo: str, *, delivery_mode: str = "background") -> ActionResult: ...

    @abstractmethod
    def type_text(
        self, text: str, *, delivery_mode: str = "background"
    ) -> ActionResult: ...

    @abstractmethod
    def click_xy(
        self,
        x: float,
        y: float,
        *,
        button: str = "left",
        click_count: int = 1,
        delivery_mode: str = "foreground",
    ) -> ActionResult: ...

    @abstractmethod
    def scroll(
        self,
        direction: str,
        amount: int = 3,
        *,
        x: float | None = None,
        y: float | None = None,
        delivery_mode: str = "foreground",
    ) -> ActionResult: ...

    @abstractmethod
    def media_status(self) -> list[MediaState]: ...

    @abstractmethod
    def media_control(self, action: str, player: str | None = None) -> ActionResult: ...

    def toggle_maximize(self, window_id: str) -> ActionResult:
        """Toggle a maximized state for ``window_id``; drivers that can resize windows override this."""
        return ActionResult(ok=False, action="toggle_maximize", code="not_supported",
                            message="Window maximize is not supported by this driver.")

    def verify_element_fresh(self, element: Element) -> tuple[bool, str]:
        """Check live that ``element`` still has the same name/role.

        Returns ``(ok, reason)``. Real drivers should override this.
        """
        return True, ""
