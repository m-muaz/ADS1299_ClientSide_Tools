from collections.abc import Callable
from dataclasses import asdict, dataclass

from app.devices import protocol
from app.devices.link import CLOCK_NAMES, LinkError, Reply

RequestTimed = Callable[[bytes, Callable[[bytes], bool], float], Reply]
Emit = Callable[..., None]
VERIFY_AFTER_START_SEC = 0.1
VERIFY_POLL_SEC = 0.25


class AnchorError(RuntimeError):
    pass


@dataclass(frozen=True)
class Anchor:
    probes: int
    min_rtt_sec: float
    offset_sec: float
    requested_unix: float
    requested_uptime: float
    echo_ok: bool


def anchor_clock(request: RequestTimed, probes: int, clock_utc: Callable[[], float], timeout_sec: float) -> Anchor:
    rounds = []
    for _ in range(probes):
        reply = request(protocol.encode_time_sync(), lambda d: len(d) >= protocol.TIME_SYNC_REPLY.size and d[0] == protocol.CMD_TIME_SYNC, timeout_sec)
        decoded = protocol.decode_time_sync(reply.data)
        if decoded is None:
            raise AnchorError("malformed CMD_TIME_SYNC reply")
        rounds.append(protocol.ntp_offset_delay(reply.sent_utc, decoded[0], decoded[1], reply.received_utc))
    offset, delay = protocol.best_round(rounds)
    t_anchor = clock_utc()
    uptime = protocol.anchor_uptime_for(t_anchor, offset)
    ack = request(protocol.encode_set_time_at(t_anchor, uptime), lambda d: len(d) >= protocol.SET_TIME_AT.size and d[0] == protocol.CMD_SET_TIME_AT, timeout_sec)
    echoed = protocol.decode_set_time_at(ack.data)
    echo_ok = echoed is not None and protocol.encode_set_time_at(*echoed) == protocol.encode_set_time_at(t_anchor, uptime)
    if not echo_ok:
        raise AnchorError(f"CMD_SET_TIME_AT echo {echoed} does not match sent {(t_anchor, uptime)}")
    return Anchor(probes, delay, offset, t_anchor, uptime, echo_ok)


def is_session_ack(data: bytes) -> bool:
    return len(data) >= protocol.SESSION_STATE_ACK_SIZE and data[0] == protocol.CMD_SESSION_STATE


def send_session(request: RequestTimed, frame: bytes, timeout_sec: float) -> protocol.SessionAck:
    ack = protocol.decode_session_ack(request(frame, is_session_ack, timeout_sec).data)
    if ack is None:
        raise AnchorError("malformed session-state reply")
    return ack


def query_state(request: RequestTimed, timeout_sec: float) -> protocol.SessionAck:
    ack = send_session(request, protocol.encode_session_query(), timeout_sec)
    if ack.status != protocol.SESSION_STATUS_OK:
        raise AnchorError(f"session-state query failed: {ack.status_text}")
    return ack


def step_to(request: RequestTimed, target_state: int, timeout_sec: float, emit: Emit, clock_utc: Callable[[], float]) -> protocol.SessionAck:
    ack = send_session(request, protocol.encode_session_set(target_state, 0, clock_utc(), 0.0), timeout_sec)
    emit("device_session_state", target=protocol.SESSION_STATE_NAMES[target_state], status=ack.status, status_text=ack.status_text,
         ack_state=ack.state_name, flags=ack.flags)
    if ack.status != protocol.SESSION_STATUS_OK or ack.state != target_state:
        raise AnchorError(f"board refused {protocol.SESSION_STATE_NAMES[target_state]}: status {ack.status_text}, state {ack.state_name}")
    return ack


def start_recording(request: RequestTimed, scheduled_unix: float, scheduled_uptime: float, timeout_sec: float) -> protocol.SessionAck:
    frame = protocol.encode_session_set(protocol.SESSION_RECORDING, protocol.SESSION_FLAG_SCHEDULED, scheduled_unix, scheduled_uptime)
    ack = send_session(request, frame, timeout_sec)
    if ack.status != protocol.SESSION_STATUS_OK:
        raise AnchorError(f"RECORDING request refused by the board: {ack.status_text} (state {ack.state_name})")
    if not ack.flags & protocol.SESSION_FLAG_SCHEDULED or ack.state != protocol.SESSION_PREPARE:
        raise AnchorError(f"RECORDING request not accepted as a scheduled start: state {ack.state_name}, flags {ack.flags}")
    if (ack.unix_time, ack.uptime_s) != (scheduled_unix, scheduled_uptime):
        raise AnchorError(f"RECORDING reply echoed {(ack.unix_time, ack.uptime_s)}, sent {(scheduled_unix, scheduled_uptime)}")
    return ack


