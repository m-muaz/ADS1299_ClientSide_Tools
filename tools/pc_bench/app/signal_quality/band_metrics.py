import cmath
import functools
import math
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .assess import AMBER, GREEN, RED
from .display_filter import PRE_ROLL_SEC, ChannelFilter, highpass, lowpass, notch
from .metrics import goertzel_power, peak_to_peak, rms

BANDS = {"delta": (1.0, 4.0), "theta": (4.0, 8.0), "alpha": (8.0, 13.0), "beta": (13.0, 30.0), "gamma": (30.0, 45.0)}
BANDPASS_HZ = (1.0, 45.0)
PSD_FFT_LEN = 2048
POWER_FLOOR_UV2 = 1e-4
MAINS_CHOICES_HZ = (50.0, 60.0)
METRIC_KEYS = frozenset({"window_sec", "step_sec", "trend_sec", "mains_hz", "rms_uv", "ptp_uv", "flat_ptp_uv"})
RMS_KEYS = frozenset({"red_low", "amber_low", "amber_high", "red_high"})
PTP_KEYS = frozenset({"amber", "red"})


class MetricsError(ValueError):
    pass


@dataclass(frozen=True)
class RmsLimits:
    red_low: float
    amber_low: float
    amber_high: float
    red_high: float


@dataclass(frozen=True)
class PtpLimits:
    amber: float
    red: float


@dataclass(frozen=True)
class MetricsConfig:
    window_sec: float
    step_sec: float
    trend_sec: float
    mains_hz: float
    rms_uv: RmsLimits
    ptp_uv: PtpLimits
    flat_ptp_uv: float
    sample_rate_hz: float
    n_channels: int

    @property
    def window_samples(self) -> int:
        return round(self.window_sec * self.sample_rate_hz)

    @property
    def step_samples(self) -> int:
        return round(self.step_sec * self.sample_rate_hz)

    @property
    def trend_points(self) -> int:
        return round(self.trend_sec / self.step_sec)

    @property
    def warm_samples(self) -> int:
        return self.window_samples + round(PRE_ROLL_SEC * self.sample_rate_hz)

    @classmethod
    def from_mapping(cls, data: Mapping, sample_rate_hz: float, n_channels: int) -> "MetricsConfig":
        if not isinstance(data, Mapping):
            raise MetricsError(f"metrics config: expected a mapping, got {type(data).__name__}")
        if set(data) != METRIC_KEYS:
            raise MetricsError(f"metrics config: keys must be exactly {sorted(METRIC_KEYS)}; unknown {sorted(set(data) - METRIC_KEYS)}, "
                               f"missing {sorted(METRIC_KEYS - set(data))}")
        rms_raw, ptp_raw = data["rms_uv"], data["ptp_uv"]
        if not isinstance(rms_raw, Mapping) or set(rms_raw) != RMS_KEYS:
            raise MetricsError(f"metrics config: rms_uv needs exactly {sorted(RMS_KEYS)}")
        if not isinstance(ptp_raw, Mapping) or set(ptp_raw) != PTP_KEYS:
            raise MetricsError(f"metrics config: ptp_uv needs exactly {sorted(PTP_KEYS)}")
        numbers = {k: data[k] for k in ("window_sec", "step_sec", "trend_sec", "mains_hz", "flat_ptp_uv")}
        numbers.update({f"rms_uv.{k}": v for k, v in rms_raw.items()})
        numbers.update({f"ptp_uv.{k}": v for k, v in ptp_raw.items()})
        for name, value in numbers.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise MetricsError(f"metrics config: {name} must be a finite number, got {value!r}")
        cfg = cls(float(data["window_sec"]), float(data["step_sec"]), float(data["trend_sec"]), float(data["mains_hz"]),
                  RmsLimits(*(float(rms_raw[k]) for k in ("red_low", "amber_low", "amber_high", "red_high"))),
                  PtpLimits(float(ptp_raw["amber"]), float(ptp_raw["red"])), float(data["flat_ptp_uv"]),
                  float(sample_rate_hz), n_channels)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        errors = []

        def check(cond: bool, msg: str) -> None:
            if not cond:
                errors.append(msg)

        fs = self.sample_rate_hz
        check(fs > 0 and self.n_channels >= 1, "sample rate and channel count must be positive")
        check(self.step_sec > 0 and self.step_sec <= self.window_sec <= self.trend_sec, "metrics: need 0 < step_sec <= window_sec <= trend_sec")
        for name, sec in (("window_sec", self.window_sec), ("step_sec", self.step_sec)):
            n = sec * fs
            check(math.isclose(n, round(n), abs_tol=1e-9) and round(n) >= 1, f"metrics: {name} * sample rate must be a whole number of samples")
        check(self.window_samples <= PSD_FFT_LEN, f"metrics: window_sec must be at most {PSD_FFT_LEN / fs:g} s")
        check(self.mains_hz in MAINS_CHOICES_HZ, f"metrics: mains_hz must be one of {MAINS_CHOICES_HZ}")
        cycles = self.window_sec * self.mains_hz
        check(math.isclose(cycles, round(cycles), abs_tol=1e-9), "metrics: window_sec must hold a whole number of mains cycles")
        trend = self.trend_sec / self.step_sec
        check(math.isclose(trend, round(trend), abs_tol=1e-9), "metrics: trend_sec must be a whole number of step_sec")
        r = self.rms_uv
        check(0 <= r.red_low < r.amber_low < r.amber_high < r.red_high, "metrics: rms_uv needs 0 <= red_low < amber_low < amber_high < red_high")
        check(0 < self.ptp_uv.amber < self.ptp_uv.red, "metrics: ptp_uv needs 0 < amber < red")
        check(self.flat_ptp_uv >= 0, "metrics: flat_ptp_uv must be >= 0")
        if errors:
            raise MetricsError("; ".join(errors))


