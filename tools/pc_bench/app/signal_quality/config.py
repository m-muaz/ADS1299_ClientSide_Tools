import math
from collections.abc import Mapping
from dataclasses import dataclass


class QualityConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Band:
    amber: float
    red: float


@dataclass(frozen=True)
class QualityConfig:
    sample_rate_hz: int
    n_channels: int
    uv_per_count: float
    full_scale_counts: int
    saturation_fraction: float
    window_sec: float
    line_freqs_hz: tuple[float, ...]
    flat_ptp_uv: float
    rms_uv: Band
    ptp_uv: Band
    line_ratio: Band
    saturated_fraction: Band

    @property
    def window_samples(self) -> int:
        return round(self.window_sec * self.sample_rate_hz)

    @classmethod
    def from_mapping(cls, data: Mapping) -> "QualityConfig":
        if not isinstance(data, Mapping):
            raise QualityConfigError(f"quality config: expected a mapping, got {type(data).__name__}")
        bands = ("rms_uv", "ptp_uv", "line_ratio", "saturated_fraction")
        scalars = ("sample_rate_hz", "n_channels", "uv_per_count", "full_scale_counts", "saturation_fraction",
                   "window_sec", "line_freqs_hz", "flat_ptp_uv")
        expected = set(scalars) | set(bands)
        if set(data) - expected:
            raise QualityConfigError(f"quality config: unknown key(s) {sorted(set(data) - expected)}")
        if expected - set(data):
            raise QualityConfigError(f"quality config: missing key(s) {sorted(expected - set(data))}")
        kwargs = {k: data[k] for k in scalars}
        kwargs["line_freqs_hz"] = tuple(data["line_freqs_hz"])
        for name in bands:
            raw = data[name]
            if not isinstance(raw, Mapping) or set(raw) != {"amber", "red"}:
                raise QualityConfigError(f"quality config: {name} needs exactly amber and red")
            kwargs[name] = Band(raw["amber"], raw["red"])
        cfg = cls(**kwargs)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        errors = []

        def check(cond: bool, msg: str) -> None:
            if not cond:
                errors.append(msg)

        check(self.sample_rate_hz > 0, "sample_rate_hz must be > 0")
        check(self.n_channels >= 1, "n_channels must be >= 1")
        check(self.uv_per_count > 0, "uv_per_count must be > 0")
        check(self.full_scale_counts > 0, "full_scale_counts must be > 0")
        check(0 < self.saturation_fraction <= 1, "saturation_fraction must be in (0, 1]")
        check(self.flat_ptp_uv >= 0, "flat_ptp_uv must be >= 0")
        check(len(self.line_freqs_hz) >= 1, "line_freqs_hz must not be empty")
        n = self.window_sec * self.sample_rate_hz
        check(self.window_sec > 0 and math.isclose(n, round(n), abs_tol=1e-9), "window_sec * sample_rate_hz must be a whole number of samples")
        for f in self.line_freqs_hz:
            check(0 < f < self.sample_rate_hz / 2, f"line frequency {f} must be below Nyquist")
            cycles = self.window_sec * f
            check(math.isclose(cycles, round(cycles), abs_tol=1e-9), f"window_sec must hold a whole number of {f} Hz cycles (line frequency / window_sec)")
        for name in ("rms_uv", "ptp_uv", "line_ratio", "saturated_fraction"):
            band: Band = getattr(self, name)
            check(band.amber <= band.red, f"{name}: amber must be <= red")
        if errors:
            raise QualityConfigError("; ".join(errors))
