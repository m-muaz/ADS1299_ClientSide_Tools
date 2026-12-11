import math

import pytest

from app.signal_quality.assess import AMBER, GREEN, RED
from app.signal_quality.band_metrics import MetricsConfig, MetricsEngine, MetricsError, compute, ptp_status, rms_status

FS = 250
BASE = {"window_sec": 5, "step_sec": 1, "trend_sec": 60, "mains_hz": 60,
        "rms_uv": {"red_low": 0.5, "amber_low": 2, "amber_high": 40, "red_high": 100},
        "ptp_uv": {"amber": 100, "red": 200}, "flat_ptp_uv": 1.0}


def config(**changes) -> MetricsConfig:
    return MetricsConfig.from_mapping({**BASE, **changes}, FS, 1)


def test_metrics_math():
    cfg = config()
    engine = MetricsEngine(cfg)
    engine.push_block([[500 + 20 * math.sin(2 * math.pi * 10 * n / FS) + 30 * math.sin(2 * math.pi * 60 * n / FS)] for n in range(8 * FS)])
    (point,) = compute(engine.snapshot(), cfg)
    assert point.rms_uv == pytest.approx(14.14, rel=0.05)
    assert point.ptp_uv == pytest.approx(40.0, abs=2.0)
    assert point.alpha == pytest.approx(23.0, abs=0.5)
    assert point.delta < point.alpha - 10
    assert point.mains == pytest.approx(26.5, abs=0.5)
    quiet = MetricsEngine(cfg)
    quiet.push_block([[37.0]] * (8 * FS))
    (flat,) = compute(quiet.snapshot(), cfg)
    assert flat.flat and flat.ptp_uv < 1.0


def test_rules_trend_reset():
    cfg = config()
    assert [rms_status(v, cfg.rms_uv) for v in (0.4, 1, 10, 70, 150)] == [RED, AMBER, GREEN, AMBER, RED]
    assert [ptp_status(v, cfg.ptp_uv) for v in (50, 150, 250)] == [GREEN, AMBER, RED]
    engine = MetricsEngine(cfg)
    engine.push_block([[0.0]] * (8 * FS))
    stale = engine.snapshot()
    engine.reset()
    engine.record(stale, compute(stale, cfg))
    assert engine.trend()[0] == ()
    engine.push_block([[0.0]] * (8 * FS))
    for _ in range(70):
        engine.push_block([[1.0]] * FS)
        snap = engine.snapshot()
        engine.record(snap, compute(snap, cfg))
    assert len(engine.trend()[0]) == 60
    engine.reset()
    assert engine.trend()[0] == () and not engine.due()
    for bad in ({"mains_hz": 55}, {"extra": 1}, {"rms_uv": {"red_low": 2, "amber_low": 2, "amber_high": 40, "red_high": 100}},
                {"ptp_uv": {"amber": 200, "red": 100}}, {"window_sec": 5.001}):
        with pytest.raises(MetricsError):
            config(**bad)
