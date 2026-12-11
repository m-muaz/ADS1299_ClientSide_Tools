"""Simulated legacy ADS1299 board. Speaks the CMD_SET_TIME protocol over a bleak-shaped client and
produces what its SD card would hold. All output is synthetic and labeled SIMULATED."""

import asyncio
import csv
import json
import math
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from app.devices import protocol
from app.sync.device_sync import SyncRecord

SD_COLUMNS = ["sample_index", *[f"ch{i}" for i in range(1, protocol.ADS_CHANNELS + 1)], "timestamp_boot"]
SD_CSV = "SIMULATED_exg.csv"
SD_META = "SIMULATED_meta.json"
SIM_ACK_TIMEOUT_SEC = 0.5
SIM_DATA_CHAR_UUID = "0000ab51-0000-1000-8000-00805f9b34fb"
SIM_UV_PER_COUNT = 0.02235
STREAM_POLL_SEC = 0.04
FAULT_KINDS = ("flat", "saturated", "line_noise", "noisy")
FULL_SCALE = 8388607
SIM_SERIES_OHM = 2200.0
SIM_TONE_PHASE = 0.7
SIM_TONE_CYCLES_PER_SAMPLE = 31.25 / protocol.ADS_SAMPLE_RATE_HZ
DEFAULT_ELECTRODE_KOHM = {1: 8.0, 2: 12.0, 3: 15.0, 4: 10.0, 5: 9.0, 6: 14.0, 7: 11.0, 8: 13.0, "ref": 6.0}
SIM_CURRENT_A = {0x00: 6e-9, 0x04: 24e-9, 0x08: 6e-6, 0x0C: 24e-6}
BOARD_LOFF_DEFAULT = 0x02
SCHEDULE_PAST_TOLERANCE_SEC = 1.0  # sd_writer.c:28-29: requested_uptime must lie in [now - 1.0, now + 60.0]
SCHEDULE_AHEAD_MAX_SEC = 60.0
SIM_MTU = 517
SIM_SERVICE_UUIDS = ("0000abf0-0000-1000-8000-00805f9b34fb",)


def sim_counts(seed: int, n: int, faults: "SimFaults | None" = None) -> list[int]:
    """Counts of sample n, a pure function of (seed, n): the SD export and the packet stream agree exactly."""
    rng = random.Random(seed * 1_000_003 + n)
    t = n / protocol.ADS_SAMPLE_RATE_HZ
    row = []
    for ch in range(protocol.ADS_CHANNELS):
        value = int(1000 * math.sin(2 * math.pi * 10 * t + ch) + rng.gauss(0, 20))
        kind = (faults.channel_faults.get(ch + 1) if faults else None)
        if kind == "flat":
            value = 0
        elif kind == "saturated":
            value = FULL_SCALE if n % 2 else -FULL_SCALE
        elif kind == "line_noise":
            value += int(6000 * math.sin(2 * math.pi * 60 * t))
        elif kind == "noisy":
            value += int(rng.gauss(0, 12000))
        row.append(value)
    return row


@dataclass(frozen=True)
class SimFaults:
    connect_fail: bool = False
    no_ack: bool = False
    link_latency_s: float = 0.0
    channel_faults: dict = field(default_factory=dict)
    drop_stream_after_s: float | None = None
    electrode_kohm: dict = field(default_factory=dict)
    session_state: int = protocol.SESSION_PREPARE
    sd_fail: bool = False


FAULT_PRESETS = {"connect_fail": {"connect_fail": True}, "no_ack": {"no_ack": True},
                 "high_impedance": {"electrode_kohm": {3: 60.0, 6: 400.0}}, "open_electrode": {"electrode_kohm": {3: None}},
                 "boot_recording": {"session_state": protocol.SESSION_RECORDING}, "sd_fail": {"sd_fail": True}}


