#!/usr/bin/env python3
"""The BLE scanner's name-prefix filter (default ESP*) and its "a" toggle."""

import asyncio
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ble_data_provider as provider  # noqa: E402


def _dev(name, address):
    return SimpleNamespace(name=name, address=address)


DEVICES = [
    _dev("ESP_SPP_SERVER_CEFC", "AA:00"),
    _dev("AirPods Pro", "BB:00"),              # sorts before every ESP name
    _dev(None, "CC:00"),                       # no name: never listed
    _dev("esp32-test", "DD:00"),
    _dev("LE-Bose", "EE:00"),
]


class FilterTests(unittest.TestCase):
    def test_default_prefix_keeps_esp_names_only(self):
        kept, hidden = provider.filter_scan_results(DEVICES, "ESP")
        self.assertEqual([d.address for d in kept], ["AA:00", "DD:00"])
        self.assertEqual(hidden, 2)            # the unnamed one is not counted

    def test_no_prefix_keeps_every_named_device(self):
        for prefix in (None, ""):
            kept, hidden = provider.filter_scan_results(DEVICES, prefix)
            self.assertEqual(len(kept), 4)
            self.assertEqual(hidden, 0)

    def test_longer_prefix(self):
        kept, _ = provider.filter_scan_results(DEVICES, "ESP_SPP")
        self.assertEqual([d.address for d in kept], ["AA:00"])


class ScannerTests(unittest.TestCase):
    def _run(self, answers, prefix="ESP"):
        scans = []

        async def discover(timeout):
            scans.append(timeout)
            return list(DEVICES)

        saved = provider.SCAN_NAME_PREFIX
        provider.SCAN_NAME_PREFIX = prefix
        try:
            with mock.patch.object(provider.BleakScanner, "discover", discover), \
                    mock.patch("builtins.input", side_effect=answers), \
                    mock.patch("builtins.print"):
                loop = asyncio.new_event_loop()
                try:
                    picked = loop.run_until_complete(provider.scan_and_select_device())
                finally:
                    loop.close()
        finally:
            provider.SCAN_NAME_PREFIX = saved
        return picked, scans

    # Sorted by name: all = AirPods Pro, esp32-test, ESP_SPP_SERVER_CEFC,
    # LE-Bose ("3" sorts before "_"); ESP* = esp32-test, ESP_SPP_SERVER_CEFC.
    def test_numbers_index_the_filtered_list(self):
        picked, scans = self._run(["2"])
        self.assertEqual(picked.address, "AA:00")    # #2 of ESP*, not of all
        self.assertEqual(len(scans), 1)

    def test_a_shows_all_without_rescanning(self):
        picked, scans = self._run(["a", "1"])
        self.assertEqual(picked.address, "BB:00")
        self.assertEqual(len(scans), 1)

    def test_a_twice_goes_back_to_the_filter(self):
        picked, _ = self._run(["a", "a", "1"])
        self.assertEqual(picked.address, "DD:00")

    def test_rescan(self):
        picked, scans = self._run(["r", "q"])
        self.assertIsNone(picked)
        self.assertEqual(len(scans), 2)

    def test_empty_prefix_lists_everything(self):
        picked, _ = self._run(["1"], prefix="")
        self.assertEqual(picked.address, "BB:00")


if __name__ == "__main__":
    unittest.main()
