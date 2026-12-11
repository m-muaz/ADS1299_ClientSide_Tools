from collections.abc import Sequence
from dataclasses import dataclass

from app.devices import protocol

SCHEMA_VERSION = "bench-0.1"
MAX_LOGGED_STREAM_ERRORS = 50

LINK_PHASES = ("disconnected", "scanning", "connecting", "connected", "streaming", "lost")
LINK_EDGES = frozenset({
    ("disconnected", "scanning"), ("scanning", "disconnected"), ("disconnected", "connecting"), ("connecting", "connected"),
    ("connected", "streaming"), ("streaming", "lost"), ("connected", "disconnected"), ("streaming", "disconnected"),
    ("lost", "disconnected"), ("connecting", "disconnected"),
})
LINK_EDGE_LIST = tuple(sorted(LINK_EDGES))

PREPARE, RECORDING, FAULT = protocol.SESSION_PREPARE, protocol.SESSION_RECORDING, protocol.SESSION_FAULT
BOARD_STATES = (PREPARE, RECORDING, FAULT)
NAMES = {code: protocol.SESSION_STATE_NAMES[code] for code in BOARD_STATES}
UNKNOWN = "unknown"

BENCH_EDGES = ((PREPARE, RECORDING, "Record"), (RECORDING, PREPARE, "Stop"), (FAULT, PREPARE, "Back to PREPARE"))


def _board_edges() -> tuple[dict, ...]:
    firmware = {(a, b) for a in BOARD_STATES for b in BOARD_STATES if a != b and b != RECORDING}
    firmware |= {(PREPARE, RECORDING)}
    bench = {(a, b): label for a, b, label in BENCH_EDGES}
    return tuple({"from": NAMES[a], "to": NAMES[b], "firmware": (a, b) in firmware, "bench": (a, b) in bench,
                  "label": bench.get((a, b))} for a, b in sorted(firmware | set(bench)))


BOARD_EDGES = _board_edges()


def check_link_edge(src: str, dst: str) -> None:
    if (src, dst) not in LINK_EDGES:
        raise AssertionError(f"illegal link phase edge {src} -> {dst}")


@dataclass(frozen=True)
class BenchContext:
    link_phase: str
    selected: bool
    board: int | None
    pending: bool
    sweep_running: bool
    clear_ok: bool
    busy: str | None = None


@dataclass(frozen=True)
class Action:
    enabled: bool
    reason: str = ""
    needs_choice: bool = False

    def as_dict(self) -> dict:
        return {"enabled": self.enabled, "reason": self.reason, "needs_choice": self.needs_choice}


_YES = Action(True)


def _no(reason: str) -> Action:
    return Action(False, reason)


def _session_gate(ctx: BenchContext) -> str | None:
    if ctx.link_phase != "streaming":
        return "not streaming"
    if ctx.board is None:
        return "board state unknown"
    return None


def _sweep_action(ctx: BenchContext) -> Action:
    block = _session_gate(ctx)
    if block:
        return _no(block)
    if ctx.board == RECORDING:
        return _no("board is RECORDING: lead-off injection is never allowed")
    if ctx.pending:
        return _no("a scheduled start is pending: stop it first")
    if ctx.sweep_running:
        return _no("a sweep is running")
    if ctx.board == FAULT:
        return _no("board is in FAULT: press Back to PREPARE first")
    return _YES


def _record_action(ctx: BenchContext) -> Action:
    block = _session_gate(ctx)
    if block:
        return _no(block)
    if ctx.board == RECORDING:
        return _no("already RECORDING")
    if ctx.board == FAULT:
        return _no("board is in FAULT: press Back to PREPARE first (the firmware accepts RECORDING only from PREPARE)")
    if ctx.pending:
        return _no("start already scheduled")
    if ctx.sweep_running:
        return _no("stop the sweep first")
    if not ctx.clear_ok:
        return _no("lead-off not confirmed cleared")
    return _YES


def _back_action(ctx: BenchContext) -> Action:
    block = _session_gate(ctx)
    if block:
        return _no(block)
    if ctx.board == RECORDING:
        return _no("board is RECORDING: use Stop first")
    if ctx.sweep_running:
        return _no("stop the sweep first")
    if ctx.board == PREPARE and not ctx.pending:
        return _no("already PREPARE")
    return _YES


