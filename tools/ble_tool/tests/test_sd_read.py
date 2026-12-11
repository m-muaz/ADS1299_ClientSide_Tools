#!/usr/bin/env python3
"""Menu "read" (CMD_SD_EXPORT) without hardware.

FakeExportPort plays main/sd_uart_reader.c: once the BLE command arrives it
sends boot-log noise, then HELLO, FILE_BEGIN / FILE_DATA (16 KB chunks) /
FILE_END per file and DONE, each frame only after the host acknowledged the
previous one -- the same stop-and-wait the firmware does.
"""

import asyncio
import json
import os
import random
import struct
import sys
import tempfile
import time
import unittest
import zlib
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ble_data_provider as provider  # noqa: E402
import exg_ble_protocol as proto  # noqa: E402

sd_reader = provider._load_sd_reader()

FRAME_HEADER = struct.Struct("<IBBHIII")
ACK = struct.Struct("<III")
CHUNK = 16384


def _frame(sequence, frame_type, payload):
    return FRAME_HEADER.pack(sd_reader.FRAME_MAGIC_VALUE, 1, frame_type, 0,
                             sequence, len(payload),
                             zlib.crc32(payload) & 0xFFFFFFFF) + payload


class FakeExportPort:
    """Serial port with the SD export firmware on the other end."""

    def __init__(self, files, corrupt=(), drop=(), baud=None, with_list=True):
        """corrupt / drop: frame indexes whose first transmission gets one
        payload byte flipped / one payload byte lost on the wire."""
        self.files = files
        self.with_list = with_list
        self.baud = baud or provider.SD_EXPORT_BAUD
        self.sequence = 0         # sequence number of the frame in flight
        self.corrupt = set(corrupt)
        self.drop = set(drop)
        self.sent = {}
        self.frames = self._build_frames()
        self.rx = bytearray()
        self.next_index = 0
        self.closed = False
        self.started = False
        self.on_done = None       # called when the host ACKs DONE
        self.skipped = []         # file indexes the host SKIPped

    def _build_frames(self):
        """(type, payload, file index or None): HELLO, LIST, SELECT, then
        BEGIN / DATA... / END per file, DONE -- the firmware's order."""
        total = sum(len(v) for v in self.files.values())
        frames = [(sd_reader.FRAME_HELLO,
                   struct.pack("<IIIQI", self.baud, CHUNK, len(self.files), total, 1),
                   None)]
        if self.with_list:
            listing = b"".join(struct.pack("<QH", len(d), len(n.encode())) + n.encode()
                               for n, d in self.files.items())
            frames.append((sd_reader.FRAME_LIST, listing, None))
            frames.append((sd_reader.FRAME_SELECT, b"", None))
        for k, (name, data) in enumerate(self.files.items()):
            encoded = name.encode()
            frames.append((sd_reader.FRAME_FILE_BEGIN,
                           struct.pack("<QH", len(data), len(encoded)) + encoded, k))
            for i in range(0, len(data), CHUNK):
                frames.append((sd_reader.FRAME_FILE_DATA, data[i:i + CHUNK], k))
            frames.append((sd_reader.FRAME_FILE_END,
                           struct.pack("<I", zlib.crc32(data) & 0xFFFFFFFF), k))
        frames.append((sd_reader.FRAME_DONE,
                       struct.pack("<IQI", len(self.files), total, 0), None))
        return frames

    def start(self):
        """CMD_SD_EXPORT accepted: console noise, then the first frame."""
        self.started = True
        self.rx += b"I (31337) ADS1299_APP: STATUS: block_count=99\r\n\x00\xff"
        self._queue_next()

    def _queue_next(self):
        if self.next_index < len(self.frames):
            index = self.next_index
            frame_type, payload, _file = self.frames[index]
            wire = bytearray(_frame(self.sequence, frame_type, payload))
            if frame_type == sd_reader.FRAME_SELECT:
                # The firmware resends SELECT while the host is choosing.
                wire += _frame(self.sequence, frame_type, payload)
            first = index not in self.sent
            self.sent[index] = self.sent.get(index, 0) + 1
            if first and index in self.corrupt:
                wire[FRAME_HEADER.size + 100] ^= 0x5A
            if first and index in self.drop:
                del wire[FRAME_HEADER.size + 100]
            self.rx += wire

    # pyserial surface used by sd_uart_download
    @property
    def in_waiting(self):
        return len(self.rx)

    def read(self, size=1):
        if not self.rx:
            time.sleep(0.001)
            return b""
        out = bytes(self.rx[:size])
        del self.rx[:size]
        return out

    def write(self, data):
        magic, sequence, status = ACK.unpack(data)
        assert magic == sd_reader.ACK_MAGIC_VALUE
        if sequence < self.sequence:
            return len(data)      # stale ACK: the firmware ignores it
        assert sequence == self.sequence, (sequence, self.sequence)
        if status in (0, 2):
            frame_type, _payload, file_index = self.frames[self.next_index]
            self.next_index += 1
            self.sequence += 1
            if status == 2:
                assert frame_type == sd_reader.FRAME_FILE_BEGIN
                self.skipped.append(file_index)
                while (self.next_index < len(self.frames) and
                       self.frames[self.next_index][2] == file_index):
                    self.next_index += 1
            if self.next_index == len(self.frames) and self.on_done:
                self.on_done()
        # status 1 (NACK): like send_frame_with_ack, send the same frame again
        self._queue_next()
        return len(data)

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.rx.clear()

    def close(self):
        self.closed = True


