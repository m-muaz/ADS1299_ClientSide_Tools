"""Regression tests for BLE fragment reassembly.

The original PacketBuffer keyed every reassembly slot on total_chunks, which
is constant at 4 for the 728-byte block. Every block therefore shared one slot,
so a single lost fragment corrupted the FOLLOWING block as well. With four
boards streaming into one host that gets four times as likely.
"""

import importlib.util
from pathlib import Path
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "exg_ble_protocol.py"
SPEC = importlib.util.spec_from_file_location("exg_ble_protocol", MODULE_PATH)
exg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exg)

TOTAL = 4


def block_fragments(tag, total=TOTAL):
    """Four distinguishable fragments for one block."""
    return [bytes([tag, index]) * 4 for index in range(1, total + 1)]


def feed(buffer, fragments, indices=None, total=TOTAL):
    """Feed selected fragments; returns the list of completed blocks."""
    completed = []
    for index in (indices if indices is not None else range(1, total + 1)):
        done, block = buffer.add_chunk(total, index, fragments[index - 1])
        if done:
            completed.append(block)
    return completed


class PacketBufferTests(unittest.TestCase):
    def test_clean_block_reassembles_in_order(self):
        buffer = exg.PacketBuffer()
        fragments = block_fragments(0xA0)
        completed = feed(buffer, fragments)
        self.assertEqual(completed, [b"".join(fragments)])
        self.assertEqual(buffer.blocks_completed, 1)
        self.assertEqual(buffer.blocks_dropped, 0)

    def test_lost_fragment_does_not_corrupt_the_next_block(self):
        """The actual bug: this failed on the old total_chunks-keyed code."""
        buffer = exg.PacketBuffer()
        first = block_fragments(0xA0)
        second = block_fragments(0xB0)

        # Block N loses fragment 3 entirely.
        feed(buffer, first, indices=[1, 2, 4])
        # Block N+1 arrives complete and MUST reassemble correctly.
        completed = feed(buffer, second)

        self.assertEqual(completed, [b"".join(second)])
        self.assertEqual(buffer.blocks_completed, 1)
        self.assertGreaterEqual(buffer.blocks_dropped, 1)

    def test_out_of_order_fragment_abandons_cleanly(self):
        buffer = exg.PacketBuffer()
        fragments = block_fragments(0xC0)
        # 1, then 3 (skipping 2) -> abandon, no emission.
        self.assertEqual(feed(buffer, fragments, indices=[1, 3]), [])
        # A fresh block still works afterwards.
        following = block_fragments(0xD0)
        self.assertEqual(feed(buffer, following), [b"".join(following)])

    def test_duplicate_fragment_abandons_rather_than_double_counting(self):
        buffer = exg.PacketBuffer()
        fragments = block_fragments(0xE0)
        self.assertEqual(feed(buffer, fragments, indices=[1, 2, 2]), [])
        self.assertEqual(buffer.blocks_completed, 0)

    def test_firmware_retransmission_reopens_the_block(self):
        """ble_transmission.c re-sends from index 1 on a partial send failure,
        leaving ble_consumed_tail unadvanced. That must just work."""
        buffer = exg.PacketBuffer()
        fragments = block_fragments(0xF0)
        feed(buffer, fragments, indices=[1, 2])      # partial send fails here
        completed = feed(buffer, fragments)          # full retransmit
        self.assertEqual(completed, [b"".join(fragments)])
        self.assertEqual(buffer.blocks_completed, 1)

    def test_rejects_nonsensical_framing(self):
        buffer = exg.PacketBuffer()
        for total, index in [(0, 1), (4, 0), (4, 5), (-1, 1)]:
            done, block = buffer.add_chunk(total, index, b"xx")
            self.assertFalse(done)
            self.assertEqual(block, b"")

    def test_single_fragment_block_emits_immediately(self):
        buffer = exg.PacketBuffer()
        done, block = buffer.add_chunk(1, 1, b"payload")
        self.assertTrue(done)
        self.assertEqual(block, b"payload")

    def test_total_change_mid_block_abandons(self):
        buffer = exg.PacketBuffer()
        buffer.add_chunk(4, 1, b"aa")
        done, _ = buffer.add_chunk(3, 2, b"bb")
        self.assertFalse(done)
        self.assertEqual(buffer.blocks_dropped, 1)


if __name__ == "__main__":
    unittest.main()
