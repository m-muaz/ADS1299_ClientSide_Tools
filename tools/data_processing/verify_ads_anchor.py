#!/usr/bin/env python3
"""Verify ADS1299 SD recording time anchors.

With session-state firmware, the ADS file is created at RECORDING start and
its header carries that scheduled start directly: unix_time_at_sync is the PC
Unix start timestamp and uptime_at_sync is the board uptime for that same
instant. In multi-board sessions, every board should therefore carry the same
unix_time_at_sync even though each board has a different local uptime.

Per-board time_offset_s values WILL differ, and that is correct: each board
has its own boot instant, so each maps the shared anchor onto a different
uptime.

ADS1299_FileHeader (36 bytes, packed, little-endian) -- frozen ABI:
    uint32   magic             0x41443132 ("AD12")
    uint8    version           1
    double   boot_uptime_s     board uptime at scheduled recording start
    double   unix_time_at_sync PC Unix timestamp requested for recording start
                               (0.0 = never anchored)
    double   uptime_at_sync    same scheduled start in board uptime seconds
    uint8[7] reserved

Exit status: 0 if every file is valid and all anchors agree, 1 otherwise.

Usage:
    python verify_ads_anchor.py board1/A1299_01.bin board2/A1299_01.bin ...
    python verify_ads_anchor.py --tolerance-us 0 *.bin
"""

import argparse
import math
import os
import struct
import sys

HEADER = struct.Struct("<IBddd7s")
HEADER_SIZE = 36
HEADER_MAGIC = 0x41443132
HEADER_VERSION = 1

RECORD = struct.Struct("<dI8iB")
RECORD_SIZE = 45

assert HEADER.size == HEADER_SIZE, "ADS1299 file header ABI changed"
assert RECORD.size == RECORD_SIZE, "ADS1299 record ABI changed"


class FileReport:
    """One board's header, plus whatever we could learn about its records."""

    def __init__(self, path):
        self.path = path
        self.errors = []
        self.version = None
        self.boot_uptime_s = None
        self.unix_time_at_sync = None
        self.uptime_at_sync = None
        self.time_offset_s = None
        self.header_start_unix = None
        self.record_count = 0
        self.first_unix = None
        self.last_unix = None

    @property
    def ok(self):
        return not self.errors

    @property
    def label(self):
        return os.path.basename(self.path)


def read_report(path):
    report = FileReport(path)
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            raw = handle.read(HEADER_SIZE)
            if len(raw) < HEADER_SIZE:
                report.errors.append(
                    f"file is {len(raw)} bytes, shorter than the {HEADER_SIZE}-byte header"
                )
                return report

            magic, version, boot_uptime_s, unix_sync, uptime_sync, _ = HEADER.unpack(raw)

            if magic != HEADER_MAGIC:
                report.errors.append(
                    f"bad magic 0x{magic:08X} (expected 0x{HEADER_MAGIC:08X})"
                )
                return report
            report.version = version
            if version != HEADER_VERSION:
                report.errors.append(
                    f"unsupported header version {version} (expected {HEADER_VERSION})"
                )
                return report

            report.boot_uptime_s = boot_uptime_s
            report.unix_time_at_sync = unix_sync
            report.uptime_at_sync = uptime_sync

            if not math.isfinite(unix_sync) or not math.isfinite(uptime_sync):
                report.errors.append("non-finite anchor in header")
                return report
            if unix_sync == 0.0:
                report.errors.append(
                    "never anchored (unix_time_at_sync == 0.0) -- no CMD_SET_TIME/"
                    "CMD_SET_TIME_AT reached this board before the file was closed"
                )
                return report

            report.time_offset_s = unix_sync - uptime_sync
            # Session-state firmware stores the scheduled start directly as
            # unix_time_at_sync. This reconstruction should agree with it and
            # remains compatible with files whose anchor was stored as an
            # offset pair.
            report.header_start_unix = boot_uptime_s + report.time_offset_s

            body_bytes = size - HEADER_SIZE
            report.record_count = body_bytes // RECORD_SIZE
            if body_bytes % RECORD_SIZE:
                report.errors.append(
                    f"trailing {body_bytes % RECORD_SIZE} bytes are not a whole record"
                )
            if report.record_count == 0:
                report.errors.append("no records after the header")
                return report

            # Record timestamps already carry time_offset once anchored, but a
            # board anchored mid-file has boot-relative records before the
            # anchor. Report absolute time from the raw timestamp plus the
            # header offset only when the record still looks boot-relative.
            first = RECORD.unpack(handle.read(RECORD_SIZE))[0]
            handle.seek(HEADER_SIZE + (report.record_count - 1) * RECORD_SIZE)
            last = RECORD.unpack(handle.read(RECORD_SIZE))[0]
            report.first_unix = _absolute(first, report.time_offset_s)
            report.last_unix = _absolute(last, report.time_offset_s)
    except OSError as exc:
        report.errors.append(f"cannot read: {exc}")
    except struct.error as exc:
        report.errors.append(f"truncated record: {exc}")
    return report


