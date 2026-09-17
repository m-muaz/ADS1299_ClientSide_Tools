"""Unit tests for the cross-board time-anchor math.

These pin the contract that makes four boards agree, with no hardware:
if the math here is right and the firmware applies
time_offset = unix_time - device_uptime_s, the boards land on one clock.

Tolerances note: the board reports esp_timer as integer microseconds, and PC
Unix time near 1.7e9 has a double ULP of ~0.24 us. Both are inherent to the
real protocol, not to the test, so equalities are asserted to ~2 us. That is
three orders of magnitude below the millisecond-scale sync error the anchor is
fighting, so it does not weaken the claims.
"""

import importlib.util
from pathlib import Path
import struct
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "exg_ble_protocol.py"
SPEC = importlib.util.spec_from_file_location("exg_ble_protocol", MODULE_PATH)
exg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exg)

US = 2e-6   # microsecond-scale tolerance, see module docstring


def synth_round(t1, board_uptime_at_t1, d_up, d_down, processing_s=0.0):
    """One synthetic probe over a link with known one-way delays.

    t1                  PC Unix seconds just before the write.
    board_uptime_at_t1  what esp_timer would read on the board at that instant.

    Returns (t1, recv_us, send_us, t4) exactly as the wire delivers them --
    recv_us/send_us are integer microseconds, like esp_timer_get_time().
    The true offset (device_uptime - pc_unix) is board_uptime_at_t1 - t1.
    """
    recv_s = board_uptime_at_t1 + d_up            # board clock at handling
    send_s = recv_s + processing_s                # board clock just before reply
    t4 = t1 + d_up + processing_s + d_down        # PC clock when reply lands
    return t1, round(recv_s * 1e6), round(send_s * 1e6), t4


class NtpMathTests(unittest.TestCase):
    def test_symmetric_link_recovers_offset_exactly(self):
        d = 0.004
        t1, uptime = 1_700_000_000.0, 123.456
        true_offset = uptime - t1

        offset, delay = exg.ntp_offset_delay(*synth_round(t1, uptime, d, d))
        self.assertAlmostEqual(offset, true_offset, delta=US)
        self.assertAlmostEqual(delay, 2 * d, delta=US)

    def test_processing_time_is_excluded_from_delay(self):
        d, processing = 0.004, 0.030
        t1, uptime = 1_700_000_000.0, 55.25
        true_offset = uptime - t1

        offset, delay = exg.ntp_offset_delay(
            *synth_round(t1, uptime, d, d, processing_s=processing))
        # The board's own processing time must not inflate the delay estimate,
        # and it must not bias the offset either.
        self.assertAlmostEqual(delay, 2 * d, delta=US)
        self.assertAlmostEqual(offset, true_offset, delta=US)

    def test_asymmetric_link_bias_is_exactly_half_the_difference(self):
        d_up, d_down = 0.010, 0.002
        t1, uptime = 1_700_000_000.0, 7.5
        true_offset = uptime - t1

        offset, delay = exg.ntp_offset_delay(
            *synth_round(t1, uptime, d_up, d_down))
        # This is the known limitation, pinned to a number.
        self.assertAlmostEqual(offset - true_offset, (d_up - d_down) / 2.0,
                               delta=US)
        self.assertAlmostEqual(delay, d_up + d_down, delta=US)

    def test_min_delay_round_is_the_least_biased(self):
        """The whole reason the recorder keeps the minimum-delay round."""
        t1_base, uptime_base = 1_700_000_000.0, 40.0
        true_offset = uptime_base - t1_base

        rounds = []
        # Several badly queued asymmetric rounds and one clean symmetric one.
        for index, (d_up, d_down) in enumerate(
                [(0.060, 0.004), (0.003, 0.003), (0.045, 0.005), (0.080, 0.002)]):
            rounds.append(exg.ntp_offset_delay(
                *synth_round(t1_base + index, uptime_base + index, d_up, d_down)))

        offset, delay = exg.best_round(rounds)
        self.assertAlmostEqual(delay, 0.006, delta=US)
        self.assertAlmostEqual(offset, true_offset, delta=US)

    def test_best_round_picks_minimum_delay(self):
        rounds = [(1.0, 0.050), (2.0, 0.004), (3.0, 0.020)]
        self.assertEqual(exg.best_round(rounds), (2.0, 0.004))

    def test_best_round_rejects_empty(self):
        with self.assertRaises(ValueError):
            exg.best_round([])


