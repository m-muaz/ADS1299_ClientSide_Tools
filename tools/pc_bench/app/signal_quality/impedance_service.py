import threading
import time
from collections.abc import Callable
from dataclasses import asdict

from app.devices import protocol
from app.devices.link import CLOCK_NAMES, LinkError
from app.signal_quality import precheck
from app.signal_quality.impedance import (AMBER, BIAS_REASON, GREEN, NO_DATA, NOT_MEASURABLE, OPEN, RED, SAMPLE_RATE_HZ, SCHEMA_VERSION,
                                          TONE_HZ, LOFF_DEFAULT, ImpedanceConfig, SweepResult)
from app.signal_quality.sweep import SweepError, run_sweep
from app.signal_quality.gate import HARD, GateError

Request = Callable[[bytes, Callable[[bytes], bool], float], bytes]
META_VERDICT = {GREEN: "GOOD", AMBER: "WARN", RED: "FAIL", OPEN: "OPEN"}


class LinkSweepTransport:
    """SweepTransport over the single device link and the monitor's capture buffer."""

    def __init__(self, request: Request, monitor, cfg: ImpedanceConfig):
        self._request, self._monitor, self._cfg = request, monitor, cfg

    def _send(self, frame: bytes, accept: Callable[[bytes], bool]) -> bytes:
        try:
            return self._request(frame, accept, self._cfg.command_timeout_sec)
        except LinkError as exc:
            raise SweepError(f"{exc} (firmware without session-state/lead-off support, or link lost)") from exc

    def _query_session(self) -> protocol.SessionAck:
        ack = protocol.decode_session_ack(self._send(
            protocol.encode_session_query(), lambda d: len(d) >= protocol.SESSION_STATE_ACK_SIZE and d[0] == protocol.CMD_SESSION_STATE))
        if ack is None or ack.status != protocol.SESSION_STATUS_OK:
            raise SweepError(f"session-state query failed: {ack.status_text if ack else 'malformed reply'}")
        return ack

    def query_state(self) -> int:
        return self._query_session().state

    def query_leadoff(self) -> bool:
        return self._query_session().leadoff_active

    def apply(self, loff: int, sensp: int, sensn: int, config4: int) -> protocol.LeadoffAck:
        reply = self._send(protocol.encode_leadoff(loff, sensp, sensn, config4),
                           lambda d: len(d) >= protocol.LEADOFF_ACK_MIN_SIZE and d[0] == protocol.CMD_LEADOFF)
        ack = protocol.decode_leadoff_ack(reply)
        if ack is None:
            raise SweepError("malformed lead-off ACK")
        self._monitor.reset_capture()
        return ack

    def meta_impedance(self, channel: int, verdict: str, current_na: int, impedance_ohm: float) -> int:
        """CMD_META_IMPEDANCE: one meta.txt line on the board's SD card; returns the ACK status."""
        frame = protocol.encode_meta_impedance(protocol.META_SOURCE_MANUAL, channel, protocol.META_VERDICTS[verdict], current_na, impedance_ohm)
        status = protocol.decode_meta_impedance_ack(self._send(frame, lambda d: len(d) >= protocol.META_IMPEDANCE_ACK_SIZE
                                                               and d[0] == protocol.CMD_META_IMPEDANCE))
        if status is None:
            raise SweepError("malformed CMD_META_IMPEDANCE ACK")
        return status

    def collect(self, n_samples: int) -> list[list[int]]:
        return self._monitor.collect(n_samples, n_samples / SAMPLE_RATE_HZ * 3 + self._cfg.command_timeout_sec)


