import json
import os
import struct
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from app.devices import protocol

MAGIC = b"EXGPKT01"
RECORD = struct.Struct("<ddH")
SCHEMA_VERSION = "pkt-0.1"
FSYNC_EVERY_SEC = 5.0
CLOCKS = {"host_utc": "time.time", "host_monotonic": "time.perf_counter"}


@dataclass(frozen=True)
class PacketRx:
    host_utc: float
    host_monotonic: float
    payload: bytes


@dataclass(frozen=True)
class PacketLog:
    packets: list[PacketRx]
    truncated: bool


class PacketLogWriter:
    """Every payload received from the board, CRC-bad ones included, with two host clocks."""

    def __init__(self, path: Path, role: str, simulated: bool, clock_utc: Callable[[], float] = time.time,
                 clock_mono: Callable[[], float] = time.perf_counter):
        self.path = Path(path)
        self.meta_path = self.path.with_name(self.path.stem + "_meta.json")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.role, self.simulated = role, simulated
        self._clock_utc, self._clock_mono = clock_utc, clock_mono
        self._lock = threading.Lock()
        self.windows: list[dict] = []
        self._f = open(self.path, "wb")
        self._f.write(MAGIC)
        self._started_utc = clock_utc()
        self._last_sync = clock_mono()
        self.n_packets = self.n_crc_fail = self.n_gaps = 0
        self.first_counter: int | None = None
        self.last_counter: int | None = None
        self._write_meta(complete=False, closed_utc=None)

    def write(self, rx: PacketRx) -> None:
        with self._lock:
            self._write(rx)

    def _write(self, rx: PacketRx) -> None:
        self._f.write(RECORD.pack(rx.host_utc, rx.host_monotonic, len(rx.payload)) + rx.payload)
        self._f.flush()
        self.n_packets += 1
        parsed = protocol.parse_ads_packet(rx.payload)
        if parsed is None:
            self.n_crc_fail += 1
        else:
            counter = parsed[0]
            if self.last_counter is not None and counter != self.last_counter + 1:
                self.n_gaps += 1
            self.first_counter = counter if self.first_counter is None else self.first_counter
            self.last_counter = counter
        if self._clock_mono() - self._last_sync >= FSYNC_EVERY_SEC:
            os.fsync(self._f.fileno())
            self._last_sync = self._clock_mono()

    def open_window(self, kind: str, **fields) -> int:
        with self._lock:
            window = {"id": len(self.windows) + 1, "kind": kind, **fields, "host_utc_start": self._clock_utc(),
                      "host_utc_end": None, "host_monotonic_start": self._clock_mono(), "host_monotonic_end": None,
                      "first_counter": self.last_counter, "last_counter": None}
            self.windows.append(window)
            self._write_meta(complete=False, closed_utc=None)
            return window["id"]

    def close_window(self, window_id: int, **fields) -> None:
        with self._lock:
            window = self.windows[window_id - 1]
            window.update(fields, host_utc_end=self._clock_utc(), host_monotonic_end=self._clock_mono())
            if window["last_counter"] is None:
                window["last_counter"] = self.last_counter
            self._write_meta(complete=self._f.closed, closed_utc=None)

    def close(self) -> None:
        with self._lock:
            self._close()

    def _close(self) -> None:
        if self._f.closed:
            return
        self._f.flush()
        os.fsync(self._f.fileno())
        self._f.close()
        self._write_meta(complete=True, closed_utc=self._clock_utc())

    def _write_meta(self, complete: bool, closed_utc: float | None) -> None:
        meta = {"schema_version": SCHEMA_VERSION, "simulated": self.simulated, "role": self.role,
                "packet_size": protocol.ADS_PACKET_SIZE, "record_format": "<d host_utc, <d host_monotonic, <H length, payload",
                "clocks": CLOCKS, "n_packets": self.n_packets, "n_crc_fail": self.n_crc_fail, "first_counter": self.first_counter,
                "last_counter": self.last_counter, "n_counter_gaps": self.n_gaps, "started_host_utc": self._started_utc,
                "closed_host_utc": closed_utc, "complete": complete, "injection_windows": self.windows}
        self.meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def read_packet_log(path: Path) -> PacketLog:
    data = Path(path).read_bytes()
    if data[: len(MAGIC)] != MAGIC:
        raise ValueError(f"{path}: not a packet log (bad magic)")
    pos, packets, truncated = len(MAGIC), [], False
    while pos < len(data):
        if pos + RECORD.size > len(data):
            truncated = True
            break
        utc, mono, length = RECORD.unpack_from(data, pos)
        pos += RECORD.size
        if pos + length > len(data):
            truncated = True
            break
        packets.append(PacketRx(utc, mono, data[pos: pos + length]))
        pos += length
    return PacketLog(packets, truncated)


def iter_samples(path: Path) -> Iterator[tuple[int, int, float, list[int], float, float]]:
    """(counter, index_in_packet, device_timestamp, counts, host_utc, host_monotonic) for CRC-valid packets."""
    for rx in read_packet_log(path).packets:
        parsed = protocol.parse_ads_packet(rx.payload)
        if parsed is None:
            continue
        counter, samples, stamps = parsed
        for i, (row, stamp) in enumerate(zip(samples, stamps)):
            yield counter, i, stamp, row, rx.host_utc, rx.host_monotonic
