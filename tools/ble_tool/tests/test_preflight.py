#!/usr/bin/env python3
"""Pure-unit tests for preflight.py. No hardware, no bleak.

The board is test_impedance_math.FakeSession -- the same model of this board's
wiring and lead-off return path the sweep is tested against -- extended with
CMD_ACQ_BIAS.
"""

import asyncio
import dataclasses
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import exg_ble_protocol as proto          # noqa: E402
import impedance as imp                   # noqa: E402
import preflight                          # noqa: E402
from test_impedance_math import FakeSession   # noqa: E402


class FakeBoard(FakeSession):
    """FakeSession plus CMD_ACQ_BIAS."""

    def __init__(self, impedances, acq_bias=(0xFF, 0xFF),
                 acq_status=proto.ACQ_BIAS_STATUS_OK, answers_acq=True,
                 **kwargs):
        super().__init__(impedances, **kwargs)
        self.acq_bias = acq_bias
        self.acq_status = acq_status
        self.answers_acq = answers_acq
        self.acq_requests = []

    async def query_acquisition_bias(self):
        if not self.answers_acq:
            raise asyncio.TimeoutError("no CMD_ACQ_BIAS ack")
        return self.acq_bias

    async def set_acquisition_bias(self, sensp, sensn):
        self.acq_requests.append((sensp, sensn))
        if self.acq_status == proto.ACQ_BIAS_STATUS_OK:
            self.acq_bias = (sensp, sensn)
        return (self.acq_status,) + tuple(self.acq_bias)


def run(board, config=None):
    return asyncio.run(preflight.run_preflight(board, config, log=lambda _m: None))


ALL_OPEN = {ch: None for ch in range(1, 9)}


def electrodes(placed):
    """Every channel open except `placed`, {channel: ohms}."""
    impedances = dict(ALL_OPEN)
    impedances.update(placed)
    return impedances


def reading(channel, ohm, verdict, railed=False, name=None):
    return imp.ChannelResult(channel=channel, impedance_ohm=ohm, amplitude_v=0.0,
                             amplitude_counts=0.0, railed=railed,
                             verdict=verdict, name=name)


class MaskSelectionTest(unittest.TestCase):
    RESULTS = [
        reading(1, 0.0, imp.VERDICT_OPEN, railed=True),
        reading(2, 12e3, imp.VERDICT_GOOD),
        reading(3, 60e3, imp.VERDICT_WARN),
        reading(4, 300e3, imp.VERDICT_FAIL),
        reading(5, 8e3, imp.VERDICT_GOOD),
        reading(5, 4e3, imp.VERDICT_GOOD, name=imp.REFERENCE_LABEL),
    ]

    def test_mask_takes_good_and_warn_electrodes_only(self):
        # The reference row (ch5, GOOD) is not an electrode and adds nothing.
        mask = preflight.select_bias_mask(self.RESULTS)
        self.assertEqual(preflight.mask_channels(mask), [2, 3, 5])