def _stop_action(ctx: BenchContext) -> Action:
    block = _session_gate(ctx)
    if block:
        return _no(block)
    return _YES if ctx.board == RECORDING or ctx.pending else _no("board is not RECORDING")


def _detach_action(ctx: BenchContext) -> Action:
    block = _session_gate(ctx)
    if block:
        return _no(block)
    return _YES if ctx.board == RECORDING else _no("detach is only allowed in RECORDING")


def _link_actions(ctx: BenchContext) -> dict[str, Action]:
    idle = ctx.link_phase in ("disconnected", "lost")
    connected = ctx.link_phase in ("connected", "streaming", "lost")
    if idle:
        connect = _YES if ctx.selected else _no("select a device")
    else:
        connect = _no("disconnect first")
    if connected:
        disconnect = Action(True, needs_choice=ctx.board == RECORDING and ctx.link_phase != "lost")
    else:
        disconnect = _no("not connected")
    return {"scan": _YES if idle else _no("disconnect first"), "connect": connect, "disconnect": disconnect}


def allowed_actions(ctx: BenchContext) -> dict[str, Action]:
    actions = {
        **_link_actions(ctx),
        "impedance": _sweep_action(ctx),
        "monitor": _sweep_action(ctx),
        "sweep_stop": _YES if ctx.sweep_running else _no("no sweep running"),
        "back": _back_action(ctx),
        "record": _record_action(ctx),
        "stop": _stop_action(ctx),
        "detach": _detach_action(ctx),
    }
    if ctx.busy:
        return {name: _no(f"busy: {ctx.busy}") for name in actions}
    return actions


class BenchLog:
    """Bounded ring of log rows with strictly increasing sequence numbers."""

    def __init__(self, capacity: int):
        self._capacity = capacity
        self._rows: list[dict] = []
        self.last_seq = 0

    def append(self, level: str, source: str, event: str, fields: dict, host_utc: float, host_mono: float) -> dict:
        self.last_seq += 1
        row = {"seq": self.last_seq, "host_utc": host_utc, "host_monotonic": host_mono, "level": level, "source": source,
               "event": event, "message": summarize(fields), "fields": fields}
        self._rows.append(row)
        del self._rows[:-self._capacity]
        return row

    def since(self, seq: int) -> list[dict]:
        return [row for row in self._rows if row["seq"] > seq]


def summarize(fields: dict, limit: int = 220) -> str:
    parts = []
    for key, value in fields.items():
        if isinstance(value, (list, tuple, dict)):
            parts.append(f"{key}=[{len(value)}]")
        elif isinstance(value, float):
            parts.append(f"{key}={value:.4g}")
        else:
            parts.append(f"{key}={value}")
    text = " ".join(parts)
    return text if len(text) <= limit else text[:limit - 3] + "..."


_WARN_EVENTS = {"state_poll_failed", "session_detach", "relay_error"}
_SOURCES = (("scan_", "scan"), ("device_link_", "link"), ("connect_", "link"), ("stream_", "stream"), ("impedance_", "impedance"),
            ("device_", "session"), ("session_", "session"), ("record_", "session"), ("board_", "session"), ("disconnect_", "session"))


def level_for(event: str) -> str:
    if event in _WARN_EVENTS or event.endswith(("_lost", "_refused")):
        return "warn"
    if event.endswith(("_error", "_failed")):
        return "error"
    return "info"


def source_for(event: str) -> str:
    for prefix, source in _SOURCES:
        if event.startswith(prefix):
            return source
    return "app"


def rate_per_sec(times: Sequence[float], now: float, window: float) -> float:
    recent = [t for t in times if now - window < t <= now]
    if len(recent) < 2 or recent[-1] <= recent[0]:
        return 0.0
    return (len(recent) - 1) / (recent[-1] - recent[0])


def latest_row(payload: bytes, uv_per_count: float) -> dict | None:
    parsed = protocol.parse_ads_packet(payload)
    if parsed is None:
        return None
    counter, samples, _ = parsed
    raw = list(samples[-1])
    return {"counter": counter, "raw": raw, "uv": [v * uv_per_count for v in raw]}
