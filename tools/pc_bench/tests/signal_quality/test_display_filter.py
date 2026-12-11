import math

import pytest

from app.signal_quality.display_filter import (BAND_CHOICES, BAND_EDGES_HZ, DisplayError, DisplayFilter, DisplaySettings, design,
                                               decimated_traces)

FS = 250.0
N = 2500
WARM = 1250


def sine(f: float, n: int = N, amp: float = 1.0, offset: float = 0.0) -> list[float]:
    return [offset + amp * math.sin(2 * math.pi * f * i / FS) for i in range(n)]


def amp_at(y: list[float], f: float, start: int = WARM) -> float:
    seg = y[start:]
    c = sum(v * math.cos(2 * math.pi * f * (start + i) / FS) for i, v in enumerate(seg)) * 2 / len(seg)
    s = sum(v * math.sin(2 * math.pi * f * (start + i) / FS) for i, v in enumerate(seg)) * 2 / len(seg)
    return math.hypot(c, s)


def run(settings: DisplaySettings, x: list[float]) -> list[float]:
    return [row[0] for row in DisplayFilter(settings, FS, 1).process_block([[v] for v in x])]


def db(ratio: float) -> float:
    return 20 * math.log10(ratio)


def test_notch_bandpass_and_presets():
    x = [a + b for a, b in zip(sine(10), sine(60))]
    y = run(DisplaySettings(60, "off", 10), x)
    assert abs(db(amp_at(y, 10) / 1.0)) < 1.0
    assert db(amp_at(y, 60) / 1.0) <= -30.0

    x = [a + b + c for a, b, c in zip(sine(10), sine(60), sine(0, offset=1000.0))]
    y = run(DisplaySettings(60, "1-50", 10), x)
    assert abs(db(amp_at(y, 10))) < 1.0
    assert db(amp_at(y, 60)) <= -30.0
    assert abs(sum(y[-WARM:]) / WARM) < 0.05

    x = [a + b for a, b in zip(sine(10), sine(50))]
    y = run(DisplaySettings(50, "off", 10), x)
    assert abs(db(amp_at(y, 10))) < 1.0 and db(amp_at(y, 50)) <= -30.0

    for band in BAND_CHOICES:
        for section in design(DisplaySettings(60, band, 10), FS):
            assert abs(section.a2) < 1.0 and abs(section.a1) < 1.0 + section.a2
    # 7 and 13 Hz are the -3 dB corners, so a 10 Hz tone sits near -2 dB in this preset
    assert abs(db(amp_at(run(DisplaySettings(0, "7-13", 1), sine(10)), 10))) < 3.0
    assert db(amp_at(run(DisplaySettings(0, "15-50", 1), sine(10)), 10)) <= -6.0
    for bad in ({"notch_hz": 25, "band": "off", "window_sec": 1}, {"notch_hz": 0, "band": "2-40", "window_sec": 1},
                {"notch_hz": 0, "band": "off", "window_sec": 7}, {"notch_hz": False, "band": "off", "window_sec": 1}):
        with pytest.raises(DisplayError):
            DisplaySettings(**bad)
    assert set(BAND_EDGES_HZ) == {"1-50", "5-50", "7-13", "15-50"}


def test_streaming_matches_batch_and_decimation():
    rows = [tuple(math.sin(0.37 * i + k) * 100 + 500 * k for k in range(8)) for i in range(1000)]
    settings = DisplaySettings(60, "1-50", 10)
    batch = DisplayFilter(settings, FS, 8).process_block(rows)
    chunked_filter = DisplayFilter(settings, FS, 8)
    chunked = []
    for i in range(0, len(rows), 20):
        chunked += chunked_filter.process_block(rows[i:i + 20])
    single = DisplayFilter(settings, FS, 8)
    stepped = [single.process_row(r) for r in rows]
    assert max(abs(a - b) for ra, rb in zip(batch, chunked) for a, b in zip(ra, rb)) < 1e-9
    assert max(abs(a - b) for ra, rb in zip(batch, stepped) for a, b in zip(ra, rb)) < 1e-9
    stride, pairs, traces = decimated_traces(rows, 8, 1, FS)
    assert stride == 1 and not pairs and len(traces) == 8 and len(traces[0]) == 250 and traces[0][-1] == round(rows[-1][0], 2)
    stride, pairs, traces = decimated_traces(rows * 3, 8, 10, FS)
    assert stride == 9 and pairs and len(traces[0]) == 2 * 278 <= 600
    assert traces[0][0] <= traces[0][1] and max(traces[0]) == round(max(r[0] for r in rows), 2)