class RunPreflightTest(unittest.TestCase):
    def test_single_chest_electrode_gets_its_own_mask(self):
        board = FakeBoard(electrodes({7: 8e3}))
        result = run(board)
        self.assertTrue(result.passed, result.blocking)
        self.assertEqual(result.mask, 0x40)
        self.assertEqual(result.applied_mask, (0x40, 0x40))
        self.assertEqual(board.acq_bias, (0x40, 0x40))

    def test_board_sees_exactly_the_menu_6_sweep(self):
        # Hardware, 2026-11-12: menu 6 read the one electrode right while the
        # preflight, which then ran a self-test and a reference pass as well,
        # read it OPEN. Now every lead-off command it sends is the menu-6
        # sweep's (without the reference), and then only the mask.
        config = imp.ImpedanceConfig()
        manual = FakeBoard(electrodes({5: 130e3}))
        asyncio.run(imp.sweep(manual, dataclasses.replace(
            config, measure_reference=False)))
        board = FakeBoard(electrodes({5: 130e3}))
        result = run(board, config)
        self.assertTrue(result.passed, result.blocking)
        self.assertEqual(board.applied, manual.applied)
        self.assertEqual(board.topologies, manual.topologies)
        self.assertEqual(board.acq_requests, [(0x10, 0x10)])

    def test_reference_is_never_injected_nor_judged(self):
        # A 525 kOhm reference (hardware, 2026-11-12) would have failed; the
        # preflight neither drives the SRB2 bus nor looks at it.
        board = FakeBoard(electrodes({8: 84e3}), reference_ohm=525e3)
        result = run(board)
        self.assertTrue(result.passed, result.blocking)
        self.assertFalse(any(sensp for _loff, sensp, _n, _c4 in board.applied))
        self.assertNotIn("  REF ", preflight.render(result))
        self.assertNotIn("reference", " ".join(result.blocking))

    def test_no_self_test_only_the_sweep_touches_the_topology(self):
        board = FakeBoard(electrodes({7: 8e3}), acq_bias=(0x5E, 0x5E))
        result = run(board)
        self.assertTrue(result.passed, result.blocking)
        # The sweep starts on the 0xFF mask -- not the board's 0x5E -- and
        # nothing else is written: no chip modes, the BIAS amplifier never
        # powered down.
        self.assertEqual(board.topologies, [preflight.SWEEP_TOPOLOGY])
        self.assertEqual((preflight.SWEEP_TOPOLOGY.bias_sensp,
                          preflight.SWEEP_TOPOLOGY.bias_sensn), (0xFF, 0xFF))
        self.assertTrue(all(t.config3 == proto.CONFIG3_DEFAULT
                            for t in board.topologies))

    class Timeline(FakeBoard):
        """FakeBoard that logs every command and collect() in order."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.timeline = []

        async def apply_leadoff(self, loff, sensp, sensn, config4,
                                topology=None):
            if topology is not None:
                self.timeline.append(("topology", topology))
            elif sensp or sensn:
                self.timeline.append(("inject", None))
            return await super().apply_leadoff(
                loff, sensp, sensn, config4, topology=topology)

        async def collect(self, n_samples):
            self.timeline.append(("collect", n_samples))
            return await super().collect(n_samples)

        async def set_acquisition_bias(self, sensp, sensn):
            self.timeline.append(("set_mask", (sensp, sensn)))
            return await super().set_acquisition_bias(sensp, sensn)

    def test_setting_the_mask_is_the_last_thing_it_does(self):
        board = self.Timeline(electrodes({7: 8e3}))
        self.assertTrue(run(board).passed)
        # Sweeps, then the mask; no waits or captures after it.
        self.assertEqual(board.timeline[-1], ("set_mask", (0x40, 0x40)))
        kinds = [kind for kind, _ in board.timeline]
        last_inject = len(kinds) - 1 - kinds[::-1].index("inject")
        self.assertLess(last_inject, kinds.index("set_mask"))

    def test_refused_mask_puts_the_chip_back_on_the_stored_one(self):
        # The only way the old mask stays: the board refuses the new one.
        board = self.Timeline(electrodes({7: 8e3}), acq_bias=(0x40, 0x40),
                              acq_status=proto.ACQ_BIAS_STATUS_RECORDING)
        self.assertFalse(run(board).passed)
        self.assertEqual(board.timeline[-1],
                         ("topology", proto.LeadoffTopology.acquisition(0x40, 0x40)))

    def test_full_montage_keeps_every_channel(self):
        board = FakeBoard({ch: 6e3 for ch in range(1, 9)})
        result = run(board)
        self.assertTrue(result.passed, result.blocking)
        self.assertEqual(result.applied_mask, (0xFF, 0xFF))

    def test_failed_and_open_electrodes_are_left_out(self):
        board = FakeBoard({1: 6e3, 2: 60e3, 3: 300e3, 4: None,
                           5: 9e3, 6: None, 7: None, 8: None})
        result = run(board)
        self.assertTrue(result.passed, result.blocking)
        self.assertEqual(preflight.mask_channels(result.mask), [1, 2, 5])

    def test_lone_high_impedance_electrode_fails_and_sets_every_channel(self):
        # Hardware run 13:43: one chest electrode at 349 kOhm, everything else
        # open -- above the 200 kOhm WARN line, so nothing qualifies.
        board = FakeBoard(electrodes({5: 349e3}))
        result = run(board)
        self.assertFalse(result.passed)
        self.assertTrue(any("no electrode" in r for r in result.blocking))
        # No electrode passed: every channel goes back into BIAS.
        self.assertEqual(board.acq_requests, [(0xFF, 0xFF)])

    def test_no_electrode_at_all_blocks_and_sets_every_channel(self):
        board = FakeBoard(dict(ALL_OPEN), acq_bias=(0x40, 0x40))
        result = run(board)
        self.assertFalse(result.passed)
        self.assertTrue(any("no electrode" in r for r in result.blocking))
        self.assertEqual(result.mask, 0)
        self.assertEqual(board.acq_requests, [(0xFF, 0xFF)])
        self.assertEqual(result.applied_mask, (0xFF, 0xFF))

    def test_firmware_without_acq_bias_is_reported_and_untouched(self):
        board = FakeBoard(electrodes({7: 8e3}), answers_acq=False)
        result = run(board)
        self.assertFalse(result.passed)
        self.assertIn("CMD_ACQ_BIAS", result.blocking[0])
        self.assertEqual(board.applied, [])

    def test_rejected_mask_blocks_and_restores(self):
        board = FakeBoard(electrodes({7: 8e3}),
                          acq_status=proto.ACQ_BIAS_STATUS_RECORDING)
        result = run(board)
        self.assertFalse(result.passed)
        self.assertIn("CMD_ACQ_BIAS rejected", result.blocking[0])
        self.assertEqual(board.topologies[-1], proto.LeadoffTopology.acquisition())

    def test_report_names_mask_and_outcome(self):
        board = FakeBoard(electrodes({7: 8e3}))
        text = preflight.render(run(board))
        self.assertIn("BIAS_SENSN=0x40", text)
        self.assertIn("PREFLIGHT PASSED", text)


if __name__ == "__main__":
    unittest.main()
