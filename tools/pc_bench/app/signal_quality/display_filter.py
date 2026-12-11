import math
from collections.abc import Sequence
from dataclasses import dataclass

NOTCH_CHOICES_HZ = (0, 50, 60)
BAND_EDGES_HZ = {"1-50": (1.0, 50.0), "5-50": (5.0, 50.0), "7-13": (7.0, 13.0), "15-50": (15.0, 50.0)}
BAND_CHOICES = ("off", *BAND_EDGES_HZ)
WINDOW_CHOICES_SEC = (1, 5, 10, 20, 30)
NOTCH_Q = 30.0
BUTTER_Q = 1 / math.sqrt(2)
PRE_ROLL_SEC = 2.0
MAX_POINTS = 600


class DisplayError(ValueError):
    pass


@dataclass(frozen=True)
class DisplaySettings:
    notch_hz: int
    band: str
    window_sec: int

    def __post_init__(self) -> None:
        if type(self.notch_hz) is not int or self.notch_hz not in NOTCH_CHOICES_HZ:
            raise DisplayError(f"notch_hz must be one of {NOTCH_CHOICES_HZ}, got {self.notch_hz!r}")
        if self.band not in BAND_CHOICES:
            raise DisplayError(f"band must be one of {BAND_CHOICES}, got {self.band!r}")
        if type(self.window_sec) is not int or self.window_sec not in WINDOW_CHOICES_SEC:
            raise DisplayError(f"window_sec must be one of {WINDOW_CHOICES_SEC}, got {self.window_sec!r}")

    def as_dict(self) -> dict:
        return {"notch_hz": self.notch_hz, "band": self.band, "window_sec": self.window_sec}


@dataclass(frozen=True)
class Biquad:
    b0: float
    b1: float
    b2: float
    a1: float
    a2: float


def _normalized(b0: float, b1: float, b2: float, a0: float, a1: float, a2: float) -> Biquad:
    return Biquad(b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


def _check_corner(f0: float, fs: float) -> float:
    if not 0 < f0 < fs / 2:
        raise DisplayError(f"corner {f0} Hz is outside (0, {fs / 2}) Hz at fs {fs} Hz")
    return 2 * math.pi * f0 / fs


def notch(f0: float, fs: float, q: float = NOTCH_Q) -> Biquad:
    w0 = _check_corner(f0, fs)
    cos_w, alpha = math.cos(w0), math.sin(w0) / (2 * q)
    return _normalized(1.0, -2 * cos_w, 1.0, 1 + alpha, -2 * cos_w, 1 - alpha)


def lowpass(f0: float, fs: float, q: float = BUTTER_Q) -> Biquad:
    w0 = _check_corner(f0, fs)
    cos_w, alpha = math.cos(w0), math.sin(w0) / (2 * q)
    return _normalized((1 - cos_w) / 2, 1 - cos_w, (1 - cos_w) / 2, 1 + alpha, -2 * cos_w, 1 - alpha)


def highpass(f0: float, fs: float, q: float = BUTTER_Q) -> Biquad:
    w0 = _check_corner(f0, fs)
    cos_w, alpha = math.cos(w0), math.sin(w0) / (2 * q)
    return _normalized((1 + cos_w) / 2, -(1 + cos_w), (1 + cos_w) / 2, 1 + alpha, -2 * cos_w, 1 - alpha)


def design(settings: DisplaySettings, fs: float) -> tuple[Biquad, ...]:
    sections = []
    if settings.notch_hz:
        sections.append(notch(float(settings.notch_hz), fs))
    if settings.band != "off":
        lo, hi = BAND_EDGES_HZ[settings.band]
        sections += [highpass(lo, fs), lowpass(hi, fs)]
    return tuple(sections)


class ChannelFilter:
    """Transposed direct form II cascade; state persists between calls."""

    def __init__(self, sections: Sequence[Biquad]):
        self._sections = [[c, 0.0, 0.0] for c in sections]

    def step(self, x: float) -> float:
        for entry in self._sections:
            c, z1, z2 = entry
            y = c.b0 * x + z1
            entry[1] = c.b1 * x - c.a1 * y + z2
            entry[2] = c.b2 * x - c.a2 * y
            x = y
        return x


class DisplayFilter:
    def __init__(self, settings: DisplaySettings, fs: float, n_channels: int):
        self.settings = settings
        self._chains = [ChannelFilter(design(settings, fs)) for _ in range(n_channels)]

    def process_row(self, row: Sequence[float]) -> tuple[float, ...]:
        if len(row) != len(self._chains):
            raise ValueError(f"expected {len(self._chains)} channels per sample, got {len(row)}")
        return tuple(chain.step(v) for chain, v in zip(self._chains, row))

    def process_block(self, rows: Sequence[Sequence[float]]) -> list[tuple[float, ...]]:
        return [self.process_row(r) for r in rows]


def rebuild(settings: DisplaySettings, fs: float, n_channels: int,
            raw_rows: Sequence[Sequence[float]]) -> tuple[DisplayFilter, list[tuple[float, ...]]]:
    """Refilter the raw history from a cold start; the pre-roll output is filter transient and is dropped."""
    chain = DisplayFilter(settings, fs, n_channels)
    out = chain.process_block(raw_rows)
    return chain, out[round(PRE_ROLL_SEC * fs):]


def decimated_traces(rows: Sequence[Sequence[float]], n_channels: int, window_sec: int,
                     fs: float) -> tuple[int, bool, list[list[float]]]:
    """Last window for display, at most MAX_POINTS values per channel, newest sample included.

    Short windows are raw samples (pairs False). Longer windows are min/max pairs per bucket of `stride`
    samples (pairs True, values interleaved min, max, ...), because plain striding aliases the band.
    """
    tail = list(rows)[-round(window_sec * fs):]
    if len(tail) <= MAX_POINTS:
        return 1, False, [[round(row[ch], 2) for row in tail] for ch in range(n_channels)]
    stride = math.ceil(len(tail) / (MAX_POINTS // 2))
    n_buckets = math.ceil(len(tail) / stride)
    buckets = [tail[max(0, len(tail) - (b + 1) * stride): len(tail) - b * stride] for b in range(n_buckets)][::-1]
    traces = []
    for ch in range(n_channels):
        values = []
        for chunk in buckets:
            column = [row[ch] for row in chunk]
            values += [round(min(column), 2), round(max(column), 2)]
        traces.append(values)
    return stride, True, traces
