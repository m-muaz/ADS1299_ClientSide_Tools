import argparse
import asyncio
import logging
import os
import socket
import struct
import csv
import subprocess
import sys
import threading
from datetime import datetime
from collections import defaultdict, deque
from pathlib import Path
import numpy as np
import time

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import exg_ble_protocol as _proto        # noqa: E402
import impedance as impedance_mod        # noqa: E402
import preflight as preflight_mod        # noqa: E402
from line_input import read_line         # noqa: E402  ESC = back to the menu

WRITE_CSV = True

# ── User-configurable defaults ────────────────────────────────────────────────
DEFAULT_SHARING   = True    # UDP broadcast on at startup

# ── ANSI color helpers (graceful fallback if terminal doesn't support them) ───
try:
    import ctypes
    ctypes.windll.kernel32.SetConsoleMode(
        ctypes.windll.kernel32.GetStdHandle(-11), 7
    )
except Exception:
    pass

C_RESET  = "\033[0m"
C_BOLD   = "\033[1m"
C_CYAN   = "\033[96m"
C_GREEN  = "\033[92m"
C_YELLOW = "\033[93m"
C_RED    = "\033[91m"
C_DIM    = "\033[2m"

# ── Menu-aware log handler ────────────────────────────────────────────────────
# While the menu is visible, log records are buffered silently.
# Option 5 ("logs") drains the buffer and streams live until Enter is pressed.
# While a command runs in quiet mode (menu d) only warnings and errors show;
# the rest waits for option 5.
class _MenuAwareHandler(logging.StreamHandler):
    def __init__(self, max_buffer: int = 500):
        super().__init__(sys.stdout)
        self.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        self._buffering = False
        self._quiet = False
        self._buf: deque = deque(maxlen=max_buffer)
        self._lock = threading.Lock()

    def emit(self, record):
        msg = self.format(record)
        with self._lock:
            if self._buffering or (self._quiet and record.levelno < logging.WARNING):
                self._buf.append(msg)
            else:
                print(msg, flush=True)

    def start_buffering(self):
        with self._lock:
            self._buffering = True
            self._quiet = False

    def start_quiet(self):
        """Live warnings and errors only; INFO is kept for option 5."""
        with self._lock:
            self._buffering = False
            self._quiet = True

    def start_streaming(self):
        """Drain buffered records then switch to live output."""
        with self._lock:
            self._buffering = False
            self._quiet = False
            while self._buf:
                print(self._buf.popleft(), flush=True)


_log_handler = _MenuAwareHandler()
logging.getLogger().setLevel(logging.INFO)
logging.getLogger().addHandler(_log_handler)
logger = logging.getLogger(__name__)

# Diagnostic: EXG_SWEEP_DEBUG=1 logs, for every lead-off capture, what was
# injected, the injected-tone level on all eight columns, and how many captured
# samples predate the command (BLE backlog).
SWEEP_DEBUG = bool(os.environ.get("EXG_SWEEP_DEBUG"))

# ── Impedance tuning ──────────────────────────────────────────────────────────
# The one place to tune this tool's impedance sweeps: the connect-time
# preflight, "p", "6" and "m" all use these. A command-line flag (--current,
# --good-kohm, --warn-kohm) still overrides a value for a single run.
#
#   reading <= GOOD_KOHM  -> GOOD
#   reading <= WARN_KOHM  -> WARN
#   reading >  WARN_KOHM  -> FAIL
#   railed                -> OPEN, whatever the thresholds
#
# The preflight puts every GOOD or WARN electrode into the BIAS mask, so
# WARN_KOHM is the pass line. The reference passes the preflight at WARN too;
# menu "6" holds it to GOOD unless --continue-on-bad-reference is given.
IMPEDANCE_CURRENT   = "6nA"     # one of "6nA", "24nA", "6uA", "24uA"
IMPEDANCE_GOOD_KOHM = 100.0
IMPEDANCE_WARN_KOHM = 200.0

# ── GATT characteristic UUIDs ─────────────────────────────────────────────────
DEVICE_NAME       = "ESP_SPP_SERVER"
SERVICE_UUID      = "0000abf0-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID   = "0000abf1-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR_UUID  = "0000abf2-0000-1000-8000-00805f9b34fb"
COMMAND_CHAR_UUID = "0000abf3-0000-1000-8000-00805f9b34fb"
STATUS_CHAR_UUID  = "0000abf4-0000-1000-8000-00805f9b34fb"

# Command byte constants
CMD_SET_TIME = 0x04
CMD_LEADOFF  = 0x06
CMD_SESSION_STATE = _proto.CMD_SESSION_STATE
CMD_ACQ_BIAS = _proto.CMD_ACQ_BIAS

# Send CMD_SET_TIME (0x04) automatically on connect. Cleared by --no-set-time.
SET_TIME_ON_CONNECT = True


def _patch_impedance_no_baseline():
    """Monkeypatch impedance.analyse_window so no baseline is subtracted.

    Baseline subtraction is pure host-side math (see impedance.py's module
    docstring / analyse_window): sweep() captures one extra "injection off"
    window per sweep, turns it into a per-channel complex bin, and every
    reading subtracts that bin before computing amplitude. Nothing about the
    firmware or the wire protocol distinguishes that pass from any other --
    firmware just executes CMD_LEADOFF register writes and streams samples.

    So the whole feature can be disabled from here by making
    analyse_window() ignore whatever baseline_bin it was called with and
    always use 0j instead. The baseline pass still runs on hardware (skipping
    the capture itself would mean editing sweep()'s control flow in
    impedance.py), but its result is now discarded, so every reading is the
    raw tone amplitude with nothing subtracted.
    """
    _orig_analyse_window = impedance_mod.analyse_window

    def _analyse_window_no_baseline(rows, channel, config, baseline_bin=0j,
                                    name=None, subtract_ohm=None):
        return _orig_analyse_window(rows, channel, config, 0j,
                                    name=name, subtract_ohm=subtract_ohm)

    impedance_mod.analyse_window = _analyse_window_no_baseline
    logger.warning(
        "--no-baseline: baseline subtraction disabled -- impedance readings "
        "are raw tone amplitude only, not corrected for ambient noise at the "
        "tone frequency")

# ── Protocol constants (must match firmware) ──────────────────────────────────
CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK = 20
ADS1299_CONFIGURED_SAMPLE_RATE_HZ          = 250
PPG_DEFAULT_SAMPLE_RATE_HZ                 = 100

# Mirror of firmware formula in ppg_ble_params.h:
#   ceil(ppg_hz * ads_samples / ads_hz) + 2
PPG_SAMPLES_PER_BLE_BLOCK = (
    (PPG_DEFAULT_SAMPLE_RATE_HZ * CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK
     + ADS1299_CONFIGURED_SAMPLE_RATE_HZ - 1) // ADS1299_CONFIGURED_SAMPLE_RATE_HZ + 2
)

# Size of a legacy ADS-only packet (no PPG / MLX fields).
ADS_ONLY_PACKET_SIZE = (
    2                                                      # header
    + 4                                                    # counter
    + CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * 8 * 4  # ads_data (int32)
    + CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * 4      # ads_timestamps (float32)
    + 2                                                    # checksum
)

# Size of a full packet with PPG but no MLX90632 fields (previous firmware revision).
FULL_NO_MLX_PACKET_SIZE = (
    2                                                      # header
    + 4                                                    # counter
    + CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * 8 * 4  # ads_data (int32)
    + CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * 4      # ads_timestamps (float32)
    + 1                                                    # ppg_count (uint8)
    + PPG_SAMPLES_PER_BLE_BLOCK * 4                       # ppg_red[] (uint32)
    + PPG_SAMPLES_PER_BLE_BLOCK * 4                       # ppg_green[] (uint32)
    + PPG_SAMPLES_PER_BLE_BLOCK * 4                       # ppg_ir[] (uint32)
    + PPG_SAMPLES_PER_BLE_BLOCK * 8                       # ppg_timestamps[] (double)
    + 2                                                    # checksum
)

# UDP ports
EXG_UDP_PORT = 6677   # OpenBCI / EEG visualizer
PPG_UDP_PORT = 6678   # aux_sensors_viz.py (PPG tab)
MLX_UDP_PORT = 6679   # aux_sensors_viz.py (Temperature tab)
BME_UDP_PORT = 6680   # aux_sensors_viz.py (BME680 tab)
IMU_UDP_PORT = 6681   # aux_sensors_viz.py (IMU tab)

# BLE scan duration
SCAN_TIMEOUT = 5
# The scanner lists only devices whose advertised name starts with this (not
# case-sensitive; the boards advertise as ESP_SPP_SERVER_XXXX). "a" in the
# scanner shows every named device; --scan-prefix changes it, "" = no filter.
SCAN_NAME_PREFIX = "ESP"

# ── Output directory helpers ──────────────────────────────────────────────────
OUTPUT_BASE_DIR = os.environ.get("OUTPUT_BASE_DIR", "./test")
DATE_FOLDER_FMT = "%Y%m%d"
FILE_TS_FMT     = "%Y%m%d_%H%M%S_%f"


def _output_dir() -> str:
    """Create and return the dated output folder for this run."""
    folder = datetime.now().strftime(DATE_FOLDER_FMT)
    base   = OUTPUT_BASE_DIR if OUTPUT_BASE_DIR else os.getcwd()
    path   = os.path.join(base, folder)
    os.makedirs(path, exist_ok=True)
    return path


def _pick_output_dir(current_dir: str) -> str:
    """Show a native folder-picker dialog; fall back to a text prompt if unavailable."""
    abs_current = os.path.abspath(current_dir)
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        chosen = filedialog.askdirectory(title="Select CSV output folder", initialdir=abs_current)
        root.destroy()
        return os.path.abspath(chosen) if chosen else abs_current
    except Exception:
        print(f"\n  Current output folder : {abs_current}")
        print("  Enter a new path, or press Enter / Esc to keep it:")
        raw = (read_line("  › ") or "").strip()
        return os.path.abspath(raw) if raw else abs_current


# ── Interactive BLE scanner ───────────────────────────────────────────────────
def filter_scan_results(devices, prefix):
    """(devices whose name starts with `prefix`, not case-sensitive; how many
    named devices that hid). prefix None or "" keeps every named device."""
    named = [d for d in devices if d.name]
    if not prefix:
        return named, 0
    kept = [d for d in named if d.name.upper().startswith(prefix.upper())]
    return kept, len(named) - len(kept)


async def scan_and_select_device():
    """Scan for BLE devices and let the user pick one. Returns a BleakDevice or None."""
    loop = asyncio.get_event_loop()

    def _header():
        print(f"\n{C_CYAN}{'─'*54}{C_RESET}")
        print(f"  {C_BOLD}BLE Device Scanner{C_RESET}")
        print(f"{C_CYAN}{'─'*54}{C_RESET}")

    show_all = not SCAN_NAME_PREFIX
    named = None                      # every named device of the last scan
    while True:
        _header()
        if named is None:
            print(f"  Scanning for {SCAN_TIMEOUT}s …", end="", flush=True)
            devices = await BleakScanner.discover(timeout=SCAN_TIMEOUT)
            named = sorted([d for d in devices if d.name],
                           key=lambda d: d.name.upper())
            print("\r", end="")
        devices_sorted, hidden = filter_scan_results(
            named, None if show_all else SCAN_NAME_PREFIX)
        total = len(devices_sorted)
        what = "" if show_all else f" {SCAN_NAME_PREFIX}*"
        print(f"  Found {C_GREEN}{total}{C_RESET}{what} device(s)"
              + (f"  {C_DIM}({hidden} other hidden; a = show all){C_RESET}"
                 if hidden else "") + " " * 20)

        if not total:
            print(f"  {C_YELLOW}No{what} BLE devices found.{C_RESET}")
        else:
            print(f"\n  {'#':>2}   {'Name':<34}  {'Address'}")
            print(f"  {'─'*2}   {'─'*34}  {'─'*17}")
            for i, d in enumerate(devices_sorted, 1):
                print(f"  {C_BOLD}{i:>2}{C_RESET}.  {d.name:<34}  {C_DIM}{d.address}{C_RESET}")

        print(f"\n{C_CYAN}{'─'*54}{C_RESET}")
        toggle = ""
        if SCAN_NAME_PREFIX:
            toggle = (f" / [a] only {SCAN_NAME_PREFIX}*" if show_all
                      else " / [a]ll devices")
        raw    = await loop.run_in_executor(
            None, input, f"  Select # / [r]escan{toggle} / [q]uit › ")
        choice = raw.strip().lower()

        if choice in ("q", "quit"):
            return None
        if choice in ("r", "rescan", ""):
            named = None
            continue
        if choice in ("a", "all") and SCAN_NAME_PREFIX:
            show_all = not show_all       # same scan, other filter
            continue
        try:
            idx = int(choice) - 1
            if 0 <= idx < total:
                picked = devices_sorted[idx]
                label  = picked.name or picked.address
                print(f"\n  {C_GREEN}✓ Selected:{C_RESET} {C_BOLD}{label}{C_RESET}  ({picked.address})")
                return picked
        except ValueError:
            pass
        print(f"  {C_RED}Invalid choice '{choice}' – enter a number from the list{C_RESET}")