class ConsolePort:
    """Another board's USB port: console text, never an SDX1 frame."""

    def __init__(self):
        self.rx = bytearray(b"I (1200) SD_WRITER_MONITOR: core=0 ads_ring=0/31\r\n" * 50)
        self.closed = False

    @property
    def in_waiting(self):
        return len(self.rx)

    def read(self, size=1):
        out = bytes(self.rx[:size])
        del self.rx[:size]
        return out

    def write(self, data):
        raise AssertionError("nothing may be sent to the other board")

    def reset_input_buffer(self):
        pass                       # the console keeps printing

    def flush(self):
        pass

    def close(self):
        self.closed = True


class FakeBleClient:
    """Just enough BleakClient for _sd_export_request."""

    def __init__(self, port, status=proto.SD_EXPORT_STATUS_OK, ctrl=None,
                 lose_ack=False):
        self.port = port
        self.status = status
        self.callback = None
        self.writes = []
        self.ctrl = ctrl          # set: drop BLE after the ACK, like the board
        self.lose_ack = lose_ack  # the ACK never reaches the host (weak link)

    async def start_notify(self, uuid, callback):
        self.callback = callback

    async def stop_notify(self, uuid):
        self.callback = None

    async def write_gatt_char(self, uuid, payload, response=True):
        self.writes.append(bytes(payload))
        if payload == proto.SD_EXPORT_REQUEST:
            if self.status == proto.SD_EXPORT_STATUS_OK:
                self.port.start()
            if not self.lose_ack:
                self.callback(None, bytearray([proto.CMD_SD_EXPORT, self.status]))
            if self.ctrl is not None and self.status == proto.SD_EXPORT_STATUS_OK:
                self.ctrl._on_disconnected(self)
                self.port.on_done = lambda: setattr(self.ctrl, "is_connected", True)