@dataclass(frozen=True)
class MetricPoint:
    at_sample: int
    channel: int
    rms_uv: float
    ptp_uv: float
    rms_status: str
    ptp_status: str
    flat: bool
    delta: float
    theta: float
    alpha: float
    beta: float
    gamma: float
    mains: float


@dataclass(frozen=True)
class MetricsSnapshot:
    generation: int
    at_sample: int
    raw: tuple[tuple[float, ...], ...]
    filtered: tuple[tuple[float, ...], ...]


def rms_status(value: float, limits: RmsLimits) -> str:
    if value < limits.red_low or value > limits.red_high:
        return RED
    if value < limits.amber_low or value > limits.amber_high:
        return AMBER
    return GREEN


def ptp_status(value: float, limits: PtpLimits) -> str:
    if value >= limits.red:
        return RED
    if value >= limits.amber:
        return AMBER
    return GREEN


@functools.lru_cache(maxsize=None)
def _twiddles(size: int) -> tuple[complex, ...]:
    return tuple(cmath.exp(-2j * math.pi * k / size) for k in range(size // 2))


@functools.lru_cache(maxsize=None)
def _bit_reversed(n: int) -> tuple[int, ...]:
    bits = n.bit_length() - 1
    return tuple(int(format(i, f"0{bits}b")[::-1], 2) for i in range(n))


def _fft(values: Sequence[complex]) -> list[complex]:
    n = len(values)
    data = [values[i] for i in _bit_reversed(n)]
    size = 2
    while size <= n:
        half, tw = size // 2, _twiddles(size)
        for start in range(0, n, size):
            for k in range(half):
                a, b = data[start + k], data[start + k + half] * tw[k]
                data[start + k], data[start + k + half] = a + b, a - b
        size *= 2
    return data


def _db(power_uv2: float) -> float:
    return 10 * math.log10(max(power_uv2, POWER_FLOOR_UV2))


def _demean(x: Sequence[float]) -> list[float]:
    mean = sum(x) / len(x)
    return [v - mean for v in x]


def band_powers_db(x: Sequence[float], fs: float) -> dict[str, float]:
    n = len(x)
    hann = [0.5 * (1 - math.cos(2 * math.pi * i / n)) for i in range(n)]
    sum_w2 = sum(w * w for w in hann)
    spectrum = _fft([complex(v * w) for v, w in zip(x, hann)] + [0j] * (PSD_FFT_LEN - n))
    bin_hz = fs / PSD_FFT_LEN
    scale = 2 / (fs * sum_w2) * bin_hz
    powers = {}
    for name, (lo, hi) in BANDS.items():
        total = sum(abs(spectrum[k]) ** 2 for k in range(PSD_FFT_LEN // 2 + 1) if lo <= k * bin_hz < hi)
        powers[name] = _db(total * scale)
    return powers


def mains_power_db(raw: Sequence[float], mains_hz: float, fs: float) -> float:
    n = len(raw)
    return _db(2 * goertzel_power(_demean(raw), mains_hz, fs) / (n * n))


def _point(channel: int, at_sample: int, raw: Sequence[float], filtered: Sequence[float], cfg: MetricsConfig) -> MetricPoint:
    flt = _demean(filtered)
    rms_uv, ptp = rms(flt), peak_to_peak(flt)
    bands = band_powers_db(flt, cfg.sample_rate_hz)
    return MetricPoint(at_sample, channel, rms_uv, ptp, rms_status(rms_uv, cfg.rms_uv), ptp_status(ptp, cfg.ptp_uv),
                       ptp < cfg.flat_ptp_uv, bands["delta"], bands["theta"], bands["alpha"], bands["beta"], bands["gamma"],
                       mains_power_db(raw, cfg.mains_hz, cfg.sample_rate_hz))


def compute(snap: MetricsSnapshot, cfg: MetricsConfig) -> tuple[MetricPoint, ...]:
    return tuple(_point(ch + 1, snap.at_sample, snap.raw[ch], snap.filtered[ch], cfg) for ch in range(cfg.n_channels))


class MetricsEngine:
    """Rolling raw and filtered windows per channel and a short trend. Not thread-safe: the caller locks."""

    def __init__(self, cfg: MetricsConfig):
        self.cfg = cfg
        lo, hi = BANDPASS_HZ
        fs = cfg.sample_rate_hz
        self._sections = (notch(cfg.mains_hz, fs), highpass(lo, fs), lowpass(hi, fs))
        self._generation = -1
        self.reset()

    def reset(self) -> None:
        cfg = self.cfg
        self._generation += 1
        self._filters = [ChannelFilter(self._sections) for _ in range(cfg.n_channels)]
        self._raw = [deque(maxlen=cfg.window_samples) for _ in range(cfg.n_channels)]
        self._filtered = [deque(maxlen=cfg.window_samples) for _ in range(cfg.n_channels)]
        self._trend = [deque(maxlen=cfg.trend_points) for _ in range(cfg.n_channels)]
        self.pushed = 0
        self._since_point = cfg.step_samples

    def push_block(self, rows_uv: Sequence[Sequence[float]]) -> None:
        for row in rows_uv:
            if len(row) != self.cfg.n_channels:
                raise ValueError(f"expected {self.cfg.n_channels} channels per sample, got {len(row)}")
            for ch, value in enumerate(row):
                x = float(value)
                self._raw[ch].append(x)
                self._filtered[ch].append(self._filters[ch].step(x))
            self.pushed += 1
            self._since_point += 1

    def due(self) -> bool:
        return self.pushed >= self.cfg.warm_samples and self._since_point >= self.cfg.step_samples

    def snapshot(self) -> MetricsSnapshot | None:
        if not self.due():
            return None
        self._since_point = 0
        return MetricsSnapshot(self._generation, self.pushed, tuple(tuple(b) for b in self._raw),
                               tuple(tuple(b) for b in self._filtered))

    def record(self, snap: MetricsSnapshot, points: Sequence[MetricPoint]) -> None:
        if snap.generation != self._generation:
            return
        for ch, point in enumerate(points):
            self._trend[ch].append(point)

    def trend(self) -> list[tuple[MetricPoint, ...]]:
        return [tuple(t) for t in self._trend]
