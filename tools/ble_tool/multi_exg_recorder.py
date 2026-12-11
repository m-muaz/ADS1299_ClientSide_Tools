#!/usr/bin/env python3
"""Record several 8-channel EXG boards at once, on one shared time anchor.

The point of this tool is that all boards' recordings carry mutually
consistent timestamps, so they can be aligned offline.

How the anchor is established:

  1. Probe each board with CMD_TIME_SYNC (0x03) many times. Each round yields
     an NTP-style (offset, delay) pair; the round with the smallest delay wins,
     because it is the one least distorted by queueing.
  2. Only after every board has finished probing, take ONE PC instant
     T_anchor = time.time().
  3. Send that same T_anchor to every board with CMD_SET_TIME_AT (0x05),
     together with the device uptime it maps to on that board
     (T_anchor + offset_board). The board stores
     time_offset = T_anchor - uptime, which never absorbs the write's
     transport latency -- and that latency is what differs per board.

Because every board receives the identical T_anchor, every board's SD file
header ends up with a byte-identical unix_time_at_sync. Verify it offline with
tools/data_processing/verify_ads_anchor.py.

A session runs through three phases; the boards themselves only know PREPARE
and RECORDING, and SYNC is this tool's name for the stretch in between:

  PREPARE    impedance on every board (written to each board's meta.txt);
             nothing is recorded anywhere.
  SYNC       optional shared-reference wiring and settling, then probing,
             the shared anchor, its verification and one scheduled start.
             The boards stay in PREPARE until the start; the pending start is
             what locks their front ends.
  RECORDING  every board writes SD from the same instant; at the end each is
             stopped (back to PREPARE, SD file closed).

Clock drift after the anchor is out of scope; the raw probe rounds are kept in
sync_report.json so a post-hoc drift fit stays possible with no firmware change.

Usage:
    python multi_exg_recorder.py --discover
    python multi_exg_recorder.py --boards boards.json --duration 300
    python multi_exg_recorder.py --boards boards.json --duration 300 --udp
"""

import argparse
import asyncio
import csv
import json
import os
import queue
import statistics
import struct
import socket
import sys
import threading
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import impedance as impedance_mod  # noqa: E402

from exg_ble_protocol import (  # noqa: E402
    ADS_COUNTS_TO_UV,
    CMD_LEADOFF,
    CMD_META_IMPEDANCE,
    CMD_SET_TIME_AT,
    CMD_SESSION_STATE,
    CMD_START_STREAM,
    CMD_STOP_STREAM,
    CMD_TIME_SYNC,
    COMMAND_CHAR_UUID,
    DEVICE_NAME_PREFIX,
    NOTIFY_CHAR_UUID,
    SAMPLES_PER_BLOCK,
    LEADOFF_ACK,
    LEADOFF_ACK_SIZE,
    LEADOFF_FLAG_TOPOLOGY,
    LEADOFF_SET,
    LEADOFF_SET_TOPO,
    SET_TIME_AT,
    SET_TIME_AT_SIZE,
    META_IMPEDANCE_ACK_SIZE,
    META_IMPEDANCE_STATUS_OK,
    META_IMPEDANCE_STATUS_TEXT,
    META_SOURCE_PREFLIGHT,
    SESSION_FAULT,
    SESSION_FLAG_SCHEDULED,
    SESSION_PREPARE,
    SESSION_QUERY,
    SESSION_RECORDING,
    SESSION_STATE_ACK,
    SESSION_STATE_ACK_SIZE,
    SESSION_STATE_NAMES,
    SESSION_STATE_SET,
    SESSION_STATUS_OK,
    SESSION_STATUS_TEXT,
    STATUS_CHAR_UUID,
    TIME_SYNC_REPLY,
    TIME_SYNC_REPLY_SIZE,
    PacketBuffer,
    anchor_uptime_for,
    best_round,
    ntp_offset_delay,
    parse_ads_packet,
)

DEFAULT_UDP_BASE_PORT = 6677     # board 0 keeps the legacy openBCI_GUI port
CONNECT_STAGGER_S = 0.5          # four simultaneous WinRT connects time one out
PROBE_GAP_S = 0.020              # land successive probes in different conn events
REBOOT_UPTIME_SLACK_S = 2.0
LEADOFF_TIMEOUT_S = 2.0          # firmware answers within ~5 ms; this is slack
SESSION_STATE_TIMEOUT_S = 3.0
RECORDING_START_LEAD_S = 2.0

DEFAULT_SYNC = {
    "probe_rounds": 25,
    "probe_timeout_s": 2.0,
    "max_accept_delay_s": 0.060,
    "verify_rounds": 5,
    "min_response_fraction": 0.60,
    "max_offset_spread_s": 0.100,
}

CSV_COLUMNS = (
    ["packet_counter", "sample_index"]
    + [f"ch{i}" for i in range(1, 9)]
    + ["timestamp_boot", "timestamp_unix"]
)


def log(message):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def addr_suffix(address):
    """Last two MAC bytes, e.g. 'A1B2'. Never print or store the full MAC."""
    cleaned = address.replace(":", "").replace("-", "")
    return cleaned[-4:].upper()


# ── Board configuration ──────────────────────────────────────────────────────
class BoardConfig:
    def __init__(self, label, address, adv_name=None):
        self.label = label
        self.address = address
        self.adv_name = adv_name

    @property
    def suffix(self):
        return addr_suffix(self.address)

    def __repr__(self):
        return f"<BoardConfig {self.label} ..{self.suffix}>"