class AnchorContractTests(unittest.TestCase):
    """End-to-end proof of the CMD_SET_TIME_AT contract, with no board."""

    def test_round_trip_through_the_firmware_formula(self):
        t_anchor = 1_700_000_500.25
        board_uptime_at_anchor = 4321.5
        offset = board_uptime_at_anchor - t_anchor

        uptime = exg.anchor_uptime_for(t_anchor, offset)
        self.assertAlmostEqual(uptime, board_uptime_at_anchor, delta=US)

        # This is exactly what ble_module.c computes on receipt.
        firmware_time_offset = t_anchor - uptime
        self.assertAlmostEqual(firmware_time_offset, -offset, delta=US)

        # A record stamped at some later board uptime must convert back to the
        # PC clock: this is what ads1299_binary_to_csv.py does offline.
        pc_time = t_anchor + 12.0
        record_uptime = board_uptime_at_anchor + 12.0
        self.assertAlmostEqual(record_uptime + firmware_time_offset, pc_time,
                               delta=US)

    def test_four_boards_share_one_clock(self):
        t_anchor = 1_700_000_500.25
        # Four boards booted at wildly different times.
        board_uptimes = [12.5, 900.25, 4321.5, 0.125]
        offsets = [u - t_anchor for u in board_uptimes]

        firmware_offsets = [
            t_anchor - exg.anchor_uptime_for(t_anchor, o) for o in offsets]

        # One shared physical instant, 30 s after the anchor. Each board stamps
        # it with its own uptime; all four must map onto the same PC time.
        pc_time = t_anchor + 30.0
        recovered = [
            (uptime + 30.0) + firmware_offset
            for uptime, firmware_offset in zip(board_uptimes, firmware_offsets)
        ]
        for value in recovered:
            self.assertAlmostEqual(value, pc_time, delta=US)
        # And they must agree with each other, which is the actual deliverable.
        self.assertLess(max(recovered) - min(recovered), US)

    def test_all_boards_store_byte_identical_unix_time_at_sync(self):
        t_anchor = 1_700_000_500.25
        board_uptimes = [12.5, 900.25, 4321.5, 0.125]

        # Every board is sent the same t_anchor unmodified, so the doubles that
        # reach unix_time_at_sync must be bit-for-bit equal. That is exactly
        # what verify_ads_anchor.py checks on the SD cards.
        frames = [
            exg.SET_TIME_AT.pack(
                exg.CMD_SET_TIME_AT, t_anchor,
                exg.anchor_uptime_for(t_anchor, uptime - t_anchor))
            for uptime in board_uptimes
        ]
        anchors = {frame[1:9] for frame in frames}
        self.assertEqual(len(anchors), 1)
        self.assertEqual(struct.unpack("<d", anchors.pop())[0], t_anchor)

        # The uptime halves must all differ -- each board has its own boot instant.
        uptimes = {frame[9:17] for frame in frames}
        self.assertEqual(len(uptimes), len(board_uptimes))

    def test_set_time_at_frame_is_17_bytes(self):
        # 17 fits SPP_CMD_MAX_LEN (20) and the default 23-byte ATT MTU.
        frame = exg.SET_TIME_AT.pack(exg.CMD_SET_TIME_AT, 1.0, 2.0)
        self.assertEqual(len(frame), 17)
        self.assertEqual(frame[0], 0x05)


if __name__ == "__main__":
    unittest.main()