class ImpedanceService:
    """Study adapter: stage machine, sweep thread, operator-facing state. Lock order: monitor lock, then this lock."""

    def __init__(self, mcfg, icfg: ImpedanceConfig, uv_per_count: float, monitor, request: Request, store,
                 log: Callable[..., None], simulated: bool, clock_utc: Callable[[], float] = time.time,
                 clock_mono: Callable[[], float] = time.perf_counter, *, precheck: dict | None = None,
                 sweeps_allowed: bool = True, on_complete: Callable[[dict], None] | None = None,
                 precheck_max_age_sec: float = 1800.0):
        self._mcfg, self.cfg, self._uv = mcfg, icfg, uv_per_count
        self._monitor, self._request, self._store, self._log = monitor, request, store, log
        self.simulated = simulated
        self._utc, self._mono = clock_utc, clock_mono
        self._precheck = precheck
        self._sweeps_allowed = sweeps_allowed
        self._on_complete = on_complete
        self._precheck_max_age_sec = precheck_max_age_sec
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stage = "impedance"
        self._sweep = {"state": "idle", "sweep_id": None, "done": 0, "total": 0, "repeat": False, "error": None}
        self._result: SweepResult | None = None
        self._finished_utc: float | None = None
        self._n_sweeps = 0
        self._clear_ok = True
        self._releasing = False
        self._already_recording = False
        self._overridden = False
        self._override_reason = ""

    def _emit(self, name: str, **fields) -> None:
        self._log(name, host_utc=self._utc(), host_monotonic=self._mono(), clocks=CLOCK_NAMES, **fields)

    def _transport(self) -> LinkSweepTransport:
        return LinkSweepTransport(self._request, self._monitor, self.cfg)

    def begin(self) -> None:
        try:
            state = self._transport().query_state()
        except SweepError:
            return
        if state == protocol.SESSION_RECORDING:
            with self._lock:
                self._already_recording = True
                self.stage = "quality"
            self._monitor.note_impedance_skipped("already_recording", protocol.SESSION_STATE_NAMES[state])
        if self._precheck is not None and not self._sweeps_allowed:
            self._accept_precheck()

    def _passed(self) -> bool:
        if self._result is not None:
            return bool(self._result.passed)
        return self._precheck is not None and bool(self._precheck["passed"])

    def _blocking(self) -> list[str] | None:
        if self._result is not None:
            return list(self._result.blocking)
        return None if self._precheck is None else list(self._precheck["blocking"])

    def _basis(self) -> str | None:
        if self._result is not None:
            return "sweep"
        if self._monitor.impedance_skip is not None:
            return "skipped"
        return "precheck" if self._precheck is not None else None

    def _check_precheck_age(self) -> None:
        age = self._utc() - self._precheck["finished_host_utc"]
        if age < 0 or age > self._precheck_max_age_sec:
            raise GateError(f"bench pre-check is older than {self._precheck_max_age_sec / 60:g} min: measure again")

    def _accept_precheck(self) -> None:
        with self._lock:
            if self.stage != "impedance":
                return
            try:
                self._check_precheck_age()
            except GateError:
                return
            self.stage = "quality"
            passed, blocking = self._passed(), self._blocking()
        self._emit("impedance_continue", override=False, reason="", passed=passed, blocking=blocking, stage_from="impedance",
                   stage_to="quality", basis="precheck", auto=True)

    def start(self, repeat: bool, stop_on_pass: bool = True) -> None:
        if self._monitor.release_info is not None or self._releasing:
            raise GateError("impedance check is pre-session only")
        if not self._sweeps_allowed:
            raise GateError("sweeps are disabled (--no-impedance); the bench pre-check is used")
        with self._lock:
            if self._sweep["state"] == "running":
                raise GateError("a sweep is already running")
            if self._already_recording:
                raise GateError("impedance check skipped: the board is already RECORDING")
            self.stage = "impedance"
            self._stop.clear()
            self._sweep = {"state": "running", "sweep_id": None, "done": 0, "total": 0, "repeat": repeat, "error": None}
            self._thread = threading.Thread(target=self._loop, args=(repeat, stop_on_pass), name="impedance-sweep", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self, repeat: bool, stop_on_pass: bool) -> None:
        final = "done"
        error = None
        last_complete = None
        try:
            while True:
                result = self._one_sweep(repeat)
                if result.started and result.error is None and not result.aborted:
                    last_complete = result
                if result.aborted:
                    final = "aborted"
                if result.error:
                    final, error = "error", result.error
                if not repeat or (stop_on_pass and result.passed) or result.error or result.aborted or self._stop.is_set():
                    break
        except Exception as exc:
            final, error = "error", f"{type(exc).__name__}: {exc}"
            self._emit("impedance_sweep_failed", error=error)
        if last_complete is not None:
            self._write_meta(last_complete)
        with self._lock:
            self._sweep.update(state=final, error=error)

    def _one_sweep(self, repeat: bool) -> SweepResult:
        with self._lock:
            self._n_sweeps += 1
            sweep_id = self._n_sweeps
            self._sweep.update(sweep_id=sweep_id, done=0, total=0, error=None)
        started_at = self._mono()
        cfg = self.cfg

        def progress(event: str, info: dict) -> None:
            if event == "start":
                window = self._monitor.begin_sweep(sweep_id)
                with self._lock:
                    self._clear_ok = False
                    self._sweep["total"] = info["total"]
                self._emit("impedance_sweep_start", sweep_id=sweep_id, repeat=repeat, current=cfg.current, tone_hz=TONE_HZ,
                           window_sec=cfg.window_sec, settle_sec=cfg.settle_sec, channels=list(cfg.channels),
                           reference_channel=cfg.reference_channel, board_session_state=info["board_state"],
                           last_counter_before=window["last_counter_before"])
            elif event == "pass":
                with self._lock:
                    self._sweep["done"] = info["done"]
            elif event == "leadoff_flag":
                self._emit("impedance_leadoff_flag", sweep_id=sweep_id, label=info["label"], leadoff_active=info["leadoff_active"],
                           error=info["error"], simulated=self.simulated)
            elif event == "cleared":
                ack = info["ack"]
                with self._lock:
                    self._clear_ok = info["clear_ok"]
                self._emit("impedance_leadoff_cleared", sweep_id=sweep_id, status=ack.status if ack else None,
                           sensp=ack.sensp if ack else None, sensn=ack.sensn if ack else None, clear_ok=info["clear_ok"])
                self._monitor.end_sweep(self._mono())

        result = run_sweep(self._transport(), cfg, self._stop.is_set, progress, sweep_id=sweep_id,
                           required_channels=self._mcfg.required_channels, uv_per_count=self._uv)
        if not result.started:
            self._emit("impedance_sweep_refused", sweep_id=sweep_id, error=result.error)
            return result
        readings = [{"id": r.id, "kohm": r.kohm, "status": r.status, "railed": r.railed} for r in result.readings]
        self._emit("impedance_sweep_end", sweep_id=sweep_id, ok=result.error is None and not result.aborted, incomplete=result.incomplete,
                   error=result.error, passed=result.passed, blocking=list(result.blocking), readings=readings,
                   duration_sec=self._mono() - started_at)
        self._store.append_jsonl(("SIMULATED_" if self.simulated else "") + "impedance_sweeps.jsonl", {
            "schema_version": SCHEMA_VERSION, "simulated": self.simulated, "sweep_id": sweep_id, "host_utc": self._utc(),
            "host_monotonic": self._mono(), "config": {"current": cfg.current, "current_a": cfg.current_a, "tone_hz": TONE_HZ,
                                                       "series_ohm": cfg.series_ohm, "window_samples": cfg.window_samples,
                                                       "settle_samples": cfg.settle_samples, "green_max_kohm": cfg.green_max_kohm,
                                                       "amber_max_kohm": cfg.amber_max_kohm},
            "board_session_state": result.board_state,
            "readings": [{k: v for k, v in asdict(r).items() if k != "side"} for r in result.readings],
            "passed": result.passed, "blocking": list(result.blocking), "incomplete": result.incomplete, "error": result.error,
            "clear_ok": result.clear_ok})
        with self._lock:
            self._result, self._finished_utc = result, self._utc()
        self._offer_precheck(result)
        return result

    def _write_meta(self, result: SweepResult) -> None:
        """Copy the last completed sweep of a run into the board's meta.txt (0x09); best effort, stops at the first failure."""
        transport, current_na, written = self._transport(), round(self.cfg.current_a * 1e9), 0
        for r in result.readings:
            if r.status not in META_VERDICT:
                continue
            channel = protocol.META_CHANNEL_REF if r.kind == "reference" else r.channel
            try:
                status = transport.meta_impedance(channel, META_VERDICT[r.status], current_na, -1.0 if r.railed else r.kohm * 1000.0)
            except SweepError as exc:
                self._emit("impedance_meta_failed", sweep_id=result.sweep_id, electrode=r.id, error=str(exc))
                return
            if status != protocol.META_STATUS_OK:
                self._emit("impedance_meta_failed", sweep_id=result.sweep_id, electrode=r.id,
                           error=protocol.META_STATUS_TEXT.get(status, f"status {status}"))
                return
            written += 1
        self._emit("impedance_meta_written", sweep_id=result.sweep_id, n=written, source="manual")

    def _offer_precheck(self, result: SweepResult) -> None:
        if self._on_complete is None:
            return
        qualifies = result.started and result.error is None and not result.aborted and not result.incomplete and result.clear_ok
        if not qualifies:
            self._emit("impedance_precheck_not_saved", sweep_id=result.sweep_id, aborted=result.aborted, incomplete=result.incomplete,
                       error=result.error, clear_ok=result.clear_ok)
            return
        record = precheck.build_record(result, self._electrodes(result), self.cfg, self._mcfg.required_channels, self._finished_utc,
                                       self._utc(), self.simulated, None)
        try:
            self._on_complete(record)
        except Exception as exc:
            self._emit("impedance_precheck_save_failed", sweep_id=result.sweep_id, error=f"{type(exc).__name__}: {exc}")

    def continue_(self, override: bool, reason: str) -> dict:
        with self._lock:
            if self._sweep["state"] == "running":
                raise GateError("sweep in progress")
            if self.stage != "impedance":
                raise GateError("not in the impedance step")
            if self._result is None and self._precheck is not None:
                self._check_precheck_age()
            passed = self._passed()
            blocking = self._blocking()
            if blocking is None:
                blocking = [f"ch{c}" for c in self._mcfg.required_channels]
            basis = self._basis()
            overridden = self._mcfg.gate == HARD and not passed
            if overridden and not override:
                raise GateError(f"gate closed: impedance not passed for {blocking}; continue needs an override with a reason")
            if overridden and len(reason.strip()) < self._mcfg.override_min_chars:
                raise GateError(f"impedance override needs a reason of at least {self._mcfg.override_min_chars} characters")
            self.stage = "quality"
            if overridden:
                self._overridden, self._override_reason = True, reason.strip()
        info = {"override": overridden, "reason": reason.strip() if overridden else "", "passed": passed, "blocking": blocking,
                "stage_from": "impedance", "stage_to": "quality", "basis": basis}
        self._emit("impedance_continue", **info)
        return info

    def skip(self, reason: str) -> None:
        with self._lock:
            if self._sweep["state"] == "running":
                raise GateError("sweep in progress")
            if self.stage != "impedance":
                raise GateError("not in the impedance step")
            if self._precheck is not None:
                raise GateError("a bench pre-check is loaded: continue with it or measure")
            if len(reason.strip()) < self._mcfg.override_min_chars:
                raise GateError(f"skipping the impedance check needs a reason of at least {self._mcfg.override_min_chars} characters")
            self.stage = "quality"
        self._monitor.note_impedance_skipped("operator", reason.strip())

    def check_release(self, hard: bool) -> None:
        with self._lock:
            if self._sweep["state"] == "running":
                raise GateError("sweep in progress")
            if not self._clear_ok:
                raise GateError("lead-off injection not confirmed cleared")
            if hard and self.stage == "impedance":
                raise GateError("impedance step not completed")

    def begin_release(self) -> None:
        with self._lock:
            if self._sweep["state"] == "running":
                raise GateError("sweep in progress")
            if not self._clear_ok:
                raise GateError("lead-off injection not confirmed cleared")
            self._releasing = True

    def abort_release(self) -> None:
        with self._lock:
            self._releasing = False

    def _flag(self, by: str) -> bool:
        return (self._monitor.impedance_skip is not None or self._overridden or not self._passed()
                or (by == "timeout" and self.stage == "impedance"))

    def _carry_fields(self) -> dict:
        superseded = self._result is not None and self._precheck is not None
        age = None if self._precheck is None else self._utc() - self._precheck["finished_host_utc"]
        basis = self._basis()
        return {"basis": basis, "precheck_used": basis == "precheck", "precheck_superseded": superseded,
                "precheck_sweep_id": None if self._precheck is None else self._precheck["sweep_id"],
                "precheck_age_sec_at_release": age}

    def release_summary(self, by: str) -> dict:
        with self._lock:
            return {"enabled": True, "stage_at_release": self.stage, "passed": self._passed(),
                    "overridden": self._overridden, "override_reason": self._override_reason,
                    "last_sweep_id": self._result.sweep_id if self._result else None, "clear_ok": self._clear_ok,
                    "skipped": self._monitor.impedance_skip, "flag_impedance": self._flag(by), **self._carry_fields()}

    def summary(self) -> dict:
        with self._lock:
            result = self._result
            return {"enabled": True, "n_sweeps": self._n_sweeps, "overridden": self._overridden,
                    "override_reason": self._override_reason, "skipped": self._monitor.impedance_skip,
                    "clear_ok": self._clear_ok, "stage": self.stage, "flag_impedance": self._flag("operator"),
                    **self._carry_fields(),
                    "last_result": None if result is None else {"sweep_id": result.sweep_id, "passed": result.passed,
                                                                "blocking": list(result.blocking), "error": result.error,
                                                                "readings": [asdict(r) for r in result.readings]}}

    def _electrodes(self, result: SweepResult | None = None) -> list[dict]:
        result = self._result if result is None else result
        by_id = {r.id: r for r in result.readings} if result else {}
        layout, required = self.cfg.layout, self._mcfg.required_channels

        def entry(id_: str, kind: str, channel: int | None, side: str, needed: bool) -> dict:
            r = by_id.get(id_)
            return {"id": id_, "kind": kind, "channel": channel, "side": side, "kohm": r.kohm if r else None,
                    "status": r.status if r else NO_DATA, "required": needed}

        rows = [entry(f"ch{ch}", "channel", ch, self.cfg.side_of(ch), ch in required) for ch in self.cfg.channels]
        rows.append(entry("ref", "reference", self.cfg.reference_channel, layout["reference_side"], self.cfg.measure_reference))
        rows.append({"id": "bias", "kind": "bias", "channel": None, "side": layout["bias_side"], "kohm": None,
                     "status": NOT_MEASURABLE, "required": False, "reason": BIAS_REASON})
        return rows

    def state(self) -> dict:
        with self._lock:
            result = self._result
            block = None
            if result is not None:
                block = {"sweep_id": result.sweep_id, "finished_host_utc": self._finished_utc, "simulated": self.simulated,
                         "passed": result.passed, "blocking": list(result.blocking), "incomplete": result.incomplete,
                         "error": result.error, "electrodes": self._electrodes()}
            electrodes = self._electrodes()
            precheck = None
            if self._precheck is not None:
                precheck = {"finished_host_utc": self._precheck["finished_host_utc"], "age_sec": self._utc() - self._precheck["finished_host_utc"],
                            "board": self._precheck["board"], "simulated": self._precheck["simulated"], "passed": self._precheck["passed"],
                            "blocking": list(self._precheck["blocking"]), "sweep_id": self._precheck["sweep_id"],
                            "participant_id": self._precheck["participant_id"], "superseded": self._result is not None}
                if self._result is None:
                    electrodes = [dict(e) for e in self._precheck["electrodes"]]
            return {"enabled": True, "stage": self.stage, "sweep": dict(self._sweep), "result": block,
                    "thresholds": {"green_max_kohm": self.cfg.green_max_kohm, "amber_max_kohm": self.cfg.amber_max_kohm,
                                   "pass_max": self.cfg.pass_max},
                    "clear_ok": self._clear_ok, "electrodes": electrodes, "skipped": self._monitor.impedance_skip,
                    "releasing": self._releasing, "basis": self._basis(), "precheck": precheck,
                    "sweeps_allowed": self._sweeps_allowed}

    def shutdown(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=self.cfg.command_timeout_sec * 4 + 10)
        self.ensure_clear("impedance_shutdown_clear")

    def ensure_clear(self, event: str) -> bool:
        if self._clear_ok:
            return True
        try:
            ack = self._transport().apply(LOFF_DEFAULT, 0, 0, 0)
            ok = ack.status == 0 and ack.sensp == 0 and ack.sensn == 0
        except (SweepError, RuntimeError):
            ok, ack = False, None
        with self._lock:
            self._clear_ok = ok
        self._emit(event, clear_ok=ok, status=ack.status if ack else None)
        return ok
