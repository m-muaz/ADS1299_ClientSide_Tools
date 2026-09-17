"""Tests for the offline four-board anchor agreement check."""

import contextlib
import importlib.util
import io
import os
from pathlib import Path
import struct
import tempfile
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "verify_ads_anchor.py"
SPEC = importlib.util.spec_from_file_location("verify_ads_anchor", MODULE_PATH)
verify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify)

ANCHOR = 1_700_000_500.25


def write_capture(path, anchor=ANCHOR, uptime=100.0, magic=None, version=1,
                  records=1, boot_uptime=None):
    """One synthetic A1299_XX.bin: 36-byte header plus whole records."""
    magic = verify.HEADER_MAGIC if magic is None else magic
    boot = uptime - 10.0 if boot_uptime is None else boot_uptime
    with open(path, "wb") as handle:
        handle.write(verify.HEADER.pack(
            magic, version, boot, anchor, uptime, b"\x00" * 7))
        for index in range(records):
            handle.write(verify.RECORD.pack(
                anchor + index * 0.004, index, *([1000 + index] * 8), 0))


def run(argv):
    """Run main(), returning (exit_code, stdout)."""
    stream = io.StringIO()
    with contextlib.redirect_stdout(stream):
        code = verify.main(argv)
    return code, stream.getvalue()


class AbiTests(unittest.TestCase):
    def test_header_and_record_sizes_are_frozen(self):
        self.assertEqual(verify.HEADER.size, 36)
        self.assertEqual(verify.RECORD.size, 45)
        self.assertEqual(verify.HEADER_MAGIC, 0x41443132)


class SharedAnchorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def path(self, name):
        return os.path.join(self.dir, name)

    def test_four_boards_sharing_an_anchor_pass(self):
        paths = []
        # Different uptimes: each board booted at its own instant, which is
        # correct and must not be flagged.
        for index, uptime in enumerate([12.5, 900.25, 4321.5, 0.125]):
            path = self.path(f"board{index + 1}_A1299_01.bin")
            write_capture(path, uptime=uptime, records=3)
            paths.append(path)

        code, output = run(paths)
        self.assertEqual(code, 0, output)
        self.assertIn("PASS", output)
        self.assertNotIn("FAIL", output)

    def test_differing_anchor_fails(self):
        good = self.path("good.bin")
        drifted = self.path("drifted.bin")
        write_capture(good)
        write_capture(drifted, anchor=ANCHOR + 0.050)   # 50 ms apart

        code, output = run([good, drifted])
        self.assertEqual(code, 1)
        self.assertIn("FAIL", output)

    def test_tolerance_can_accept_a_known_difference(self):
        good = self.path("good.bin")
        drifted = self.path("drifted.bin")
        write_capture(good)
        write_capture(drifted, anchor=ANCHOR + 0.050)

        code, _ = run(["--tolerance-us", "60000", good, drifted])
        self.assertEqual(code, 0)

    def test_warn_only_reports_but_exits_zero(self):
        good = self.path("good.bin")
        drifted = self.path("drifted.bin")
        write_capture(good)
        write_capture(drifted, anchor=ANCHOR + 0.050)

        code, output = run(["--warn-only", good, drifted])
        self.assertEqual(code, 0)
        self.assertIn("FAIL", output)

    def test_scheduled_header_starts_can_be_checked_independently(self):
        first = self.path("first.bin")
        second = self.path("second.bin")
        write_capture(first, anchor=ANCHOR, uptime=100.0,
                      boot_uptime=100.0)
        # The second board has a different local uptime but the same direct
        # scheduled Unix start in the header.
        write_capture(second, anchor=ANCHOR, uptime=900.0,
                      boot_uptime=900.0)
        code, output = run([
            "--start-tolerance-us", "1", first, second])
        self.assertEqual(code, 0, output)
        self.assertIn("Scheduled-start header check", output)

    def test_different_scheduled_header_starts_fail(self):
        first = self.path("first.bin")
        second = self.path("second.bin")
        write_capture(first, uptime=100.0, boot_uptime=95.0)
        write_capture(second, uptime=900.0, boot_uptime=895.010)
        code, output = run([
            "--start-tolerance-us", "1000", first, second])
        self.assertEqual(code, 1)
        self.assertIn("header recording starts disagree", output)


class RejectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def path(self, name):
        return os.path.join(self.dir, name)

    def test_never_anchored_file_fails(self):
        path = self.path("unanchored.bin")
        write_capture(path, anchor=0.0, uptime=0.0)
        code, output = run([path])
        self.assertEqual(code, 1)
        self.assertIn("never anchored", output)

    def test_bad_magic_fails(self):
        path = self.path("badmagic.bin")
        write_capture(path, magic=0xDEADBEEF)
        code, output = run([path])
        self.assertEqual(code, 1)
        self.assertIn("bad magic", output)

    def test_bad_version_fails(self):
        path = self.path("badversion.bin")
        write_capture(path, version=9)
        code, output = run([path])
        self.assertEqual(code, 1)
        self.assertIn("unsupported header version", output)

    def test_truncated_header_fails(self):
        path = self.path("short.bin")
        with open(path, "wb") as handle:
            handle.write(b"\x00" * 10)
        code, output = run([path])
        self.assertEqual(code, 1)
        self.assertIn("shorter than", output)

    def test_header_without_records_fails(self):
        path = self.path("empty.bin")
        write_capture(path, records=0)
        code, output = run([path])
        self.assertEqual(code, 1)
        self.assertIn("no records", output)

    def test_one_bad_file_fails_the_whole_run(self):
        good = self.path("good.bin")
        bad = self.path("bad.bin")
        write_capture(good)
        write_capture(bad, magic=0xDEADBEEF)
        code, _ = run([good, bad])
        self.assertEqual(code, 1)


class OffsetTests(unittest.TestCase):
    def test_per_board_offsets_differ_but_map_to_one_clock(self):
        with tempfile.TemporaryDirectory() as directory:
            uptimes = [12.5, 900.25, 4321.5]
            reports = []
            for index, uptime in enumerate(uptimes):
                path = os.path.join(directory, f"b{index}.bin")
                write_capture(path, uptime=uptime, records=2)
                reports.append(verify.read_report(path))

            for report in reports:
                self.assertTrue(report.ok, report.errors)
            offsets = [r.time_offset_s for r in reports]
            # Offsets must differ -- each board has its own boot instant.
            self.assertEqual(len(set(offsets)), len(uptimes))
            # But every board reconstructs the same anchor.
            for report, uptime in zip(reports, uptimes):
                self.assertAlmostEqual(
                    report.time_offset_s + uptime, ANCHOR, delta=1e-6)


if __name__ == "__main__":
    unittest.main()
