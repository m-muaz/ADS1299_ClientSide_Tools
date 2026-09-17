"""Tests for the frozen 728-byte ADS1299 BLE packet.

The wire format feeds openBCI_GUI through BLE.py and must not change:
uint16 header 0xAAAA, uint32 counter, int32 ads_data[160],
float ads_timestamps[20], uint16 CRC16-CCITT over the first 726 bytes.
"""

import importlib.util
from pathlib import Path
import struct
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "exg_ble_protocol.py"
SPEC = importlib.util.spec_from_file_location("exg_ble_protocol", MODULE_PATH)
exg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exg)


def sample_packet(counter=1234):
    samples = [[(s * 8 + c) - 80 for c in range(8)] for s in range(20)]
    timestamps = [round(100.0 + s * 0.004, 6) for s in range(20)]
    return counter, samples, timestamps, exg.build_ads_packet(
        counter, samples, timestamps)


class FrozenFormatTests(unittest.TestCase):
    def test_packet_geometry_is_frozen(self):
        self.assertEqual(exg.ADS_PACKET_SIZE, 728)
        self.assertEqual(exg.SAMPLES_PER_BLOCK, 20)
        self.assertEqual(exg.ADS_CHANNELS, 8)
        self.assertEqual(exg.ADS_PACKET_HEADER, 0xAAAA)

    def test_crc16_is_ccitt_false(self):
        # Canonical check vector for CRC16-CCITT poly 0x1021, init 0xFFFF.
        self.assertEqual(exg.crc16_ccitt(b"123456789"), 0x29B1)

    def test_crc_covers_the_first_726_bytes(self):
        _, _, _, packet = sample_packet()
        expected = exg.crc16_ccitt(packet[:726])
        self.assertEqual(struct.unpack_from("<H", packet, 726)[0], expected)


class RoundTripTests(unittest.TestCase):
    def test_synthetic_packet_round_trips(self):
        counter, samples, timestamps, packet = sample_packet()
        self.assertEqual(len(packet), 728)

        parsed = exg.parse_ads_packet(packet)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.counter, counter)
        self.assertEqual(parsed.samples, samples)
        for actual, expected in zip(parsed.timestamps, timestamps):
            self.assertAlmostEqual(actual, expected, places=5)

    def test_negative_channel_values_survive(self):
        samples = [[-(s * 8 + c) - 1 for c in range(8)] for s in range(20)]
        timestamps = [0.004 * s for s in range(20)]
        packet = exg.build_ads_packet(9, samples, timestamps)
        self.assertEqual(exg.parse_ads_packet(packet).samples, samples)


class RejectionTests(unittest.TestCase):
    def test_one_flipped_byte_is_rejected_by_crc(self):
        _, _, _, packet = sample_packet()
        for position in (0, 5, 100, 400, 725):
            corrupt = bytearray(packet)
            corrupt[position] ^= 0xFF
            self.assertIsNone(
                exg.parse_ads_packet(bytes(corrupt)),
                f"corruption at byte {position} was not rejected")

    def test_wrong_lengths_are_rejected(self):
        _, _, _, packet = sample_packet()
        self.assertIsNone(exg.parse_ads_packet(packet[:-1]))       # 727
        self.assertIsNone(exg.parse_ads_packet(packet + b"\x00"))  # 729
        self.assertIsNone(exg.parse_ads_packet(b""))

    def test_wrong_header_is_rejected(self):
        _, _, _, packet = sample_packet()
        corrupt = bytearray(packet)
        corrupt[0:2] = struct.pack(">H", 0xBBBB)
        # Fix the CRC so only the header is wrong.
        corrupt[726:728] = struct.pack("<H", exg.crc16_ccitt(bytes(corrupt[:726])))
        self.assertIsNone(exg.parse_ads_packet(bytes(corrupt)))


if __name__ == "__main__":
    unittest.main()