def load_boards(path):
    with open(path, "r", encoding="utf-8") as handle:
        raw = json.load(handle)

    entries = raw.get("boards")
    if not entries:
        raise SystemExit(f"{path}: no 'boards' array")

    boards = []
    seen = {}
    for index, entry in enumerate(entries):
        address = entry.get("address")
        if not address:
            raise SystemExit(
                f"{path}: boards[{index}] has no 'address'. MAC is the primary "
                f"key -- adv-name suffixes can collide between units.")
        key = address.upper()
        if key in seen:
            raise SystemExit(
                f"{path}: address of boards[{index}] duplicates boards[{seen[key]}]. "
                f"Each board must be listed exactly once.")
        seen[key] = index
        boards.append(BoardConfig(
            label=entry.get("label") or f"board{index + 1}",
            address=address,
            adv_name=entry.get("adv_name"),
        ))

    sync = dict(DEFAULT_SYNC)
    sync.update(raw.get("sync") or {})
    return boards, sync


async def discover(timeout=8.0):
    from bleak import BleakScanner
    log(f"Scanning {timeout:.0f}s for '{DEVICE_NAME_PREFIX}*' ...")
    devices = await BleakScanner.discover(timeout=timeout)
    matches = [d for d in devices
               if (d.name or "").startswith(DEVICE_NAME_PREFIX)]
    if not matches:
        log("No EXG boards found.")
        return 1

    matches.sort(key=lambda d: d.name or "")
    log(f"Found {len(matches)} board(s). Paste-ready boards.json:\n")
    template = {
        "boards": [
            {"label": f"board{i + 1}", "address": d.address, "adv_name": d.name}
            for i, d in enumerate(matches)
        ],
        "sync": dict(DEFAULT_SYNC),
    }
    print(json.dumps(template, indent=2))
    print("\n# boards.json holds full MACs -- keep it gitignored.")
    return 0


