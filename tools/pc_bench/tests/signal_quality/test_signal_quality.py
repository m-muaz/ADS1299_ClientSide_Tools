import ast
import math
import random
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from app.signal_quality import AMBER, GREEN, NO_DATA, RED, QualityConfig, QualityConfigError, QualityMonitor, assess_channel
from app.signal_quality.metrics import detrend, line_ratio, peak_to_peak, rms, saturated_fraction

FS = 250
UV = 0.02235
RAW = {
    "sample_rate_hz": FS, "n_channels": 2, "uv_per_count": UV, "full_scale_counts": 8388607, "saturation_fraction": 0.95,
    "window_sec": 2.0, "line_freqs_hz": [50, 60], "flat_ptp_uv": 1.0,
    "rms_uv": {"amber": 40, "red": 100}, "ptp_uv": {"amber": 200, "red": 500},
    "line_ratio": {"amber": 0.3, "red": 0.6}, "saturated_fraction": {"amber": 0.0, "red": 0.02},
}
CFG = QualityConfig.from_mapping(RAW)
N = CFG.window_samples


def sine(freq: float, amp_uv: float, n: int = N) -> list[float]:
    return [amp_uv * math.sin(2 * math.pi * freq * i / FS) for i in range(n)]


def counts(uv: list[float]) -> list[float]:
    return [v / UV for v in uv]


def noise(rms_uv: float, seed: int = 1) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(0, rms_uv) for _ in range(N)]


def test_package_imports_only_stdlib():
    pkg = Path(__file__).resolve().parents[2] / "app" / "signal_quality"
    service_modules = {"impedance_service.py", "monitor_service.py", "precheck_io.py", "monitor_config.py"}
    for path in pkg.glob("*.py"):
        if path.name in service_modules:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [] if node.level else [node.module or ""]
            else:
                continue
            assert all(n.split(".")[0] in sys.stdlib_module_names for n in names), (path.name, names)


def test_metrics_on_known_signals():
    x = sine(10, 50)
    assert rms(x) == pytest.approx(50 / math.sqrt(2), rel=1e-3) and peak_to_peak(x) == pytest.approx(100, rel=1e-2)
    assert line_ratio(detrend(sine(50, 30)), 50, FS) == pytest.approx(1.0, rel=1e-3)
    assert line_ratio(detrend(sine(60, 30)), 60, FS) == pytest.approx(1.0, rel=1e-3)
    assert line_ratio(detrend(sine(10, 30)), 50, FS) < 1e-6
    assert peak_to_peak(detrend([5.0] * N)) == pytest.approx(0, abs=1e-9)
    assert peak_to_peak(detrend([i * 3.0 + sine(10, 5)[i] for i in range(N)])) == pytest.approx(10, rel=0.05)
    assert saturated_fraction([0, 9, 10, -10], 10) == 0.5


def test_assess_status_boundaries():
    def status(uv: list[float], cfg: QualityConfig = CFG):
        return assess_channel(counts(uv), cfg)

    assert status(noise(10)).status == GREEN
    assert assess_channel(counts(noise(10))[: N - 1], CFG).status == NO_DATA
    assert status(noise(60)).status == AMBER and "rms:amber" in status(noise(60)).reasons
    assert status(noise(150)).status == RED
    assert status([a + b for a, b in zip(noise(5), sine(50, 25))]).status == RED
    assert status([0.0] * N).status == RED and "flat:red" in status([0.0] * N).reasons
    clipped = counts(noise(10))
    clipped[:50] = [8388607] * 50
    assert assess_channel(clipped, CFG).status == RED
    edge = assess_channel(counts(noise(10)), replace(CFG, rms_uv=replace(CFG.rms_uv, amber=rms(noise(10)))))
    assert edge.status == GREEN
    monitor = QualityMonitor(CFG, max_trace_sec=1.0)
    monitor.push_block([[int(c), 0] for c in counts(noise(10))])
    assert [q.status for q in monitor.assess()] == [GREEN, RED] and len(monitor.trace(1.0, 2)[0]) == 125


def test_quality_config_fails_loud():
    def load(**changes):
        return QualityConfig.from_mapping({**RAW, **changes})

    with pytest.raises(QualityConfigError, match="missing"):
        QualityConfig.from_mapping({k: v for k, v in RAW.items() if k != "window_sec"})
    with pytest.raises(QualityConfigError, match="unknown"):
        load(extra=1)
    with pytest.raises(QualityConfigError, match="amber must be <= red"):
        load(rms_uv={"amber": 100, "red": 40})
    with pytest.raises(QualityConfigError, match="whole number"):
        load(window_sec=2.35)
    with pytest.raises(QualityConfigError, match="Nyquist"):
        load(line_freqs_hz=[130])
