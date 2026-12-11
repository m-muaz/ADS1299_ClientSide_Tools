import math
from types import SimpleNamespace

import pytest

from app.signal_quality import QualityConfigError
from app.signal_quality.impedance import (AMBER, GREEN, OPEN, RED, ElectrodeReading, ImpedanceConfig, analyse_window, classify,
                                          evaluate, goertzel_amplitude, impedance_ohms, plan_steps)
from app.signal_quality.sweep import CaptureError, SweepError, run_sweep

UV = 0.02235
RAW = {"enabled": True, "current": "6nA", "window_sec": 0.256, "settle_sec": 0.1, "post_clear_discard_sec": 0.2, "series_ohm": 2200,
       "green_max_kohm": 20, "amber_max_kohm": 100, "pass_max": "amber", "measure_reference": True, "reference_channel": 1,
       "capture_retries": 1, "command_timeout_sec": 3.0,
       "layout": {"left": [1, 2, 3, 4], "right": [5, 6, 7, 8], "reference_side": "left", "bias_side": "right"}}


def counts_for(kohm: float, current_a: float = 6e-9) -> float:
    return (4 / math.pi) * current_a * (kohm * 1000 + 2200) / (UV * 1e-6)


def tone(amplitude: float, n: int) -> list[float]:
    return [amplitude * math.sin(2 * math.pi * i / 8 + 0.7) for i in range(n)]


def reading(id_: str, status: str) -> ElectrodeReading:
    return ElectrodeReading(id_, "channel", 1, "left", 1.0, status, 1.0, 1, False, 0.0)


def test_impedance_math_golden_and_config():
    amp = goertzel_amplitude(tone(1000.0, 512), 31.25, 250.0)
    assert abs(amp) == pytest.approx(1000.0, rel=1e-9) and amp.real == pytest.approx(-85.29440196037297, rel=1e-6)
    assert impedance_ohms(2000 * 0.02235e-6, 6e-9, 2200) == pytest.approx(3651.2163173109893, rel=1e-12)
    assert impedance_ohms(1e-9, 6e-9, 2200) == 0.0 and impedance_ohms(2000 * 0.02235e-6, 24e-9, 2200) == 0.0
    assert [classify(20.0, False, 20, 100), classify(20.01, False, 20, 100), classify(100.0, False, 20, 100),
            classify(100.01, False, 20, 100), classify(1.0, True, 20, 100)] == [GREEN, AMBER, AMBER, RED, OPEN]

    cfg = ImpedanceConfig.from_mapping(RAW)
    rows = [[0.0] * 8 for _ in range(64)]
    for i, v in enumerate(tone(counts_for(10), 64)):
        rows[i][2] = v + 500.0 * math.sin(2 * math.pi * i / 8 + 2.0)
    baseline = goertzel_amplitude([500.0 * math.sin(2 * math.pi * i / 8 + 2.0) for i in range(64)], 31.25, 250.0)
    kohm, amplitude, peak, railed, _ = analyse_window(rows, 3, cfg, UV, baseline)
    assert kohm == pytest.approx(10.0, rel=1e-6) and not railed and amplitude == pytest.approx(counts_for(10), rel=1e-6)
    assert analyse_window([[8388607] * 8] * 64, 1, cfg, UV)[3] is True

    labels = [(s.label, s.sensp, s.sensn) for s in plan_steps(cfg)]
    assert labels == [("baseline", 0, 0), *[(f"ch{c}", 0, 1 << (c - 1)) for c in range(1, 9)], ("ref", 1, 0)]
    ok = [reading(f"ch{c}", GREEN) for c in range(1, 9)] + [reading("ref", GREEN)]
    mixed = [reading("ch3", AMBER) if r.id == "ch3" else r for r in ok]
    assert evaluate(mixed, range(1, 9), "amber", True) == (True, ()) and evaluate(mixed, range(1, 9), "green", True) == (False, ("ch3",))
    bad_ref = [reading("ref", RED) if r.id == "ref" else r for r in ok]
    assert evaluate(bad_ref, range(1, 9), "amber", True) == (False, ("ref",)) and evaluate(ok[:-1], [1, 2], "amber", False)[0]

    for key in RAW:
        with pytest.raises(QualityConfigError, match="missing"):
            ImpedanceConfig.from_mapping({k: v for k, v in RAW.items() if k != key})
    for patch, message in (({"extra": 1}, "unknown"), ({"window_sec": 2.0}, "multiple of 8"), ({"current": "12nA"}, "6nA"),
                           ({"green_max_kohm": 200}, "green_max_kohm"), ({"pass_max": "red"}, "pass_max")):
        with pytest.raises(QualityConfigError, match=message):
            ImpedanceConfig.from_mapping({**RAW, **patch})
    with pytest.raises(QualityConfigError, match="permutation"):
        ImpedanceConfig.from_mapping({**RAW, "layout": {**RAW["layout"], "right": [5, 6, 7, 9]}}).check_channels(8)


class Ack(SimpleNamespace):
    @property
    def status_text(self) -> str:
        return f"status {self.status}"