# ── Per-board session ────────────────────────────────────────────────────────
class BoardSession:
    """One BleakClient plus all per-board state. No shared class attributes."""

    def __init__(self, config, sync, out_dir, udp_port=None):
        self.config = config
        self.sync = sync
        self.client = None
        self.connected = False

        self.buffer = PacketBuffer()
        self.crc16_errors = 0
        self.disconnects = 0
        self.reanchors = 0
        self.blocks_received = 0

        self.rounds = []                 # every (offset, delay) probe round
        self.timeouts = 0
        self.offset_best = None
        self.delay_best = None
        self.anchor_uptime = None
        self.ack_unix = None
        self.ack_uptime = None
        self.ack_matches_sent = False
        self.post_verify_residuals = []
        self.last_seen_uptime = 0.0

        self._status_waiters = []
        self._status_lock = threading.Lock()

        # CSV is drained on a worker thread: at 4 boards x 12.5 blocks/s x 20
        # samples that is 1000 rows/s aggregate, and doing writerow+flush inline
        # in the notification callback starts dropping notifications.
        self.csv_path = os.path.join(
            out_dir, f"{config.label}_{config.suffix}_exg.csv")
        self._rows = queue.Queue()
        self._writer_stop = threading.Event()
        self._writer_thread = None

        self.udp_port = udp_port
        self._udp_sock = None
        self._udp_count = 0
        self._udp_queue = []

        # Impedance sweep capture. While a sweep is running the notification
        # callback diverts samples here instead of the CSV queue, so injected
        # current never contaminates the session recording.
        self._capture = None
        # Held for the whole sweep phase, not just while capturing: between
        # channels the stream is still live, and those samples carry injected
        # current too. They must never reach the session CSV or the GUI.
        self.suspend_recording = False
        self.impedance = None
        self.session_state = SESSION_PREPARE
        self.recording_start_unix = None
        self.recording_start_uptime = None

    # ── plumbing ─────────────────────────────────────────────────────────────
    @property
    def name(self):
        return f"{self.config.label}(..{self.config.suffix})"

    @property
    def label(self):
        """Display name used by the impedance sweep."""
        return self.name

    def start_csv_writer(self):
        def run():
            with open(self.csv_path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(CSV_COLUMNS)
                pending = 0
                while not (self._writer_stop.is_set() and self._rows.empty()):
                    try:
                        row = self._rows.get(timeout=0.2)
                    except queue.Empty:
                        if pending:
                            handle.flush()
                            pending = 0
                        continue
                    writer.writerow(row)
                    pending += 1
                    if pending >= 200:
                        handle.flush()
                        pending = 0
                handle.flush()

        self._writer_thread = threading.Thread(
            target=run, name=f"csv-{self.config.label}", daemon=True)
        self._writer_thread.start()

    def stop_csv_writer(self):
        self._writer_stop.set()
        if self._writer_thread is not None:
            self._writer_thread.join(timeout=10.0)

    def _on_status(self, _sender, data):
        """0x03 replies and the 0x05 ACK both land here; discriminate on data[0]."""
        payload = bytes(data)
        with self._status_lock:
            waiters = list(self._status_waiters)
        for opcode, future, loop in waiters:
            if payload and payload[0] == opcode and not future.done():
                loop.call_soon_threadsafe(_set_if_pending, future, payload)
                break

    async def _await_status(self, opcode, timeout):
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        entry = (opcode, future, loop)
        with self._status_lock:
            self._status_waiters.append(entry)
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            with self._status_lock:
                if entry in self._status_waiters:
                    self._status_waiters.remove(entry)

    async def connect(self, stagger_s=0.0):
        from bleak import BleakClient
        if stagger_s:
            await asyncio.sleep(stagger_s)
        log(f"{self.name}: connecting ...")
        self.client = BleakClient(self.config.address)
        await self.client.connect()
        self.connected = True
        await self.client.start_notify(STATUS_CHAR_UUID, self._on_status)
        log(f"{self.name}: connected")

    async def disconnect(self):
        if self.client is not None and self.connected:
            try:
                await self.client.disconnect()
            except Exception as exc:      # noqa: BLE001 - teardown is best effort
                log(f"{self.name}: disconnect error: {exc}")
        self.connected = False

    async def set_session_state(self, state, unix_time=None, uptime_s=0.0,
                                scheduled=False):
        """Set/query the firmware state and validate its 20-byte ACK."""
        unix_time = time.time() if unix_time is None else unix_time
        flags = SESSION_FLAG_SCHEDULED if scheduled else 0
        frame = SESSION_STATE_SET.pack(
            CMD_SESSION_STATE, state, flags, unix_time, uptime_s)
        waiter = asyncio.create_task(
            self._await_status(CMD_SESSION_STATE, SESSION_STATE_TIMEOUT_S))
        await asyncio.sleep(0)  # install the waiter before the fast firmware ACK
        await self.client.write_gatt_char(
            COMMAND_CHAR_UUID, frame, response=False)
        try:
            payload = await waiter
        except asyncio.TimeoutError as exc:
            raise RuntimeError(f"{self.name}: no CMD_SESSION_STATE ACK") from exc
        if len(payload) < SESSION_STATE_ACK_SIZE:
            raise RuntimeError(
                f"{self.name}: short session-state ACK ({len(payload)} bytes)")
        opcode, status, current, ack_flags, ack_unix, ack_uptime = (
            SESSION_STATE_ACK.unpack(payload[:SESSION_STATE_ACK_SIZE]))
        if opcode != CMD_SESSION_STATE or status != SESSION_STATUS_OK:
            reason = SESSION_STATUS_TEXT.get(status, f"status {status}")
            raise RuntimeError(f"{self.name}: session-state rejected: {reason}")
        self.session_state = current
        if current == SESSION_RECORDING:
            self.recording_start_unix = ack_unix
            self.recording_start_uptime = ack_uptime
        return current, ack_flags, ack_unix, ack_uptime

    async def query_session_state(self):
        return await self.set_session_state(
            SESSION_QUERY, unix_time=0.0, uptime_s=0.0)

    # ── probing ──────────────────────────────────────────────────────────────
    async def probe_once(self):
        """One CMD_TIME_SYNC round. Returns (offset, delay) or None on timeout.

        Known limitation: writes to 0xABF3 are Write-Without-Response, so t1 is
        'just before Bleak's write returned', not 'on the air'. Recorded in
        sync_report.json rather than pretended away.
        """
        t1 = time.time()
        await self.client.write_gatt_char(
            COMMAND_CHAR_UUID, bytes([CMD_TIME_SYNC]), response=False)
        try:
            payload = await self._await_status(
                CMD_TIME_SYNC, self.sync["probe_timeout_s"])
        except asyncio.TimeoutError:
            self.timeouts += 1
            return None
        t4 = time.time()

        if len(payload) < TIME_SYNC_REPLY_SIZE:
            self.timeouts += 1
            return None
        _, recv_us, send_us = TIME_SYNC_REPLY.unpack(payload[:TIME_SYNC_REPLY_SIZE])
        self.last_seen_uptime = send_us / 1e6
        return ntp_offset_delay(t1, recv_us, send_us, t4)

    async def probe(self, rounds):
        collected = []
        for _ in range(rounds):
            result = await self.probe_once()
            if result is not None:
                collected.append(result)
            await asyncio.sleep(PROBE_GAP_S)
        self.rounds.extend(collected)
        return collected

    def evaluate_probes(self, rounds_requested):
        """Decide whether this board's probing is good enough to anchor on.

        Returns a list of problems; empty means acceptable. Aborting is better
        than silently anchoring on a bad estimate, because a bad anchor has no
        visible symptom until the recordings fail to align.
        """
        problems = []
        if not self.rounds:
            return [f"{self.name}: no probe rounds returned"]

        fraction = len(self.rounds) / float(rounds_requested)
        if fraction < self.sync["min_response_fraction"]:
            problems.append(
                f"{self.name}: only {len(self.rounds)}/{rounds_requested} probe "
                f"rounds returned ({fraction:.0%} < "
                f"{self.sync['min_response_fraction']:.0%})")

        offset, delay = best_round(self.rounds)
        self.offset_best, self.delay_best = offset, delay

        if delay > self.sync["max_accept_delay_s"]:
            problems.append(
                f"{self.name}: best round-trip delay {delay * 1e3:.1f} ms exceeds "
                f"{self.sync['max_accept_delay_s'] * 1e3:.1f} ms")

        spread = self.offset_spread()
        if spread > self.sync["max_offset_spread_s"]:
            problems.append(
                f"{self.name}: offset spread {spread * 1e3:.1f} ms is implausible "
                f"(> {self.sync['max_offset_spread_s'] * 1e3:.1f} ms)")
        return problems

    def offset_spread(self):
        if len(self.rounds) < 2:
            return 0.0
        offsets = [r[0] for r in self.rounds]
        return max(offsets) - min(offsets)

    def delay_stats(self):
        if not self.rounds:
            return {"min": None, "median": None, "p95": None}
        delays = sorted(r[1] for r in self.rounds)
        p95_index = min(len(delays) - 1, int(round(0.95 * (len(delays) - 1))))
        return {
            "min": delays[0],
            "median": statistics.median(delays),
            "p95": delays[p95_index],
        }

    # ── anchoring ────────────────────────────────────────────────────────────
    async def send_anchor(self, t_anchor):
        """Send the shared anchor. t_anchor is already in the past when this
        write lands -- that is precisely why CMD_SET_TIME_AT exists."""
        uptime = anchor_uptime_for(t_anchor, self.offset_best)
        self.anchor_uptime = uptime
        payload = SET_TIME_AT.pack(CMD_SET_TIME_AT, t_anchor, uptime)
        await self.client.write_gatt_char(COMMAND_CHAR_UUID, payload, response=False)

        try:
            ack = await self._await_status(
                CMD_SET_TIME_AT, self.sync["probe_timeout_s"])
        except asyncio.TimeoutError:
            raise RuntimeError(f"{self.name}: no CMD_SET_TIME_AT ACK")

        if len(ack) < SET_TIME_AT_SIZE:
            raise RuntimeError(
                f"{self.name}: short CMD_SET_TIME_AT ACK ({len(ack)} bytes)")
        _, self.ack_unix, self.ack_uptime = SET_TIME_AT.unpack(ack[:SET_TIME_AT_SIZE])

        # Bit-for-bit, not approximately: the board echoes what it parsed, so
        # any difference means it did not read what we sent.
        self.ack_matches_sent = (
            struct.pack("<dd", self.ack_unix, self.ack_uptime)
            == struct.pack("<dd", t_anchor, uptime))
        if not self.ack_matches_sent:
            raise RuntimeError(
                f"{self.name}: CMD_SET_TIME_AT ACK does not echo what was sent "
                f"(sent {t_anchor!r}/{uptime!r}, got {self.ack_unix!r}/{self.ack_uptime!r})")
        log(f"{self.name}: anchored, offset={self.offset_best * 1e3:+.3f} ms "
            f"delay={self.delay_best * 1e3:.1f} ms")

    @property
    def time_offset(self):
        """unix = boot_timestamp + time_offset, matching the firmware's global."""
        if self.anchor_uptime is None:
            return None
        return self.ack_unix - self.anchor_uptime

    async def post_verify(self, rounds):
        """Free, firmware-free evidence that the anchor took.

        Re-probe and check that converting the board's own clock through the
        anchor lands inside the PC-side window the probe was measured in.
        """
        offset = self.time_offset
        if offset is None:
            return
        for _ in range(rounds):
            t1 = time.time()
            await self.client.write_gatt_char(
                COMMAND_CHAR_UUID, bytes([CMD_TIME_SYNC]), response=False)
            try:
                payload = await self._await_status(
                    CMD_TIME_SYNC, self.sync["probe_timeout_s"])
            except asyncio.TimeoutError:
                continue
            t4 = time.time()
            _, recv_us, _send_us = TIME_SYNC_REPLY.unpack(
                payload[:TIME_SYNC_REPLY_SIZE])
            board_unix = recv_us / 1e6 + offset
            self.post_verify_residuals.append(board_unix - (t1 + t4) / 2.0)
            await asyncio.sleep(PROBE_GAP_S)

    # ── streaming ────────────────────────────────────────────────────────────
    def _on_data(self, _sender, data):
        """Keep this cheap: reassemble, parse, queue. No I/O on this thread."""
        payload = bytes(data)
        if len(payload) < 4 or payload[0] != 0x23 or payload[1] != 0x23:
            return
        complete, block = self.buffer.add_chunk(payload[2], payload[3], payload[4:])
        if not complete:
            return

        packet = parse_ads_packet(block)
        if packet is None:
            self.crc16_errors += 1
            return

        self.blocks_received += 1

        capture = self._capture
        if capture is not None:
            capture.extend(packet.samples)
            return
        if self.suspend_recording:
            return

        offset = self.time_offset or 0.0
        for index in range(SAMPLES_PER_BLOCK):
            boot = packet.timestamps[index]
            self._rows.put(
                [packet.counter, index] + packet.samples[index]
                + [f"{boot:.6f}", f"{boot + offset:.6f}"])
        if self._udp_sock is not None:
            self._udp_send(packet, offset)

    def _udp_send(self, packet, offset):
        """OpenBCI datagram, byte-identical to DataProvider.make_packet:
        32 float64 per sample (index 0 = counter, 1..8 = uV, 30 = timestamp),
        three samples per datagram."""
        for index in range(SAMPLES_PER_BLOCK):
            values = [0.0] * 32
            values[0] = float(self._udp_count)
            for channel in range(8):
                values[1 + channel] = packet.samples[index][channel] * ADS_COUNTS_TO_UV
            values[30] = packet.timestamps[index] + offset
            self._udp_count += 1
            self._udp_queue.append(struct.pack("<32d", *values))
            if len(self._udp_queue) >= 3:
                datagram = b"".join(self._udp_queue[:3])
                del self._udp_queue[:3]
                try:
                    self._udp_sock.sendto(datagram, ("127.0.0.1", self.udp_port))
                except OSError as exc:
                    log(f"{self.name}: UDP send failed: {exc}")

    # ── impedance sweep ──────────────────────────────────────────────────────
    async def apply_leadoff(self, loff, sensp, sensn, config4, topology=None):
        """Send CMD_LEADOFF and return the board's status byte.

        `topology` optionally appends the six registers that decide where the
        injected current returns; omitting it leaves them untouched. The ACK also
        carries the registers read back off the chip; a mismatch is reported by
        the firmware as its own status, so it is enough to look at status here.
        """
        if topology is None:
            frame = LEADOFF_SET.pack(CMD_LEADOFF, loff, sensp, sensn, config4, 0)
        else:
            frame = LEADOFF_SET_TOPO.pack(
                CMD_LEADOFF, loff, sensp, sensn, config4,
                LEADOFF_FLAG_TOPOLOGY, *topology)
        await self.client.write_gatt_char(COMMAND_CHAR_UUID, frame, response=False)
        payload = await self._await_status(CMD_LEADOFF, LEADOFF_TIMEOUT_S)
        if len(payload) < LEADOFF_ACK_SIZE:
            raise impedance_mod.ImpedanceError(
                f"{self.name}: short CMD_LEADOFF ack ({len(payload)} bytes)")
        return LEADOFF_ACK.unpack(payload[:LEADOFF_ACK_SIZE])[1]

    async def collect(self, n_samples):
        """Capture n_samples rows of raw counts from the live stream."""
        self._capture = []
        try:
            deadline = time.monotonic() + n_samples / 250.0 * 3.0 + 2.0
            while len(self._capture) < n_samples:
                if time.monotonic() > deadline:
                    raise impedance_mod.ImpedanceError(
                        f"{self.name}: only {len(self._capture)}/{n_samples} "
                        f"samples arrived; is the board streaming?")
                await asyncio.sleep(0.05)
            return self._capture[:n_samples]
        finally:
            self._capture = None

    async def run_impedance(self, config, on_progress=None):
        self.impedance = await impedance_mod.sweep(self, config, on_progress)
        return self.impedance

    async def write_impedance_meta(self, config):
        """Put this board's impedance readings in its meta.txt (CMD 0x09).
        Best effort: a refusal or timeout is logged, never raised."""
        if self.impedance is None:
            return
        frames = impedance_mod.meta_impedance_frames(
            self.impedance.channels, config, META_SOURCE_PREFLIGHT)
        for frame in frames:
            await self.client.write_gatt_char(
                COMMAND_CHAR_UUID, frame, response=False)
            try:
                payload = await self._await_status(
                    CMD_META_IMPEDANCE, SESSION_STATE_TIMEOUT_S)
            except asyncio.TimeoutError:
                log(f"{self.name}: no CMD_META_IMPEDANCE ACK; impedance not in meta.txt")
                return
            status = payload[1] if len(payload) >= META_IMPEDANCE_ACK_SIZE else None
            if status != META_IMPEDANCE_STATUS_OK:
                log(f"{self.name}: meta impedance refused: "
                    f"{META_IMPEDANCE_STATUS_TEXT.get(status, status)}")
                return

    async def start_stream(self):
        if self.udp_port is not None:
            self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            log(f"{self.name}: UDP -> 127.0.0.1:{self.udp_port}")
        await self.client.start_notify(NOTIFY_CHAR_UUID, self._on_data)
        await self.client.write_gatt_char(
            COMMAND_CHAR_UUID, bytes([CMD_START_STREAM]), response=False)
        log(f"{self.name}: streaming")

    async def stop_stream(self):
        try:
            await self.client.write_gatt_char(
                COMMAND_CHAR_UUID, bytes([CMD_STOP_STREAM]), response=False)
            await self.client.stop_notify(NOTIFY_CHAR_UUID)
        except Exception as exc:          # noqa: BLE001 - teardown is best effort
            log(f"{self.name}: stop error: {exc}")
        if self._udp_sock is not None:
            self._udp_sock.close()
            self._udp_sock = None

    # ── resilience ───────────────────────────────────────────────────────────
    async def ensure_anchored(self, t_anchor):
        """After a reconnect, re-anchor only if the board actually rebooted.

        time_offset is a firmware global that survives a BLE disconnect, so a
        plain reconnect needs no re-anchoring. A reboot loses it (and opens a
        fresh A1299_XX.bin), and shows up as the uptime going backwards. Re-send
        the SAME original T_anchor so the shared-anchor invariant holds.
        """
        before = self.last_seen_uptime
        result = await self.probe_once()
        if result is None:
            return False
        if self.last_seen_uptime + REBOOT_UPTIME_SLACK_S >= before:
            return False

        log(f"{self.name}: reboot detected (uptime {before:.1f}s -> "
            f"{self.last_seen_uptime:.1f}s); re-anchoring")
        rounds = await self.probe(self.sync["probe_rounds"])
        if rounds:
            self.offset_best, self.delay_best = best_round(rounds)
        await self.send_anchor(t_anchor)
        self.reanchors += 1
        return True

    def report(self):
        stats = self.delay_stats()
        return {
            "label": self.config.label,
            "address_suffix": self.config.suffix,
            "adv_name": self.config.adv_name,
            "probe_rounds_returned": len(self.rounds),
            "probe_timeouts": self.timeouts,
            "delay_min_s": stats["min"],
            "delay_median_s": stats["median"],
            "delay_p95_s": stats["p95"],
            "offset_best_s": self.offset_best,
            "offset_spread_s": self.offset_spread(),
            "anchor_uptime_s": self.anchor_uptime,
            "time_offset_s": self.time_offset,
            "ack_unix_s": self.ack_unix,
            "ack_uptime_s": self.ack_uptime,
            "ack_matches_sent": self.ack_matches_sent,
            "post_verify_residual_s": {
                "count": len(self.post_verify_residuals),
                "max_abs": (max(abs(r) for r in self.post_verify_residuals)
                            if self.post_verify_residuals else None),
                "values": self.post_verify_residuals,
            },
            "impedance": (self.impedance.to_dict()
                          if self.impedance is not None else None),
            "csv_path": os.path.basename(self.csv_path),
            "blocks_completed": self.buffer.blocks_completed,
            "blocks_dropped": self.buffer.blocks_dropped,
            "crc16_errors": self.crc16_errors,
            "disconnects": self.disconnects,
            "reanchors": self.reanchors,
            # Raw rounds are the cheap hedge that keeps a post-hoc drift fit
            # possible later with zero firmware change.
            "rounds": [{"offset_s": o, "delay_s": d} for o, d in self.rounds],
        }


def _set_if_pending(future, value):
    if not future.done():
        future.set_result(value)


# ── session driver ───────────────────────────────────────────────────────────
async def _run_impedance_phase(sessions, config, ignore_failures):
    """Stream, sweep every board concurrently, print the report, stop streaming.

    Streaming is started for the sweep and stopped again afterwards, so the
    recording proper begins on a clean stream with no injected current in it.
    """
    log(f"Impedance sweep: {config.describe()}")
    per_pass = config.settle_s + config.window_n / 250.0
    eta = f"~{config.passes * per_pass:.0f}s per board"
    log(f"  {eta}, boards run concurrently")

    def on_progress(label, done, total):
        if done:
            log(f"  {label}: channel {done}/{total} done")

    for session in sessions:
        session.suspend_recording = True
    await asyncio.gather(*[s.start_stream() for s in sessions])
    try:
        results = await asyncio.gather(*[
            s.run_impedance(config, on_progress) for s in sessions
        ])
    finally:
        await asyncio.gather(*[s.stop_stream() for s in sessions],
                             return_exceptions=True)
        for session in sessions:
            session.suspend_recording = False

    log("")
    for line in impedance_mod.render_report(results).splitlines():
        log(line)
    log("")
    await asyncio.gather(*[s.write_impedance_meta(config) for s in sessions])

    bad = [r.label for r in results if not r.ready]
    if not bad:
        log("All boards ready.")
        return
    if ignore_failures:
        log(f"Continuing despite impedance failures on: {', '.join(bad)} "
            f"(--ignore-impedance)")
        return
    raise SystemExit(
        f"Impedance check failed on: {', '.join(bad)}. Re-seat the electrodes, "
        f"or pass --ignore-impedance to record anyway.")


async def _reference_settling_phase(sessions, wait_for_reference,
                                    settle_seconds):
    """Keep BLE live and SD data off while the shared reference is wired."""
    if not wait_for_reference and settle_seconds <= 0:
        return
    for session in sessions:
        session.suspend_recording = True
    await asyncio.gather(*[s.start_stream() for s in sessions])
    try:
        if wait_for_reference:
            log("Connect the shared reference, then press Enter to continue.")
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, input, "")
        if settle_seconds > 0:
            log(f"Settling for {settle_seconds:.1f}s with BLE live and SD data off ...")
            await asyncio.sleep(settle_seconds)
    finally:
        await asyncio.gather(*[s.stop_stream() for s in sessions],
                             return_exceptions=True)


