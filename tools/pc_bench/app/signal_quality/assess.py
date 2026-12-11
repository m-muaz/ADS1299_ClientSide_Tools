from collections.abc import Sequence
from dataclasses import dataclass

from .config import Band, QualityConfig
from .metrics import detrend, line_ratio, peak_to_peak, rms, saturated_fraction

GREEN, AMBER, RED, NO_DATA = "green", "amber", "red", "no_data"
_RANK = {GREEN: 0, AMBER: 1, RED: 2}


@dataclass(frozen=True)
class ChannelQuality:
    channel: int
    status: str
    reasons: tuple[str, ...]
    rms_uv: float | None
    ptp_uv: float | None
    line_ratio: float | None
    line_hz: float | None
    saturated_fraction: float | None
    n_samples: int


def no_data(channel: int, n_samples: int = 0) -> ChannelQuality:
    return ChannelQuality(channel, NO_DATA, (), None, None, None, None, None, n_samples)


def _band_status(value: float, band: Band) -> str:
    return RED if value > band.red else AMBER if value > band.amber else GREEN


def assess_channel(counts: Sequence[float], cfg: QualityConfig, channel: int = 1) -> ChannelQuality:
    if len(counts) < cfg.window_samples:
        return no_data(channel, len(counts))
    window = list(counts)[-cfg.window_samples:]
    uv = detrend([c * cfg.uv_per_count for c in window])
    rms_uv, ptp_uv = rms(uv), peak_to_peak(uv)
    ratios = {f: line_ratio(uv, f, cfg.sample_rate_hz) for f in cfg.line_freqs_hz}
    line_hz = max(ratios, key=ratios.__getitem__)
    sat = saturated_fraction(window, cfg.saturation_fraction * cfg.full_scale_counts)
    checks = {"rms": _band_status(rms_uv, cfg.rms_uv), "ptp": _band_status(ptp_uv, cfg.ptp_uv),
              "line": _band_status(ratios[line_hz], cfg.line_ratio), "saturation": _band_status(sat, cfg.saturated_fraction)}
    reasons = [f"{name}:{s}" for name, s in checks.items() if s != GREEN]
    status = max(checks.values(), key=_RANK.__getitem__)
    if ptp_uv < cfg.flat_ptp_uv:
        reasons.append("flat:red")
        status = RED
    return ChannelQuality(channel, status, tuple(reasons), rms_uv, ptp_uv, ratios[line_hz], line_hz, sat, len(window))