class SimBoard:
    def __init__(self, role: str, clock: Callable[[], float] = time.time, seed: int = 0,
                 faults: SimFaults | None = None, uptime_at_start_s: float = 30.0):
        self.role = role
        self.faults = faults or SimFaults()
        self.seed = seed
        self._clock = clock
        self._t0 = clock() - uptime_at_start_s
        self.unix_time_at_sync: float | None = None
        self.uptime_at_sync_s: float | None = None
        self._emitted_blocks = 0
        self.session_state = self.faults.session_state
        self.leadoff = (BOARD_LOFF_DEFAULT, 0, 0)
        self.injection_epochs: list[tuple[int, int, int, int]] = []
        self.anchor: tuple[float, float] | None = None
        self.recording_request: dict | None = None
        self.pending_start: tuple[float, float] | None = None
        self.recording_started: tuple[float, float] | None = None
        self.command_log: list[bytes] = []
        self.meta_lines: list[str] = []
        if self.session_state == protocol.SESSION_RECORDING:
            self.recording_started = (clock(), self.uptime())

    def start_stream(self) -> None:
        self._emitted_blocks = int(self.uptime() * protocol.ADS_SAMPLE_RATE_HZ) // protocol.SAMPLES_PER_BLOCK

    def packets_until(self, uptime_s: float) -> list[bytes]:
        self._cross_scheduled_start()
        total = int(uptime_s * protocol.ADS_SAMPLE_RATE_HZ) // protocol.SAMPLES_PER_BLOCK
        packets = []
        for block in range(self._emitted_blocks, total):
            first = block * protocol.SAMPLES_PER_BLOCK
            idx = range(first, first + protocol.SAMPLES_PER_BLOCK)
            packets.append(protocol.build_ads_packet(block, [self._with_tone(n, sim_counts(self.seed, n, self.faults)) for n in idx],
                                                     [n / protocol.ADS_SAMPLE_RATE_HZ for n in idx]))
        self._emitted_blocks = max(self._emitted_blocks, total)
        return packets

    def uptime(self) -> float:
        return self._clock() - self._t0

    def electrode_kohm(self, key) -> float | None:
        if key in self.faults.electrode_kohm:
            return self.faults.electrode_kohm[key]
        return DEFAULT_ELECTRODE_KOHM[key]

    def _epoch_at(self, n: int) -> tuple[int, int, int] | None:
        found = None
        for start, loff, sensp, sensn in self.injection_epochs:
            if start <= n:
                found = (loff, sensp, sensn)
        return found

    def _with_tone(self, n: int, row: list[int]) -> list[int]:
        epoch = self._epoch_at(n)
        if epoch is None or (epoch[1] == 0 and epoch[2] == 0):
            return row
        loff, sensp, sensn = epoch
        phase = math.sin(2 * math.pi * SIM_TONE_CYCLES_PER_SAMPLE * n + SIM_TONE_PHASE)
        current = SIM_CURRENT_A[loff & 0x0C]
        out = []
        for ch, value in enumerate(row, start=1):
            parts = ([self.electrode_kohm(ch)] if sensn >> (ch - 1) & 1 else []) + ([self.electrode_kohm("ref")] if sensp else [])
            if not parts:
                out.append(value)
                continue
            if any(p is None for p in parts):
                amplitude = 2.0 * FULL_SCALE
            else:
                ohms = sum(parts) * 1000.0 + SIM_SERIES_OHM
                amplitude = (4 / math.pi) * current * ohms / (SIM_UV_PER_COUNT * 1e-6)
            out.append(int(max(-FULL_SCALE, min(FULL_SCALE, value + amplitude * phase))))
        return out

    def _set_leadoff(self, loff: int, sensp: int, sensn: int) -> None:
        self.leadoff = (loff, sensp, sensn)
        self.injection_epochs.append((math.ceil(self.uptime() * protocol.ADS_SAMPLE_RATE_HZ), loff, sensp, sensn))

    def handle_command(self, data: bytes) -> list[bytes]:
        if not data:
            raise ValueError("simulated board got an empty command")
        self._cross_scheduled_start()
        self.command_log.append(bytes(data))
        cmd = data[0]
        if cmd in (protocol.CMD_START_STREAM, protocol.CMD_STOP_STREAM):
            return []
        if cmd == protocol.CMD_SET_TIME:
            unix_time = protocol.decode_set_time(data)
            self.receive_set_time(unix_time)
            return [protocol.encode_set_time(unix_time)]
        if cmd == protocol.CMD_TIME_SYNC:
            micros = int(self.uptime() * 1e6)
            return [protocol.TIME_SYNC_REPLY.pack(protocol.CMD_TIME_SYNC, micros, micros)]
        if cmd == protocol.CMD_SET_TIME_AT:
            self.anchor = protocol.decode_set_time_at(data)
            return [protocol.encode_set_time_at(*self.anchor)]
        if cmd == protocol.CMD_LEADOFF:
            return [self._leadoff_command(data)]
        if cmd == protocol.CMD_SESSION_STATE:
            return [self._session_command(data)]
        if cmd == protocol.CMD_META_IMPEDANCE:
            return [self._meta_impedance_command(data)]
        raise ValueError(f"simulated board does not handle command {bytes(data)!r}")

    def _leadoff_command(self, data: bytes) -> bytes:
        if len(data) != protocol.LEADOFF_SET.size:
            return protocol.encode_leadoff_ack(1, *self.leadoff)
        _, loff, sensp, sensn, _config4, _flags = protocol.LEADOFF_SET.unpack(data)
        locked = self.session_state == protocol.SESSION_RECORDING or self.pending_start is not None
        if (sensp or sensn) and locked:
            return protocol.encode_leadoff_ack(protocol.LEADOFF_STATUS_ERROR, *self.leadoff)
        self._set_leadoff(loff, sensp, sensn)
        return protocol.encode_leadoff_ack(protocol.LEADOFF_STATUS_OK, loff, sensp, sensn)

    def _cross_scheduled_start(self) -> None:
        if self.pending_start is None or self.uptime() < self.pending_start[1]:
            return
        unix_time, uptime_s = self.pending_start
        self.pending_start = None
        if self.faults.sd_fail:
            self.session_state = protocol.SESSION_FAULT
        else:
            self.session_state = protocol.SESSION_RECORDING
            self.recording_started = (unix_time, uptime_s)

    def _session_ack(self, status: int, state: int, flags: int = 0, unix_time: float = 0.0, uptime_s: float = 0.0) -> bytes:
        leadoff = protocol.SESSION_FLAG_LEADOFF_ACTIVE if (self.leadoff[1] or self.leadoff[2]) else 0
        return protocol.encode_session_ack(status, state, flags | leadoff, unix_time, uptime_s)

    def _session_query(self) -> bytes:
        if self.pending_start is not None:
            return self._session_ack(protocol.SESSION_STATUS_OK, self.session_state, protocol.SESSION_FLAG_SCHEDULED, *self.pending_start)
        if self.session_state == protocol.SESSION_RECORDING and self.recording_started is not None:
            return self._session_ack(protocol.SESSION_STATUS_OK, self.session_state, 0, *self.recording_started)
        return self._session_ack(protocol.SESSION_STATUS_OK, self.session_state)

    def _meta_impedance_command(self, data: bytes) -> bytes:
        """CMD_META_IMPEDANCE: accepted in every state, one meta.txt line per valid request (ble_module.c)."""
        if len(data) < protocol.META_IMPEDANCE.size:
            return bytes([protocol.CMD_META_IMPEDANCE, protocol.META_STATUS_BAD_LENGTH])
        _, source, channel, verdict, current_na, ohm = protocol.META_IMPEDANCE.unpack(data[:protocol.META_IMPEDANCE.size])
        verdicts = {v: k for k, v in protocol.META_VERDICTS.items()}
        if source > protocol.META_SOURCE_MANUAL or channel > protocol.ADS_CHANNELS or verdict not in verdicts:
            return bytes([protocol.CMD_META_IMPEDANCE, protocol.META_STATUS_BAD_VALUE])
        kohm = "railed" if ohm < 0 else f"{ohm / 1000.0:.1f}"
        self.meta_lines.append(f"impedance source={('preflight', 'manual')[source]} ch={channel or 'REF'} kohm={kohm} "
                               f"verdict={verdicts[verdict]} current_na={current_na}")
        return bytes([protocol.CMD_META_IMPEDANCE, protocol.META_STATUS_OK])

    def _schedule_recording(self, flags: int, unix_time: float, uptime_s: float) -> bytes:
        state = self.session_state
        if self.pending_start is not None:
            return self._session_ack(protocol.SESSION_STATUS_BAD_STATE, state, protocol.SESSION_FLAG_SCHEDULED, *self.pending_start)
        if state != protocol.SESSION_PREPARE:
            return self._session_ack(protocol.SESSION_STATUS_BAD_STATE, state)
        now = self.uptime()
        in_window = math.isfinite(unix_time) and math.isfinite(uptime_s) and now - SCHEDULE_PAST_TOLERANCE_SEC <= uptime_s <= now + SCHEDULE_AHEAD_MAX_SEC
        if not flags & protocol.SESSION_FLAG_SCHEDULED or not in_window:
            return self._session_ack(protocol.SESSION_STATUS_BAD_TIME, state)
        self.pending_start = (unix_time, uptime_s)
        self.recording_request = {"flags": flags, "requested_unix": unix_time, "requested_uptime": uptime_s}
        return self._session_ack(protocol.SESSION_STATUS_OK, state, protocol.SESSION_FLAG_SCHEDULED, unix_time, uptime_s)

    def _session_command(self, data: bytes) -> bytes:
        """PREPARE -> RECORDING only as a scheduled start; any state -> PREPARE or FAULT (sd_writer.c)."""
        if len(data) < protocol.SESSION_STATE_SET.size:
            return self._session_ack(protocol.SESSION_STATUS_BAD_STATE, self.session_state)
        _, state, flags, unix_time, uptime_s = protocol.SESSION_STATE_SET.unpack(data[:protocol.SESSION_STATE_SET.size])
        if state == protocol.SESSION_QUERY:
            return self._session_query()
        if state > protocol.SESSION_FAULT:
            return self._session_ack(protocol.SESSION_STATUS_BAD_STATE, self.session_state)
        if state != protocol.SESSION_PREPARE and (self.leadoff[1] or self.leadoff[2]):
            self._set_leadoff(BOARD_LOFF_DEFAULT, 0, 0)
        if state == protocol.SESSION_RECORDING:
            return self._schedule_recording(flags, unix_time, uptime_s)
        self.pending_start = None
        if self.session_state == protocol.SESSION_RECORDING:
            self.meta_lines.append(f"close {SD_CSV}")
        self.session_state = state
        return self._session_ack(protocol.SESSION_STATUS_OK, state, 0, 0.0, self.uptime())

    def receive_set_time(self, unix_time: float) -> None:
        self.unix_time_at_sync = unix_time
        self.uptime_at_sync_s = self.uptime() + self.faults.link_latency_s

    def export_sd(self, out_dir: Path) -> Path:
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        n_samples = int(self.uptime() * protocol.ADS_SAMPLE_RATE_HZ)
        with open(out_dir / SD_CSV, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(SD_COLUMNS)
            for n in range(n_samples):
                t = n / protocol.ADS_SAMPLE_RATE_HZ
                writer.writerow([n, *sim_counts(self.seed, n, self.faults), f"{t:.6f}"])
        meta = {
            "simulated": True,
            "role": self.role,
            "sample_rate_hz": protocol.ADS_SAMPLE_RATE_HZ,
            "unix_time_at_sync": self.unix_time_at_sync,
            "uptime_at_sync_s": self.uptime_at_sync_s,
            "anchor_unix_uptime": self.anchor,
            "recording_request": self.recording_request,
            "recording_started_uptime": self.recording_started[1] if self.recording_started else None,
        }
        (out_dir / SD_META).write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return out_dir


class SimClient:
    address = "SIM:00:00:00"

    def __init__(self, board: SimBoard, disconnected_callback: Callable | None = None):
        self._board = board
        self._notify: dict[str, Callable] = {}
        self._stream_task: asyncio.Task | None = None
        self._disconnected = disconnected_callback
        self.connects = 0
        self.services = [SimpleNamespace(uuid=u) for u in SIM_SERVICE_UUIDS]
        self.mtu_size = SIM_MTU

    async def __aenter__(self):
        if self._board.faults.connect_fail:
            raise ConnectionError("simulated connect failure")
        self.connects += 1
        return self

    async def __aexit__(self, *exc) -> None:
        await self._cancel_stream()

    async def _cancel_stream(self) -> None:
        if self._stream_task is not None:
            self._stream_task.cancel()
            await asyncio.gather(self._stream_task, return_exceptions=True)
            self._stream_task = None

    async def _stream(self, callback: Callable) -> None:
        board = self._board
        started = board.uptime()
        while True:
            await asyncio.sleep(STREAM_POLL_SEC)
            limit = board.faults.drop_stream_after_s
            if limit is not None and board.uptime() - started >= limit:
                if self._disconnected is not None:
                    self._disconnected(self)
                return
            for payload in board.packets_until(board.uptime()):
                callback(None, bytearray(payload))

    async def start_notify(self, uuid: str, callback: Callable) -> None:
        self._notify[uuid] = callback
        if uuid == SIM_DATA_CHAR_UUID:
            self._board.start_stream()
            self._stream_task = asyncio.get_running_loop().create_task(self._stream(callback))

    async def stop_notify(self, uuid: str) -> None:
        self._notify.pop(uuid, None)
        if uuid == SIM_DATA_CHAR_UUID:
            await self._cancel_stream()

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool = False) -> None:
        if uuid != protocol.COMMAND_CHAR_UUID:
            raise ValueError(f"simulated board does not handle write {uuid} {bytes(data)!r}")
        replies = self._board.handle_command(bytes(data))
        callback = self._notify.get(protocol.STATUS_CHAR_UUID)
        if not self._board.faults.no_ack and callback is not None:
            for reply in replies:
                callback(None, bytearray(reply))


async def sync_sim(role: str, clock: Callable[[], float] | None, faults: SimFaults | None):
    from app.sync.ear_eeg_sync import sync_with_client

    board = SimBoard(role, clock=clock or time.time, faults=faults)
    try:
        async with SimClient(board) as client:
            record = await sync_with_client(client, role, client.address, clock=board._clock, ack_timeout_sec=SIM_ACK_TIMEOUT_SEC)
    except Exception as exc:
        record = SyncRecord(role, SimClient.address, "gatt_struct", board._clock(), "error", repr(exc))
    return record, board

