import math
from collections.abc import Sequence


def detrend(x: Sequence[float]) -> list[float]:
    n = len(x)
    if n == 0:
        return []
    mean_t = (n - 1) / 2
    mean_x = sum(x) / n
    var_t = sum((i - mean_t) ** 2 for i in range(n))
    slope = sum((i - mean_t) * (v - mean_x) for i, v in enumerate(x)) / var_t if var_t else 0.0
    return [v - mean_x - slope * (i - mean_t) for i, v in enumerate(x)]


def rms(x: Sequence[float]) -> float:
    return math.sqrt(sum(v * v for v in x) / len(x)) if x else 0.0


def peak_to_peak(x: Sequence[float]) -> float:
    return max(x) - min(x) if x else 0.0


def saturated_fraction(counts: Sequence[float], limit_counts: float) -> float:
    return sum(abs(c) >= limit_counts for c in counts) / len(counts) if counts else 0.0


def goertzel_power(x: Sequence[float], freq_hz: float, sample_rate_hz: float) -> float:
    coeff = 2 * math.cos(2 * math.pi * freq_hz / sample_rate_hz)
    s1 = s2 = 0.0
    for v in x:
        s1, s2 = v + coeff * s1 - s2, s1
    return s1 * s1 + s2 * s2 - coeff * s1 * s2


def line_ratio(detrended: Sequence[float], freq_hz: float, sample_rate_hz: float) -> float:
    """Share of the window variance carried by a sinusoid at freq_hz; exact when the window holds whole cycles."""
    n = len(detrended)
    variance = sum(v * v for v in detrended) / n if n else 0.0
    if variance == 0.0:
        return 0.0
    return 2 * goertzel_power(detrended, freq_hz, sample_rate_hz) / (n * n) / variance