def recording_target_uptime(session, t_anchor, t_start):
    """Map one common Unix start to an independent board uptime."""
    return session.anchor_uptime + (t_start - t_anchor)


async def _start_recording_barrier(sessions, t_anchor):
    """Schedule one common start, then verify every board crossed the barrier."""
    t_start = time.time() + RECORDING_START_LEAD_S
    log(f"Scheduled recording start: {t_start:.6f}")
    replies = await asyncio.gather(*[
        session.set_session_state(
            SESSION_RECORDING,
            unix_time=t_start,
            uptime_s=recording_target_uptime(session, t_anchor, t_start),
            scheduled=True)
        for session in sessions
    ])
    for session, (_state, flags, ack_unix, ack_uptime) in zip(sessions, replies):
        expected_uptime = recording_target_uptime(session, t_anchor, t_start)
        if not (flags & SESSION_FLAG_SCHEDULED) or (
                struct.pack("<dd", ack_unix, ack_uptime) !=
                struct.pack("<dd", t_start, expected_uptime)):
            raise RuntimeError(f"{session.name}: scheduled-start ACK mismatch")

    await asyncio.sleep(max(0.0, t_start - time.time()) + 0.15)
    states = await asyncio.gather(*[s.query_session_state() for s in sessions])
    failed = [s.name for s, reply in zip(sessions, states)
              if reply[0] != SESSION_RECORDING]
    if failed:
        await asyncio.gather(*[
            s.set_session_state(SESSION_FAULT) for s in sessions
        ], return_exceptions=True)
        raise RuntimeError(
            "recording barrier failed; boards not recording: " + ", ".join(failed))
    for session in sessions:
        session.suspend_recording = False
    log(f"All {len(sessions)} board(s) confirmed RECORDING")
    return t_start


