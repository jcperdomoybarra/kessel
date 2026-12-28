"""OS-agnostic core: types, driver contract, safety, hooks and engine."""

from .driver import OSDriver
from .engine import KesselEngine
from .hooks import HookRegistry
from .safety import (
    ConfirmationRequiredError,
    ForegroundRequiredError,
    InputInterruptedError,
    KesselSafetyError,
    RiskGuard,
    SnapshotStore,
    StaleElementError,
    check_input_fence,
    compute_element_token,
)
from .types import (
    ActionResult,
    DoctorCheck,
    Element,
    MediaState,
    Rect,
    Snapshot,
    Window,
)

__all__ = [
    "ActionResult", "ConfirmationRequiredError", "DoctorCheck", "Element",
    "ForegroundRequiredError", "HookRegistry", "InputInterruptedError",
    "KesselEngine", "KesselSafetyError", "MediaState", "OSDriver", "Rect",
    "RiskGuard", "Snapshot", "SnapshotStore", "StaleElementError", "Window",
    "check_input_fence", "compute_element_token",
]
