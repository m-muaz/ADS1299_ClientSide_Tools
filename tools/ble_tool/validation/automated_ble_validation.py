"""Automated hardware check for the ADS1299 BLE firmware.

This script intentionally imports protocol constants, the fragment buffer, and
the CRC16 implementation from the delivered ``ble_data_provider.py`` so the
test exercises the same host-side contract as the interactive client.
"""

import argparse
import asyncio
import json
import statistics
import struct
import sys
import time
from pathlib import Path

from bleak import BleakClient, BleakScanner

BLE_TOOL_DIR = Path(__file__).resolve().parents[1]
if str(BLE_TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(BLE_TOOL_DIR))

from ble_data_provider import (
    ADS_ONLY_PACKET_SIZE,
    BLEController,
    CMD_SET_TIME,
    COMMAND_CHAR_UUID,
    CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK,
    DEVICE_NAME,
    NOTIFY_CHAR_UUID,
    PacketBuffer,
    STATUS_CHAR_UUID,
)
from exg_ble_protocol import (
    CMD_SET_TIME_AT,
    CMD_TIME_SYNC,
    SET_TIME_AT,
    SET_TIME_AT_SIZE,
    TIME_SYNC_REPLY,
    TIME_SYNC_REPLY_SIZE,
    anchor_uptime_for,
    ntp_offset_delay,
)


ADS_CHANNEL_COUNT = 8
ADS_PACKET_HEADER = 0xAAAA
CMD_START_STREAM = 0x01
CMD_STOP_STREAM = 0x02


def calculate_crc16(data: bytes) -> int:
    return BLEController.calculate_crc16(None, data)


def validate_ads_packet(packet: bytes) -> dict:
    if len(packet) != ADS_ONLY_PACKET_SIZE:
        raise ValueError(
            f"ADS packet length={len(packet)}, expected={ADS_ONLY_PACKET_SIZE}"
        )

    header = struct.unpack_from(">H", packet, 0)[0]
    if header != ADS_PACKET_HEADER:
        raise ValueError(f"ADS header=0x{header:04X}, expected=0xAAAA")

    received_crc = struct.unpack_from("<H", packet, len(packet) - 2)[0]
    calculated_crc = calculate_crc16(packet[:-2])
    if received_crc != calculated_crc:
        raise ValueError(
            f"CRC16 received=0x{received_crc:04X}, "
            f"calculated=0x{calculated_crc:04X}"
        )

    counter = struct.unpack_from("<I", packet, 2)[0]
    timestamp_offset = 6 + (
        CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * ADS_CHANNEL_COUNT * 4
    )
    timestamps = list(
        struct.unpack_from(
            f"<{CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK}f",
            packet,
            timestamp_offset,
        )
    )
    timestamp_steps = [
        later - earlier for earlier, later in zip(timestamps, timestamps[1:])
    ]
    if any(step <= 0.0 for step in timestamp_steps):
        raise ValueError("ADS timestamps are not strictly increasing")

    return {
        "counter": counter,
        "first_timestamp_s": timestamps[0],
        "last_timestamp_s": timestamps[-1],
        "median_sample_interval_s": statistics.median(timestamp_steps),
        "crc16": received_crc,
    }


async def discover_target(timeout_s: float, address=None, name=None):
    """Pick exactly one board.

    With four boards advertising, returning matches[0] silently grabs an
    arbitrary one and the result JSON does not say which. So: --address (exact
    MAC, preferred) or --name selects; with neither, and more than one match,
    this errors out listing every match instead of guessing.
    """
    devices = await BleakScanner.discover(timeout=timeout_s)
    matches = [
        device
        for device in devices
        if device.name and device.name.startswith(DEVICE_NAME)
    ]
    if not matches:
        visible_names = sorted(
            {device.name for device in devices if device.name}
        )
        raise RuntimeError(
            f"No {DEVICE_NAME} device found; visible names={visible_names}"
        )

    if address is not None:
        wanted = address.upper()
        selected = [d for d in matches if d.address.upper() == wanted]
        if not selected:
            raise RuntimeError(
                f"No {DEVICE_NAME} device with address {address}; "
                f"found {[d.address for d in matches]}"
            )
        return selected[0]

    if name is not None:
        selected = [d for d in matches if d.name == name]
        if len(selected) != 1:
            raise RuntimeError(
                f"--name {name!r} matched {len(selected)} devices; "
                f"use --address for an exact MAC"
            )
        return selected[0]

    if len(matches) > 1:
        listing = ", ".join(f"{d.name} ({d.address})" for d in matches)
        raise RuntimeError(
            f"{len(matches)} {DEVICE_NAME} devices are advertising: {listing}. "
            f"Pass --address (exact MAC, preferred) or --name to choose one."
        )
    return matches[0]


