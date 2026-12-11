import struct
from collections.abc import Sequence
from dataclasses import dataclass

RELAY_PORT_RANGE = (1024, 65535)
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
SAMPLES_PER_DATAGRAM = 3
VALUES_PER_SAMPLE = 32
CHANNELS = 8
TIMESTAMP_SLOT = 30
DATAGRAM_BYTES = SAMPLES_PER_DATAGRAM * VALUES_PER_SAMPLE * 8
FIRMWARE_UV_PER_COUNT = 2 * 4.5 / 24 / 2**24 * 1e6
_DATAGRAM = struct.Struct(f"<{SAMPLES_PER_DATAGRAM * VALUES_PER_SAMPLE}d")
_PAD = (0.0,) * (TIMESTAMP_SLOT - 1 - CHANNELS)


@dataclass(frozen=True)
class RelaySettings:
    enabled: bool
    host: str
    port: int


class RelayFormatter:
    """Firmware wire format for the OpenBCI GUI: 32 float64 per sample, 3 samples per datagram, little-endian.

    The counter advances only for samples that are emitted, so dropped samples leave no counter gap.
    The timestamp slot carries the device sample time (device clock), not host time.
    """

    def __init__(self) -> None:
        self._counter = 0
        self._queue: list[tuple[tuple[float, ...], float]] = []

    @property
    def queued(self) -> int:
        return len(self._queue)

    def push_block(self, samples: Sequence[Sequence[int]], timestamps: Sequence[float]) -> list[bytes]:
        if len(samples) != len(timestamps):
            raise ValueError(f"relay: {len(samples)} samples but {len(timestamps)} timestamps")
        for raw, stamp in zip(samples, timestamps):
            if len(raw) != CHANNELS:
                raise ValueError(f"relay: expected {CHANNELS} channels, got {len(raw)}")
            self._queue.append((tuple(c * FIRMWARE_UV_PER_COUNT for c in raw), float(stamp)))
        datagrams = []
        while len(self._queue) >= SAMPLES_PER_DATAGRAM:
            values = [v for uv, stamp in self._queue[:SAMPLES_PER_DATAGRAM] for v in self._row(uv, stamp)]
            datagrams.append(_DATAGRAM.pack(*values))
            del self._queue[:SAMPLES_PER_DATAGRAM]
        return datagrams

    def drop(self) -> int:
        dropped = len(self._queue)
        self._queue.clear()
        return dropped

    def reset(self) -> None:
        self._counter = 0
        self._queue.clear()

    def _row(self, uv: tuple[float, ...], stamp: float) -> tuple[float, ...]:
        row = (float(self._counter), *uv, *_PAD, stamp, 0.0)
        self._counter += 1
        return row
