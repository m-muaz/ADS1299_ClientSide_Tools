import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from app.bench.config import BenchConfig, resolve
from app.bench.core import (MAX_LOGGED_STREAM_ERRORS, NAMES, PREPARE, RECORDING, SCHEMA_VERSION, UNKNOWN, BenchContext,
                            BenchLog, LINK_EDGE_LIST, BOARD_EDGES, allowed_actions, check_link_edge, latest_row, level_for,
                            rate_per_sec, source_for)
from app.bench.relay import RelayFormatter
from app.bench.relay_socket import UdpSender
from app.bench.scanner import ScanEntry, Scanner
from app.devices import protocol
from app.devices.link import CLOCK_NAMES, DeviceLink, LinkError
from app.devices.packet_log import PacketLogWriter, PacketRx
from app.devices.sim import SimBoard, SimFaults
from app.eventlog.store import SessionStore
from app.signal_quality.config import QualityConfig
from app.signal_quality.display_filter import (DisplayError, DisplayFilter, DisplaySettings, PRE_ROLL_SEC, WINDOW_CHOICES_SEC,
                                               decimated_traces, rebuild)
from app.signal_quality import precheck
from app.signal_quality.impedance import ImpedanceConfig
from app.signal_quality.sweep import SweepError
from app.sync.clock_anchor import AnchorError, prepare_recording, query_state, step_to
from app.sync.device_sync import build_link
from app.signal_quality.monitor_config import StudyView
from app.signal_quality import precheck_io
from app.signal_quality.gate import GateError
from app.signal_quality.impedance_service import ImpedanceService
from app.signal_quality.monitor_service import MonitorService

SIM_PREFIX = "SIMULATED_"
OPEN_WAIT_SEC = 5.0
OPEN_POLL_SEC = 0.02
CMD_LOCK_WAIT_SEC = 15.0
STALE_POLLS = 3
RECORDING_ACTIONS = ("stop", "detach")


class BenchError(ValueError):
    pass


@dataclass
class Connection:
    entry: ScanEntry
    index: int
    started_utc: float
    link: DeviceLink | None = None
    monitor: MonitorService | None = None
    impedance: ImpedanceService | None = None
    writer: PacketLogWriter | None = None
    poll_stop: threading.Event = field(default_factory=threading.Event)
    poller: threading.Thread | None = None
    mtu: int | None = None
    packets: int = 0
    crc_fail: int = 0
    gaps: int = 0
    last_counter: int | None = None
    last_packet_mono: float | None = None
    latest: dict | None = None
    times: deque = field(default_factory=deque)

    def sweeping(self) -> bool:
        return self.impedance.state()["sweep"]["state"] == "running"