async def run_validation(scan_timeout_s: float, stream_timeout_s: float,
                         address=None, name=None,
                         anchor_cmd: int = CMD_SET_TIME) -> dict:
    started_at = time.time()
    result = {
        "passed": False,
        "started_unix_s": started_at,
        "anchor_cmd": anchor_cmd,
        "checks": {},
    }

    device = await discover_target(scan_timeout_s, address=address, name=name)
    result["device_name"] = device.name
    # Recorded so a four-board run says which unit this result belongs to.
    result["device_address"] = device.address
    result["checks"]["device_discovered"] = True

    status_event = asyncio.Event()
    packet_event = asyncio.Event()
    status_frames = []
    complete_packets = []
    packet_buffer = PacketBuffer()

    def status_handler(_sender, data: bytearray):
        frame = bytes(data)
        if len(frame) >= 9 and frame[0] == anchor_cmd:
            status_frames.append(frame)
            status_event.set()

    probe_frames = []
    probe_event = asyncio.Event()

    def probe_handler(_sender, data: bytearray):
        frame = bytes(data)
        if len(frame) >= TIME_SYNC_REPLY_SIZE and frame[0] == CMD_TIME_SYNC:
            probe_frames.append(frame)
            probe_event.set()

    def data_handler(_sender, data: bytearray):
        frame = bytes(data)
        if len(frame) < 4 or frame[:2] != b"##":
            return
        complete, packet = packet_buffer.add_chunk(frame[2], frame[3], frame[4:])
        if complete:
            complete_packets.append(packet)
            if len(complete_packets) >= 3:
                packet_event.set()

    async with BleakClient(device) as client:
        result["checks"]["connected"] = bool(client.is_connected)

        available = {
            characteristic.uuid.lower()
            for service in client.services
            for characteristic in service.characteristics
        }
        required = {
            COMMAND_CHAR_UUID.lower(),
            STATUS_CHAR_UUID.lower(),
            NOTIFY_CHAR_UUID.lower(),
        }
        missing = sorted(required - available)
        if missing:
            raise RuntimeError(f"Required GATT characteristics missing: {missing}")
        result["checks"]["gatt_contract"] = True

        if anchor_cmd == CMD_SET_TIME:
            # Unchanged 0x04 path: the byte-identical 9-byte echo assertion is
            # the regression guard that this opcode still works as it always did.
            await client.start_notify(STATUS_CHAR_UUID, status_handler)
            sent_unix_s = time.time()
            sync_frame = struct.pack("<Bd", CMD_SET_TIME, sent_unix_s)
            if len(sync_frame) != 9:
                raise AssertionError(f"Unexpected sync frame length: {len(sync_frame)}")
            await client.write_gatt_char(COMMAND_CHAR_UUID, sync_frame)
            await asyncio.wait_for(status_event.wait(), timeout=3.0)

            ack = status_frames[0]
            echoed_unix_s = struct.unpack("<d", ack[1:9])[0]
            if ack[:9] != sync_frame:
                raise ValueError(
                    f"SET_TIME ACK did not echo the sent frame: sent={sent_unix_s:.6f}, "
                    f"echoed={echoed_unix_s:.6f}"
                )
            result["sync"] = {
                "command": CMD_SET_TIME,
                "frame_length": len(sync_frame),
                "sent_unix_s": sent_unix_s,
                "echoed_unix_s": echoed_unix_s,
            }
            result["checks"]["set_time_ack"] = True
            await client.stop_notify(STATUS_CHAR_UUID)
        else:
            # 0x05: probe once for an RTT-compensated offset, then anchor and
            # assert the 17-byte ACK echoes both fields bit-for-bit.
            await client.start_notify(STATUS_CHAR_UUID, probe_handler)
            t1 = time.time()
            await client.write_gatt_char(
                COMMAND_CHAR_UUID, bytes([CMD_TIME_SYNC]), response=False)
            await asyncio.wait_for(probe_event.wait(), timeout=3.0)
            t4 = time.time()
            _, recv_us, send_us = TIME_SYNC_REPLY.unpack(
                probe_frames[0][:TIME_SYNC_REPLY_SIZE])
            offset, delay = ntp_offset_delay(t1, recv_us, send_us, t4)
            await client.stop_notify(STATUS_CHAR_UUID)

            await client.start_notify(STATUS_CHAR_UUID, status_handler)
            sent_unix_s = time.time()
            sent_uptime_s = anchor_uptime_for(sent_unix_s, offset)
            sync_frame = SET_TIME_AT.pack(
                CMD_SET_TIME_AT, sent_unix_s, sent_uptime_s)
            if len(sync_frame) != SET_TIME_AT_SIZE:
                raise AssertionError(f"Unexpected sync frame length: {len(sync_frame)}")
            await client.write_gatt_char(COMMAND_CHAR_UUID, sync_frame)
            await asyncio.wait_for(status_event.wait(), timeout=3.0)

            ack = status_frames[0]
            if len(ack) < SET_TIME_AT_SIZE:
                raise ValueError(
                    f"SET_TIME_AT ACK too short: {len(ack)} bytes, "
                    f"expected {SET_TIME_AT_SIZE}"
                )
            _, echoed_unix_s, echoed_uptime_s = SET_TIME_AT.unpack(
                ack[:SET_TIME_AT_SIZE])
            if ack[:SET_TIME_AT_SIZE] != sync_frame:
                raise ValueError(
                    f"SET_TIME_AT ACK did not echo the sent frame: "
                    f"sent={sent_unix_s:.6f}/{sent_uptime_s:.6f}, "
                    f"echoed={echoed_unix_s:.6f}/{echoed_uptime_s:.6f}"
                )
            result["sync"] = {
                "command": CMD_SET_TIME_AT,
                "frame_length": len(sync_frame),
                "sent_unix_s": sent_unix_s,
                "sent_uptime_s": sent_uptime_s,
                "echoed_unix_s": echoed_unix_s,
                "echoed_uptime_s": echoed_uptime_s,
                "probe_offset_s": offset,
                "probe_delay_s": delay,
            }
            result["checks"]["set_time_at_ack"] = True
            await client.stop_notify(STATUS_CHAR_UUID)

        await client.start_notify(NOTIFY_CHAR_UUID, data_handler)
        try:
            await client.write_gatt_char(
                COMMAND_CHAR_UUID, bytes([CMD_START_STREAM])
            )
            await asyncio.wait_for(packet_event.wait(), timeout=stream_timeout_s)
        finally:
            try:
                await client.write_gatt_char(
                    COMMAND_CHAR_UUID, bytes([CMD_STOP_STREAM])
                )
            finally:
                await client.stop_notify(NOTIFY_CHAR_UUID)

    validated_packets = [
        validate_ads_packet(packet) for packet in complete_packets[:3]
    ]
    counters = [packet["counter"] for packet in validated_packets]
    counter_steps = [
        (later - earlier) & 0xFFFFFFFF
        for earlier, later in zip(counters, counters[1:])
    ]
    if any(step == 0 or step > 0x80000000 for step in counter_steps):
        raise ValueError(f"Invalid ADS block counter progression: {counters}")

    median_interval = statistics.median(
        packet["median_sample_interval_s"] for packet in validated_packets
    )
    if not 0.003 <= median_interval <= 0.005:
        raise ValueError(
            f"ADS sample interval {median_interval:.6f}s is outside 250 SPS tolerance"
        )

    result["ads_stream"] = {
        "packets_validated": len(validated_packets),
        "packet_length": ADS_ONLY_PACKET_SIZE,
        "counters": counters,
        "counter_steps": counter_steps,
        "median_sample_interval_s": median_interval,
        "packets": validated_packets,
    }
    result["checks"]["ads_header"] = True
    result["checks"]["ads_crc16"] = True
    result["checks"]["ads_counter_progression"] = True
    result["checks"]["ads_timestamp_rate"] = True
    result["passed"] = True
    result["duration_s"] = time.time() - started_at
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate firmware SET_TIME and ADS BLE streaming"
    )
    parser.add_argument("--scan-timeout", type=float, default=8.0)
    parser.add_argument("--stream-timeout", type=float, default=10.0)
    parser.add_argument(
        "--address",
        help="exact MAC of the board to validate (preferred when several "
             "boards are advertising)",
    )
    parser.add_argument(
        "--name",
        help="exact advertised name of the board to validate",
    )
    parser.add_argument(
        "--anchor-cmd", choices=("0x04", "0x05"), default="0x04",
        help="time-anchor opcode to exercise: 0x04 CMD_SET_TIME (default, "
             "keeps the byte-identical echo regression guard) or 0x05 "
             "CMD_SET_TIME_AT (probe, then assert the 17-byte ACK echo)",
    )
    parser.add_argument(
        "--output", default="ble_validation_result.json",
        help="JSON result path (default: ble_validation_result.json)",
    )
    args = parser.parse_args()

    output_path = Path(args.output)
    try:
        result = asyncio.run(
            run_validation(
                args.scan_timeout,
                args.stream_timeout,
                address=args.address,
                name=args.name,
                anchor_cmd=int(args.anchor_cmd, 16),
            )
        )
        exit_code = 0
    except Exception as exc:
        result = {
            "passed": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        exit_code = 1

    output_path.write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