def _absolute(timestamp, offset_s):
    """Return a Unix timestamp for a record.

    A record written after the anchor already has time_offset folded in by the
    firmware, so it is far larger than any plausible uptime. One written before
    the anchor is still boot-relative and needs the offset added.
    """
    if timestamp > 1_000_000_000.0:   # ~2001-09-09, far beyond any uptime
        return timestamp
    return timestamp + offset_s


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Verify that ADS1299 recordings share one time anchor.")
    parser.add_argument("paths", nargs="+",
                        help="one A1299_XX.bin per board")
    parser.add_argument("--tolerance-us", type=float, default=0.0,
                        help="allowed spread between per-file unix_time_at_sync "
                             "values, in microseconds (default 0: the host sends "
                             "one identical anchor to every board, so they should "
                             "match bit-for-bit)")
    parser.add_argument("--warn-only", action="store_true",
                        help="report disagreement but still exit 0")
    parser.add_argument(
        "--start-tolerance-us", type=float, default=None,
        help="also require reconstructed header recording-start timestamps to "
             "agree within this many microseconds; intended for files created "
             "by CMD_SESSION_STATE firmware")
    args = parser.parse_args(argv)

    reports = [read_report(path) for path in args.paths]

    print(f"Checked {len(reports)} file(s)\n")
    name_width = max(len(r.label) for r in reports)
    for report in reports:
        if report.ok:
            print(f"  {report.label:<{name_width}}  OK   "
                  f"anchor={report.unix_time_at_sync:.6f}  "
                  f"uptime={report.uptime_at_sync:.6f}  "
                  f"offset={report.time_offset_s:.6f}  "
                  f"records={report.record_count}")
            print(f"  {'':<{name_width}}       "
                  f"requested_start={report.header_start_unix:.6f}  "
                  f"first_sample={report.first_unix:.6f}  "
                  f"end={report.last_unix:.6f}")
        else:
            print(f"  {report.label:<{name_width}}  FAIL")
            for error in report.errors:
                print(f"  {'':<{name_width}}       {error}")

    bad = [r for r in reports if not r.ok]
    good = [r for r in reports if r.ok]

    failed = bool(bad)
    if len(good) > 1:
        anchors = [r.unix_time_at_sync for r in good]
        spread_s = max(anchors) - min(anchors)
        spread_us = spread_s * 1e6
        agree = spread_us <= args.tolerance_us
        print(f"\nShared-anchor check over {len(good)} file(s): "
              f"spread={spread_us:.3f} us  tolerance={args.tolerance_us:.3f} us")
        if agree:
            print("  PASS: all boards carry the same session anchor.")
        else:
            print("  FAIL: boards do not share one anchor. They were not "
                  "anchored in the same session, or a board was re-anchored "
                  "with a different T_anchor.")
            for report in good:
                print(f"    {report.label:<{name_width}}  "
                      f"{report.unix_time_at_sync:.6f}")
            failed = True
        if args.start_tolerance_us is not None:
            starts = [r.header_start_unix for r in good]
            start_spread_us = (max(starts) - min(starts)) * 1e6
            starts_agree = start_spread_us <= args.start_tolerance_us
            print(f"\nScheduled-start header check: spread={start_spread_us:.3f} us  "
                  f"tolerance={args.start_tolerance_us:.3f} us")
            if starts_agree:
                print("  PASS: all binary headers carry the same recording start.")
            else:
                print("  FAIL: binary header recording starts disagree.")
                failed = True
    elif len(good) == 1:
        print("\nOnly one valid file: nothing to cross-check.")

    if failed and args.warn_only:
        print("\n--warn-only: reporting success despite the failures above.")
        return 0
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