class BenchService:
    """Adapter for the device bench: one board connection at a time, every button routed through core.allowed_actions."""

    def __init__(self, cfg: BenchConfig, pv: StudyView, scanner: Scanner, session_dir: Path, *, simulated: bool,
                 sim_faults: SimFaults | None = None, packet_log: bool | None = None, participant_id: str | None = None,
                 clock_utc: Callable[[], float] = time.time,
                 clock_mono: Callable[[], float] = time.perf_counter, sleep: Callable[[float], None] = time.sleep):
        self.cfg, self.pv, self.scanner, self.simulated = cfg, pv, scanner, simulated
        self.session_dir = Path(session_dir)
        self._packet_log = cfg.packet_log if packet_log is None else packet_log
        self._utc, self._mono, self._sleep = clock_utc, clock_mono, sleep
        self._prefix = SIM_PREFIX if simulated else ""
        self._store = SessionStore(self.session_dir)
        self._ring = BenchLog(cfg.log_ring_lines)
        self._log_lock = threading.Lock()
        self._lock = threading.Lock()
        self._cmd_lock = threading.Lock()
        self._busy: str | None = None
        self._phase = "disconnected"
        self._scan = {"state": "idle", "entries": [], "selected": None, "scanned_host_utc": None, "error": None}
        self._conn: Connection | None = None
        self._board: dict = {"code": None, "pending": False, "pending_unix": None, "pending_uptime": None, "updated_mono": None}
        self._board_gen = 0
        self._link_error: str | None = None
        self._connections = 0
        self._records: list[float] = []
        self._closed_connections: list[dict] = []
        self._clear_ok = True
        self._ads_error_logged = False
        self._final_board: str | None = None
        quality = QualityConfig.from_mapping(pv.monitor.quality)
        self._fs, self._n_channels = quality.sample_rate_hz, quality.n_channels
        self._display_settings: DisplaySettings = cfg.display
        self._display: DisplayFilter | None = None
        self._raw_rows: deque = deque()
        self._filtered_rows: deque = deque()
        self._reset_display()
        self._exit_action: str | None = None
        self._done = False
        self._relay_enabled = cfg.relay.enabled
        self._relay_fmt = RelayFormatter()
        self._relay_sender = UdpSender(cfg.relay.host, cfg.relay.port)
        self._relay_sent = 0
        self._relay_errors = 0
        self._relay_error_streak = False
        self._relay_suspended: str | None = None
        self.role = pv.monitor.device
        self.target_prefix = pv.devices.roster[self.role].name_prefix or ""
        self.sim_board = SimBoard(self.role, clock=clock_utc, faults=sim_faults) if simulated else None
        try:
            self._participant_id = None if participant_id is None else precheck.validate_participant_id(participant_id)
        except precheck.PrecheckError as exc:
            raise BenchError(f"--participant-id: {exc}") from exc
        self._precheck_state: dict | None = None
        self._pointer = resolve(pv.impedance_precheck.pointer_path)
        self.log("bench_start", simulated=simulated, session_dir=str(self.session_dir), target_prefix=self.target_prefix)

    @property
    def log_file(self) -> Path:
        return self.session_dir / (self._prefix + "bench_log.jsonl")

    def log(self, name: str, /, **fields) -> dict:
        utc = fields.pop("host_utc", None)
        mono = fields.pop("host_monotonic", None)
        fields.pop("clocks", None)
        fields.pop("clock", None)
        with self._log_lock:
            row = self._ring.append(level_for(name), source_for(name), name, fields, self._utc() if utc is None else utc,
                                    self._mono() if mono is None else mono)
            self._store.append_jsonl(self.log_file.name, {
                "schema_version": SCHEMA_VERSION, "simulated": self.simulated, "seq": row["seq"], "host_utc": row["host_utc"],
                "host_monotonic": row["host_monotonic"], "clocks": CLOCK_NAMES, "level": row["level"], "source": row["source"],
                "event": name, "message": row["message"], "fields": fields})
        return row

    def log_since(self, seq: int) -> dict:
        with self._log_lock:
            return {"rows": self._ring.since(seq), "last_seq": self._ring.last_seq}

    @contextmanager
    def _command(self, name: str) -> Iterator[None]:
        if not self._cmd_lock.acquire(blocking=False):
            raise BenchError(f"busy: {self._busy}")
        with self._lock:
            self._busy = name
        try:
            yield
        except BenchError as exc:
            self.log("command_refused", command=name, reason=str(exc))
            raise
        except (AnchorError, LinkError, SweepError, GateError) as exc:
            self.log("command_failed", command=name, error=str(exc))
            raise BenchError(str(exc)) from exc
        finally:
            with self._lock:
                self._busy = None
            self._cmd_lock.release()

    def _set_phase(self, dst: str) -> None:
        with self._lock:
            try:
                check_link_edge(self._phase, dst)
            except AssertionError as exc:
                self.log("app_error", error=str(exc))
            self._phase = dst

    def _context(self, busy: str | None) -> tuple[BenchContext, str]:
        with self._lock:
            conn, phase, board = self._conn, self._phase, dict(self._board)
            selected, updated = self._scan["selected"] is not None, board["updated_mono"]
        running, clear_ok = False, True
        if conn is not None and conn.impedance is not None:
            imp = conn.impedance.state()
            running, clear_ok = imp["sweep"]["state"] == "running", imp["clear_ok"]
        stale = updated is None or phase == "lost" or (busy is None and not running and self._mono() - updated > STALE_POLLS * self.cfg.state_poll_sec)
        code = None if stale else board["code"]
        ctx = BenchContext(phase, selected, code, bool(board["pending"]) and code is not None, running, clear_ok, busy)
        return ctx, UNKNOWN if code is None else NAMES[code]

    def _require(self, action: str) -> None:
        ctx, _ = self._context(None)
        result = allowed_actions(ctx)[action]
        if not result.enabled:
            raise BenchError(result.reason)

    def _apply_board(self, ack: protocol.SessionAck, source: str, gen: int | None = None) -> None:
        pending = bool(ack.flags & protocol.SESSION_FLAG_SCHEDULED) and ack.state == PREPARE
        with self._lock:
            if gen is not None and gen != self._board_gen:
                return
            changed = (self._board["code"], self._board["pending"]) != (ack.state, pending)
            self._board = {"code": ack.state, "pending": pending, "pending_unix": ack.unix_time if pending else None,
                           "pending_uptime": ack.uptime_s if pending else None, "updated_mono": self._mono(),
                           "leadoff_active": ack.leadoff_active, "ads_file_error": ack.ads_file_error}
            if source != "query":
                self._board_gen += 1
        if changed or source != "query":
            self.log("board_state", state=ack.state_name, source=source, changed=changed, pending_start=pending,
                     leadoff_active=ack.leadoff_active, ads_file_error=ack.ads_file_error)
        if ack.ads_file_error and not self._ads_error_logged:
            self._ads_error_logged = True
            self.log("board_ads_file_error", note="the board reports an ADS data file error; the SD recording may be incomplete")

    def _refresh_board(self, conn: Connection, source: str = "command") -> protocol.SessionAck:
        ack = query_state(conn.link.request_timed, self.cfg.command_timeout_sec)
        self._apply_board(ack, source)
        return ack

    def _emit(self, name: str, /, **fields) -> None:
        self.log(name, host_utc=self._utc(), host_monotonic=self._mono(), **fields)

    def _need_conn(self) -> Connection:
        conn = self._conn
        if conn is None or conn.link is None:
            raise BenchError("not connected")
        return conn

    def scan(self) -> dict:
        with self._command("scan"):
            self._require("scan")
            was_idle = self._phase == "disconnected"
            if was_idle:
                self._set_phase("scanning")
            with self._lock:
                self._scan.update(state="scanning", error=None)
            self.log("scan_start", timeout_sec=self.cfg.scan_timeout_sec)
            try:
                entries = self.scanner.scan(self.cfg.scan_timeout_sec)
            except Exception as exc:
                with self._lock:
                    self._scan.update(state="error", error=repr(exc))
                self.log("scan_error", error=repr(exc))
                raise BenchError(f"scan failed: {exc!r}") from exc
            finally:
                if was_idle:
                    self._set_phase("disconnected")
            with self._lock:
                keep = self._scan["selected"] if any(e.address == self._scan["selected"] for e in entries) else None
                self._scan.update(state="idle", entries=entries, selected=keep, scanned_host_utc=self._utc())
            self.log("scan_result", n=len(entries), entries=[e.as_dict() for e in entries])
            return {"ok": True, "entries": [e.as_dict() for e in entries]}

    def select(self, address: str) -> dict:
        with self._lock:
            idle = self._phase in ("disconnected", "lost")
            entry = next((e for e in self._scan["entries"] if e.address == address), None)
            if not idle or entry is None:
                reason = "disconnect first" if not idle else f"unknown address {address!r}"
            else:
                reason = None
                self._scan["selected"] = address
        if reason:
            raise BenchError(reason)
        self.log("device_selected", name=entry.name, address=address, target=entry.target)
        return {"ok": True}

    def _selected_entry(self) -> ScanEntry:
        with self._lock:
            return next(e for e in self._scan["entries"] if e.address == self._scan["selected"])

    def connect(self) -> dict:
        with self._command("connect"):
            self._require("connect")
            entry = self._selected_entry()
            device = self.scanner.device_for(entry.address)
            if not self.simulated and device is None:
                raise BenchError("device is not in the last scan: rescan, then connect")
            if self._conn is not None:
                self._teardown(self._conn, stop_stream=False)
            self._set_phase("connecting")
            self._link_error = None
            self._connections += 1
            self.log("connect_start", name=entry.name, address=entry.address, connection=self._connections)
            conn = Connection(entry, self._connections, self._utc())
            self._conn = conn
            try:
                self._open(conn, device)
            except Exception as exc:
                text = str(exc) if isinstance(exc, (BenchError, LinkError, AnchorError)) else f"{type(exc).__name__}: {exc}"
                self._link_error = text
                self.log("device_link_error", error=text)
                self._teardown(conn, stop_stream=True)
                raise BenchError(f"connect failed: {text}") from exc
            return {"ok": True}

    def _reset_display(self) -> None:
        with self._lock:
            self._display = DisplayFilter(self._display_settings, self._fs, self._n_channels)
            self._raw_rows = deque(maxlen=round((WINDOW_CHOICES_SEC[-1] + PRE_ROLL_SEC) * self._fs))
            self._filtered_rows = deque(maxlen=round(WINDOW_CHOICES_SEC[-1] * self._fs))

    def _push_display(self, payload: bytes, uv_per_count: float) -> None:
        parsed = protocol.parse_ads_packet(payload)
        if parsed is None:
            return
        rows = [tuple(v * uv_per_count for v in sample) for sample in parsed[1]]
        self._raw_rows.extend(rows)
        self._filtered_rows.extend(self._display.process_block(rows))

    def set_display(self, body: dict) -> dict:
        try:
            settings = DisplaySettings(notch_hz=body.get("notch_hz"), band=body.get("band"), window_sec=body.get("window_sec"))
        except DisplayError as exc:
            raise BenchError(str(exc)) from exc
        with self._lock:
            self._display_settings = settings
            self._display, filtered = rebuild(settings, self._fs, self._n_channels, list(self._raw_rows))
            self._filtered_rows = deque(filtered, maxlen=self._filtered_rows.maxlen)
        self.log("display_settings", **settings.as_dict())
        return {"ok": True, "settings": settings.as_dict()}

    def _display_state(self, connected: bool) -> dict:
        with self._lock:
            settings = self._display_settings
            rows = list(self._filtered_rows) if connected else []
        stride, pairs, traces = decimated_traces(rows, self._n_channels, settings.window_sec, self._fs) if connected else (1, False, [])
        return {"settings": {**settings.as_dict(), "sample_rate_hz": self._fs}, "stride": stride, "pairs": pairs, "traces": traces}

    def _open(self, conn: Connection, device) -> None:
        pv, cfg = self.pv, self.cfg
        self._reset_display()
        with self._lock:
            self._relay_fmt.reset()
            self._relay_suspended = None
        if self._packet_log:
            path = self.session_dir / f"{self._prefix}ble_packets_{conn.index}.bin"
            conn.writer = PacketLogWriter(path, self.role, self.simulated, self._utc, self._mono)
        monitor = MonitorService(replace(pv.monitor, log_signal_quality=True), self._store, self.log, self.simulated, conn.writer, self._utc, self._mono)
        conn.monitor = monitor
        link = build_link("sim" if self.simulated else "real", self.role, self._sink(conn), self._link_log, device=device,
                          board=self.sim_board, clock=self._utc, verbose_steps=True, query_timeout_sec=cfg.command_timeout_sec)
        conn.link = link
        monitor.set_link_state(lambda: link.state)
        icfg = ImpedanceConfig.from_mapping(pv.monitor.impedance)
        conn.impedance = ImpedanceService(pv.monitor, icfg, monitor.quality_cfg.uv_per_count, monitor, link.request, self._store,
                                          self.log, self.simulated, self._utc, self._mono, on_complete=self._precheck_saver(conn))
        monitor.attach(conn.impedance, None)
        record = link.start()
        if record.result != "ok":
            raise BenchError(record.detail)
        deadline = self._mono() + OPEN_WAIT_SEC
        while link.state != "open":
            if self._mono() > deadline:
                raise BenchError(f"link did not reach the streaming state (state {link.state})")
            self._sleep(OPEN_POLL_SEC)
        try:
            self._refresh_board(conn, "query")
        except (AnchorError, LinkError) as exc:
            self.log("state_poll_failed", error=str(exc))
        conn.poller = threading.Thread(target=self._poll_loop, args=(conn,), name="bench-poll", daemon=True)
        conn.poller.start()

    def _link_log(self, name: str, /, **fields) -> None:
        conn = self._conn
        if name == "device_link_step" and conn is not None:
            if fields.get("step") == "mtu":
                conn.mtu = fields.get("mtu_size")
            if fields.get("step") == "sync" and fields.get("result") == "ok":
                self._set_phase("connected")
        elif name == "device_link_open" and conn is not None:
            conn.mtu = fields.get("mtu_size", conn.mtu)
            self._set_phase("streaming")
        elif name == "device_link_lost" and conn is not None and not conn.poll_stop.is_set():
            self._set_phase("lost")
            self._link_error = "link lost"
        elif name == "device_link_error":
            self._link_error = str(fields.get("error"))
        self.log(name, **fields)

    def _sink(self, conn: Connection) -> Callable[[PacketRx], None]:
        def tap(rx: PacketRx) -> None:
            conn.monitor.feed(rx)
            row = latest_row(rx.payload, conn.monitor.quality_cfg.uv_per_count)
            event = None
            with self._lock:
                conn.packets += 1
                conn.last_packet_mono = rx.host_monotonic
                conn.times.append(rx.host_monotonic)
                while conn.times and conn.times[0] < rx.host_monotonic - 2 * self.cfg.rate_window_sec:
                    conn.times.popleft()
                if row is None:
                    conn.crc_fail += 1
                    if conn.crc_fail <= MAX_LOGGED_STREAM_ERRORS:
                        event = ("stream_crc_fail", {"payload_len": len(rx.payload), "n": conn.crc_fail})
                else:
                    if conn.last_counter is not None and row["counter"] != conn.last_counter + 1:
                        conn.gaps += 1
                        if conn.gaps <= MAX_LOGGED_STREAM_ERRORS:
                            event = ("stream_gap", {"expected": conn.last_counter + 1, "got": row["counter"], "n": conn.gaps})
                    conn.last_counter = row["counter"]
                    conn.latest = {**row, "host_utc": rx.host_utc}
                    self._push_display(rx.payload, conn.monitor.quality_cfg.uv_per_count)
            if row is not None:
                self._relay_block(conn, rx.payload)
            if event is not None:
                self.log(event[0], **event[1])

        return tap

    def _relay_block(self, conn: Connection, payload: bytes) -> None:
        with self._lock:
            enabled, leadoff = self._relay_enabled, bool(self._board.get("leadoff_active"))
        if not enabled:
            self._relay_fmt.drop()
            self._relay_suspended = None
            return
        if conn.sweeping():
            hold = "sweep"
        elif leadoff:
            hold = "lead-off"
        else:
            hold = None
        self._relay_suspended = hold
        if hold is not None:
            self._relay_fmt.drop()
            return
        parsed = protocol.parse_ads_packet(payload)
        if parsed is None:
            return
        _, samples, stamps = parsed
        for datagram in self._relay_fmt.push_block(samples, stamps):
            self._relay_send(datagram)

    def _relay_send(self, datagram: bytes) -> None:
        try:
            self._relay_sender.send(datagram)
        except OSError as exc:
            with self._lock:
                self._relay_errors += 1
                first = not self._relay_error_streak
                self._relay_error_streak = True
            if first:
                self.log("relay_error", error=repr(exc), host=self.cfg.relay.host, port=self.cfg.relay.port)
            return
        with self._lock:
            self._relay_sent += 1
            self._relay_error_streak = False

    def set_relay(self, body: dict) -> dict:
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise BenchError("relay: enabled must be true or false")
        with self._lock:
            changed = self._relay_enabled != enabled
            self._relay_enabled = enabled
        if changed:
            self.log("relay_enabled" if enabled else "relay_disabled", host=self.cfg.relay.host, port=self.cfg.relay.port)
        return {"ok": True, "relay": self._relay_state()}

    def _relay_state(self) -> dict:
        with self._lock:
            return {"enabled": self._relay_enabled, "host": self.cfg.relay.host, "port": self.cfg.relay.port,
                    "sent": self._relay_sent, "errors": self._relay_errors, "suspended_reason": self._relay_suspended}

    def _stats(self, conn: Connection) -> dict:
        now = self._mono()
        with self._lock:
            since = None if conn.last_packet_mono is None else now - conn.last_packet_mono
            return {"packets": conn.packets, "rate_pps": rate_per_sec(list(conn.times), now, self.cfg.rate_window_sec),
                    "crc_fail": conn.crc_fail, "gaps": conn.gaps, "blocks_dropped": conn.link.blocks_dropped if conn.link else 0,
                    "last_counter": conn.last_counter, "since_last_packet_sec": since}

    def _poll_loop(self, conn: Connection) -> None:
        last_stats = self._mono()
        while not conn.poll_stop.wait(self.cfg.state_poll_sec):
            if conn.link.state != "open":
                return
            if self._mono() - last_stats >= self.cfg.stats_log_sec:
                last_stats = self._mono()
                self.log("stream_stats", **self._stats(conn))
            if self._busy is not None or conn.sweeping():
                continue
            with self._lock:
                gen = self._board_gen
            try:
                ack = query_state(conn.link.request_timed, self.cfg.command_timeout_sec)
            except (AnchorError, LinkError) as exc:
                self.log("state_poll_failed", error=str(exc))
                continue
            self._apply_board(ack, "query", gen)

    def _step(self, action: str, target: int) -> dict:
        with self._command(action):
            conn = self._need_conn()
            self._refresh_board(conn)
            self._require(action)
            step_to(conn.link.request_timed, target, self.cfg.command_timeout_sec, self._emit, self._utc)
            ack = self._refresh_board(conn)
            if action == "stop":
                self.log("session_stop")
            return {"ok": True, "board": ack.state_name}

    def _confirm_cleared(self, conn: Connection) -> None:
        if not conn.impedance.ensure_clear("impedance_leadoff_cleared"):
            raise BenchError("lead-off injection could not be confirmed cleared; not recording")

    def back(self) -> dict:
        return self._step("back", PREPARE)

    def stop(self) -> dict:
        return self._step("stop", PREPARE)

    def record(self, confirm: bool) -> dict:
        if not confirm:
            self.log("command_refused", command="record", reason="confirmation missing")
            raise BenchError("RECORDING writes to the SD card: confirmation required")
        with self._command("record"):
            conn = self._need_conn()
            self._refresh_board(conn)
            self._require("record")
            self._confirm_cleared(conn)
            with self._lock:
                self._records.append(self._utc())
            self.log("record_confirmed")
            anchor = self.pv.monitor.clock_anchor
            try:
                info = prepare_recording(conn.link.request_timed, anchor["probes"], self.cfg.command_timeout_sec, anchor["start_lead_sec"],
                                         anchor["verify_timeout_sec"], self._utc, self._mono, self._sleep, self.log)
            finally:
                try:
                    self._refresh_board(conn)
                except (AnchorError, LinkError):
                    pass
            return {"ok": True, "board": "RECORDING", "scheduled_unix": info.get("scheduled_unix")}

    def detach(self) -> dict:
        with self._command("detach"):
            conn = self._need_conn()
            self._refresh_board(conn)
            self._require("detach")
            self.log("session_detach", note="the board keeps recording to SD after the link closes")
            self._teardown(conn, stop_stream=False)
            return {"ok": True}

    def disconnect(self, recording_action: str | None = None) -> dict:
        with self._command("disconnect"):
            self._require("disconnect")
            conn = self._need_conn()
            ctx, _ = self._context(None)
            needs_choice = allowed_actions(ctx)["disconnect"].needs_choice
            stop_stream = True
            if needs_choice:
                if recording_action not in RECORDING_ACTIONS:
                    raise BenchError("board is RECORDING: choose stop or detach")
                self.log("disconnect_choice", recording_action=recording_action)
                if recording_action == "stop":
                    self._apply_board(step_to(conn.link.request_timed, PREPARE, self.cfg.command_timeout_sec, self._emit, self._utc), "stop")
                    self.log("session_stop")
                else:
                    self.log("session_detach", note="the board keeps recording to SD after the link closes")
                    stop_stream = False
            self._teardown(conn, stop_stream=stop_stream)
            return {"ok": True}

    def sweep_start(self, repeat: bool, until_stopped: bool) -> dict:
        with self._command("sweep"):
            conn = self._need_conn()
            self._refresh_board(conn)
            self._require("monitor" if until_stopped else "impedance")
            conn.impedance.start(repeat or until_stopped, stop_on_pass=not until_stopped)
            return {"ok": True}

    def sweep_stop(self) -> dict:
        with self._command("sweep_stop"):
            conn = self._need_conn()
            self._require("sweep_stop")
            conn.impedance.stop()
            return {"ok": True}

    def set_participant(self, body: dict) -> dict:
        try:
            value = precheck.validate_participant_id(body.get("participant_id", ""))
        except precheck.PrecheckError as exc:
            raise BenchError(str(exc)) from exc
        with self._lock:
            self._participant_id = value
        self.log("participant_set", participant_id=value)
        return {"ok": True, "participant_id": value}

    def _precheck_saver(self, conn: Connection) -> Callable[[dict], None]:
        def save(record: dict) -> None:
            now = self._utc()
            with self._lock:
                participant = self._participant_id
            full = {**record, "participant_id": participant, "saved_host_utc": now, "bench_session_dir": str(self.session_dir),
                    "connection": conn.index, "board": {"name": conn.entry.name, "address": conn.entry.address}}
            path = precheck_io.save(full, self.session_dir, self._pointer, self.simulated, now)
            with self._lock:
                self._precheck_state = {"saved_host_utc": now, "path": str(path), "passed": full["passed"], "sweep_id": full["sweep_id"],
                                        "participant_id": participant}
            self.log("impedance_precheck_saved", path=str(path), pointer=str(self._pointer), sweep_id=full["sweep_id"],
                     passed=full["passed"], simulated=self.simulated, participant_id=participant)
        return save

    def _teardown(self, conn: Connection, stop_stream: bool) -> None:
        conn.poll_stop.set()
        try:
            if conn.impedance is not None and conn.link is not None:
                conn.impedance.shutdown()
                self._clear_ok = conn.impedance.state()["clear_ok"]
        except Exception as exc:
            self.log("app_error", error=f"impedance shutdown: {exc!r}")
        if conn.poller is not None and conn.poller is not threading.current_thread():
            conn.poller.join(timeout=self.cfg.command_timeout_sec + 2)
        if conn.link is not None:
            conn.link.stop(stop_stream)
        if conn.writer is not None:
            conn.writer.close()
        with self._lock:
            stats = {"name": conn.entry.name, "address": conn.entry.address, "mtu": conn.mtu, "started_host_utc": conn.started_utc,
                     "closed_host_utc": self._utc(), "packets": conn.packets, "crc_fail": conn.crc_fail, "gaps": conn.gaps}
            self._closed_connections.append(stats)
            self._conn = None
            self._relay_suspended = None
            self._final_board = NAMES.get(self._board["code"])
            self._board = {"code": None, "pending": False, "pending_unix": None, "pending_uptime": None, "updated_mono": None,
                           "leadoff_active": None, "ads_file_error": False}
            self._board_gen += 1
        self._set_phase("disconnected")

    def state(self) -> dict:
        busy = self._busy
        ctx, board_name = self._context(busy)
        with self._lock:
            conn, phase, scan, link_error = self._conn, self._phase, dict(self._scan), self._link_error
            board = dict(self._board)
            entries = [e.as_dict() for e in scan["entries"]]
            selected = next((e for e in scan["entries"] if e.address == scan["selected"]), None)
        stats = self._stats(conn) if conn is not None and conn.link is not None else None
        signal = conn.monitor.state() if conn is not None and conn.monitor is not None else None
        display = self._display_state(conn is not None and conn.link is not None)
        link = {"phase": phase, "name": conn.entry.name if conn else None, "address": conn.entry.address if conn else None,
                "mtu": conn.mtu if conn else None, "packets": 0, "rate_pps": 0.0, "crc_fail": 0, "gaps": 0, "blocks_dropped": 0,
                "last_counter": None, "since_last_packet_sec": None, "error": link_error}
        if stats:
            link.update(stats)
        age = None if board["updated_mono"] is None else self._mono() - board["updated_mono"]
        with self._lock:
            latest = conn.latest if conn else None
        return {
            "schema_version": SCHEMA_VERSION, "simulated": self.simulated, "session_dir": str(self.session_dir),
            "log_file": str(self.log_file), "busy": busy, "link": link,
            "scan": {"state": scan["state"], "entries": entries, "selected": scan["selected"], "target_prefix": self.target_prefix,
                     "scanned_host_utc": scan["scanned_host_utc"], "error": scan["error"]},
            "board": {"state": board_name, "code": ctx.board, "pending_start": ctx.pending, "pending_unix": board["pending_unix"],
                      "pending_uptime": board["pending_uptime"], "age_sec": age,
                      "leadoff_active": board.get("leadoff_active"), "ads_file_error": board.get("ads_file_error", False)},
            "actions": {name: action.as_dict() for name, action in allowed_actions(ctx).items()},
            "diagram": {"link_edges": [list(e) for e in LINK_EDGE_LIST], "board_edges": list(BOARD_EDGES)},
            "latest": latest, "signal": signal, "display": display, "relay": self._relay_state(),
            "participant_id": self._participant_id, "precheck": self._precheck_state,
            "flags_hint": f"--device-mac {selected.address}" if selected is not None else None}

    def shutdown(self, recording_action: str | None = None) -> None:
        with self._lock:
            if self._done:
                return
            self._done = True
        locked = self._cmd_lock.acquire(timeout=CMD_LOCK_WAIT_SEC)
        try:
            conn = self._conn
            if conn is not None:
                recording = self._phase == "streaming" and self._board["code"] == RECORDING
                if recording:
                    self._exit_action = recording_action or self.cfg.exit_action_if_recording
                    if self._exit_action == "stop":
                        try:
                            ack = step_to(conn.link.request_timed, PREPARE, self.cfg.command_timeout_sec, self._emit, self._utc)
                            self._apply_board(ack, "command")
                            self.log("session_stop")
                        except (AnchorError, LinkError) as exc:
                            self.log("command_failed", command="shutdown_stop", error=str(exc))
                    else:
                        self.log("session_detach", note="the board keeps recording to SD after the link closes")
                self._teardown(conn, stop_stream=self._exit_action != "detach")
            self._write_summary()
            self._relay_sender.close()
        finally:
            if locked:
                self._cmd_lock.release()

    def _write_summary(self) -> None:
        with self._lock:
            summary = {"schema_version": SCHEMA_VERSION, "simulated": self.simulated, "connections": list(self._closed_connections),
                       "record_confirmations": {"count": len(self._records), "host_utc": list(self._records)},
                       "final_board_state": self._final_board,
                       "exit_action": self._exit_action, "leadoff_clear_ok": self._clear_ok}
        if self.sim_board is not None:
            summary["sim_command_log"] = [frame.hex() for frame in self.sim_board.command_log]
        self._store.write_json(self._prefix + "bench_summary.json", summary)
        self.log("bench_exit", exit_action=self._exit_action)
