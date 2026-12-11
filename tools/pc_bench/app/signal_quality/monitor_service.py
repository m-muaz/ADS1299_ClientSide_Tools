import math
import threading
import time
from collections.abc import Callable
from dataclasses import asdict

from app.devices import protocol
from app.devices.packet_log import PacketLogWriter, PacketRx
from app.eventlog.store import SessionStore
from app.signal_quality import SCHEMA_VERSION, NO_DATA, QualityConfig, QualityMonitor
from app.signal_quality.band_metrics import MetricsConfig, MetricsEngine, compute
from app.signal_quality.sweep import CaptureError
from app.signal_quality.gate import HARD, OFF, GateError, GateTracker, check_release

TIMEOUT_RETRY_SEC = 0.5
HOOK_RETRY_SEC = 5.0
HOOK_FAILED = "release failed"


class MonitorService:
    """Study-side adapter: packets in, quality statuses and gate decisions out. One lock guards all state."""

    def __init__(self, cfg, store: SessionStore, log: Callable[..., None], simulated: bool,
                 packet_log: PacketLogWriter | None = None, clock_utc: Callable[[], float] = time.time,
                 clock_mono: Callable[[], float] = time.perf_counter):
        self.cfg = cfg
        self.quality_cfg = QualityConfig.from_mapping(cfg.quality)
        self._store, self._log, self.simulated = store, log, simulated
        self._packet_log = packet_log
        self._utc, self._mono = clock_utc, clock_mono
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._qm = QualityMonitor(self.quality_cfg, max_trace_sec=0.0)
        self._metrics_cfg = MetricsConfig.from_mapping(cfg.metrics, self.quality_cfg.sample_rate_hz, self.quality_cfg.n_channels)
        self._metrics = MetricsEngine(self._metrics_cfg)
        self._tap = None
        self._tracker = GateTracker(cfg.required_channels, cfg.green_hold_sec)
        self._channels = tuple(NO_DATA for _ in range(self.quality_cfg.n_channels))
        self._assessed = ()
        self._gate = self._tracker.update({}, self._mono())
        self._last_assess = self._last_log = float("-inf")
        self._last_packet: float | None = None
        self.n_packets = self.n_crc_fail = self.n_gaps = 0
        self._last_counter: int | None = None
        self._link_state: Callable[[], str] = lambda: "open"
        self._gate_started: float | None = None
        self.release_info: dict | None = None
        self.phase = "gate"
        self.impedance = None
        self.impedance_skip: dict | None = None
        self._release_hook: Callable[[], dict] | None = None
        self._sweep: dict | None = None
        self._discard: dict | None = None
        self._capture: list[tuple[int, list]] = []
        self._capture_crc = 0
        self._timeout_retry_at = float("-inf")

    def set_link_state(self, fn: Callable[[], str]) -> None:
        self._link_state = fn

    def attach_relay(self, tap) -> None:
        self._tap = tap

    def attach(self, impedance, release_hook: Callable[[], dict] | None) -> None:
        self.impedance = impedance
        self._release_hook = release_hook

    def begin_gate(self) -> None:
        with self._lock:
            self._gate_started = self._mono()
        if self.impedance is not None:
            self.impedance.begin()

    def note_impedance_skipped(self, reason: str, text: str = "") -> None:
        self.impedance_skip = {"reason": reason, "text": text}
        self._log("impedance_skipped", reason=reason, text=text, host_utc=self._utc(), host_monotonic=self._mono())

    def stage(self) -> str:
        if self.release_info is not None:
            return "released"
        return self.impedance.stage if self.impedance is not None else "quality"

    def _paused(self) -> bool:
        return self._sweep is not None or self._discard is not None

    def begin_sweep(self, sweep_id: int) -> dict:
        with self._lock:
            if self._sweep is not None:
                raise RuntimeError("a sweep is already capturing")
            if self._discard is not None:
                self._close_window(self._last_counter)
            window = self._packet_log.open_window("leadoff_injection", sweep_id=sweep_id) if self._packet_log is not None else None
            self._sweep = {"id": sweep_id, "window": window}
            self._capture, self._capture_crc = [], 0
            return {"last_counter_before": self._last_counter}

    def reset_capture(self) -> None:
        with self._lock:
            self._capture, self._capture_crc = [], 0

    def end_sweep(self, clear_time_mono: float | None) -> None:
        with self._lock:
            sweep, self._sweep = self._sweep, None
            if sweep is None:
                return
            until = (self._mono() if clear_time_mono is None else clear_time_mono) + self.cfg.impedance["post_clear_discard_sec"]
            self._discard = {"until": until, "window": sweep["window"], "sweep_id": sweep["id"]}
            self._capture = []
            self._cond.notify_all()

    def collect(self, n_samples: int, timeout_sec: float) -> list[list[int]]:
        need = math.ceil(n_samples / protocol.SAMPLES_PER_BLOCK)
        deadline = self._mono() + timeout_sec
        with self._cond:
            while True:
                if self._sweep is None:
                    raise CaptureError("no sweep is capturing")
                if self._capture_crc:
                    raise CaptureError("CRC-bad block during capture")
                if len(self._capture) >= need:
                    break
                remaining = deadline - self._mono()
                if remaining <= 0:
                    raise CaptureError(f"timed out after {timeout_sec:.1f} s with {len(self._capture)} of {need} blocks")
                self._cond.wait(min(remaining, 0.1))
            blocks = self._capture[:need]
        counters = [c for c, _ in blocks]
        if counters != list(range(counters[0], counters[0] + need)):
            raise CaptureError(f"counter gap in capture: {counters}")
        return [row for _, samples in blocks for row in samples][:n_samples]

    def _close_window(self, last_counter: int | None) -> None:
        discard, self._discard = self._discard, None
        if discard is not None and discard["window"] is not None:
            self._packet_log.close_window(discard["window"], last_counter=last_counter)
        self._qm.reset()
        self._metrics.reset()
        self._assessed = self._qm.assess()
        self._gate = self._tracker.update({}, self._mono())

    def feed(self, rx: PacketRx) -> None:
        if self._packet_log is not None:
            self._packet_log.write(rx)
        parsed = protocol.parse_ads_packet(rx.payload)
        with self._lock:
            self.n_packets += 1
            if parsed is None:
                self.n_crc_fail += 1
                if self._sweep is not None:
                    self._capture_crc += 1
                return
            counter, samples, stamps = parsed
            if self._last_counter is not None and counter != self._last_counter + 1:
                self.n_gaps += 1
                self._metrics.reset()
            self._last_counter = counter
            self._last_packet = rx.host_monotonic
            if self._sweep is not None:
                self._capture.append((counter, samples))
                self._cond.notify_all()
            elif self._discard is not None and rx.host_monotonic < self._discard["until"]:
                pass
            else:
                if self._discard is not None:
                    self._close_window(counter)
                self._qm.push_block(samples)
                uv = self.quality_cfg.uv_per_count
                self._metrics.push_block([[c * uv for c in row] for row in samples])
            hold = "sweep" if self._paused() else None
            self._refresh(rx.host_monotonic)
        if self._tap is not None:
            self._tap.push(samples, stamps, hold)

    def _stale(self, now: float) -> bool:
        return self._last_packet is None or now - self._last_packet > self.cfg.stale_sec

    def _refresh(self, now: float) -> None:
        if now - self._last_assess < 1.0 / self.cfg.update_hz:
            return
        self._last_assess = now
        if self._paused():
            sweep = self._sweep or self._discard
            self._write_row(now, True, sweep["id"] if self._sweep else sweep["sweep_id"], [])
            return
        self._assessed = self._qm.assess()
        stale = self._stale(now)
        statuses = {q.channel: (NO_DATA if stale else q.status) for q in self._assessed}
        self._gate = self._tracker.update(statuses, now)
        self._write_row(now, False, None, [
            {"ch": q.channel, "status": statuses[q.channel], "rms_uv": q.rms_uv, "ptp_uv": q.ptp_uv,
             "line_ratio": q.line_ratio, "saturated_fraction": q.saturated_fraction} for q in self._assessed])

    def _write_row(self, now: float, paused: bool, sweep_id: int | None, channels: list) -> None:
        if not self.cfg.log_signal_quality or now - self._last_log < self.cfg.log_interval_sec:
            return
        self._last_log = now
        self._store.append_jsonl(("SIMULATED_" if self.simulated else "") + "signal_quality.jsonl", {
            "schema_version": SCHEMA_VERSION, "simulated": self.simulated, "host_utc": self._utc(), "host_monotonic": now,
            "phase": self.phase, "stage": self.stage(), "paused": paused, "sweep_id": sweep_id, "link": self._link(now),
            "channels": channels})

    def _link(self, now: float) -> dict:
        since = None if self._last_packet is None else now - self._last_packet
        return {"state": self._link_state(), "packets": self.n_packets, "crc_fail": self.n_crc_fail, "gaps": self.n_gaps,
                "since_last_packet_sec": since}

    def _impedance_state(self) -> dict:
        if self.impedance is not None:
            return self.impedance.state()
        return {"enabled": False, "stage": "quality", "sweep": None, "result": None, "thresholds": None, "clear_ok": True,
                "electrodes": [], "skipped": self.impedance_skip}

    def state(self) -> dict:
        with self._lock:
            now = self._mono()
            self._last_assess = float("-inf")
            self._refresh(now)
            stale = self._stale(now)
            channels = [{"ch": q.channel, "status": NO_DATA if stale else q.status, "reasons": list(q.reasons), "rms_uv": q.rms_uv,
                         "ptp_uv": q.ptp_uv, "line_ratio": q.line_ratio, "line_hz": q.line_hz, "saturated_fraction": q.saturated_fraction,
                         "required": q.channel in self.cfg.required_channels} for q in self._assessed]
            released = self.release_info is not None
            snap = self._metrics.snapshot()
            result = {"simulated": self.simulated, "phase": self.phase, "stage": self.stage(), "paused": self._paused(),
                      "link": self._link(now), "channels": channels, "impedance": self._impedance_state(),
                      "gate": {"mode": self.cfg.gate, "open": self._gate.open, "green_for_sec": self._gate.green_for_sec,
                               "hold_sec": self.cfg.green_hold_sec, "blocking": list(self._gate.blocking), "released": released,
                               "timeout_remaining_sec": self._timeout_remaining(now), "override_min_chars": self.cfg.override_min_chars}}
        if snap is not None:
            points = compute(snap, self._metrics_cfg)
            with self._lock:
                self._metrics.record(snap, points)
        with self._lock:
            result["metrics"] = self._metrics_view(stale)
        return result

    def _metrics_view(self, stale: bool) -> dict:
        cfg, now_sample = self._metrics_cfg, self._metrics.pushed
        trend = self._metrics.trend()

        def column(points, attr: str, digits: int) -> list:
            return [round(getattr(p, attr), digits) for p in points]

        channels = []
        for ch, points in enumerate(trend, start=1):
            channels.append({
                "ch": ch, "t": [round((now_sample - p.at_sample) / cfg.sample_rate_hz, 2) for p in points],
                "rms": column(points, "rms_uv", 3), "ptp": column(points, "ptp_uv", 3),
                "rms_s": [p.rms_status for p in points], "ptp_s": [p.ptp_status for p in points],
                "flat": [p.flat for p in points],
                **{band: column(points, band, 2) for band in ("delta", "theta", "alpha", "beta", "gamma", "mains")}})
        return {"window_sec": cfg.window_sec, "step_sec": cfg.step_sec, "trend_sec": cfg.trend_sec, "mains_hz": cfg.mains_hz,
                "stale": stale, "warming_up": not trend or not trend[0],
                "thresholds": {"rms_uv": asdict(cfg.rms_uv), "ptp_uv": asdict(cfg.ptp_uv), "flat_ptp_uv": cfg.flat_ptp_uv},
                "channels": channels}

    def _timeout_remaining(self, now: float) -> float | None:
        if self.cfg.gate != HARD or self.cfg.hard_gate_timeout_sec <= 0 or self._gate_started is None or self.release_info is not None:
            return None
        return max(0.0, self.cfg.hard_gate_timeout_sec - (now - self._gate_started))

    def released(self) -> bool:
        with self._lock:
            if self.release_info is not None:
                return True
            now = self._mono()
            due = self._timeout_remaining(now) == 0.0 and now >= self._timeout_retry_at
        if not due:
            return False
        try:
            self._do_release("timeout", False, "")
        except GateError as exc:
            hook_failed = str(exc).startswith(HOOK_FAILED)
            self._timeout_retry_at = self._mono() + (HOOK_RETRY_SEC if hook_failed else TIMEOUT_RETRY_SEC)
            if hook_failed:
                self._log("signal_gate_timeout_release_failed", error=str(exc), host_utc=self._utc(), host_monotonic=self._mono())
            return False
        return True

    def release(self, override: bool, reason: str) -> dict:
        with self._lock:
            if self.release_info is not None:
                raise GateError("gate already released")
            if self.impedance is not None:
                self.impedance.check_release(self.cfg.gate == HARD)
            check_release(self.cfg.gate, self._gate, override, reason, self.cfg.override_min_chars)
        return self._do_release("operator", override, reason)

    def _do_release(self, by: str, override: bool, reason: str) -> dict:
        if self.impedance is not None:
            self.impedance.begin_release()
        device: dict = {}
        try:
            if self._release_hook is not None:
                device = self._release_hook()
        except Exception as exc:
            if self.impedance is not None:
                self.impedance.abort_release()
            raise GateError(f"{HOOK_FAILED}, gate stays closed: {exc}") from exc
        with self._lock:
            if self.release_info is not None:
                raise GateError("gate already released")
            return self._release(by, override, reason, device)

    def _release(self, by: str, override: bool, reason: str, device: dict) -> dict:
        now = self._mono()
        stale = self._stale(now)
        statuses = {q.channel: (NO_DATA if stale else q.status) for q in self._assessed}
        off = self.cfg.gate == OFF
        not_green = [] if off else [ch for ch in self.cfg.required_channels if statuses.get(ch) != "green"]
        impedance = self.impedance.release_summary(by) if self.impedance is not None else self._impedance_disabled_summary()
        info = {"gate_mode": self.cfg.gate, "gate_open": True if off else self._gate.open,
                "override": False if off else override and self.cfg.gate == HARD and not self._gate.open,
                "override_reason": "" if off else (reason.strip() if override else ""), "released_by": by,
                "required_channels": [] if off else list(self.cfg.required_channels), "green_hold_sec": self.cfg.green_hold_sec,
                "not_green_required_channels": not_green,
                "flag_signal_quality": None if off else (bool(not_green) or by == "timeout"),
                "channel_status": [] if off else [{"ch": q.channel, "status": statuses.get(q.channel), "reasons": list(q.reasons),
                                                   "rms_uv": q.rms_uv, "ptp_uv": q.ptp_uv, "line_ratio": q.line_ratio,
                                                   "saturated_fraction": q.saturated_fraction} for q in self._assessed],
                "impedance": impedance, "device_recording": device,
                "link": self._link(now), "host_utc": self._utc(), "host_monotonic": now}
        self.release_info = info
        self.phase = "session"
        self._log("signal_gate_released", **info)
        return info

    def _impedance_disabled_summary(self) -> dict:
        return {"enabled": False, "skipped": self.impedance_skip, "flag_impedance": self.impedance_skip is not None,
                "basis": "skipped" if self.impedance_skip is not None else None, "precheck_used": False}

    def summary(self) -> dict:
        with self._lock:
            impedance = self.impedance.summary() if self.impedance is not None else self._impedance_disabled_summary()
            return {"enabled": True, "simulated": self.simulated, "release": self.release_info, "impedance": impedance,
                    "n_packets": self.n_packets, "n_crc_fail": self.n_crc_fail, "n_counter_gaps": self.n_gaps,
                    "config": {k: v for k, v in asdict(self.cfg).items()}}