async def _run_impedance_monitor(sessions, config):
    """Sweep every board on repeat, repainting one combined frame per round.

    Used while seating electrodes: adjust a contact and watch its row move on
    the next round. Runs until Ctrl-C.
    """
    log(f"Impedance monitor: {config.describe()}")
    log("  repainting every round across all boards; Ctrl-C to stop")
    log("")

    for session in sessions:
        session.suspend_recording = True
    await asyncio.gather(*[s.start_stream() for s in sessions])

    writer = impedance_mod.FrameWriter()
    try:
        await impedance_mod.monitor(
            sessions, config,
            on_frame=lambda rnd, results, elapsed: writer.write(
                impedance_mod.render_monitor_frame(results, rnd, elapsed)))
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        await asyncio.gather(*[s.stop_stream() for s in sessions])
        for session in sessions:
            session.suspend_recording = False


async def run_session(boards, sync, out_dir, duration, use_udp, udp_base,
                      impedance_config=None, impedance_only=False,
                      ignore_impedance=False, impedance_monitor=False,
                      wait_for_reference=False, settle_seconds=0.0):
    sessions = [
        BoardSession(config, sync, out_dir,
                     udp_port=(udp_base + index) if use_udp else None)
        for index, config in enumerate(boards)
    ]

    # Four simultaneous WinRT connects reliably time one out; stagger them.
    await asyncio.gather(*[
        session.connect(stagger_s=index * CONNECT_STAGGER_S)
        for index, session in enumerate(sessions)
    ])

    try:
        log("── PREPARE ──")
        await asyncio.gather(*[
            s.set_session_state(SESSION_PREPARE) for s in sessions
        ])
        if impedance_config is not None:
            # Before probing and anchoring: the sweep needs the stream running
            # but not a time anchor, and its settling churn should not sit
            # between the anchor instant and the recording.
            if impedance_monitor:
                await _run_impedance_monitor(sessions, impedance_config)
                return sessions, None
            await _run_impedance_phase(sessions, impedance_config,
                                       ignore_impedance)
            if impedance_only:
                return sessions, None
        # Recording without an impedance phase remains supported, but the
        # operator explicitly assumes responsibility for contact quality.

        log("── SYNC ──")
        await _reference_settling_phase(
            sessions, wait_for_reference, settle_seconds)

        rounds = sync["probe_rounds"]
        log(f"Probing {len(sessions)} board(s), {rounds} rounds each ...")
        await asyncio.gather(*[s.probe(rounds) for s in sessions])

        problems = []
        for session in sessions:
            problems.extend(session.evaluate_probes(rounds))
        if problems:
            for problem in problems:
                log(f"ABORT: {problem}")
            raise SystemExit(
                "Refusing to anchor on bad probe data. A bad anchor has no "
                "visible symptom until the recordings fail to align offline.")

        # One instant, taken only after ALL probing is done, sent unmodified to
        # every board. This is what makes the four headers byte-identical.
        t_anchor = time.time()
        log(f"Anchor instant: {t_anchor:.6f}")
        await asyncio.gather(*[s.send_anchor(t_anchor) for s in sessions])

        verify_rounds = sync["verify_rounds"]
        if verify_rounds:
            log(f"Post-anchor verification, {verify_rounds} rounds each ...")
            await asyncio.gather(*[s.post_verify(verify_rounds) for s in sessions])
            for session in sessions:
                residuals = session.post_verify_residuals
                if residuals:
                    log(f"  {session.name}: max |residual| = "
                        f"{max(abs(r) for r in residuals) * 1e3:.1f} ms")

        for session in sessions:
            session.suspend_recording = True
            session.start_csv_writer()
        await asyncio.gather(*[s.start_stream() for s in sessions])
        recording_start = await _start_recording_barrier(sessions, t_anchor)
        log("── RECORDING ──")

        log(f"Recording for {duration:.0f}s ... (Ctrl-C to stop early)")
        deadline = recording_start + duration
        try:
            while time.time() < deadline:
                await asyncio.sleep(1.0)
                for session in sessions:
                    if session.client is not None and not session.client.is_connected:
                        if session.connected:
                            session.connected = False
                            session.disconnects += 1
                            log(f"{session.name}: disconnected; reconnecting ...")
                        try:
                            await session.connect()
                            await session.ensure_anchored(t_anchor)
                            await session.start_stream()
                        except Exception as exc:   # noqa: BLE001
                            log(f"{session.name}: reconnect failed: {exc}")
        except KeyboardInterrupt:
            log("Interrupted; stopping early.")

        await asyncio.gather(*[
            s.set_session_state(SESSION_PREPARE) for s in sessions
        ], return_exceptions=False)
        log("All boards stopped; back in PREPARE")
        await asyncio.gather(*[s.stop_stream() for s in sessions],
                             return_exceptions=True)
        return sessions, t_anchor
    finally:
        # A normal path already moved RECORDING -> PREPARE. On an exception, make
        # a best-effort transition to FAULT so no connected board silently keeps
        # appending sensor data after the coordinated session has failed.
        await asyncio.gather(*[
            s.set_session_state(SESSION_FAULT)
            for s in sessions
            if s.connected and s.session_state == SESSION_RECORDING
        ], return_exceptions=True)
        for session in sessions:
            session.stop_csv_writer()
        await asyncio.gather(*[s.disconnect() for s in sessions],
                             return_exceptions=True)


