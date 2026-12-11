"""Subset of tools/ble_tool/exg_ble_protocol.py (ADS1299_BLE-full_EEG), vendored unchanged in behavior.

Vendored from EXG_Firmware_UT commit a233663caf25b7cbb35609a5ab4553242a6e3120 (branch full_EEG).
"""

import math
import struct
from dataclasses import dataclass

COMMAND_CHAR_UUID = "0000abf3-0000-1000-8000-00805f9b34fb"
STATUS_CHAR_UUID = "0000abf4-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR_UUID = "0000abf2-0000-1000-8000-00805f9b34fb"
DATA_CHAR_UUID = NOTIFY_CHAR_UUID
CMD_START_STREAM = 0x01
CMD_STOP_STREAM = 0x02
CMD_TIME_SYNC = 0x03
CMD_SET_TIME = 0x04
CMD_SET_TIME_AT = 0x05
CMD_LEADOFF = 0x06
CMD_SESSION_STATE = 0x07
CMD_META_IMPEDANCE = 0x09

SAMPLES_PER_BLOCK = 20
ADS_CHANNELS = 8
ADS_SAMPLE_RATE_HZ = 250
ADS_PACKET_HEADER = 0xAAAA
ADS_PACKET_SIZE = 2 + 4 + SAMPLES_PER_BLOCK * ADS_CHANNELS * 4 + SAMPLES_PER_BLOCK * 4 + 2
assert ADS_PACKET_SIZE == 728

_BODY = struct.Struct(f"<{SAMPLES_PER_BLOCK * ADS_CHANNELS}i{SAMPLES_PER_BLOCK}f")