class ReadSdCardTests(unittest.TestCase):
    def setUp(self):
        rng = random.Random(3)
        self.files = {
            "A1299_00.bin": bytes(rng.randrange(256) for _ in range(40000)),
            "log.txt": b"I (207) EVENT_LOGGER: SESSION SYSTEM start\n",
            "meta.txt": b"[0.246214] power on\n",
            "System Volume Information/IndexerVolumeGuid": b"{guid}",
            "empty.txt": b"",
            ".Spotlight-V100/Store-V2/x/store.db": b"spotlight",
            "notes.csv": b"a,b\n",
        }
        self.port = FakeExportPort(self.files)
        self.opened = []
        self._open_port = sd_reader.open_port

        def fake_open(name, baud):
            self.opened.append((name, baud))
            return self.port

        sd_reader.open_port = fake_open

    def tearDown(self):
        sd_reader.open_port = self._open_port

    def _controller(self, out_dir, status=proto.SD_EXPORT_STATUS_OK):
        ctrl = provider.BLEController()
        ctrl.client = FakeBleClient(self.port, status)
        ctrl.is_connected = True
        ctrl.sd_port = "/dev/cu.fake"
        ctrl.sd_out_dir = out_dir
        ctrl.sd_choose = lambda entries: None      # everything
        return ctrl

    def _run(self, coro):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    def test_copies_every_file(self):
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(d)
            out_dir, result = self._run(ctrl.read_sd_card())
            self.assertEqual(self.opened, [("/dev/cu.fake", provider.SD_EXPORT_BAUD)])
            self.assertEqual(ctrl.client.writes, [proto.SD_EXPORT_REQUEST])
            self.assertTrue(self.port.closed)
            self.assertEqual(Path(out_dir).parent, Path(d))
            for name, data in self.files.items():
                self.assertEqual((Path(out_dir) / name).read_bytes(), data, name)
            self.assertEqual(result["file_count"], len(self.files))
            manifest = json.loads((Path(out_dir) / "manifest.json").read_text())
            self.assertEqual(manifest["total_bytes"],
                             sum(len(v) for v in self.files.values()))
            self.assertFalse(list(Path(out_dir).rglob("*.part")))

    def test_damaged_frames_are_resent(self):
        # frames: 0 HELLO, 1 LIST, 2 SELECT, 3 BEGIN A1299_00.bin, 4 and 5 its
        # first two data chunks
        self.port = FakeExportPort(self.files, corrupt=[4], drop=[5])
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(d)
            out_dir, result = self._run(ctrl.read_sd_card())
            self.assertEqual(result["resent_frames"], 2)
            self.assertEqual(self.port.sent[4], 2)
            self.assertEqual(self.port.sent[5], 2)
            for name, data in self.files.items():
                self.assertEqual((Path(out_dir) / name).read_bytes(), data, name)

    def test_finds_the_exporting_port_among_several(self):
        other = ConsolePort()
        ports = {"/dev/cu.usbserial-120": other, "/dev/cu.usbserial-130": self.port}
        sd_reader.open_port = lambda name, baud: ports[name]
        find = sd_reader.find_serial_ports
        sd_reader.find_serial_ports = lambda: sorted(ports)
        try:
            with tempfile.TemporaryDirectory() as d:
                ctrl = self._controller(d)
                ctrl.sd_port = None
                out_dir, result = self._run(ctrl.read_sd_card())
                self.assertEqual(result["received_files"], len(self.files))
                self.assertEqual(ctrl.sd_port, "/dev/cu.usbserial-130")
                self.assertTrue(other.closed and self.port.closed)
                for name, data in self.files.items():
                    self.assertEqual((Path(out_dir) / name).read_bytes(), data)
        finally:
            sd_reader.find_serial_ports = find

    def test_explicit_out_dir(self):
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(None)
            target = Path(d) / "board2"
            out_dir, _ = self._run(ctrl.read_sd_card(out_dir=target))
            self.assertEqual(Path(out_dir), target)
            self.assertTrue((target / "log.txt").exists())

    def test_ble_drops_for_the_read_and_comes_back(self):
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(d)
            ctrl.client = FakeBleClient(self.port, ctrl=ctrl)
            out_dir, result = self._run(ctrl.read_sd_card())
            self.assertEqual(result["file_count"], len(self.files))
            self.assertTrue(ctrl.is_connected)
            self.assertFalse(ctrl.sd_export_active)
            self.assertEqual(ctrl.retry_count, 0)

    def test_monitor_waits_during_the_read(self):
        ctrl = provider.BLEController()
        ctrl.is_running = True
        ctrl.is_connected = False
        ctrl.sd_export_active = True
        calls = []

        async def fake_connect():
            calls.append(1)
            return False

        ctrl.connect_to_device = fake_connect

        async def run():
            task = asyncio.ensure_future(ctrl.connection_monitor())
            await asyncio.sleep(1.2)
            ctrl.is_running = False
            await task

        self._run(run())
        self.assertEqual(calls, [])

    def test_lost_ack_still_reads(self):
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(d)
            ctrl.client = FakeBleClient(self.port, ctrl=ctrl, lose_ack=True)
            _out, result = self._run(ctrl.read_sd_card())
            self.assertEqual(result["received_files"], len(self.files))
            self.assertTrue(ctrl.is_connected)       # reconnected afterwards

    def test_lost_ack_and_nothing_on_usb(self):
        provider.SD_EXPORT_NO_ACK_WAIT_S, saved = 0.5, provider.SD_EXPORT_NO_ACK_WAIT_S
        try:
            with tempfile.TemporaryDirectory() as d:
                ctrl = self._controller(d)
                ctrl.client = FakeBleClient(self.port, lose_ack=True,
                                            status=1)   # never starts
                with self.assertRaisesRegex(RuntimeError, "did not answer"):
                    self._run(ctrl.read_sd_card())
                self.assertFalse(ctrl.sd_export_active)
        finally:
            provider.SD_EXPORT_NO_ACK_WAIT_S = saved

    def test_baud_mismatch_is_reported(self):
        self.port = FakeExportPort(self.files, baud=2000000)
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(d)
            with self.assertRaisesRegex(ValueError, "2000000 baud"):
                self._run(ctrl.read_sd_card())
            self.assertTrue(self.port.closed)

    def test_picked_files_only(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(d)
            del ctrl.sd_choose                     # the real picker
            names = [n for n in self.files if n.endswith((".txt", ".bin"))
                     and "/" not in n]
            with mock.patch.object(provider, "read_line", side_effect=["x", "9", "1,3"]), \
                    mock.patch("builtins.print"):
                out_dir, result = self._run(ctrl.read_sd_card())
            got = sorted(str(p.relative_to(out_dir)) for p in Path(out_dir).rglob("*")
                         if p.is_file() and p.name != "manifest.json")
            self.assertEqual(got, sorted([names[0], names[2]]))
            self.assertEqual(result["received_files"], 2)
            self.assertEqual(sorted(e["path"] for e in result["skipped"]),
                             sorted(set(self.files) - {names[0], names[2]}))
            self.assertEqual(len(self.port.skipped), len(self.files) - 2)

    def test_quiet_log_mode(self):
        import io
        import logging
        from unittest import mock
        handler = provider._MenuAwareHandler()
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            handler.start_quiet()
            handler.emit(logging.LogRecord("x", logging.INFO, __file__, 1, "stats line", None, None))
            handler.emit(logging.LogRecord("x", logging.WARNING, __file__, 1, "link lost", None, None))
            self.assertNotIn("stats line", out.getvalue())
            self.assertIn("link lost", out.getvalue())
            handler.start_streaming()                # option 5 shows what was held
            self.assertIn("stats line", out.getvalue())

    def test_esc_in_the_picker_copies_nothing_and_leaves_no_folder(self):
        from unittest import mock
        for key in (None, "q"):                    # Esc, or q
            self.port = FakeExportPort(self.files)
            with self.subTest(key=key), tempfile.TemporaryDirectory() as d:
                ctrl = self._controller(d)
                del ctrl.sd_choose
                with mock.patch.object(provider, "read_line", side_effect=[key]), \
                        mock.patch("builtins.print"):
                    out_dir, result = self._run(ctrl.read_sd_card())
                self.assertEqual(result["received_files"], 0)
                self.assertEqual(len(self.port.skipped), len(self.files))
                self.assertFalse(Path(out_dir).exists())
                self.assertEqual(os.listdir(d), [])

    def test_enter_skips_os_folders(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(d)
            del ctrl.sd_choose
            with mock.patch.object(provider, "read_line", side_effect=[""]), \
                    mock.patch("builtins.print"):
                out_dir, result = self._run(ctrl.read_sd_card())
            self.assertFalse((Path(out_dir) / "System Volume Information").exists())
            self.assertEqual((Path(out_dir) / "A1299_00.bin").read_bytes(),
                             self.files["A1299_00.bin"])
            self.assertEqual(sorted(e["path"] for e in result["skipped"]),
                             sorted(["System Volume Information/IndexerVolumeGuid",
                                     ".Spotlight-V100/Store-V2/x/store.db",
                                     "notes.csv"]))

    def test_old_firmware_without_list(self):
        self.port = FakeExportPort(self.files, with_list=False)
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(d)
            ctrl.sd_choose = lambda entries: self.fail("no LIST, no picker")
            _out, result = self._run(ctrl.read_sd_card())
            self.assertEqual(result["received_files"], len(self.files))

    def test_board_refuses(self):
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(d, status=1)
            with self.assertRaisesRegex(RuntimeError, "RECORDING"):
                self._run(ctrl.read_sd_card())
            self.assertTrue(self.port.closed)
            self.assertFalse(self.port.started)
            self.assertEqual(os.listdir(d), [])

    def test_default_goes_into_dated_output_folder(self):
        with tempfile.TemporaryDirectory() as d:
            ctrl = self._controller(None)
            saved = provider.OUTPUT_BASE_DIR
            provider.OUTPUT_BASE_DIR = d
            try:
                out_dir, _ = self._run(ctrl.read_sd_card())
            finally:
                provider.OUTPUT_BASE_DIR = saved
            self.assertEqual(Path(out_dir).parent,
                             Path(d) / datetime.now().strftime(provider.DATE_FOLDER_FMT))
            self.assertTrue(Path(out_dir).name.startswith("sd_card_"))
            self.assertEqual((Path(out_dir) / "log.txt").read_bytes(),
                             self.files["log.txt"])


class SerialPortTests(unittest.TestCase):
    def test_port_choice(self):
        ctrl = provider.BLEController()
        find = sd_reader.find_serial_ports
        try:
            sd_reader.find_serial_ports = lambda: ["/dev/cu.usbserial-1"]
            self.assertEqual(ctrl._sd_serial_ports(sd_reader), ["/dev/cu.usbserial-1"])
            sd_reader.find_serial_ports = lambda: []
            with self.assertRaisesRegex(RuntimeError, "no USB-UART"):
                ctrl._sd_serial_ports(sd_reader)
            sd_reader.find_serial_ports = lambda: ["/dev/a", "/dev/b"]
            self.assertEqual(ctrl._sd_serial_ports(sd_reader), ["/dev/a", "/dev/b"])
            ctrl.sd_port = "COM7"
            self.assertEqual(ctrl._sd_serial_ports(sd_reader), ["COM7"])
        finally:
            sd_reader.find_serial_ports = find


if __name__ == "__main__":
    unittest.main()