# ── Packet reassembly buffer ──────────────────────────────────────────────────
class PacketBuffer:
    """Sequential reassembly of the 4-byte-prefixed BLE fragments.

    The wire framing ('#', '#', total, index) carries no block identifier, so
    fragments can only be reassembled sequentially: index 1 opens a block,
    every later fragment must be exactly one past what is already held, and the
    block is emitted once it is full. Anything else abandons the block in
    flight rather than mixing fragments from two different blocks together.

    Firmware retransmission is handled by this shape: on a partial send failure
    ble_transmission.c leaves ble_consumed_tail unadvanced and re-sends the
    whole block starting at index 1, which simply reopens the block here.
    CRC16 over the reassembled payload remains the backstop.
    """

    def __init__(self):
        self.current: list = []
        self.current_total = 0
        self.blocks_completed = 0
        self.blocks_dropped = 0

    def _abandon(self):
        if self.current:
            self.blocks_dropped += 1
        self.current = []
        self.current_total = 0

    def add_chunk(self, total_chunks: int, chunk_num: int, data: bytes) -> tuple[bool, bytes]:
        if total_chunks < 1 or chunk_num < 1 or chunk_num > total_chunks:
            self._abandon()
            return False, b""

        if chunk_num == 1:
            # A new block starts here; anything in flight never completed.
            self._abandon()
            self.current_total = total_chunks
            self.current = [data]
        else:
            in_sequence = (
                self.current
                and total_chunks == self.current_total
                and chunk_num == len(self.current) + 1
            )
            if not in_sequence:
                self._abandon()
                return False, b""
            self.current.append(data)

        if len(self.current) == self.current_total:
            complete_data = b"".join(self.current)
            self.current = []
            self.current_total = 0
            self.blocks_completed += 1
            return True, complete_data

        return False, b""


class BackToMenu(Exception):
    """ESC at a sub-menu prompt: drop what was being asked and show the menu."""


# Shown under every finished command; Enter or Esc returns to the menu.
CONTINUE_PROMPT = "  Enter / Esc = back to the menu "


