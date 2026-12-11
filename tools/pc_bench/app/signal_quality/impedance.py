"""Electrode impedance math and verdicts. Pure: no I/O, no clock, no randomness.

Deviation note: the math is vendored, not imported, from EXG_Firmware_UT (branch full_EEG, commit
a233663caf25b7cbb35609a5ab4553242a6e3120): tools/ble_tool/exg_ble_protocol.py (goertzel_amplitude,
impedance_ohms, LEADOFF_CURRENT_A, SQUARE_WAVE_FUNDAMENTAL) and tools/ble_tool/impedance.py (classify,
analyse_window, trimmed). Re-sync by comparing the golden values in tests/signal_quality/test_impedance.py.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .config import QualityConfigError

SAMPLE_RATE_HZ = 250.0
FULL_SCALE_COUNTS = 2 ** 23
RAILED_FRACTION = 0.98
TONE_HZ = 31.25
SQUARE_WAVE_FUNDAMENTAL = 4.0 / math.pi
CURRENT_A = {"6nA": 6e-9, "24nA": 24e-9, "6uA": 6e-6, "24uA": 24e-6}
LOFF_MAG_BITS = {"6nA": 0x00, "24nA": 0x04, "6uA": 0x08, "24uA": 0x0C}
LOFF_TONE_31P25_HZ = 0x02
LOFF_DEFAULT = 0x02
GREEN, AMBER, RED, OPEN, NOT_MEASURABLE, NO_DATA = "green", "amber", "red", "open", "not_measurable", "no_data"
_RANK = {GREEN: 0, AMBER: 1, RED: 2, OPEN: 3}
PASS_MAX_CHOICES = (GREEN, AMBER)
SIDES = ("left", "right")
BIAS_REASON = "not measurable: the powered BIAS output carries the return current"
SCHEMA_VERSION = "imp-0.1"


@dataclass(frozen=True)
class ImpedanceConfig:
    enabled: bool
    current: str
    window_sec: float
    settle_sec: float
    post_clear_discard_sec: float
    series_ohm: float
    green_max_kohm: float
    amber_max_kohm: float
    pass_max: str
    measure_reference: bool
    reference_channel: int
    capture_retries: int
    command_timeout_sec: float
    layout: Mapping

    @property
    def current_a(self) -> float:
        return CURRENT_A[self.current]

    @property
    def loff(self) -> int:
        return LOFF_MAG_BITS[self.current] | LOFF_TONE_31P25_HZ

    @property
    def window_samples(self) -> int:
        return round(self.window_sec * SAMPLE_RATE_HZ)

    @property
    def settle_samples(self) -> int:
        return round(self.settle_sec * SAMPLE_RATE_HZ)

    @property
    def channels(self) -> tuple[int, ...]:
        return tuple(sorted([*self.layout["left"], *self.layout["right"]]))

    def side_of(self, channel: int) -> str:
        return "left" if channel in self.layout["left"] else "right"

    @classmethod
    def from_mapping(cls, data: Mapping) -> "ImpedanceConfig":
        if not isinstance(data, Mapping):
            raise QualityConfigError(f"impedance config: expected a mapping, got {type(data).__name__}")
        names = set(cls.__dataclass_fields__)
        if set(data) - names:
            raise QualityConfigError(f"impedance config: unknown key(s) {sorted(set(data) - names)}")
        if names - set(data):
            raise QualityConfigError(f"impedance config: missing key(s) {sorted(names - set(data))}")
        cfg = cls(**{k: data[k] for k in names})
        cfg.validate()
        return cfg

    def validate(self) -> None:
        errors = []

        def check(cond: bool, msg: str) -> None:
            if not cond:
                errors.append(msg)

        check(self.current in CURRENT_A, f"current must be one of {list(CURRENT_A)}, got {self.current!r}")
        samples = self.window_sec * SAMPLE_RATE_HZ
        check(self.window_sec > 0 and math.isclose(samples, round(samples), abs_tol=1e-9) and round(samples) % 8 == 0,
              f"window_sec {self.window_sec} must hold a whole multiple of 8 samples at {SAMPLE_RATE_HZ:g} Hz")
        check(self.settle_sec >= 0 and self.post_clear_discard_sec >= 0, "settle_sec and post_clear_discard_sec must be >= 0")
        check(self.series_ohm >= 0, "series_ohm must be >= 0")
        check(0 < self.green_max_kohm <= self.amber_max_kohm, "need 0 < green_max_kohm <= amber_max_kohm")
        check(self.pass_max in PASS_MAX_CHOICES, f"pass_max must be one of {list(PASS_MAX_CHOICES)}")
        check(self.capture_retries >= 0 and self.command_timeout_sec > 0, "capture_retries must be >= 0 and command_timeout_sec > 0")
        layout = self.layout
        ok_layout = isinstance(layout, Mapping) and set(layout) == {"left", "right", "reference_side", "bias_side"}
        check(ok_layout, "layout needs exactly left, right, reference_side, bias_side")
        if ok_layout:
            check(layout["reference_side"] in SIDES and layout["bias_side"] in SIDES and layout["reference_side"] != layout["bias_side"],
                  "layout reference_side and bias_side must be different values of left/right")
            both = [*layout["left"], *layout["right"]]
            check(len(set(both)) == len(both), "layout left and right must not repeat a channel")
            check(self.reference_channel in both, "reference_channel must be one of the layout channels")
        if errors:
            raise QualityConfigError("impedance config: " + "; ".join(errors))

    def check_channels(self, n_channels: int) -> None:
        if sorted(self.channels) != list(range(1, n_channels + 1)):
            raise QualityConfigError(f"impedance config: layout left + right must be a permutation of 1..{n_channels}")


@dataclass(frozen=True)
class ElectrodeReading:
    id: str
    kind: str
    channel: int
    side: str
    kohm: float | None
    status: str
    amplitude_counts: float
    peak_counts: int
    railed: bool
    baseline_counts: float


@dataclass(frozen=True)
class SweepResult:
    sweep_id: int
    readings: tuple[ElectrodeReading, ...]
    passed: bool
    blocking: tuple[str, ...]
    error: str | None
    incomplete: bool
    clear_ok: bool
    aborted: bool = False
    board_state: int | None = None
    started: bool = False
    clear_ack: object | None = None


@dataclass(frozen=True)
class Step:
    label: str
    kind: str
    channel: int | None
    sensp: int
    sensn: int


def goertzel_amplitude(samples: Sequence[float], f0: float, fs: float) -> complex:
    n = len(samples)
    if n == 0:
        raise ValueError("no samples")
    omega = 2.0 * math.pi * (f0 * n / fs) / n
    cos_w = math.cos(omega)
    coeff = 2.0 * cos_w
    s_prev = s_prev2 = 0.0
    for value in samples:
        s_prev, s_prev2 = value + coeff * s_prev - s_prev2, s_prev
    return complex(s_prev - s_prev2 * cos_w, s_prev2 * math.sin(omega)) * (2.0 / n)


def impedance_ohms(amplitude_v: float, current_a: float, series_ohm: float = 0.0) -> float:
    if current_a <= 0.0:
        raise ValueError("current must be positive")
    return max(abs(amplitude_v) / (SQUARE_WAVE_FUNDAMENTAL * current_a) - series_ohm, 0.0)


def classify(kohm: float, railed: bool, green_max_kohm: float, amber_max_kohm: float) -> str:
    if railed:
        return OPEN
    return GREEN if kohm <= green_max_kohm else AMBER if kohm <= amber_max_kohm else RED


def analyse_window(rows: Sequence[Sequence[int]], channel: int, cfg: ImpedanceConfig, uv_per_count: float,
                   baseline_bin: complex = 0j) -> tuple[float, float, int, bool, complex]:
    """(kohm, amplitude_counts, peak_counts, railed, raw_bin) for the 1-based channel column of a captured window."""
    counts = [row[channel - 1] for row in rows]
    peak = max((abs(v) for v in counts), default=0)
    raw = goertzel_amplitude(counts, TONE_HZ, SAMPLE_RATE_HZ)
    amplitude = abs(raw - baseline_bin)
    ohms = impedance_ohms(amplitude * uv_per_count * 1e-6, cfg.current_a, cfg.series_ohm)
    return ohms / 1000.0, amplitude, peak, peak >= RAILED_FRACTION * FULL_SCALE_COUNTS, raw


def plan_steps(cfg: ImpedanceConfig) -> tuple[Step, ...]:
    steps = [Step("baseline", "baseline", None, 0, 0)]
    steps += [Step(f"ch{ch}", "channel", ch, 0, 1 << (ch - 1)) for ch in cfg.channels]
    if cfg.measure_reference:
        steps.append(Step("ref", "reference", cfg.reference_channel, 1 << (cfg.reference_channel - 1), 0))
    return tuple(steps)


def evaluate(readings: Sequence[ElectrodeReading], required_channels: Sequence[int], pass_max: str,
             measure_reference: bool) -> tuple[bool, tuple[str, ...]]:
    limit = _RANK[pass_max]
    by_id = {r.id: r for r in readings}
    wanted = [f"ch{ch}" for ch in required_channels] + (["ref"] if measure_reference else [])
    blocking = tuple(i for i in wanted if i not in by_id or _RANK[by_id[i].status] > limit)
    return not blocking, blocking
