from collections import deque
from collections.abc import Sequence

from .assess import ChannelQuality, assess_channel
from .config import QualityConfig
from .metrics import detrend


class QualityMonitor:
    """Rolling per-channel buffers. Not thread-safe: the caller locks."""

    def __init__(self, cfg: QualityConfig, max_trace_sec: float = 0.0):
        self.cfg = cfg
        size = max(cfg.window_samples, round(max_trace_sec * cfg.sample_rate_hz))
        self._buffers = [deque(maxlen=size) for _ in range(cfg.n_channels)]

    def push_block(self, samples: Sequence[Sequence[int]]) -> None:
        for row in samples:
            if len(row) != self.cfg.n_channels:
                raise ValueError(f"expected {self.cfg.n_channels} channels per sample, got {len(row)}")
            for buf, value in zip(self._buffers, row):
                buf.append(value)

    def reset(self) -> None:
        for buf in self._buffers:
            buf.clear()

    def assess(self) -> tuple[ChannelQuality, ...]:
        return tuple(assess_channel(list(buf), self.cfg, ch) for ch, buf in enumerate(self._buffers, start=1))

    def trace(self, seconds: float, decimate: int = 1) -> list[list[float]]:
        n = round(seconds * self.cfg.sample_rate_hz)
        return [detrend([c * self.cfg.uv_per_count for c in list(buf)[-n:]])[::decimate] for buf in self._buffers]