def crc16_ccitt(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1
        crc &= 0xFFFF
    return crc


def build_ads_packet(counter: int, samples: list[list[int]], timestamps: list[float]) -> bytes:
    flat = [v for sample in samples for v in sample]
    body = struct.pack(">H", ADS_PACKET_HEADER) + struct.pack("<I", counter) + _BODY.pack(*flat, *timestamps)
    return body + struct.pack("<H", crc16_ccitt(body))


def parse_ads_packet(data: bytes):
    if len(data) != ADS_PACKET_SIZE:
        return None
    if struct.unpack_from(">H", data, 0)[0] != ADS_PACKET_HEADER:
        return None
    if crc16_ccitt(data[:-2]) != struct.unpack_from("<H", data, ADS_PACKET_SIZE - 2)[0]:
        return None
    counter = struct.unpack_from("<I", data, 2)[0]
    flat = _BODY.unpack_from(data, 6)
    n = SAMPLES_PER_BLOCK * ADS_CHANNELS
    samples = [list(flat[s * ADS_CHANNELS:(s + 1) * ADS_CHANNELS]) for s in range(SAMPLES_PER_BLOCK)]
    return counter, samples, list(flat[n:])


def encode_set_time(unix_time: float) -> bytes:
    return struct.pack("<Bd", CMD_SET_TIME, unix_time)


def decode_set_time(data: bytes) -> float | None:
    if len(data) < 9 or data[0] != CMD_SET_TIME:
        return None
    return struct.unpack("<d", bytes(data[1:9]))[0]


TIME_SYNC_REPLY = struct.Struct("<BQQ")
SET_TIME_AT = struct.Struct("<Bdd")

LEADOFF_SET = struct.Struct("<BBBBBB")
LEADOFF_ACK = struct.Struct("<BBBBBBBBBBBBB")
LEADOFF_ACK_MIN_SIZE = 9
LEADOFF_STATUS_OK, LEADOFF_STATUS_ERROR = 0, 4
LEADOFF_STATUS_TEXT = {0: "applied", 1: "bad request length", 2: "board not sampling (pump timeout)",
                       3: "register readback mismatch", 4: "device error"}

SESSION_STATE_SET = struct.Struct("<BBBdd")
SESSION_STATE_ACK = struct.Struct("<BBBBdd")
SESSION_STATE_ACK_SIZE = SESSION_STATE_ACK.size
SESSION_PREPARE, SESSION_RECORDING, SESSION_FAULT, SESSION_QUERY = 0, 1, 2, 0xFF
SESSION_FLAG_SCHEDULED = 0x01
SESSION_FLAG_LEADOFF_ACTIVE = 0x02
SESSION_FLAG_ADS_FILE_ERROR = 0x04
SESSION_STATUS_OK, SESSION_STATUS_BAD_STATE, SESSION_STATUS_BAD_TIME = 0, 1, 2
SESSION_STATE_NAMES = {0: "PREPARE", 1: "RECORDING", 2: "FAULT", 0xFF: "QUERY"}
SESSION_STATUS_TEXT = {0: "ok", 1: "invalid state transition", 2: "invalid scheduled time", 3: "storage error", 4: "firmware timeout"}

META_IMPEDANCE = struct.Struct("<BBBBHf")
META_IMPEDANCE_ACK_SIZE = 2
META_SOURCE_PREFLIGHT, META_SOURCE_MANUAL = 0, 1
META_VERDICTS = {"GOOD": 0, "WARN": 1, "FAIL": 2, "OPEN": 3}
META_CHANNEL_REF = 0
META_STATUS_OK, META_STATUS_BAD_LENGTH, META_STATUS_BAD_VALUE = 0, 1, 2
META_STATUS_TEXT = {0: "ok", 1: "bad request length", 2: "bad value"}

FRAGMENT_PREFIX = b"##"
MIN_MTU = 207


def encode_time_sync() -> bytes:
    return bytes([CMD_TIME_SYNC])


def decode_time_sync(data: bytes) -> tuple[int, int] | None:
    if len(data) < TIME_SYNC_REPLY.size or data[0] != CMD_TIME_SYNC:
        return None
    _, recv_us, send_us = TIME_SYNC_REPLY.unpack(bytes(data[:TIME_SYNC_REPLY.size]))
    return recv_us, send_us


def encode_set_time_at(unix_time: float, uptime_s: float) -> bytes:
    return SET_TIME_AT.pack(CMD_SET_TIME_AT, unix_time, uptime_s)


def decode_set_time_at(data: bytes) -> tuple[float, float] | None:
    if len(data) < SET_TIME_AT.size or data[0] != CMD_SET_TIME_AT:
        return None
    _, unix_time, uptime_s = SET_TIME_AT.unpack(bytes(data[:SET_TIME_AT.size]))
    return unix_time, uptime_s


def encode_leadoff(loff: int, sensp: int, sensn: int, config4: int = 0) -> bytes:
    return LEADOFF_SET.pack(CMD_LEADOFF, loff, sensp, sensn, config4, 0)


@dataclass(frozen=True)
class LeadoffAck:
    status: int
    loff: int
    sensp: int
    sensn: int

    @property
    def status_text(self) -> str:
        return LEADOFF_STATUS_TEXT.get(self.status, f"unknown status {self.status}")


def decode_leadoff_ack(data: bytes) -> LeadoffAck | None:
    if len(data) < LEADOFF_ACK_MIN_SIZE or data[0] != CMD_LEADOFF:
        return None
    return LeadoffAck(data[1], data[2], data[3], data[4])


def encode_session_query() -> bytes:
    return SESSION_STATE_SET.pack(CMD_SESSION_STATE, SESSION_QUERY, 0, 0.0, 0.0)


def encode_session_set(state: int, flags: int, requested_unix: float, target_uptime: float) -> bytes:
    return SESSION_STATE_SET.pack(CMD_SESSION_STATE, state, flags, requested_unix, target_uptime)


@dataclass(frozen=True)
class SessionAck:
    status: int
    state: int
    flags: int
    unix_time: float
    uptime_s: float

    @property
    def status_text(self) -> str:
        return SESSION_STATUS_TEXT.get(self.status, f"unknown status {self.status}")

    @property
    def state_name(self) -> str:
        return SESSION_STATE_NAMES.get(self.state, f"state {self.state}")

    @property
    def leadoff_active(self) -> bool:
        return bool(self.flags & SESSION_FLAG_LEADOFF_ACTIVE)

    @property
    def ads_file_error(self) -> bool:
        return bool(self.flags & SESSION_FLAG_ADS_FILE_ERROR)


def decode_session_ack(data: bytes) -> SessionAck | None:
    if len(data) < SESSION_STATE_ACK_SIZE or data[0] != CMD_SESSION_STATE:
        return None
    _, status, state, flags, unix_time, uptime_s = SESSION_STATE_ACK.unpack(bytes(data[:SESSION_STATE_ACK_SIZE]))
    return SessionAck(status, state, flags, unix_time, uptime_s)


def encode_session_ack(status: int, state: int, flags: int, unix_time: float, uptime_s: float) -> bytes:
    return SESSION_STATE_ACK.pack(CMD_SESSION_STATE, status, state, flags, unix_time, uptime_s)


def encode_leadoff_ack(status: int, loff: int, sensp: int, sensn: int, config4: int = 0) -> bytes:
    return LEADOFF_ACK.pack(CMD_LEADOFF, status, loff, sensp, sensn, config4, 0, 0, 0xEC, 0xFF, 0xFF, 0xFF, 0x68)


def encode_meta_impedance(source: int, channel: int, verdict: int, current_na: int, impedance_ohm: float) -> bytes:
    """One electrode's impedance for meta.txt; channel 0 is the reference, impedance_ohm < 0 means railed."""
    return META_IMPEDANCE.pack(CMD_META_IMPEDANCE, source, channel, verdict, current_na, impedance_ohm)


def decode_meta_impedance_ack(data: bytes) -> int | None:
    if len(data) < META_IMPEDANCE_ACK_SIZE or data[0] != CMD_META_IMPEDANCE:
        return None
    return data[1]


def ntp_offset_delay(t1: float, recv_us: int, send_us: int, t4: float) -> tuple[float, float]:
    t2, t3 = recv_us / 1e6, send_us / 1e6
    return ((t2 - t1) + (t3 - t4)) / 2.0, (t4 - t1) - (t3 - t2)


def anchor_uptime_for(t_anchor: float, offset: float) -> float:
    return t_anchor + offset


def best_round(rounds: list[tuple[float, float]]) -> tuple[float, float]:
    finite = [r for r in rounds if math.isfinite(r[1])]
    if not finite:
        raise ValueError("no usable probe rounds")
    return min(finite, key=lambda r: r[1])


def encode_fragment(total: int, index: int, payload: bytes) -> bytes:
    return FRAGMENT_PREFIX + bytes([total, index]) + payload


def decode_fragment(data: bytes) -> tuple[int, int, bytes] | None:
    if len(data) < 4 or bytes(data[:2]) != FRAGMENT_PREFIX:
        return None
    return data[2], data[3], bytes(data[4:])


class PacketBuffer:
    """Sequential reassembly of ## fragments: index 1 opens a block, anything out of order abandons it."""

    def __init__(self) -> None:
        self.current: list[bytes] = []
        self.current_total = 0
        self.blocks_completed = 0
        self.blocks_dropped = 0

    def _abandon(self) -> None:
        if self.current:
            self.blocks_dropped += 1
        self.current, self.current_total = [], 0

    def add_chunk(self, total_chunks: int, chunk_num: int, data: bytes) -> tuple[bool, bytes]:
        if total_chunks < 1 or chunk_num < 1 or chunk_num > total_chunks:
            self._abandon()
            return False, b""
        if chunk_num == 1:
            self._abandon()
            self.current_total, self.current = total_chunks, [bytes(data)]
        elif not (self.current and total_chunks == self.current_total and chunk_num == len(self.current) + 1):
            self._abandon()
            return False, b""
        else:
            self.current.append(bytes(data))
        if len(self.current) == self.current_total:
            block = b"".join(self.current)
            self.current, self.current_total = [], 0
            self.blocks_completed += 1
            return True, block
        return False, b""