def verify_recording(request: RequestTimed, scheduled_unix: float, timeout_sec: float, verify_timeout_sec: float,
                     clock_utc: Callable[[], float], sleep: Callable[[float], None]) -> tuple[protocol.SessionAck, float]:
    start_at = scheduled_unix + VERIFY_AFTER_START_SEC
    while clock_utc() < start_at:
        sleep(min(start_at - clock_utc(), VERIFY_POLL_SEC))
    deadline = clock_utc() + verify_timeout_sec
    while True:
        ack = query_state(request, timeout_sec)
        if ack.state == protocol.SESSION_RECORDING:
            return ack, clock_utc()
        if ack.state == protocol.SESSION_FAULT:
            raise AnchorError("board entered FAULT at the scheduled start: the SD file could not be created")
        if clock_utc() >= deadline:
            raise AnchorError(f"board did not cross the scheduled start within {verify_timeout_sec} s (state {ack.state_name})")
        sleep(VERIFY_POLL_SEC)


def _ready_for_release(request: RequestTimed, timeout_sec: float, emit: Emit, clock_utc: Callable[[], float]) -> bool:
    """Leave the board in PREPARE with no start pending; False when it is already RECORDING and nothing may be written."""
    state = query_state(request, timeout_sec)
    if state.state == protocol.SESSION_RECORDING:
        return False
    if state.state == protocol.SESSION_FAULT:
        raise AnchorError("board is in FAULT; request PREPARE first")
    if state.flags & protocol.SESSION_FLAG_SCHEDULED:
        emit("device_pending_start_discarded", state=state.state_name, pending_unix=state.unix_time, pending_uptime=state.uptime_s)
        step_to(request, protocol.SESSION_PREPARE, timeout_sec, emit, clock_utc)
    return True


def _cancel(request: RequestTimed, timeout_sec: float, emit: Emit, clock_utc: Callable[[], float]) -> None:
    try:
        step_to(request, protocol.SESSION_PREPARE, timeout_sec, emit, clock_utc)
    except (AnchorError, LinkError) as exc:
        emit("device_cancel_failed", error=str(exc))


def prepare_recording(request: RequestTimed, probes: int, timeout_sec: float, lead_sec: float, verify_timeout_sec: float,
                      clock_utc: Callable[[], float], clock_mono: Callable[[], float], sleep: Callable[[float], None],
                      log: Callable[..., None]) -> dict:
    """From PREPARE: anchor the device clock (0x05), schedule RECORDING and verify by QUERY; a RECORDING board is left untouched."""

    def emit(name: str, **fields) -> None:
        log(name, host_utc=clock_utc(), host_monotonic=clock_mono(), clocks=CLOCK_NAMES, **fields)

    try:
        if not _ready_for_release(request, timeout_sec, emit, clock_utc):
            emit("device_recording_start", skipped=True, reason="already_recording", state="RECORDING")
            return {"skipped": True, "reason": "already_recording"}
        anchor = anchor_clock(request, probes, clock_utc, timeout_sec)
        emit("device_clock_anchor", **asdict(anchor))
        scheduled_unix, scheduled_uptime = anchor.requested_unix + lead_sec, anchor.requested_uptime + lead_sec
        try:
            ack = start_recording(request, scheduled_unix, scheduled_uptime, timeout_sec)
            verified, verified_utc = verify_recording(request, scheduled_unix, timeout_sec, verify_timeout_sec, clock_utc, sleep)
        except (AnchorError, LinkError):
            _cancel(request, timeout_sec, emit, clock_utc)
            raise
    except LinkError as exc:
        raise AnchorError(str(exc)) from exc
    emit("device_recording_start", skipped=False, status=ack.status_text, state=ack.state_name, flags=ack.flags,
         ack_unix=ack.unix_time, ack_uptime=ack.uptime_s, scheduled_unix=scheduled_unix, scheduled_uptime=scheduled_uptime,
         lead_sec=lead_sec, verified_state=verified.state_name, verified_host_utc=verified_utc)
    return {"skipped": False, "anchor": asdict(anchor), "ack_unix": ack.unix_time, "ack_uptime": ack.uptime_s,
            "scheduled_unix": scheduled_unix, "scheduled_uptime": scheduled_uptime, "verified_host_utc": verified_utc}