# ── BLE Controller ────────────────────────────────────────────────────────────
class BLEController:
    def __init__(self, selected_device=None):
        self.selected_device = selected_device
        self.client: BleakClient = None
        self.is_connected    = False
        self.is_running      = True
        self.retry_count     = 0
        self.max_retry       = 3
        self.packet_buffer   = PacketBuffer()
        self.packet_count    = 0
        self.data_streaming  = False
        self.notification_enabled = False
        self.last_packet_stats_time        = datetime.now()
        self.packet_count_since_last_stats = 0

        # Shared timestamp stem so EXG and aux files are always co-named
        self._session_ts = datetime.now().strftime(FILE_TS_FMT)[:-3]

        # EXG CSV
        # PC-side CSV copy of the stream. Only while the board is RECORDING:
        # nothing is recorded, on SD or here, while preparing.
        self.save_data       = False
        self.csv_file        = None
        self.csv_writer      = None
        self.pre_save_buffer = None   # list while folder picker is open, else None

        # Aux (PPG + MLX) CSV
        self.aux_file        = None
        self.aux_writer      = None
        self.pre_aux_buffer  = None

        # Marking CSV
        self.marking_file    = None
        self.marking_writer  = None

        # Impedance sweep state. _impedance_capture is a list only while a
        # sweep is capturing; the notification handler checks it.
        self._impedance_capture  = None
        self.impedance_config    = None
        self.impedance_on_start  = False
        self.impedance_exit_after = False
        self.impedance_monitor    = False
        self.session_state        = _proto.SESSION_PREPARE
        # PC time the board's current SD recording started (from its ACK).
        self.recording_started_unix = None

        # Connect-time preflight (preflight.py): the menu-6 impedance sweep and
        # the BIAS mask chosen from it. A failed preflight turns the override on
        # by itself, so only a preflight that has not run (or was invalidated by
        # a board restart) holds recording back. --skip-preflight turns it off.
        self.preflight_enabled  = True
        self.preflight_result   = None
        self.preflight_override = False
        # The board's acquisition BIAS masks (CMD_ACQ_BIAS), once known. The
        # impedance sweep reads this to restore onto the same baseline.
        self.acquisition_bias   = None

        # SD card download over USB (menu "read" / d, CMD_SD_EXPORT): serial
        # port (None = every USB-UART plugged in; the board's is found by its
        # frames) and the parent folder for the copies (None = the dated
        # output folder, next to the CSV copies).
        self.sd_port          = None
        self.sd_out_dir       = None
        # True while the board has BLE off for an SD read: the drop is
        # expected and the connection monitor waits instead of reconnecting.
        self.sd_export_active = False

        # Legacy boards (power-on -> record -> keep recording until power off)
        # have no CMD_SESSION_STATE / CMD_LEADOFF support at all. Set by
        # --legacy-board; skips the session-state handshake on connect (saves
        # ~6s of dead timeout per connect/reconnect) and hides the menu items
        # that would otherwise just time out.
        self.legacy_board = False

    # ── EXG file ──────────────────────────────────────────────────────────────
    def setup_data_file(self):
        if not self.save_data:
            return
        try:
            filepath = os.path.join(_output_dir(), f"{self._session_ts}_ads1299_data.csv")
            if WRITE_CSV:
                self.csv_file   = open(filepath, "w", newline="", encoding="utf-8")
                self.csv_writer = csv.writer(self.csv_file)
                header = ["packet_counter", "sample_index"] + [f"ch{i+1}" for i in range(8)] + ["timestamp"]
                self.csv_writer.writerow(header)
                self.csv_file.flush()
            logger.info(f"EXG data → {filepath}")
        except Exception as e:
            logger.error(f"Failed to create EXG file: {e}")
            self.save_data = False

    def close_data_file(self):
        if self.pre_save_buffer and self.csv_writer:
            for row in self.pre_save_buffer:
                self.csv_writer.writerow(row)
            logger.info(f"Flushed {len(self.pre_save_buffer)} buffered EXG samples on exit")
        self.pre_save_buffer = None
        if self.csv_file:
            try:
                self.csv_file.flush()
                self.csv_file.close()
            except Exception as e:
                logger.error(f"Error closing EXG file: {e}")
            finally:
                self.csv_file   = None
                self.csv_writer = None

    # ── Aux file (PPG + MLX) ──────────────────────────────────────────────────
    def setup_aux_file(self):
        if not self.save_data:
            return
        try:
            filepath = os.path.join(_output_dir(), f"{self._session_ts}_aux_data.csv")
            if WRITE_CSV:
                self.aux_file   = open(filepath, "w", newline="", encoding="utf-8")
                self.aux_writer = csv.writer(self.aux_file)
                self.aux_writer.writerow(["red", "green", "ir", "timestamp"])
                self.aux_file.flush()
            logger.info(f"Aux data  → {filepath}")
        except Exception as e:
            logger.error(f"Failed to create aux file: {e}")

    def close_aux_file(self):
        if self.pre_aux_buffer and self.aux_writer:
            for row in self.pre_aux_buffer:
                self.aux_writer.writerow(row)
            logger.info(f"Flushed {len(self.pre_aux_buffer)} buffered aux samples on exit")
        self.pre_aux_buffer = None
        if self.aux_file:
            try:
                self.aux_file.flush()
                self.aux_file.close()
            except Exception as e:
                logger.error(f"Error closing aux file: {e}")
            finally:
                self.aux_file   = None
                self.aux_writer = None

    # ── Marking file ──────────────────────────────────────────────────────────
    def setup_marking_file(self):
        if not self.save_data:
            return
        try:
            filepath = os.path.join(_output_dir(), f"{self._session_ts}_ads1299_marking.csv")
            self.marking_file   = open(filepath, "w", newline="", encoding="utf-8")
            self.marking_writer = csv.writer(self.marking_file)
            self.marking_writer.writerow(["button_id", "timestamp", "datetime"])
            self.marking_file.flush()
            logger.info(f"Markings  → {filepath}")
        except Exception as e:
            logger.error(f"Failed to create marking file: {e}")

    def close_marking_file(self):
        if self.marking_file:
            try:
                self.marking_file.flush()
                self.marking_file.close()
            except Exception as e:
                logger.error(f"Error closing marking file: {e}")
            finally:
                self.marking_file   = None
                self.marking_writer = None

    def record_marking(self, button_id: int):
        if self.marking_writer:
            try:
                ts  = datetime.now()
                row = [button_id, ts.timestamp(), ts.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]]
                self.marking_writer.writerow(row)
                self.marking_file.flush()
                logger.info(f"Recorded marking: Button{button_id} @ {row[2]}")
            except Exception as e:
                logger.error(f"Failed to save marking: {e}")
        else:
            logger.warning("Marking file is not open")

    # ── CRC ───────────────────────────────────────────────────────────────────
    def calculate_crc16(self, data: bytes) -> int:
        crc = 0xFFFF
        for byte in data:
            crc ^= byte << 8
            for _ in range(8):
                crc = (crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
        return crc

    # ── Packet parser ─────────────────────────────────────────────────────────
    def parse_data_packet(self, data: bytes):
        try:
            expected_size = (
                2                                                      # header
                + 4                                                    # counter
                + CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * 8 * 4  # ads_data (int32)
                + CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * 4      # ads_timestamps (float32)
                + 1                                                    # ppg_count (uint8)
                + PPG_SAMPLES_PER_BLE_BLOCK * 4                       # ppg_red[] (uint32)
                + PPG_SAMPLES_PER_BLE_BLOCK * 4                       # ppg_green[] (uint32)
                + PPG_SAMPLES_PER_BLE_BLOCK * 4                       # ppg_ir[] (uint32)
                + PPG_SAMPLES_PER_BLE_BLOCK * 8                       # ppg_timestamps[] (double)
                + 4                                                    # mlx_ambient_temperature_c (float)
                + 4                                                    # mlx_object_temperature_c (float)
                + 4                                                    # mlx_sample_count (uint32)
                + 2                                                    # checksum
            )

            if len(data) == expected_size:
                has_aux = True
                has_mlx = True
            elif len(data) == FULL_NO_MLX_PACKET_SIZE:
                has_aux = True
                has_mlx = False
                if not getattr(self, '_no_mlx_logged', False):
                    logger.info("Full packet without MLX90632 fields detected (older firmware revision)")
                    self._no_mlx_logged = True
            elif len(data) == ADS_ONLY_PACKET_SIZE:
                has_aux = False
                has_mlx = False
                if not getattr(self, '_ads_only_logged', False):
                    logger.info("ADS-only packet detected — PPG/MLX fields absent (legacy firmware mode)")
                    self._ads_only_logged = True
            else:
                logger.error(
                    f"Packet size mismatch: expected {expected_size} (full), "
                    f"{FULL_NO_MLX_PACKET_SIZE} (no MLX), or {ADS_ONLY_PACKET_SIZE} (ADS-only), "
                    f"actual={len(data)}"
                )
                return

            header = struct.unpack(">H", data[0:2])[0]
            if header != 0xAAAA:
                logger.error(f"Invalid packet header: 0x{header:04x}")
                return

            counter = struct.unpack("<I", data[2:6])[0]

            # ── ADS1299 samples ───────────────────────────────────────────────
            ads_offset = 6
            ads_data   = []
            for s in range(CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK):
                base = ads_offset + s * 8 * 4
                ads_data.append([
                    struct.unpack("<i", data[base + ch*4 : base + (ch+1)*4])[0]
                    for ch in range(8)
                ])

            ts_offset  = ads_offset + CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * 8 * 4
            timestamps = [
                struct.unpack("<f", data[ts_offset + i*4 : ts_offset + i*4 + 4])[0]
                for i in range(CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK)
            ]

            # ── PPG + MLX ─────────────────────────────────────────────────────
            if has_aux:
                ppg_offset = ts_offset + CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * 4
                ppg_count  = data[ppg_offset]
                ppg_offset += 1

                ppg_all_reds = struct.unpack(
                    f"<{PPG_SAMPLES_PER_BLE_BLOCK}I",
                    data[ppg_offset : ppg_offset + PPG_SAMPLES_PER_BLE_BLOCK * 4]
                )
                ppg_offset += PPG_SAMPLES_PER_BLE_BLOCK * 4

                ppg_all_greens = struct.unpack(
                    f"<{PPG_SAMPLES_PER_BLE_BLOCK}I",
                    data[ppg_offset : ppg_offset + PPG_SAMPLES_PER_BLE_BLOCK * 4]
                )
                ppg_offset += PPG_SAMPLES_PER_BLE_BLOCK * 4

                ppg_all_irs = struct.unpack(
                    f"<{PPG_SAMPLES_PER_BLE_BLOCK}I",
                    data[ppg_offset : ppg_offset + PPG_SAMPLES_PER_BLE_BLOCK * 4]
                )
                ppg_offset += PPG_SAMPLES_PER_BLE_BLOCK * 4

                ppg_all_ts = struct.unpack(
                    f"<{PPG_SAMPLES_PER_BLE_BLOCK}d",
                    data[ppg_offset : ppg_offset + PPG_SAMPLES_PER_BLE_BLOCK * 8]
                )
                ppg_offset += PPG_SAMPLES_PER_BLE_BLOCK * 8

                ppg_reds   = ppg_all_reds[:ppg_count]
                ppg_greens = ppg_all_greens[:ppg_count]
                ppg_irs    = ppg_all_irs[:ppg_count]
                ppg_tss    = ppg_all_ts[:ppg_count]
            else:
                ppg_count = 0
                ppg_reds = ppg_greens = ppg_irs = ppg_tss = ()

            # ── MLX90632 ──────────────────────────────────────────────────────
            if has_mlx:
                mlx_offset = ppg_offset
                mlx_ambient_c, mlx_object_c = struct.unpack(
                    "<ff", data[mlx_offset : mlx_offset + 8]
                )
                mlx_sample_count = struct.unpack(
                    "<I", data[mlx_offset + 8 : mlx_offset + 12]
                )[0]
            else:
                mlx_ambient_c = mlx_object_c = float("nan")
                mlx_sample_count = 0

            # ── CRC ───────────────────────────────────────────────────────────
            if self.calculate_crc16(data[:-2]) != struct.unpack("<H", data[-2:])[0]:
                logger.error("CRC mismatch — packet dropped")
                return

            # ── Save EXG ──────────────────────────────────────────────────────
            if self.save_data and self.csv_writer:
                try:
                    for s in range(CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK):
                        self.csv_writer.writerow([counter, s] + ads_data[s] + [timestamps[s]])
                    if self.packet_count % 10 == 0:
                        self.csv_file.flush()
                except Exception as e:
                    logger.error(f"Failed to save EXG data: {e}")
            elif self.pre_save_buffer is not None:
                for s in range(CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK):
                    self.pre_save_buffer.append([counter, s] + ads_data[s] + [timestamps[s]])

            # ── Save aux (PPG) ────────────────────────────────────────────────
            if ppg_count > 0:
                if self.save_data and self.aux_writer:
                    try:
                        for red, green, ir, ts in zip(ppg_reds, ppg_greens, ppg_irs, ppg_tss):
                            self.aux_writer.writerow([red, green, ir, ts])
                        if self.packet_count % 10 == 0:
                            self.aux_file.flush()
                    except Exception as e:
                        logger.error(f"Failed to save aux data: {e}")
                elif self.pre_aux_buffer is not None:
                    for red, green, ir, ts in zip(ppg_reds, ppg_greens, ppg_irs, ppg_tss):
                        self.pre_aux_buffer.append([red, green, ir, ts])

            # ── Statistics ────────────────────────────────────────────────────
            self.packet_count += 1
            self.packet_count_since_last_stats += 1
            now       = datetime.now()
            time_diff = (now - self.last_packet_stats_time).total_seconds()
            if time_diff >= 5.0:
                sps    = self.packet_count_since_last_stats * CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK / time_diff
                udp_kb = DataProvider.udp_bytes_sent / 1024
                logger.info(
                    f"[BLE]  {sps:.1f} sps  "
                    f"({self.packet_count_since_last_stats} blocks / {time_diff:.1f}s)  |  "
                    f"[UDP]  sent={DataProvider.udp_sent}  {udp_kb:.1f} KB  "
                    f"sharing={'ON' if DataProvider.sharing_enabled else 'OFF'}"
                )
                if ppg_count > 0:
                    logger.info(
                        f"PPG: {ppg_count} samples/block  "
                        f"red={ppg_reds[0]}  green={ppg_greens[0]}  ir={ppg_irs[0]}"
                    )
                if has_mlx:
                    fresh = mlx_sample_count != getattr(self, '_last_mlx_sample_count', None)
                    logger.info(
                        f"MLX90632: ambient={mlx_ambient_c:.2f}C  object={mlx_object_c:.2f}C  "
                        f"samples={mlx_sample_count}  [{'fresh' if fresh else 'repeat — not updating?'}]"
                    )
                    self._last_mlx_sample_count = mlx_sample_count
                self.last_packet_stats_time        = now
                self.packet_count_since_last_stats = 0

            return ads_data, timestamps, ppg_reds, ppg_greens, ppg_irs, ppg_tss, mlx_ambient_c, mlx_object_c, mlx_sample_count

        except struct.error as e:
            logger.error(f"Packet parse error: {e}  (len={len(data)})")
        except Exception as e:
            logger.error(f"Error processing packet: {e}")
            logger.exception("Detail:")

    # ── Notification handler ──────────────────────────────────────────────────
    def notification_handler(self, sender: int, data: bytearray):
        if not self.data_streaming:
            return
        try:
            if len(data) >= 4 and data[0] == ord("#") and data[1] == ord("#"):
                complete, full_data = self.packet_buffer.add_chunk(data[2], data[3], data[4:])
                if complete and SWEEP_DEBUG:
                    self._sweep_debug_track(full_data)
                if complete:
                    # During an impedance sweep the stream carries injected
                    # current: divert it away from CSV, UDP and the stats so it
                    # never contaminates the recording.
                    capture = getattr(self, "_impedance_capture", None)
                    if capture is not None:
                        packet = _proto.parse_ads_packet(full_data)
                        if packet is not None:
                            capture.extend(packet.samples)
                            ts = getattr(self, "_impedance_capture_ts", None)
                            if ts is not None:
                                ts.extend(packet.timestamps)
                        return
                    result = self.parse_data_packet(full_data)
                    if result is not None:
                        (ads_data, timestamps, ppg_reds, ppg_greens, ppg_irs, ppg_tss,
                         mlx_ambient_c, mlx_object_c, mlx_sample_count) = result
                        DataProvider.push_data(ads_data, timestamps)
                        for red, green, ir, ts in zip(ppg_reds, ppg_greens, ppg_irs, ppg_tss):
                            DataProvider.push_ppg(red, green, ir, ts)
                        DataProvider.push_mlx(mlx_ambient_c, mlx_object_c, mlx_sample_count, time.time())
        except Exception as e:
            logger.error(f"Notification handler error: {e}")

    # ── Time sync (CMD 0x04) ──────────────────────────────────────────────────
    async def send_cmd_set_time(self):
        """Send PC Unix time to device and wait for ACK on STATUS_CHAR_UUID."""
        ack_event = asyncio.Event()
        ack_data: list = []

        def _ack_handler(sender, data: bytearray):
            if len(data) >= 9 and data[0] == CMD_SET_TIME:
                ack_data.append(data)
                ack_event.set()

        unix_now = time.time()
        logger.info(f"Sending time sync: {unix_now:.3f}  "
                    f"({datetime.fromtimestamp(unix_now).strftime('%Y-%m-%d %H:%M:%S')})")
        payload = struct.pack('<Bd', CMD_SET_TIME, unix_now)

        try:
            await self._subscribe_status(_ack_handler)
            await self.client.write_gatt_char(COMMAND_CHAR_UUID, payload)
            await asyncio.wait_for(ack_event.wait(), timeout=3.0)
            synced = struct.unpack('<d', bytes(ack_data[0][1:9]))[0]
            logger.info(f"Time sync ACK — device echo: {synced:.3f}  "
                        f"({datetime.fromtimestamp(synced).strftime('%Y-%m-%d %H:%M:%S')})")
        except asyncio.TimeoutError:
            logger.warning("Time sync timed out (3 s) — SD timestamps will be boot-relative (non-fatal)")
        except Exception as e:
            logger.warning(f"Time sync failed: {e} (non-fatal)")
        finally:
            try:
                await self.client.stop_notify(STATUS_CHAR_UUID)
            except Exception:
                pass

    # ── Impedance sweep (CMD 0x06) ────────────────────────────────────────────
    @property
    def label(self):
        if self.selected_device is None:
            return "device"
        return self.selected_device.name or self.selected_device.address

    async def apply_leadoff(self, loff, sensp, sensn, config4, topology=None):
        """Send CMD_LEADOFF and return the board's status byte.

        `topology` optionally appends the six registers that decide where the
        injected current returns; omitting it leaves them untouched.
        """
        ack_event = asyncio.Event()
        ack_data: list = []

        def _ack_handler(sender, data: bytearray):
            if len(data) >= _proto.LEADOFF_ACK_SIZE and data[0] == CMD_LEADOFF:
                ack_data.append(bytes(data))
                ack_event.set()

        if topology is None:
            frame = _proto.LEADOFF_SET.pack(
                CMD_LEADOFF, loff, sensp, sensn, config4, 0)
        else:
            frame = _proto.LEADOFF_SET_TOPO.pack(
                CMD_LEADOFF, loff, sensp, sensn, config4,
                _proto.LEADOFF_FLAG_TOPOLOGY, *topology)
        await self._subscribe_status(_ack_handler)
        try:
            await self.client.write_gatt_char(COMMAND_CHAR_UUID, frame)
            await asyncio.wait_for(ack_event.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            raise impedance_mod.ImpedanceError(
                "no CMD_LEADOFF ack within 3 s -- is the firmware up to date?")
        finally:
            try:
                await self.client.stop_notify(STATUS_CHAR_UUID)
            except Exception:
                pass
        if SWEEP_DEBUG:
            self._dbg_last_cmd = (time.time(), sensp, sensn, topology)
        return _proto.LEADOFF_ACK.unpack(
            ack_data[0][:_proto.LEADOFF_ACK_SIZE])[1]

    # ── Acquisition BIAS masks (CMD 0x08) ─────────────────────────────────────
    async def _acq_bias_request(self, frame):
        ack_event = asyncio.Event()
        ack_data: list = []

        def _ack_handler(sender, data: bytearray):
            if len(data) >= _proto.ACQ_BIAS_ACK_SIZE and data[0] == CMD_ACQ_BIAS:
                ack_data.append(bytes(data))
                ack_event.set()

        await self._subscribe_status(_ack_handler)
        try:
            await self.client.write_gatt_char(COMMAND_CHAR_UUID, frame)
            await asyncio.wait_for(ack_event.wait(), timeout=3.0)
        finally:
            try:
                await self.client.stop_notify(STATUS_CHAR_UUID)
            except Exception:
                pass
        _cmd, status, sensp, sensn = _proto.ACQ_BIAS_ACK.unpack(
            ack_data[0][:_proto.ACQ_BIAS_ACK_SIZE])
        return status, sensp, sensn

    async def query_acquisition_bias(self):
        """The board's acquisition BIAS masks, (bias_sensp, bias_sensn)."""
        status, sensp, sensn = await self._acq_bias_request(_proto.ACQ_BIAS_QUERY)
        if status != _proto.ACQ_BIAS_STATUS_OK:
            raise RuntimeError(_proto.ACQ_BIAS_STATUS_TEXT.get(
                status, f"status {status}"))
        self.acquisition_bias = (sensp, sensn)
        return sensp, sensn

    async def set_acquisition_bias(self, sensp, sensn):
        """Set the board's acquisition BIAS masks; returns (status, sensp, sensn)
        with the masks read back from the chip (or still in effect on failure).
        The firmware logs every change to log.txt and meta.txt."""
        status, rsensp, rsensn = await self._acq_bias_request(
            _proto.ACQ_BIAS_SET.pack(CMD_ACQ_BIAS, sensp, sensn))
        if status == _proto.ACQ_BIAS_STATUS_OK:
            self.acquisition_bias = (rsensp, rsensn)
        return status, rsensp, rsensn

    # ── Impedance to meta.txt (CMD 0x09) ──────────────────────────────────────
    async def write_impedance_meta(self, channels, source, config=None):
        """Put these impedance readings in the board's meta.txt, one line per
        electrode. Best effort: a failure is logged, never raised."""
        config = config or self.impedance_config or impedance_mod.ImpedanceConfig()
        frames = impedance_mod.meta_impedance_frames(channels, config, source)
        if not frames:
            return 0
        acks = asyncio.Queue()

        def _ack_handler(sender, data: bytearray):
            if (len(data) >= _proto.META_IMPEDANCE_ACK_SIZE and
                    data[0] == _proto.CMD_META_IMPEDANCE):
                acks.put_nowait(data[1])

        written = 0
        try:
            await self._subscribe_status(_ack_handler)
            for frame in frames:
                await self.client.write_gatt_char(COMMAND_CHAR_UUID, frame)
                status = await asyncio.wait_for(acks.get(), timeout=3.0)
                if status != _proto.META_IMPEDANCE_STATUS_OK:
                    raise RuntimeError(_proto.META_IMPEDANCE_STATUS_TEXT.get(
                        status, f"status {status}"))
                written += 1
            logger.info("Impedance written to the board's meta.txt (%d rows)",
                        written)
        except Exception as e:
            logger.warning("Could not write impedance to meta.txt "
                           "(%d/%d rows): %s", written, len(frames), e or type(e).__name__)
        finally:
            try:
                await self.client.stop_notify(STATUS_CHAR_UUID)
            except Exception:
                pass
        return written

    # ── Connect-time preflight ────────────────────────────────────────────────
    @property
    def preflight_passed(self):
        return self.preflight_result is not None and self.preflight_result.passed

    def _preflight_status(self):
        if not self.preflight_enabled:
            return f"{C_DIM}skipped{C_RESET}"
        if self.preflight_passed:
            sensp, sensn = self.preflight_result.applied_mask
            return f"{C_GREEN}PASSED{C_RESET} BIAS 0x{sensn:02X}"
        if self.preflight_override:
            if self.preflight_result is not None:
                return f"{C_YELLOW}FAILED, override ON{C_RESET}"
            return f"{C_YELLOW}OVERRIDDEN{C_RESET}"
        if self.preflight_result is None:
            return f"{C_DIM}not run{C_RESET}"
        return f"{C_RED}FAILED{C_RESET}"

    async def run_preflight(self):
        """Impedance sweep (as menu 6) and BIAS mask (see preflight.py)."""
        if not self.data_streaming:
            logger.warning("Preflight needs the stream running; skipping")
            return None
        if self.session_state == _proto.SESSION_RECORDING:
            logger.info("Board is RECORDING; preflight skipped (the firmware "
                        "refuses front-end changes while recording)")
            return None

        # The injected current is not data.
        saved_save, saved_share = self.save_data, DataProvider.sharing_enabled
        self.save_data = False
        DataProvider.sharing_enabled = False
        try:
            result = await preflight_mod.run_preflight(
                self, self.impedance_config, log=logger.info)
        finally:
            self.save_data, DataProvider.sharing_enabled = saved_save, saved_share
        self.preflight_result = result
        # A failed preflight never blocks recording: the override goes on by
        # itself, and the failure stays in the report and as a WARNING.
        self.preflight_override = not result.passed
        if result.electrodes is not None:
            await self.write_impedance_meta(list(result.electrodes.channels),
                                            _proto.META_SOURCE_PREFLIGHT)

        print()
        print(preflight_mod.render(result))
        if not result.passed:
            logger.warning(
                "Preflight failed; override turned on automatically: recording "
                "is allowed. BIAS mask %s",
                "0x%02X/0x%02X" % self.acquisition_bias
                if self.acquisition_bias else "unknown")
            print(f"  {C_YELLOW}Override is ON: recording is allowed anyway. "
                  f"Fix the above and press p to run the preflight again.{C_RESET}")
        print()
        return result

    def recording_blocked_reason(self):
        """None when a recording may start, else why not."""
        if self.legacy_board:
            return "a legacy board has no session-state machine"
        if not self.is_connected:
            return "the board is not connected"
        if self.session_state == _proto.SESSION_RECORDING:
            return "the board is already RECORDING"
        if self.session_state == _proto.SESSION_FAULT:
            return "the board is in FAULT (check its SD card): press s to clear it"
        if not self.preflight_enabled:
            return None
        if self.preflight_passed or self.preflight_override:
            return None
        return (f"preflight has not passed ({self._preflight_status()}): "
                f"press p to run it, or o to override")

    async def _check_bias_after_reconnect(self):
        """The firmware keeps the mask across a disconnect but not a reboot."""
        if not self.preflight_passed:
            return
        try:
            current = await self.query_acquisition_bias()
        except Exception as e:
            logger.warning(f"Could not read the BIAS mask after reconnect: {e}")
            return
        if tuple(current) != tuple(self.preflight_result.applied_mask):
            logger.warning(
                "Board BIAS mask is 0x%02X/0x%02X, not the 0x%02X/0x%02X the "
                "preflight set: the board restarted. Run p again before recording.",
                current[0], current[1], *self.preflight_result.applied_mask)
            self.preflight_result = None

    async def set_session_state(self, state, unix_time=None, uptime_s=0.0,
                                scheduled=False):
        """Use the same SD/session state protocol as multi_exg_recorder.py."""
        ack_event = asyncio.Event()
        ack_data = []

        def _ack_handler(_sender, data: bytearray):
            if (len(data) >= _proto.SESSION_STATE_ACK_SIZE and
                    data[0] == CMD_SESSION_STATE):
                ack_data.append(bytes(data))
                ack_event.set()

        unix_time = time.time() if unix_time is None else unix_time
        flags = _proto.SESSION_FLAG_SCHEDULED if scheduled else 0
        frame = _proto.SESSION_STATE_SET.pack(
            CMD_SESSION_STATE, state, flags, unix_time, uptime_s)
        await self._subscribe_status(_ack_handler)
        try:
            await self.client.write_gatt_char(COMMAND_CHAR_UUID, frame)
            await asyncio.wait_for(ack_event.wait(), timeout=3.0)
        finally:
            try:
                await self.client.stop_notify(STATUS_CHAR_UUID)
            except Exception:
                pass
        fields = _proto.SESSION_STATE_ACK.unpack(
            ack_data[0][:_proto.SESSION_STATE_ACK_SIZE])
        _opcode, status, current, ack_flags, ack_unix, ack_uptime = fields
        if status != _proto.SESSION_STATUS_OK:
            reason = _proto.SESSION_STATUS_TEXT.get(status, f"status {status}")
            raise RuntimeError(f"session-state command rejected: {reason}")
        self.session_state = current
        self.recording_started_unix = (
            ack_unix if current == _proto.SESSION_RECORDING else None)
        logger.info(
            "Session state: %s (timestamp %.6f, uptime %.6f)",
            _proto.SESSION_STATE_NAMES.get(current, str(current)),
            ack_unix, ack_uptime)
        return current, ack_flags, ack_unix, ack_uptime

    async def query_session_state(self):
        return await self.set_session_state(
            _proto.SESSION_QUERY, unix_time=0.0, uptime_s=0.0)

    async def adopt_or_initialize_session_state(self):
        """Adopt an existing board session without stopping active recording."""
        try:
            state, flags, unix_time, uptime_s = await self.query_session_state()
        except Exception as exc:
            logger.warning(
                "Session-state query failed: %s; initializing PREPARE",
                exc)
            try:
                await self.set_session_state(_proto.SESSION_PREPARE)
            except Exception as init_exc:
                logger.warning("Could not initialize PREPARE: %s", init_exc)
                return None
            return self.session_state

        name = _proto.SESSION_STATE_NAMES.get(state, str(state))
        if state == _proto.SESSION_RECORDING:
            logger.info(
                "Board is already RECORDING; adopting existing session "
                "without resetting it")
        elif flags & _proto.SESSION_FLAG_SCHEDULED:
            logger.info(
                "Board has scheduled session state %s for %.6f / %.6f; "
                "adopting it", name, unix_time, uptime_s)
        else:
            logger.info("Board session state adopted: %s", name)
        return state

    async def start_recording(self):
        """PREPARE -> RECORDING: open a new A1299_NN.bin on SD. The board keeps
        recording after this script disconnects; stop_recording() ends it."""
        reason = self.recording_blocked_reason()
        if reason:
            raise RuntimeError(f"cannot record: {reason}")
        return await self.schedule_recording_start()

    async def stop_recording(self):
        """RECORDING -> PREPARE: the firmware closes the SD file and writes
        "close <path>" to meta.txt. The PC-side CSV copy closes with it."""
        await self.set_session_state(_proto.SESSION_PREPARE)
        if self.save_data:
            self.save_data = False
            self.close_data_file()
            self.close_aux_file()
            self.close_marking_file()

    async def schedule_recording_start(self, lead_seconds=1.5):
        """Schedule and verify SD recording while BLE continues uninterrupted."""
        target = time.time() + lead_seconds
        await self.set_session_state(
            _proto.SESSION_RECORDING, unix_time=target, uptime_s=0.0,
            scheduled=True)
        await asyncio.sleep(max(0.0, target - time.time()) + 0.15)
        state, _flags, _unix, _uptime = await self.query_session_state()
        if state != _proto.SESSION_RECORDING:
            raise RuntimeError("board did not cross the scheduled recording start")
        return target

    async def _subscribe_status(self, handler):
        """start_notify on the status characteristic, dropping a subscription
        an earlier command left behind (its stop_notify failed because the
        link dropped, e.g. the board turning BLE off for an SD read); bleak
        would otherwise refuse with "notifications already started"."""
        try:
            await self.client.stop_notify(STATUS_CHAR_UUID)
        except Exception:
            pass
        await self.client.start_notify(STATUS_CHAR_UUID, handler)

    # ── SD card download over USB (menu "read" / d, CMD 0x0A) ─────────────────
    async def _sd_export_request(self):
        ack_event = asyncio.Event()
        ack_data: list = []

        def _ack_handler(sender, data: bytearray):
            if (len(data) >= _proto.SD_EXPORT_ACK_SIZE and
                    data[0] == _proto.CMD_SD_EXPORT):
                ack_data.append(bytes(data))
                ack_event.set()

        await self._subscribe_status(_ack_handler)
        try:
            await self.client.write_gatt_char(COMMAND_CHAR_UUID,
                                              _proto.SD_EXPORT_REQUEST)
            await asyncio.wait_for(ack_event.wait(), timeout=3.0)
        finally:
            try:
                await self.client.stop_notify(STATUS_CHAR_UUID)
            except Exception:
                pass
        return ack_data[0][1]

    @staticmethod
    def sd_choose(entries):
        """Menu "read": list the card and ask which files to copy. Runs on the
        download thread while the board waits (up to 5 min) at SELECT.

        Lists the data files only: *.txt / *.bin (log.txt, meta.txt,
        A1299_NN.bin) outside the folders an OS writes to a card on its own,
        and not ._* copies. Enter = all of them; numbers and ranges (3,5-7)
        pick by #; a = every file on the card; q or Esc = none (the board
        skips every file and the menu comes back).
        """
        def data_file(path):
            first = path.split("/", 1)[0]
            name = path.rsplit("/", 1)[-1]
            return (first not in SD_SYSTEM_FOLDERS and not name.startswith("._")
                    and name.lower().endswith(SD_DATA_SUFFIXES))

        listed = [e for e in entries if data_file(e["path"])]
        hidden = len(entries) - len(listed)
        print(f"\n  {C_BOLD}SD card: {len(listed)} files{C_RESET}"
              + (f"  {C_DIM}(+{hidden} system files not shown){C_RESET}" if hidden else ""))
        for i, e in enumerate(listed, 1):
            print(f"  {i:4d}  {_human_size(e['size']):>9}  {e['path']}")
        print(f"  {C_DIM}Enter = all {len(listed)} · 3,5-7 = by number · "
              f"q / Esc = none, back to the menu{C_RESET}")
        while True:
            try:
                answer = read_line("  Copy: ")
            except EOFError:
                answer = ""
            if answer is None or answer.strip().lower() == "q":
                print(f"  {C_DIM}Nothing to copy. The menu comes back once the "
                      f"board has resumed and BLE has reconnected.{C_RESET}")
                return []
            answer = answer.strip().lower()
            if answer == "":
                return [e["path"] for e in listed]
            if answer == "a":
                return [e["path"] for e in entries]
            picked = set()
            try:
                for part in answer.replace(" ", "").split(","):
                    if "-" in part:
                        lo, hi = (int(x) for x in part.split("-", 1))
                        picked.update(range(lo, hi + 1))
                    elif part:
                        picked.add(int(part))
            except ValueError:
                picked = set()
            if not picked or not all(1 <= n <= len(listed) for n in picked):
                print(f"  {C_YELLOW}Enter, or numbers 1..{len(listed)} "
                      f"(a = every file on the card, q / Esc = none){C_RESET}")
                continue
            return [listed[n - 1]["path"] for n in sorted(picked)]

    async def _reconnect_after_sd_read(self, timeout_s=45.0):
        """The board restarts BLE once the export ends (also when it failed);
        let the connection monitor reconnect and wait for it."""
        self.retry_count = 0
        if self.is_connected:
            return
        logger.info("SD read over; waiting for the board's BLE to come back")
        deadline = time.monotonic() + timeout_s
        while not self.is_connected and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
        if not self.is_connected:
            logger.warning("Board not reconnected yet; the connection monitor "
                           "keeps trying")

    def _sd_serial_ports(self, sd_reader):
        """Candidate ports: --sd-port (or the one found last time), else every
        USB-UART plugged in; with several, the exporting one is found by its
        frames (sd_reader.find_exporting_port)."""
        if self.sd_port:
            return [self.sd_port]
        ports = sd_reader.find_serial_ports()
        if not ports:
            raise RuntimeError("no USB-UART port found; connect the board's USB "
                               "cable (or pass --sd-port)")
        return ports

    async def read_sd_card(self, out_dir=None):
        """Copy the files picked from the board's SD card to `out_dir`, by
        default <dated output folder>/sd_card_<time>/ (or
        --sd-out-dir/<timestamp>/).

        The data goes over the USB cable, not BLE: the board closes its SD
        files, stops sampling and sends the card over UART0 (3 Mbps, CRC on
        every frame and file; tools/sd_reader/sd_uart_download.py). The board
        turns BLE off for the transfer and back on afterwards, without a
        reboot (BIAS mask and time sync stay); this waits for the reconnect.
        The ports are opened before the command so no frame is missed.
        Returns (folder, manifest).
        """
        sd_reader = _load_sd_reader()
        names = self._sd_serial_ports(sd_reader)
        if out_dir is not None:
            out_dir = Path(out_dir)
        elif self.sd_out_dir:
            out_dir = Path(self.sd_out_dir) / datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        else:
            out_dir = Path(_output_dir()) / datetime.now().strftime("sd_card_%H-%M-%S")
        opened = []
        for name in names:
            try:
                opened.append((name, sd_reader.open_port(name, SD_EXPORT_BAUD)))
            except Exception as e:
                logger.warning(f"{name}: cannot open ({e}); skipped")
        if not opened:
            raise RuntimeError(f"none of {names} could be opened")
        exporting = False
        port = None
        loop = asyncio.get_running_loop()
        try:
            for _name, p in opened:
                p.reset_input_buffer()
            # Set before the command: the board drops BLE right after its ACK.
            self.sd_export_active = True
            try:
                status = await self._sd_export_request()
            except Exception as e:
                # On a weak link the ACK can be lost while the board still
                # starts exporting (and turns BLE off): look for its frames.
                logger.warning(f"{self.label}: no ACK for the SD read "
                               f"({e!r}); listening on USB in case it started")
                status = None
            if status is not None and status != _proto.SD_EXPORT_STATUS_OK:
                raise RuntimeError("board refused: " + _proto.SD_EXPORT_STATUS_TEXT.get(
                    status, f"status {status}"))
            exporting = status is not None
            if status is not None and len(opened) == 1:
                port_name, port = opened[0]
            else:
                try:
                    index, port = await loop.run_in_executor(
                        None, sd_reader.find_exporting_port, [p for _n, p in opened],
                        SD_EXPORT_NO_ACK_WAIT_S if status is None else 30.0)
                except TimeoutError:
                    if status is None:
                        raise RuntimeError("the board did not answer the SD read "
                                           "command (no ACK over BLE, no frames on "
                                           "USB); weak BLE link?") from None
                    raise
                exporting = True
                port_name = opened[index][0]
                if len(opened) > 1:
                    self.sd_port = port_name      # remembered for next time
                    logger.info(f"{self.label} is on {port_name}")
            logger.info("Board is sending its SD card over %s → %s",
                        port_name, out_dir.resolve())
            started = time.monotonic()
            last = [0.0]

            def _progress(done, total):
                now = time.monotonic()
                if now - last[0] >= 0.5 or done == total:
                    last[0] = now
                    pct = 100.0 * done / total if total else 100.0
                    rate = done / max(now - started, 1e-6) / 1024
                    print(f"\r  {done / 1e6:7.2f} / {total / 1e6:.2f} MB  "
                          f"{pct:5.1f} %  {rate:6.0f} KB/s", end="", flush=True)

            result = await loop.run_in_executor(None, lambda: sd_reader.download(
                port_name, SD_EXPORT_BAUD, out_dir, SD_EXPORT_FRAME_TIMEOUT_S,
                reset=False, port=port, progress=_progress, verbose=False,
                choose=self.sd_choose))
        finally:
            for _name, p in opened:
                p.close()
            self.sd_export_active = False
            if exporting:
                await self._reconnect_after_sd_read()
        print()
        elapsed = time.monotonic() - started
        if result.get("received_files", result["file_count"]) == 0:
            # q / Esc in the picker: nothing came over, so leave no folder
            # holding only manifest.json behind.
            try:
                (out_dir / "manifest.json").unlink(missing_ok=True)
                out_dir.rmdir()
            except OSError:
                pass
            logger.info("SD read: nothing picked, nothing copied")
            print(f"  {C_DIM}Nothing copied.{C_RESET}")
            return out_dir, result
        logger.info("SD card copied: %d of %d files, %.2f MB in %.1f s (%d "
                    "frame(s) resent after a CRC/length error) → %s",
                    result.get("received_files", result["file_count"]),
                    result["file_count"],
                    result.get("received_bytes", result["total_bytes"]) / 1e6,
                    elapsed, result.get("resent_frames", 0), out_dir.resolve())
        names = [e["path"] for e in result["files"]]
        shown = ", ".join(names) if len(names) <= 3 else f"{len(names)} files"
        resent = result.get("resent_frames", 0)
        print(f"  {C_GREEN}✓ {shown}{C_RESET}  ({_human_size(result.get('received_bytes', 0))}, "
              f"{elapsed:.1f} s{f', {resent} frame(s) resent' if resent else ''}) "
              f"→ {_short_path(out_dir)}")
        logger.info("Board back in PREPARE over BLE; sampling resumed")
        return out_dir, result

    async def collect(self, n_samples):
        """Capture n_samples rows of raw counts from the live stream."""
        self._impedance_capture = []
        self._impedance_capture_ts = [] if SWEEP_DEBUG else None
        try:
            deadline = time.monotonic() + n_samples / 250.0 * 3.0 + 2.0
            while len(self._impedance_capture) < n_samples:
                if time.monotonic() > deadline:
                    raise impedance_mod.ImpedanceError(
                        f"only {len(self._impedance_capture)}/{n_samples} "
                        f"samples arrived; is the board streaming?")
                await asyncio.sleep(0.05)
            rows = self._impedance_capture[:n_samples]
            if SWEEP_DEBUG:
                try:
                    self._sweep_debug_report(
                        rows, self._impedance_capture_ts[:n_samples])
                except Exception as e:                      # noqa: BLE001
                    logger.warning(f"SWEEP_DBG failed: {e}")
            return rows
        finally:
            self._impedance_capture = None
            self._impedance_capture_ts = None

    # ── EXG_SWEEP_DEBUG helpers ───────────────────────────────────────────────
    _DBG_TS_LAST = 6 + CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK * 8 * 4 \
        + (CONFIG_ADS1299_SAMPLES_PER_TRANSPORT_BLOCK - 1) * 4

    def _sweep_debug_track(self, full_data):
        """Smallest (PC arrival - device timestamp) seen: the zero-backlog offset.
        Blocks are fresh right after connecting (the firmware discards the BLE
        tail while nobody is connected), so the minimum is the no-lag baseline."""
        if len(full_data) < self._DBG_TS_LAST + 4:
            return
        ts = struct.unpack_from("<f", full_data, self._DBG_TS_LAST)[0]
        off = time.time() - ts
        cur = getattr(self, "_dbg_min_off", None)
        self._dbg_min_off = off if cur is None else min(cur, off)
        self._dbg_last_off = off

    def _sweep_debug_report(self, rows, ts):
        cmd = getattr(self, "_dbg_last_cmd", None)
        if cmd is None or not rows:
            return
        t_ack, sensp, sensn, topology = cmd
        config = self.impedance_config or impedance_mod.ImpedanceConfig()
        min_off = getattr(self, "_dbg_min_off", None)
        if min_off is not None and ts:
            t_dev_ack = t_ack - min_off
            stale = sum(1 for t in ts if t < t_dev_ack)
            backlog = getattr(self, "_dbg_last_off", min_off) - min_off
            timing = f"stale={stale}/{len(rows)} backlog={backlog:.2f}s"
        else:
            timing = "stale=?"
        window = rows[-config.window_n:] if len(rows) > config.window_n else rows
        cells = []
        for ch in range(8):
            col = [r[ch] for r in window]
            # Peak as % of full scale and DC level (input-referred mV): an input
            # pushed out of the PGA's range can sit short of the 98% rail test
            # and still carry almost no tone, which reads as a low impedance.
            peak_pct = 100.0 * max(abs(v) for v in col) / _proto.ADS_FULL_SCALE_COUNTS
            dc_mv = sum(col) / len(col) * _proto.ADS_COUNTS_TO_V * 1e3
            level = f"pk{peak_pct:.0f}% dc{dc_mv:+.1f}mV"
            if peak_pct >= 100.0 * impedance_mod.RAILED_FRACTION:
                cells.append(f"{ch + 1}:RAIL({level})")
                continue
            amp_v = abs(_proto.goertzel_amplitude(
                col, config.tone_hz, _proto.ADS_SAMPLE_RATE_HZ)) * _proto.ADS_COUNTS_TO_V
            cells.append(f"{ch + 1}:{amp_v * 3.141592653589793 / (4 * config.current_a) / 1e3:.1f}k"
                         f"({level})")
        topo = ("-" if topology is None else
                f"chn=0x{topology.chn_value:02X}/0x{topology.chn_mask:02X}"
                f" bias=0x{topology.bias_sensn:02X} cfg3=0x{topology.config3:02X}")
        logger.info("SWEEP_DBG sensp=0x%02X sensn=0x%02X topo=%s %s | %s",
                    sensp, sensn, topo, timing, "  ".join(cells))

    async def run_impedance(self, config=None):
        """Sweep every channel and print the report. Returns a BoardResult."""
        config = config or self.impedance_config or impedance_mod.ImpedanceConfig()
        if not self.data_streaming:
            logger.warning("Impedance sweep needs the stream running; skipping")
            return None
        if self.session_state == _proto.SESSION_RECORDING:
            raise impedance_mod.ImpedanceError(
                "the board is RECORDING; stop the recording first")

        # Suspend CSV and UDP for the duration: the injected tone is not data.
        saved_save, saved_share = self.save_data, DataProvider.sharing_enabled
        self.save_data = False
        DataProvider.sharing_enabled = False
        logger.info(f"Impedance sweep: {config.describe()}")
        try:
            result = await impedance_mod.sweep(self, config)
        finally:
            self.save_data, DataProvider.sharing_enabled = saved_save, saved_share

        print()
        print(impedance_mod.render_table(result))
        print()
        await self.write_impedance_meta(result.channels, _proto.META_SOURCE_MANUAL,
                                        config)
        return result

    async def run_impedance_monitor(self, config=None, should_stop=None,
                                    stop_hint=None):
        """Sweep continuously, repainting the table each round until stopped.

        This is the electrode-adjusting view: press or re-gel a contact and
        watch its row move on the next round.
        """
        config = config or self.impedance_config or impedance_mod.ImpedanceConfig()
        if not self.data_streaming:
            logger.warning("Impedance monitor needs the stream running; skipping")
            return
        if self.session_state == _proto.SESSION_RECORDING:
            raise impedance_mod.ImpedanceError(
                "the board is RECORDING; stop the recording first")

        saved_save, saved_share = self.save_data, DataProvider.sharing_enabled
        self.save_data = False
        DataProvider.sharing_enabled = False
        writer = impedance_mod.FrameWriter()
        progress_started = False
        stop_hint = stop_hint or "Ctrl-C to stop"

        def _should_stop():
            return (progress_started and should_stop is not None
                    and should_stop())

        def _write_frame(rnd, results, elapsed, status=None):
            nonlocal progress_started
            if status is not None:
                progress_started = True
            writer.write(impedance_mod.render_monitor_frame(
                results, rnd, elapsed, status, stop_hint=stop_hint))

        print(f"\n  {C_DIM}Impedance monitor: {config.describe()}{C_RESET}\n")
        try:
            await impedance_mod.monitor(
                [self], config,
                on_frame=lambda rnd, results, elapsed:
                    _write_frame(rnd, results, elapsed),
                on_progress_frame=lambda rnd, results, elapsed, status:
                    _write_frame(rnd, results, elapsed, status),
                should_stop=_should_stop)
        except asyncio.CancelledError:
            pass
        finally:
            self.save_data, DataProvider.sharing_enabled = saved_save, saved_share
        print()

    # ── Stream control ────────────────────────────────────────────────────────
    async def start_data_stream(self):
        try:
            await self.client.start_notify(NOTIFY_CHAR_UUID, self.notification_handler)
            self.notification_enabled = True
            await self.client.write_gatt_char(COMMAND_CHAR_UUID, bytes([0x01]))
            self.data_streaming = True
        except Exception as e:
            logger.error(f"Failed to start data stream: {e}")

    async def stop_data_stream(self):
        try:
            await self.client.write_gatt_char(COMMAND_CHAR_UUID, bytes([0x02]))
            if self.notification_enabled:
                await self.client.stop_notify(NOTIFY_CHAR_UUID)
                self.notification_enabled = False
            self.data_streaming = False
        except Exception as e:
            logger.error(f"Failed to stop data stream: {e}")

    def _on_disconnected(self, client):
        """Bleak's callback when the link drops (or disconnect() closes it).

        Without it is_connected stayed True after a drop -- such as the board
        turning BLE off for an SD read -- so the connection monitor never
        reconnected.
        """
        if client is not self.client:
            return
        if self.sd_export_active:
            logger.info("Board turned BLE off for the SD read; reconnecting "
                        "when it is done")
        elif self.is_connected:
            logger.warning("BLE link lost; reconnecting")
        self.is_connected = False
        self.notification_enabled = False
        self.data_streaming = False

    # ── Connection ────────────────────────────────────────────────────────────
    async def connect_to_device(self) -> bool:
        try:
            if self.selected_device is None:
                logger.error("No device selected")
                return False

            label = self.selected_device.name or self.selected_device.address
            logger.info(f"Connecting to {label} …")
            self.client = BleakClient(self.selected_device,
                                      disconnected_callback=self._on_disconnected)
            await self.client.connect()

            try:
                self.client._backend._mtu_size = 207
                logger.info("MTU set to 207")
            except Exception as e:
                logger.warning(f"Failed to set MTU: {e}")

            self.is_connected = True
            self.retry_count  = 0
            self.last_packet_stats_time        = datetime.now()
            self.packet_count_since_last_stats = 0

            logger.info(f"Connected to {label}")
            if self.legacy_board:
                # No CMD_SESSION_STATE support -- skip the query/adopt
                # round-trips entirely rather than eating two 3s timeouts.
                state = None
            else:
                state = await self.adopt_or_initialize_session_state()
            if SET_TIME_ON_CONNECT and state != _proto.SESSION_RECORDING:
                await self.send_cmd_set_time()
            elif state == _proto.SESSION_RECORDING:
                logger.info(
                    "Skipping CMD_SET_TIME because board is already RECORDING")
            else:
                logger.info("Skipping CMD_SET_TIME (--no-set-time)")
            logger.info("Auto-starting data stream …")
            await self.start_data_stream()
            if not self.legacy_board:
                await self._check_bias_after_reconnect()
            return True

        except BleakError as e:
            logger.error(f"Connection error: {e}")
            self.is_connected = False
            return False
        except (asyncio.TimeoutError, TimeoutError):
            # The board is off, out of range, or still has BLE off for an SD read.
            logger.warning(f"{self.label}: connection attempt timed out")
            self.is_connected = False
            return False
        except Exception as e:
            logger.error(f"Unknown error: {e}")
            logger.exception("Detail:")
            self.is_connected = False
            return False

    async def disconnect(self, stop_stream=True):
        if self.client and self.client.is_connected:
            if stop_stream and self.data_streaming:
                await self.stop_data_stream()
            # Cleared first so _on_disconnected does not report a lost link.
            self.is_connected = False
            await self.client.disconnect()
            if not stop_stream:
                self.notification_enabled = False
                self.data_streaming = False
            self.is_connected = False

    async def connection_monitor(self):
        while self.is_running:
            if self.sd_export_active:
                # The board has BLE off for the SD read; read_sd_card() resets
                # retry_count once it is over and the board advertises again.
                await asyncio.sleep(0.5)
                continue
            if not self.is_connected and self.retry_count < self.max_retry:
                logger.info(f"Reconnecting … (attempt {self.retry_count + 1}/{self.max_retry})")
                self.retry_count += 1
                if await self.connect_to_device():
                    logger.info("Reconnected, stream resumed")
                else:
                    await asyncio.sleep(2)
            await asyncio.sleep(1)

    # ── Interactive menu ──────────────────────────────────────────────────────
    def _print_menu(self):
        save_state    = f"{C_GREEN}ON{C_RESET} " if self.save_data               else f"{C_DIM}OFF{C_RESET}"
        sharing_state = f"{C_GREEN}ON{C_RESET} " if DataProvider.sharing_enabled else f"{C_DIM}OFF{C_RESET}"
        stream_state  = f"{C_GREEN}ON{C_RESET} " if self.data_streaming          else f"{C_RED}OFF{C_RESET}"
        device_label  = (self.selected_device.name or self.selected_device.address) if self.selected_device else ""
        udp_info      = (
            f"{C_GREEN}{DataProvider.udp_sent}{C_RESET} datagrams sent"
            if DataProvider.sharing_enabled else f"{C_DIM}sharing off{C_RESET}"
        )
        recording = self.session_state == _proto.SESSION_RECORDING
        fault = self.session_state == _proto.SESSION_FAULT
        print(f"\n{C_CYAN}{'─'*54}{C_RESET}")
        print(f"  {C_BOLD}BLE Data Controller{C_RESET}  {C_DIM}{device_label}{C_RESET}")
        print(f"{C_CYAN}{'─'*54}{C_RESET}")
        if not self.is_connected:
            board_state = f"{C_RED}DISCONNECTED{C_RESET}"
            if self.retry_count >= self.max_retry:
                board_state += " (gave up reconnecting; quit and start again)"
        elif self.legacy_board:
            board_state = f"{C_DIM}legacy (always recording){C_RESET}"
        elif fault:
            board_state = f"{C_RED}FAULT{C_RESET}"
        elif recording:
            board_state = f"{C_GREEN}RECORDING{C_RESET}"
            if self.recording_started_unix:
                board_state += (f" since " + datetime.fromtimestamp(
                    self.recording_started_unix).strftime("%H:%M:%S"))
        else:
            board_state = _proto.SESSION_STATE_NAMES.get(
                self.session_state, str(self.session_state))
        print(f"  BLE stream: {stream_state}  │  Board: {board_state}  │  "
              f"UDP sharing: {sharing_state}  │  CSV: {save_state}")
        if not self.legacy_board:
            print(f"  Preflight: {self._preflight_status()}")
        print(f"  EXG → :{EXG_UDP_PORT}   PPG → :{PPG_UDP_PORT}   MLX → :{MLX_UDP_PORT}   "
              f"BME680 → :{BME_UDP_PORT}   IMU → :{IMU_UDP_PORT}   │  {udp_info}")
        if self.save_data:
            save_path = os.path.join(os.path.abspath(OUTPUT_BASE_DIR), datetime.now().strftime(DATE_FOLDER_FMT))
            print(f"  CSV → {C_DIM}{save_path}{C_RESET}")
        print(f"  {'─'*50}")
        print(f"  {C_BOLD}1{C_RESET}  share      – Start UDP broadcast")
        print(f"  {C_BOLD}2{C_RESET}  unshare    – Stop  UDP broadcast")
        print(f"  {C_BOLD}5{C_RESET}  logs       – Show live logs  (Enter to return)")
        if self.legacy_board:
            print(f"  {C_BOLD}3{C_RESET}  save on    – Enable  CSV saving  (EXG + aux)")
            print(f"  {C_BOLD}4{C_RESET}  save off   – Disable CSV saving")
            print(f"  {C_BOLD}q{C_RESET}  quit       – Disconnect (the board keeps recording to SD)")
        elif recording:
            print(f"  {C_BOLD}3{C_RESET}  save on    – Also save the stream to CSV on this PC")
            print(f"  {C_BOLD}4{C_RESET}  save off   – Stop the PC CSV copy")
            print(f"  {C_BOLD}s{C_RESET}  stop       – End the SD recording, back to PREPARE")
            print(f"  {C_BOLD}q{C_RESET}  quit       – Disconnect; the board keeps recording to SD")
        else:
            if fault:
                print(f"  {C_BOLD}s{C_RESET}  stop       – Clear the FAULT, back to PREPARE")
            print(f"  {C_BOLD}p{C_RESET}  preflight  – Impedance (as 6), then set the BIAS mask")
            print(f"  {C_BOLD}o{C_RESET}  override   – Allow recording without a passing preflight")
            print(f"  {C_BOLD}6{C_RESET}  impedance  – Measure electrode impedance, per channel")
            print(f"  {C_BOLD}m{C_RESET}  monitor    – Same sweep on repeat, repainting each round")
            print(f"  {C_BOLD}r{C_RESET}  record     – Start SD recording (survives disconnecting)")
            if not fault:
                print(f"  {C_BOLD}d{C_RESET}  read       – Copy the SD card's files to this PC over USB")
            print(f"  {C_BOLD}q{C_RESET}  quit       – Disconnect")
        print(f"{C_CYAN}{'─'*54}{C_RESET}")

    async def user_input_handler(self):
        """Wait for BLE connection then show the interactive menu."""
        logger.info("Waiting for BLE connection before showing menu …")
        while self.is_running and not self.data_streaming:
            await asyncio.sleep(0.3)
        if not self.is_running:
            return

        if self.preflight_enabled and not self.legacy_board:
            try:
                await self.run_preflight()
            except Exception as e:
                logger.error(f"Preflight could not run: {e}")

        if self.impedance_on_start and self.legacy_board:
            logger.warning(
                "--impedance* ignored: --legacy-board has no CMD_LEADOFF support")
            self.impedance_on_start = False

        if self.impedance_on_start:
            self.impedance_on_start = False
            try:
                if self.impedance_monitor:
                    # Runs until Ctrl-C; KeyboardInterrupt is handled by the
                    # caller, which disconnects cleanly.
                    await self.run_impedance_monitor()
                else:
                    await self.run_impedance()
            except impedance_mod.ImpedanceError as e:
                logger.error(f"Impedance sweep failed: {e}")
            if self.impedance_exit_after or self.impedance_monitor:
                self.is_running = False
                return

        _log_handler.start_buffering()
        loop = asyncio.get_event_loop()

        # Which commands each board phase offers; anything else is refused with
        # the phase it belongs to, so a stale menu cannot reach the board.
        prepare_only = ("preflight", "p", "override", "o", "impedance", "6",
                        "monitor", "m", "record", "r", "8", "read", "d")
        recording_only = ("stop", "s", "save on", "3", "save off", "4")
        needs_link = tuple(c for c in prepare_only if c not in ("override", "o")
                           ) + ("stop", "s")

        while self.is_running:
            try:
                self._print_menu()
                line = await loop.run_in_executor(None, read_line, "  Command: ")
                # The main menu is the top level: Esc just redraws it.
                cmd  = (line or "").strip().lower()
                recording = self.session_state == _proto.SESSION_RECORDING
                fault = self.session_state == _proto.SESSION_FAULT

                if cmd in ("quit", "q", "9"):
                    if self.legacy_board or (recording and self.is_connected):
                        print(f"  {C_YELLOW}The board keeps recording to SD. Reconnect "
                              f"and press s to stop it, or power it off.{C_RESET}")
                    self.is_running = False

                elif cmd in needs_link and not self.is_connected:
                    print(f"  {C_YELLOW}Not connected; waiting for the board to "
                          f"reconnect.{C_RESET}")

                elif self.legacy_board and cmd in prepare_only + ("stop", "s"):
                    print(f"  {C_YELLOW}Not supported on a legacy board "
                          f"(no session-state machine).{C_RESET}")

                elif not self.legacy_board and recording and cmd in prepare_only:
                    print(f"  {C_YELLOW}The board is RECORDING; press s to stop "
                          f"first.{C_RESET}")

                elif (not self.legacy_board and not recording
                        and cmd in recording_only
                        and not (fault and cmd in ("stop", "s"))):
                    print(f"  {C_YELLOW}Only while RECORDING; press r to start a "
                          f"recording.{C_RESET}")

                elif cmd in ("preflight", "p"):
                    _log_handler.start_streaming()
                    try:
                        await self.run_preflight()
                    finally:
                        _log_handler.start_buffering()
                    await loop.run_in_executor(None, read_line, CONTINUE_PROMPT)

                elif cmd in ("override", "o"):
                    if self.preflight_passed:
                        print(f"  {C_DIM}Preflight already passed; nothing to override.{C_RESET}")
                    else:
                        self.preflight_override = True
                        logger.warning(
                            "Preflight overridden by the operator: recording is "
                            "allowed without a passing preflight; BIAS mask stays %s",
                            "0x%02X/0x%02X" % self.acquisition_bias
                            if self.acquisition_bias else "unknown")

                elif cmd in ("record", "r", "8"):
                    reason = self.recording_blocked_reason()
                    if reason:
                        print(f"  {C_YELLOW}Cannot record: {reason}.{C_RESET}")
                        continue
                    # The log is buffered under the menu, so say it here too.
                    try:
                        target = await self.start_recording()
                    except Exception as e:
                        print(f"  {C_RED}Recording did not start: {e}{C_RESET}")
                        continue
                    logger.info("SD recording confirmed; requested start %.6f",
                                target)
                    print(f"  {C_GREEN}SD recording started.{C_RESET}")

                elif cmd in ("stop", "s"):
                    try:
                        await self.stop_recording()
                    except Exception as e:
                        print(f"  {C_RED}Stop failed: {e}{C_RESET}")
                        continue
                    logger.info("SD recording stopped; board back in PREPARE")
                    print(f"  {C_GREEN}SD recording stopped; board back in "
                          f"PREPARE.{C_RESET}")

                elif cmd in ("share", "1"):
                    DataProvider.sharing_enabled = True
                    logger.info("UDP data sharing started")

                elif cmd in ("unshare", "2"):
                    DataProvider.sharing_enabled = False
                    logger.info("UDP data sharing stopped")

                elif cmd in ("save on", "3"):
                    if not self.save_data:
                        # Buffer incoming rows while the folder picker is open
                        self.pre_save_buffer = []
                        self.pre_aux_buffer  = []

                        global OUTPUT_BASE_DIR
                        chosen = await loop.run_in_executor(None, _pick_output_dir, OUTPUT_BASE_DIR)
                        OUTPUT_BASE_DIR = chosen

                        # Refresh session stem so both files share the same prefix
                        self._session_ts = datetime.now().strftime(FILE_TS_FMT)[:-3]
                        self.save_data   = True
                        self.setup_data_file()
                        self.setup_aux_file()
                        self.setup_marking_file()

                        # Flush EXG buffer
                        buffered_exg, self.pre_save_buffer = self.pre_save_buffer, None
                        if buffered_exg and self.csv_writer:
                            for row in buffered_exg:
                                self.csv_writer.writerow(row)
                            self.csv_file.flush()
                            logger.info(f"Flushed {len(buffered_exg)} buffered EXG samples")

                        # Flush aux buffer
                        buffered_aux, self.pre_aux_buffer = self.pre_aux_buffer, None
                        if buffered_aux and self.aux_writer:
                            for row in buffered_aux:
                                self.aux_writer.writerow(row)
                            self.aux_file.flush()
                            logger.info(f"Flushed {len(buffered_aux)} buffered aux samples")

                    logger.info(f"CSV saving enabled → {os.path.abspath(OUTPUT_BASE_DIR)}")

                elif cmd in ("save off", "4"):
                    if self.save_data:
                        self.save_data = False
                        self.close_data_file()
                        self.close_aux_file()
                        self.close_marking_file()
                    logger.info("CSV saving disabled")

                elif cmd in ("impedance", "6"):
                    _log_handler.start_streaming()
                    try:
                        await self.run_impedance()
                    except impedance_mod.ImpedanceError as e:
                        print(f"  {C_RED}Impedance sweep failed: {e}{C_RESET}")
                    finally:
                        _log_handler.start_buffering()
                    await loop.run_in_executor(None, read_line, CONTINUE_PROMPT)

                elif cmd in ("read", "d"):
                    print(f"  {C_DIM}(Close idf.py monitor first: it shares the "
                          f"board's USB port.){C_RESET}")
                    _log_handler.start_quiet()
                    copied = None
                    try:
                        _out, result = await self.read_sd_card()
                        copied = result.get("received_files", 0)
                    except Exception as e:
                        print(f"\n  {C_RED}SD read failed: {e}{C_RESET}")
                    finally:
                        _log_handler.start_buffering()
                    if copied == 0:
                        continue          # q / Esc in the picker: back to the menu
                    await loop.run_in_executor(None, read_line, CONTINUE_PROMPT)

                elif cmd in ("monitor", "m"):
                    # The monitor task and the keypress race; whichever
                    # finishes first cancels the other. The sweep restores
                    # lead-off in its own finally block, so cancellation is the
                    # intended way to leave the live watcher.
                    print(f"  {C_DIM}Press Enter or Esc to stop the monitor.{C_RESET}")
                    task = asyncio.ensure_future(self.run_impedance_monitor(
                        stop_hint="Enter / Esc to stop"))
                    keypress = asyncio.ensure_future(
                        loop.run_in_executor(None, read_line, ""))
                    try:
                        await asyncio.wait({task, keypress},
                                           return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        task.cancel()
                        try:
                            await task
                        except (asyncio.CancelledError, impedance_mod.ImpedanceError) as e:
                            if isinstance(e, impedance_mod.ImpedanceError):
                                print(f"  {C_RED}Impedance monitor failed: {e}{C_RESET}")
                        keypress.cancel()
                        try:
                            await keypress
                        except asyncio.CancelledError:
                            pass

                elif cmd in ("logs", "5"):
                    print(f"\n{C_DIM}  ── Log view  (Enter / Esc to return) ──{C_RESET}")
                    _log_handler.start_streaming()
                    await loop.run_in_executor(None, read_line, "")
                    _log_handler.start_buffering()

                elif cmd == "":
                    pass

                else:
                    print(f"  {C_YELLOW}Unknown command '{cmd}'{C_RESET}")

            except Exception as e:
                logger.error(f"Input handler error: {e}")
                # An error before input() would otherwise spin this loop.
                await asyncio.sleep(0.5)

    async def run(self):
        """Scan → select device → connect → interactive menu."""
        picked = await scan_and_select_device()
        if picked is None:
            logger.info("No device selected – exiting.")
            return
        self.selected_device = picked

        try:
            monitor_task = asyncio.create_task(self.connection_monitor())
            input_task   = asyncio.create_task(self.user_input_handler())
            await asyncio.gather(monitor_task, input_task)
        except Exception as e:
            logger.error(f"Run error: {e}")
        finally:
            # Disconnecting never stops an SD recording: the board keeps writing
            # until a later session sends stop (s) or it is powered off.
            await self.disconnect()
            self.close_data_file()
            self.close_aux_file()
            self.close_marking_file()


# ── SD card download (menu "read" / d) ────────────────────────────────────────
# Folders an OS writes to a card on its own; menu "read" skips them by default.
SD_SYSTEM_FOLDERS = {".Spotlight-V100", ".fseventsd", ".Trashes",
                     "System Volume Information"}
# What menu "read" lists and copies by default: logs, meta and ADS data files.
SD_DATA_SUFFIXES = (".txt", ".bin")
# A lost ACK: how long to watch USB for the export the board may have started
# (it sends HELLO ~1 s after the command, and again every 2 s).
SD_EXPORT_NO_ACK_WAIT_S = 8.0
SD_EXPORT_BAUD = 3000000   # main/sd_uart_reader.c SD_EXPORT_BAUD_RATE
SD_EXPORT_FRAME_TIMEOUT_S = 60.0


def _short_path(path):
    """Path relative to the working directory when it is inside it."""
    path = Path(path).resolve()
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def _human_size(n):
    for unit, size in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= size:
            return f"{n / size:.2f} {unit}" if unit != "KB" else f"{n / size:.0f} KB"
    return f"{n} B"


def _load_sd_reader():
    sd_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "..", "sd_reader")
    if sd_dir not in sys.path:
        sys.path.insert(0, sd_dir)
    try:
        import sd_uart_download
    except ImportError as exc:
        raise RuntimeError(f"{exc}; install it with: pip install pyserial") from exc
    return sd_uart_download


# ── Data provider (UDP broadcast) ─────────────────────────────────────────────
class DataProvider:
    def make_packet(ads_data, timestamp):
        ads_uv = np.array(ads_data, dtype=np.float64)
        VREF, GAIN = 4.5, 24
        ads_uv = ads_uv * (2 * VREF / GAIN) / (2**24) * 1e6  # counts → µV

        packets = np.zeros(32, dtype=np.float64)
        packets[0]   = DataProvider.count
        packets[1:9] = ads_uv

        if DataProvider.count == 0:
            DataProvider.first_packet_time = time.time()
            logger.info(f"First packet: system={DataProvider.first_packet_time:.3f}  device={timestamp:.3f}")

        if DataProvider.last_device_timestamp is not None:
            jump = timestamp - DataProvider.last_device_timestamp
            if abs(jump) > 0.2:
                logger.warning(f"Large timestamp jump at packet {DataProvider.count}: {jump:.3f}s")
        DataProvider.last_device_timestamp = timestamp

        # 5s warm-up uses device time; after that anchor to PC system time
        elapsed = time.time() - DataProvider.first_packet_time
        if elapsed < 5.0:
            packets[30] = timestamp
        elif DataProvider.reference_system_time is None:
            DataProvider.reference_system_time = time.time()
            DataProvider.reference_device_time = timestamp
            packets[30] = DataProvider.reference_system_time
            logger.info(f"Timestamp sync established after {elapsed:.1f}s")
        else:
            packets[30] = DataProvider.reference_system_time + (timestamp - DataProvider.reference_device_time)

        DataProvider.count += 1
        return packets

    def init():
        DataProvider.count                 = 0
        DataProvider.reference_system_time = None
        DataProvider.reference_device_time = None
        DataProvider.first_packet_time     = None
        DataProvider.last_device_timestamp = None
        DataProvider.sharing_enabled       = DEFAULT_SHARING
        DataProvider.udp_sent              = 0
        DataProvider.udp_bytes_sent        = 0

        # EXG socket → OpenBCI / EEG visualizer (port 6677 only)
        DataProvider.exg_sock    = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        DataProvider.exg_clients = [("127.0.0.1", EXG_UDP_PORT)]

        # PPG socket → aux_sensors_viz.py PPG tab (port 6678)
        DataProvider.ppg_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        # MLX90632 socket → aux_sensors_viz.py Temperature tab (port 6679)
        DataProvider.mlx_sock        = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        DataProvider.last_mlx_count  = None

        # BME680 socket → aux_sensors_viz.py BME680 tab (port 6680)
        DataProvider.bme_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        # BMI270/IMU socket → aux_sensors_viz.py IMU tab (port 6681)
        DataProvider.imu_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        DataProvider.queue = []
        logger.info(
            f"DataProvider init – sharing={'ON' if DEFAULT_SHARING else 'OFF'}  "
            f"EXG→:{EXG_UDP_PORT}  PPG→:{PPG_UDP_PORT}  MLX→:{MLX_UDP_PORT}  "
            f"BME680→:{BME_UDP_PORT}  IMU→:{IMU_UDP_PORT}"
        )

    def push_ppg(red, green, ir, ts):
        """Send one PPG sample to aux_sensors_viz.py.
        Struct: uint32 red, uint32 green, uint32 ir, double ts."""
        packet = struct.pack("<IIId", red, green, ir, ts)
        DataProvider.ppg_sock.sendto(packet, ("127.0.0.1", PPG_UDP_PORT))

    def push_mlx(ambient_c, object_c, sample_count, ts):
        """Send one MLX90632 reading to aux_sensors_viz.py's Temperature tab, but only
        when sample_count has actually advanced — the BLE packet repeats the same
        reading at ~12.5 Hz while the sensor itself only updates at ~1 Hz, so
        without this check we'd flood the socket with duplicate points.
        sample_count == 0 means no MLX90632 reading has ever been taken yet (still
        booting, or older firmware without MLX fields, where it's always 0) — skip
        rather than push a meaningless zero/NaN point.
        Struct: float ambient_c, float object_c, uint32 sample_count, double ts."""
        if sample_count == 0 or sample_count == DataProvider.last_mlx_count:
            return
        DataProvider.last_mlx_count = sample_count
        packet = struct.pack("<ffId", ambient_c, object_c, sample_count, ts)
        DataProvider.mlx_sock.sendto(packet, ("127.0.0.1", MLX_UDP_PORT))

    def push_bme680(pressure_hpa, humidity_percent, ts):
        """Send one BME680 reading to aux_sensors_viz.py's BME680 tab.
        Struct: float pressure_hpa, float humidity_percent, double ts."""
        packet = struct.pack("<ffd", pressure_hpa, humidity_percent, ts)
        DataProvider.bme_sock.sendto(packet, ("127.0.0.1", BME_UDP_PORT))

    def push_imu(ax, ay, az, gx, gy, gz, ts):
        """Send one BMI270 reading to aux_sensors_viz.py's IMU tab.
        Struct: float ax,ay,az (mg), gx,gy,gz (dps), double ts."""
        packet = struct.pack("<6fd", ax, ay, az, gx, gy, gz, ts)
        DataProvider.imu_sock.sendto(packet, ("127.0.0.1", IMU_UDP_PORT))

    def push_data(ads_data, timestamps):
        assert len(ads_data) == len(timestamps), "Data/timestamp length mismatch"
        if not DataProvider.sharing_enabled:
            return
        for i in range(len(ads_data)):
            DataProvider.queue.append(DataProvider.make_packet(ads_data[i], timestamps[i]))

        while len(DataProvider.queue) >= 3:
            packet_data = b"".join(p.astype("<f8").tobytes() for p in DataProvider.queue[:3])
            for ip, port in DataProvider.exg_clients:
                try:
                    DataProvider.exg_sock.sendto(packet_data, (ip, port))
                    DataProvider.udp_sent       += 1
                    DataProvider.udp_bytes_sent += len(packet_data)
                    if DataProvider.udp_sent == 1:
                        logger.info(f"First EXG datagram → {ip}:{port}  ({len(packet_data)} bytes)")
                except Exception as e:
                    logger.error(f"UDP send failed → {ip}:{port}: {e}")
            DataProvider.queue = DataProvider.queue[3:]


if __name__ == "__main__":
    _parser = argparse.ArgumentParser(
        description="Legacy single-board EXG BLE client.")
    _parser.add_argument(
        "--no-set-time", action="store_true",
        help="Do not send CMD_SET_TIME (0x04) on connect. Use this against a "
             "board already anchored by multi_exg_recorder.py -- otherwise "
             "this client silently overwrites the good 0x05 anchor with a "
             "worse arrival-time 0x04 one.")
    _parser.add_argument(
        "-l", "--legacy", "--legacy-board", dest="legacy_board",
        action="store_true",
        help="Board has no CMD_SESSION_STATE / CMD_LEADOFF support (simple "
             "power-on -> record -> keep-recording-until-power-off firmware). "
             "Skips the session-state query/adopt handshake on connect "
             "(saves ~6s of dead timeout per connect/reconnect) and disables "
             "the preflight/impedance/monitor/record/stop menu items, "
             "which would otherwise just time out against this firmware.")
    _parser.add_argument(
        "--skip-preflight", action="store_true",
        help="Do not run the connect-time preflight (the menu-6 impedance "
             "sweep, BIAS mask from the result). Arming and recording are then "
             "not gated on it, and the board keeps whatever BIAS mask it has.")
    _parser.add_argument(
        "--no-baseline", action="store_true",
        help="skip baseline subtraction in impedance readings (monkeypatch, "
             "host-side only -- see impedance.py's module docstring). Useful "
             "for a quick test without the extra 'injection off' pass factored "
             "in; readings will run a little high on well-seated electrodes.")
    impedance_mod.add_cli_arguments(_parser)
    if IMPEDANCE_CURRENT not in impedance_mod.CURRENT_CHOICES:
        _parser.error(f"IMPEDANCE_CURRENT = {IMPEDANCE_CURRENT!r} is not one of "
                      f"{', '.join(impedance_mod.CURRENT_CHOICES)}")
    # The tuning block at the top of this file, as the flags' defaults; --help
    # shows these values.
    _parser.set_defaults(current=IMPEDANCE_CURRENT,
                         good_kohm=IMPEDANCE_GOOD_KOHM,
                         warn_kohm=IMPEDANCE_WARN_KOHM)
    _parser.add_argument(
        "--scan-prefix", default=SCAN_NAME_PREFIX, metavar="PREFIX",
        help=f"list only BLE devices whose name starts with PREFIX (default "
             f"{SCAN_NAME_PREFIX!r}, not case-sensitive; '' lists every named "
             f"device). In the scanner, a switches between the filter and all "
             f"devices.")
    _sd = _parser.add_argument_group("SD card download (menu read / d)")
    _sd.add_argument(
        "--sd-port", default=None,
        help="serial port of the board's USB cable, e.g. /dev/cu.usbserial-130 "
             "or COM7 (default: every USB-UART plugged in; the board's is found "
             "by its export frames)")
    _sd.add_argument(
        "--sd-out-dir", default=None,
        help="parent folder; each download gets a timestamped subfolder "
             "(default: sd_card_<time>/ in the dated output folder, "
             "$OUTPUT_BASE_DIR/<YYYYMMDD>/)")
    _args = _parser.parse_args()
    SET_TIME_ON_CONNECT = not _args.no_set_time  # noqa: F811 - module-level flag
    SCAN_NAME_PREFIX = _args.scan_prefix.strip()  # noqa: F811 - module-level flag

    if _args.no_baseline:
        _patch_impedance_no_baseline()

    DataProvider.init()
    controller = BLEController()
    controller.legacy_board = _args.legacy_board
    controller.preflight_enabled = not (_args.skip_preflight or _args.legacy_board)
    # Built unconditionally so flags like --current/--channels also apply to
    # a sweep triggered later from the interactive "6" menu command, not only
    # to an auto-run-on-connect sweep.
    controller.impedance_config = impedance_mod.config_from_args(_args)
    controller.sd_port = _args.sd_port
    controller.sd_out_dir = _args.sd_out_dir
    if _args.impedance or _args.impedance_only or _args.impedance_monitor:
        controller.impedance_on_start  = True
        controller.impedance_exit_after = _args.impedance_only
        controller.impedance_monitor   = _args.impedance_monitor
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(controller.run())
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt – shutting down …")
        try:
            loop.run_until_complete(controller.disconnect())
        except Exception:
            pass
    finally:
        controller.close_data_file()
        controller.close_aux_file()
        controller.close_marking_file()
        if not loop.is_closed():
            loop.close()
        logger.info("Shutdown complete.")
