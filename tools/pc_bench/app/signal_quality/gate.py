from collections.abc import Mapping
from dataclasses import dataclass

OFF, HARD, TRACES_ONLY = "off", "hard", "traces_only"
GATE_MODES = (OFF, HARD, TRACES_ONLY)
GREEN = "green"


class GateError(ValueError):
    pass


@dataclass(frozen=True)
class GateState:
    open: bool
    green_for_sec: float
    blocking: tuple[int, ...]


class GateTracker:
    """Open once every required channel has been green without interruption for hold_sec."""

    def __init__(self, required: tuple[int, ...], hold_sec: float):
        self.required = tuple(required)
        self.hold_sec = hold_sec
        self._green_since: float | None = None

    def update(self, statuses: Mapping[int, str], now: float) -> GateState:
        blocking = tuple(ch for ch in self.required if statuses.get(ch) != GREEN)
        if blocking:
            self._green_since = None
            return GateState(False, 0.0, blocking)
        if self._green_since is None:
            self._green_since = now
        green_for = now - self._green_since
        return GateState(green_for >= self.hold_sec, green_for, ())


def check_release(mode: str, state: GateState, override: bool, reason: str, min_chars: int) -> None:
    if mode in (OFF, TRACES_ONLY) or state.open:
        return
    if not override:
        raise GateError(f"gate closed: channel(s) {list(state.blocking) or 'all'} not green long enough; start anyway needs an override with a reason")
    if len(reason.strip()) < min_chars:
        raise GateError(f"gate override needs a reason of at least {min_chars} characters")