def write_report(path, t_anchor, sessions, sync):
    reports = [s.report() for s in sessions]

    pairwise = {}
    for i, a in enumerate(sessions):
        for b in sessions[i + 1:]:
            if a.delay_best is not None and b.delay_best is not None:
                key = f"{a.config.label}-{b.config.label}"
                pairwise[key] = (a.delay_best - b.delay_best) / 2.0

    document = {
        "anchor_unix_s": t_anchor,
        "created": datetime.now().isoformat(timespec="seconds"),
        "sync_settings": sync,
        "boards": reports,
        "pairwise_owd_difference_s": pairwise,
        "known_limitations": [
            "Writes to the command characteristic are Write-Without-Response, "
            "so t1 is 'just before Bleak's write returned', not 'on the air'.",
            "The NTP offset estimator assumes a symmetric link; on an "
            "asymmetric one it is biased by exactly (d_up - d_down) / 2.",
            "Clock drift after the anchor is out of scope. At +/-10-40 ppm a "
            "board accumulates 3.6-14 ms per 100 s, so the anchor dominates "
            "the error budget only for roughly the first minute. The raw probe "
            "rounds are kept here so a post-hoc drift fit is possible with no "
            "firmware change.",
            "Record timestamps are float32 on the wire and on disk, so ULP "
            "grows with uptime: ~244 us at 1 h, ~7.8 ms at 24 h. Power-cycle "
            "the boards before a long session.",
            "SD is the authoritative record; BLE is live monitoring. Check "
            "blocks_dropped before trusting the BLE CSVs.",
        ],
    }
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(document, handle, indent=2)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Record several EXG boards on one shared time anchor.")
    parser.add_argument("--boards", help="path to boards.json")
    parser.add_argument("--discover", action="store_true",
                        help="scan for boards and print a boards.json template")
    parser.add_argument("--scan-timeout", type=float, default=8.0)
    parser.add_argument("--duration", type=float, default=300.0,
                        help="recording length in seconds (default 300)")
    parser.add_argument("--out-dir", default=None,
                        help="session output directory "
                             "(default recordings/<timestamp>)")
    parser.add_argument("--udp", action="store_true",
                        help="also stream OpenBCI datagrams; board N goes to "
                             "port base+N, one openBCI_GUI instance per board")
    parser.add_argument("--udp-base-port", type=int, default=DEFAULT_UDP_BASE_PORT)
    parser.add_argument(
        "--wait-for-reference", action="store_true",
        help="after local impedance passes, keep BLE live and wait for Enter "
             "while the shared reference is connected")
    parser.add_argument(
        "--settle-seconds", type=float, default=0.0,
        help="BLE-only settling time after reference connection (default 0)")
    impedance_mod.add_cli_arguments(parser)
    args = parser.parse_args(argv)

    if args.discover:
        return asyncio.run(discover(args.scan_timeout))

    if not args.boards:
        parser.error("--boards is required (or use --discover)")

    boards, sync = load_boards(args.boards)
    log(f"{len(boards)} board(s): " + ", ".join(f"..{b.suffix}" for b in boards))

    out_dir = args.out_dir or os.path.join(
        "recordings", datetime.now().strftime("%Y%m%d_%H%M%S"))
    os.makedirs(out_dir, exist_ok=True)
    log(f"Output directory: {out_dir}")

    impedance_config = None
    if args.impedance or args.impedance_only or args.impedance_monitor:
        impedance_config = impedance_mod.config_from_args(args)

    try:
        sessions, t_anchor = asyncio.run(
            run_session(boards, sync, out_dir, args.duration,
                        args.udp, args.udp_base_port,
                        impedance_config=impedance_config,
                        impedance_only=args.impedance_only,
                        ignore_impedance=args.ignore_impedance,
                        impedance_monitor=args.impedance_monitor,
                        wait_for_reference=args.wait_for_reference,
                        settle_seconds=args.settle_seconds))
    except SystemExit:
        raise
    except Exception as exc:              # noqa: BLE001
        log(f"Session failed: {exc}")
        return 1

    if args.impedance_monitor:
        # The monitor is a live view, not a measurement of record.
        return 0

    if args.impedance_only:
        # No anchor and no recording happened, so the sync report would be
        # empty. Write just the impedance results and exit on readiness.
        path = os.path.join(out_dir, "impedance_report.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({
                "created": datetime.now().isoformat(timespec="seconds"),
                "boards": [s.impedance.to_dict() for s in sessions
                           if s.impedance is not None],
            }, handle, indent=2)
        log(f"Report: {path}")
        ready = all(s.impedance is not None and s.impedance.ready
                    for s in sessions)
        return 0 if ready else 1

    report_path = os.path.join(out_dir, "sync_report.json")
    write_report(report_path, t_anchor, sessions, sync)

    log("")
    log("Session summary")
    for session in sessions:
        stats = session.delay_stats()
        log(f"  {session.name}: blocks={session.buffer.blocks_completed} "
            f"dropped={session.buffer.blocks_dropped} "
            f"crc16_errors={session.crc16_errors} "
            f"delay_min={stats['min'] * 1e3:.1f}ms "
            f"reanchors={session.reanchors}")
    log(f"Report: {report_path}")
    log("Cross-check the SD cards offline with "
        "tools/data_processing/verify_ads_anchor.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