class FakeTransport:
    def __init__(self, kohm=10.0, state=0, fail_apply_at=None, raise_collect_at=None, gaps=0, clear_status=0, mismatch_at=None):
        self.kohm, self.state, self.fail_apply_at, self.raise_collect_at = kohm, state, fail_apply_at, raise_collect_at
        self.gaps, self.clear_status, self.mismatch_at = gaps, clear_status, mismatch_at
        self.applies: list[tuple[int, int, int]] = []
        self.sens = (0, 0)
        self.collects = 0
        self.queries: list[int] = []
        self.leadoff_fail = False

    def query_state(self) -> int:
        return self.state

    def query_leadoff(self) -> bool:
        self.queries.append(len(self.applies))
        if self.leadoff_fail:
            raise SweepError("leadoff query: no reply")
        return True

    def apply(self, loff, sensp, sensn, config4):
        index = len(self.applies)
        self.applies.append((loff, sensp, sensn))
        cleared = (loff, sensp, sensn) == (2, 0, 0)
        if cleared and self.clear_status:
            return Ack(status=self.clear_status, loff=loff, sensp=sensp, sensn=sensn)
        if index == self.fail_apply_at and not cleared:
            return Ack(status=4, loff=loff, sensp=sensp, sensn=sensn)
        if index == self.mismatch_at:
            return Ack(status=0, loff=loff, sensp=sensp, sensn=sensn ^ 1)
        self.sens = (sensp, sensn)
        return Ack(status=0, loff=loff, sensp=sensp, sensn=sensn)

    def collect(self, n):
        self.collects += 1
        if self.raise_collect_at == self.collects:
            raise RuntimeError("boom")
        if self.gaps:
            self.gaps -= 1
            raise CaptureError("counter gap")
        sensp, sensn = self.sens
        rows = [[0.0] * 8 for _ in range(n)]
        for ch in range(8):
            if sensn >> ch & 1 or sensp:
                for i, v in enumerate(tone(counts_for(self.kohm), n)):
                    rows[i][ch] = v
        return rows


def sweep(transport, cfg=None, stop=lambda: False):
    events = []
    result = run_sweep(transport, cfg or ImpedanceConfig.from_mapping(RAW), stop, lambda e, i: events.append(e), sweep_id=1,
                       required_channels=range(1, 9), uv_per_count=UV)
    return result, events


def test_run_sweep_driver_safety():
    transport = FakeTransport()
    result, events = sweep(transport)
    assert result.passed and result.clear_ok and not result.incomplete and len(result.readings) == 9 and events[0] == "start" and events[-1] == "cleared"
    assert [r.kohm for r in result.readings] == pytest.approx([10.0] * 9, rel=1e-6)
    assert transport.applies == [(2, 0, 0), *[(2, 0, 1 << c) for c in range(8)], (2, 1, 0), (2, 0, 0)]

    refused = FakeTransport(state=1)
    result, _ = sweep(refused)
    assert refused.applies == [] and "RECORDING" in result.error and not result.started and result.clear_ok

    bad = FakeTransport(fail_apply_at=3)
    result, _ = sweep(bad)
    assert bad.applies[-1] == (2, 0, 0) and result.incomplete and "ch3" in result.error and [r.id for r in result.readings] == ["ch1", "ch2"] and result.clear_ok

    crash = FakeTransport(raise_collect_at=3)
    result, _ = sweep(crash)
    assert crash.applies[-1] == (2, 0, 0) and "boom" in result.error and result.clear_ok

    stuck = FakeTransport(clear_status=4)
    assert sweep(stuck)[0].clear_ok is False

    retried = FakeTransport(gaps=1)
    result, _ = sweep(retried)
    assert result.passed and len(retried.applies) == 12
    result, _ = sweep(FakeTransport(gaps=2))
    assert "baseline: capture failed after 2 attempt(s)" in result.error and result.incomplete

    calls = iter([False, False, True])
    stopped = FakeTransport()
    result, _ = sweep(stopped, stop=lambda: next(calls, True))
    assert result.aborted and result.incomplete and stopped.applies[-1] == (2, 0, 0) and result.clear_ok

    result, _ = sweep(FakeTransport(mismatch_at=2))
    assert "readback" in result.error and result.incomplete


def sweep_with_progress(transport):
    progress = []
    result = run_sweep(transport, ImpedanceConfig.from_mapping(RAW), lambda: False, lambda e, i: progress.append((e, i)), sweep_id=1,
                       required_channels=range(1, 9), uv_per_count=UV)
    return result, progress


def test_sweep_leadoff_query():
    transport = FakeTransport()
    result, progress = sweep_with_progress(transport)
    flags = [info for name, info in progress if name == "leadoff_flag"]
    assert transport.queries == [2] and flags == [{"label": "ch1", "leadoff_active": True, "error": None}] and result.passed
    failing = FakeTransport()
    failing.leadoff_fail = True
    result, progress = sweep_with_progress(failing)
    flags = [info for name, info in progress if name == "leadoff_flag"]
    assert flags == [{"label": "ch1", "leadoff_active": None, "error": "leadoff query: no reply"}] and result.passed
