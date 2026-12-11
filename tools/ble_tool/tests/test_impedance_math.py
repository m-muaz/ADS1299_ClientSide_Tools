#!/usr/bin/env python3
"""Pure-unit tests for the electrode-impedance math. No hardware, no bleak.

The point of these is that the whole measurement chain -- injected square wave
-> ADC counts -> Goertzel bin -> ohms -> verdict -- is checkable without a
board, so a regression in the math shows up here rather than in a session.
"""

import argparse
import asyncio
import io
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import exg_ble_protocol as proto          # noqa: E402
import impedance as imp                   # noqa: E402


FS = proto.ADS_SAMPLE_RATE_HZ             # 250.0
TONE = 31.25                              # fDR / 8
GAIN = proto.ADS_GAIN                     # 24, already folded into ADS_COUNTS_TO_V


def square(n, fs=FS, f0=TONE, phase=0.0):
    """Unit-amplitude square wave, the shape of the lead-off current."""
    return [1.0 if math.sin(2 * math.pi * f0 * i / fs + phase) >= 0 else -1.0
            for i in range(n)]


def counts_for(impedance_ohm, n, current=6e-9, phase=0.0, extra=None,
               series_ohm=imp.SERIES_OHM):
    """ADC counts a channel would report for a given electrode impedance.

    The injected current develops across the electrode *and* the input
    protection resistor in series with it, which is what the front end actually
    sees; the measurement chain subtracts `series_ohm` again on the way out.

    ADS_COUNTS_TO_V is already input-referred -- it carries the 1/GAIN -- so the
    PGA gain must not be applied a second time here.
    """
    volts_per_count = proto.ADS_COUNTS_TO_V
    rows = []
    wave = square(n, phase=phase)
    for i in range(n):
        v_electrode = current * (impedance_ohm + series_ohm) * wave[i]
        value = v_electrode / volts_per_count
        if extra is not None:
            value += extra(i)
        rows.append(int(round(value)))
    return rows


def rows_for(channel, counts):
    """Wrap a single channel's counts into 8-wide sample rows."""
    rows = []
    for value in counts:
        row = [0] * 8
        row[channel - 1] = value
        rows.append(row)
    return rows


class GoertzelTests(unittest.TestCase):
    def test_recovers_sine_amplitude_exactly_on_a_coherent_bin(self):
        n = 512
        samples = [3.0 * math.sin(2 * math.pi * TONE * i / FS + 0.7)
                   for i in range(n)]
        amplitude = abs(proto.goertzel_amplitude(samples, TONE, FS))
        self.assertAlmostEqual(amplitude, 3.0, places=9)

    def test_tone_is_exactly_one_eighth_of_the_sample_rate(self):
        # This is the property the whole design leans on: 31.25 Hz = fDR / 8,
        # so any window that is a multiple of 8 samples lands on an exact bin.
        self.assertAlmostEqual(TONE * 8, FS, places=9)
        for n in (256, 512, 1000, 2048):
            self.assertEqual((TONE * n / FS) % 1.0, 0.0,
                             f"N={n} is not a coherent window")

    def test_square_wave_fundamental_is_four_over_pi(self):
        # Phase-shifted off the sample instants so the synthetic square is not
        # itself degenerate at 8 samples/cycle.
        amplitude = abs(proto.goertzel_amplitude(
            square(4096, fs=1000.0, f0=31.25), 31.25, 1000.0))
        self.assertAlmostEqual(amplitude, proto.SQUARE_WAVE_FUNDAMENTAL, places=3)

    def test_a_non_coherent_window_leaks_and_reads_low(self):
        # Why window_n must be a multiple of 8: an incoherent window under-reads.
        coherent = abs(proto.goertzel_amplitude(
            [math.sin(2 * math.pi * TONE * i / FS) for i in range(512)], TONE, FS))
        incoherent = abs(proto.goertzel_amplitude(
            [math.sin(2 * math.pi * TONE * i / FS) for i in range(509)], TONE, FS))
        self.assertAlmostEqual(coherent, 1.0, places=9)
        self.assertLess(incoherent, coherent)

    def test_empty_input_is_rejected(self):
        with self.assertRaises(ValueError):
            proto.goertzel_amplitude([], TONE, FS)


class ImpedanceFormulaTests(unittest.TestCase):
    def test_known_impedance_round_trips(self):
        for target in (1e3, 10e3, 50e3, 250e3, 1e6):
            counts = counts_for(target, 512, series_ohm=0.0)
            amplitude = abs(proto.goertzel_amplitude(counts, TONE, FS))
            ohms = proto.impedance_ohms(amplitude * proto.ADS_COUNTS_TO_V, 6e-9)
            self.assertAlmostEqual(ohms / target, 1.0, delta=0.01,
                                   msg=f"{target} ohm read back as {ohms}")

    def test_series_resistance_is_subtracted(self):
        counts = counts_for(12_200.0, 512, series_ohm=0.0)
        amplitude = abs(proto.goertzel_amplitude(counts, TONE, FS)) \
            * proto.ADS_COUNTS_TO_V
        with_series = proto.impedance_ohms(amplitude, 6e-9, series_ohm=2200.0)
        without = proto.impedance_ohms(amplitude, 6e-9)
        self.assertAlmostEqual(without - with_series, 2200.0, delta=1.0)

    def test_never_returns_negative(self):
        self.assertEqual(proto.impedance_ohms(0.0, 6e-9, series_ohm=5000.0), 0.0)

    def test_current_must_be_positive(self):
        with self.assertRaises(ValueError):
            proto.impedance_ohms(1e-6, 0.0)

    def test_a_larger_current_measures_the_same_impedance(self):
        # 24 nA into the same electrode gives 4x the voltage and the same ohms.
        counts = counts_for(10e3, 512, current=24e-9, series_ohm=0.0)
        amplitude = abs(proto.goertzel_amplitude(counts, TONE, FS)) \
            * proto.ADS_COUNTS_TO_V
        self.assertAlmostEqual(
            proto.impedance_ohms(amplitude, 24e-9) / 10e3, 1.0, delta=0.01)


class InterferenceTests(unittest.TestCase):
    def test_mains_at_ten_times_the_tone_does_not_move_the_reading(self):
        # 50 and 60 Hz are not harmonics of 31.25 Hz and, over a coherent
        # window, do not land in the bin. This is the argument for choosing the
        # 31.25 Hz tone, written as a test rather than a comment.
        clean = counts_for(10e3, 512, series_ohm=0.0)
        peak = max(abs(v) for v in clean)
        for mains in (50.0, 60.0):
            noisy = counts_for(
                10e3, 512, series_ohm=0.0,
                extra=lambda i, f=mains: 10 * peak * math.sin(2 * math.pi * f * i / FS))
            amplitude = abs(proto.goertzel_amplitude(noisy, TONE, FS)) \
                * proto.ADS_COUNTS_TO_V
            ohms = proto.impedance_ohms(amplitude, 6e-9)
            self.assertAlmostEqual(ohms / 10e3, 1.0, delta=0.02,
                                   msg=f"{mains} Hz moved the reading to {ohms}")

    def test_baseline_subtraction_removes_a_tone_frequency_interferer(self):
        config = imp.ImpedanceConfig()
        # An interferer sitting exactly on the tone would otherwise inflate the
        # reading; the injection-off baseline pass cancels it.
        def interferer(i):
            return 4000.0 * math.sin(2 * math.pi * TONE * i / FS + 1.1)

        # Generate at the current the config analyses with, not counts_for's 6 nA.
        baseline_counts = counts_for(0.0, 512, current=config.current_a,
                                     series_ohm=0.0, extra=interferer)
        baseline_bin = proto.goertzel_amplitude(baseline_counts, TONE, FS)

        measured = rows_for(1, counts_for(10e3, 512, current=config.current_a,
                                          extra=interferer))
        naive = imp.analyse_window(measured, 1, config)
        corrected = imp.analyse_window(measured, 1, config, baseline_bin)

        self.assertGreater(abs(naive.impedance_ohm - 10e3),
                           abs(corrected.impedance_ohm - 10e3))
        self.assertAlmostEqual(corrected.impedance_ohm / 10e3, 1.0, delta=0.01)


class VerdictTests(unittest.TestCase):
    def setUp(self):
        self.config = imp.ImpedanceConfig(good_kohm=20.0, warn_kohm=100.0)

    def test_thresholds_are_inclusive_at_the_boundary(self):
        self.assertEqual(imp.classify(20_000.0, False, self.config), imp.VERDICT_GOOD)
        self.assertEqual(imp.classify(20_001.0, False, self.config), imp.VERDICT_WARN)
        self.assertEqual(imp.classify(100_000.0, False, self.config), imp.VERDICT_WARN)
        self.assertEqual(imp.classify(100_001.0, False, self.config), imp.VERDICT_FAIL)

    def test_railed_beats_every_threshold(self):
        self.assertEqual(imp.classify(0.0, True, self.config), imp.VERDICT_OPEN)

    def test_open_electrode_rails_and_reports_open(self):
        railed = [int(0.995 * proto.ADS_FULL_SCALE_COUNTS) * (1 if i % 8 < 4 else -1)
                  for i in range(512)]
        result = imp.analyse_window(rows_for(3, railed), 3, self.config)
        self.assertTrue(result.railed)
        self.assertEqual(result.verdict, imp.VERDICT_OPEN)
        self.assertEqual(result.format_impedance(), "open")

    def test_a_quiet_channel_is_good(self):
        result = imp.analyse_window(rows_for(2, counts_for(5e3, 512)), 2, self.config)
        self.assertEqual(result.verdict, imp.VERDICT_GOOD)
        self.assertFalse(result.railed)


class ConfigTests(unittest.TestCase):
    def test_default_current_is_6na(self):
        # The smallest source the ADS1299 has, the same as the firmware's idle
        # LOFF (0x02, proto.LOFF_DEFAULT). It was 24 nA for SNR, and once read
        # 24 uA, which rails gain 24 above ~7 kOhm (every real electrode OPEN)
        # and exceeds the IEC 60601-1 patient auxiliary current limit.
        # loff_register() packs the comparator threshold and 31.2 Hz tone
        # unchanged.
        self.assertEqual(imp.ImpedanceConfig().current_code, proto.LOFF_MAG_6NA)
        self.assertEqual(imp.ImpedanceConfig().loff_register,
                         proto.loff_register(current=proto.LOFF_MAG_6NA))
        self.assertEqual(imp.ImpedanceConfig().loff_register, proto.LOFF_DEFAULT)
        self.assertLess(imp.ImpedanceConfig().current_a, 10e-6)

    def test_cli_defaults_come_from_the_config(self):
        # The dataclass is the one place the defaults live: parsing no flags
        # must give back exactly ImpedanceConfig(), so the two cannot drift.
        parser = argparse.ArgumentParser()
        imp.add_cli_arguments(parser)
        parsed = imp.config_from_args(parser.parse_args([]))
        default = imp.ImpedanceConfig()
        for name in ("current_code", "good_kohm", "warn_kohm"):
            self.assertEqual(getattr(parsed, name), getattr(default, name), name)

    def test_set_defaults_overrides_and_a_flag_beats_it(self):
        # How ble_data_provider.py applies its tuning block.
        parser = argparse.ArgumentParser()
        imp.add_cli_arguments(parser)
        parser.set_defaults(current="24nA", good_kohm=30.0, warn_kohm=150.0)
        tuned = imp.config_from_args(parser.parse_args([]))
        self.assertEqual(tuned.current_code, proto.LOFF_MAG_24NA)
        self.assertEqual((tuned.good_kohm, tuned.warn_kohm), (30.0, 150.0))
        flagged = imp.config_from_args(
            parser.parse_args(["--current", "6nA", "--warn-kohm", "250"]))
        self.assertEqual(flagged.current_code, proto.LOFF_MAG_6NA)
        self.assertEqual((flagged.good_kohm, flagged.warn_kohm), (30.0, 250.0))

    def test_current_name_round_trips(self):
        for name, code in imp.CURRENT_CHOICES.items():
            self.assertEqual(imp.current_name(code), name)
        with self.assertRaises(ValueError):
            imp.current_name(0x01)

    def test_comparators_are_off_by_default(self):
        # The current source is gated by LOFF_SENSP/SENSN, not by PD_LOFF_COMP,
        # so the comparators stay powered down unless explicitly asked for.
        self.assertEqual(imp.ImpedanceConfig().config4, 0x00)
        self.assertEqual(imp.ImpedanceConfig(enable_comparators=True).config4,
                         proto.CONFIG4_PD_LOFF_COMP)

    def test_a_non_multiple_of_eight_window_is_rejected(self):
        with self.assertRaises(ValueError):
            imp.ImpedanceConfig(window_n=500)

    def test_both_shipped_windows_are_coherent(self):
        for config in (imp.ImpedanceConfig(), imp.ImpedanceConfig.fast()):
            self.assertEqual(config.window_n % 8, 0)

    def test_the_carrier_cannot_be_its_own_alternate(self):
        # A channel cannot source into its own P node and be read against the
        # reference at the same time, so the alternate has to differ.
        with self.assertRaises(ValueError):
            imp.ImpedanceConfig(return_path=imp.RETURN_BIASIN,
                                carrier_channel=8, carrier_channel_alt=8)

    def test_an_unknown_return_path_is_rejected(self):
        with self.assertRaises(ValueError):
            imp.ImpedanceConfig(return_path="magic")

    def test_servo_is_the_default_return_path(self):
        # Reproduce OpenBCI V2: lead-off only moves LOFF_SENS*, while the live
        # acquisition BIAS loop supplies the return path.
        self.assertEqual(imp.ImpedanceConfig().return_path, imp.RETURN_SERVO)

    def test_warn_below_good_is_rejected(self):
        with self.assertRaises(ValueError):
            imp.ImpedanceConfig(good_kohm=100.0, warn_kohm=20.0)


class FakeSession:
    """A synthetic board with known per-electrode impedances.

    Models this board's wiring and, crucially, where an injected current
    *returns*: scalp electrodes sit on the INxN pins, the INxP pins float, and
    SRB2 is closed on every channel unless a topology block opens it. So a
    LOFF_SENSN bit excites electrode n, while a LOFF_SENSP bit reaches either the
    shared SRB2 reference bus or -- on a channel whose CHnSET has been rewired to
    BIASIN -- the BIAS electrode.

    That distinction is the whole point: a P-side source on the BIASIN carrier
    leaves the reference current-free, so a channel reads its own electrode
    alone, whereas one on the SRB2 bus puts the reference in series with it.
    Getting it wrong silently folds Z_ref into every reading, which is exactly
    what these tests pin down.
    """

    label = "Fake"

    def __init__(self, impedances, fail_status=None, reference_ohm=4e3,
                 bias_ohm=6e3):
        self.impedances = impedances
        self.reference_ohm = reference_ohm
        self.bias_ohm = bias_ohm
        self.fail_status = fail_status
        self.sensp = 0
        self.sensn = 0
        # Whatever ImpedanceConfig.loff_register encodes; the sweep always
        # applies one before the first collect(), so this default is never
        # actually read for a signal.
        self.current_a = proto.LEADOFF_CURRENT_A[proto.LOFF_MAG_6NA]
        self.applied = []          # (loff, sensp, sensn, config4) per request
        self.topologies = []       # every topology block received, in order
        self.chnset = {ch: proto.CHNSET_ACQUISITION for ch in range(1, 9)}
        self.config3 = proto.CONFIG3_DEFAULT
        # Passes whose window was read on a channel that was carrying BIASIN at
        # the time -- that would difference against the far side of the BIAS
        # electrode and fold Z_bias into the reading, so it must stay empty.
        self.read_on_carrier = []

    async def apply_leadoff(self, loff, sensp, sensn, config4, topology=None):
        self.applied.append((loff, sensp, sensn, config4))
        self.sensp = sensp
        self.sensn = sensn
        # ILEAD_OFF[1:0] lives at bits 3:2; decode it so collect() injects the
        # same current the config actually asked for, not a stale guess.
        self.current_a = proto.LEADOFF_CURRENT_A[loff & 0x0C]
        if topology is not None:
            self.topologies.append(topology)
            self.config3 = topology.config3
            for ch in range(1, 9):
                if topology.chn_mask & (1 << (ch - 1)):
                    self.chnset[ch] = topology.chn_value
        if self.fail_status is not None and (sensp or sensn):
            return self.fail_status
        return proto.LEADOFF_STATUS_OK

    def carries_biasin(self, channel):
        return self.chnset[channel] == proto.CHNSET_BIASIN_CARRIER

    def excitation(self):
        """What every channel's column shows: {channel: (ohms, series_ohm)}.

        The chip digitises all eight channels every sample, so a window carries
        more than the one row the sweep asked for. Each channel reads
        V(its P node) - V(its N node), and any node not carrying current sits at
        the body potential, so a column is non-zero only when one of that
        channel's own two nodes is driven:

          * LOFF_SENSN on channel k drives its scalp electrode -> Z_k
          * LOFF_SENSP on a channel wired to BIASIN drives the BIAS electrode,
            because that node reaches the body through no other conductor
            -> Z_bias
          * LOFF_SENSP on a channel with SRB2 closed drives the SRB2 bus, and
            hence the reference electrode -> Z_ref

        A channel with both driven sees the two in series across two protection
        resistors.
        """
        one = imp.SERIES_OHM
        columns = {}
        for ch in range(1, 9):
            bit = 1 << (ch - 1)
            parts, railed = [], False
            if self.sensn & bit:
                if self.impedances[ch] is None:
                    railed = True
                else:
                    parts.append(self.impedances[ch])
            if self.sensp & bit:
                if self.carries_biasin(ch):
                    if self.bias_ohm is None:
                        railed = True
                    else:
                        parts.append(self.bias_ohm)
                elif self.chnset[ch] & proto.CHNSET_SRB2_CLOSED:
                    parts.append(self.reference_ohm)
            if railed:
                columns[ch] = (None, one)
            elif parts:
                columns[ch] = (sum(parts), len(parts) * one)
        return columns

    async def collect(self, n_samples):
        columns = self.excitation()
        rows = [[0] * 8 for _ in range(n_samples)]
        railed_counts = int(0.995 * proto.ADS_FULL_SCALE_COUNTS)
        for channel, (target, series) in columns.items():
            if target is None:
                counts = [railed_counts * (1 if i % 8 < 4 else -1)
                          for i in range(n_samples)]
            else:
                counts = counts_for(target, n_samples, current=self.current_a,
                                   series_ohm=series)
            for i, value in enumerate(counts):
                rows[i][channel - 1] = value
        return rows


def injecting_pairs(session):
    return [(p, n) for _, p, n, _ in session.applied if p or n]


def biasin_config(**kwargs):
    """The optional topology-changing mode used by its focused tests."""
    return imp.ImpedanceConfig(return_path=imp.RETURN_BIASIN, **kwargs)


class SweepTests(unittest.TestCase):
    def test_full_sweep_recovers_every_channel(self):
        targets = {1: 5e3, 2: 15e3, 3: 60e3, 4: 300e3,
                   5: 8e3, 6: 12e3, 7: 25e3, 8: None}
        session = FakeSession(targets)
        # Thresholds pinned so the targets land in every verdict band; the
        # defaults are tuning values and move.
        result = asyncio.run(imp.sweep(
            session, imp.ImpedanceConfig(good_kohm=20.0, warn_kohm=100.0)))

        self.assertIsNone(result.error)
        # OpenBCI mode reports 8 electrodes + the SRB2 reference. The powered
        # BIAS output is the unobserved return and has no separate row.
        self.assertEqual(len(result.channels), 9)
        electrodes = [c for c in result.channels
                      if not c.is_reference and not c.is_bias]
        self.assertEqual(len(electrodes), 8)
        for channel in electrodes:
            target = targets[channel.channel]
            if target is None:
                self.assertEqual(channel.verdict, imp.VERDICT_OPEN)
            else:
                self.assertAlmostEqual(channel.impedance_ohm / target, 1.0,
                                       delta=0.02)
        self.assertFalse(result.ready)
        self.assertEqual(result.tally(),
                         {imp.VERDICT_GOOD: 5, imp.VERDICT_WARN: 2,
                          imp.VERDICT_FAIL: 1, imp.VERDICT_OPEN: 1})

    def test_a_clean_board_is_ready(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        result = asyncio.run(imp.sweep(session, imp.ImpedanceConfig()))
        self.assertTrue(result.ready)
        self.assertIn("BOARD READY", imp.render_table(result))

    def test_each_channel_is_sunk_alone_against_the_biasin_carrier(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        asyncio.run(imp.sweep(session, biasin_config(
            measure_reference=False)))

        # Carrier 8 sources for channels 1..7; measuring channel 8 hands the
        # role to the alternate so a channel never sources into its own P node.
        self.assertEqual(injecting_pairs(session),
                         [(0x80, 1 << i) for i in range(7)] + [(0x40, 0x80)])
        # Injecting on several at once sums their currents through the shared
        # return and muddies every reading.
        for sensp, sensn in injecting_pairs(session):
            self.assertEqual(bin(sensp).count("1"), 1)
            self.assertEqual(bin(sensn).count("1"), 1)

    def test_a_channel_is_differenced_against_srb2_not_against_biasin(self):
        # The carrier's P node is the one wired to BIASIN. The *measured*
        # channel keeps SRB2 closed, so its PGA differences its own electrode
        # against the reference -- which carries no current, so V(SRB2) =
        # V(body) and Z_bias drops out. Reading it against BIASIN instead would
        # difference against the far side of the BIAS electrode and fold Z_bias
        # into all eight numbers.
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        asyncio.run(imp.sweep(session, biasin_config(
            measure_reference=False)))

        for channel in range(1, 9):
            self.assertNotEqual(
                session.chnset[channel], proto.CHNSET_BIASIN_CARRIER,
                f"channel {channel} was left wired to BIASIN")
        # And no pass is ever read on the channel that is carrying BIASIN.
        self.assertEqual(session.read_on_carrier, [])

    def test_the_scalp_electrode_sources_and_biasin_sinks(self):
        # LOFF_FLIP = 1 is "INnP pulled to AVSS, INnN pulled to AVDD"
        # (SBAS499C Table 22), so the loop runs
        #   AVDD -> INkN -> electrode k -> body -> BIAS -> BIASIN -> INcP -> AVSS
        # Each channel's bit governs its own two pins, so one static 0xFF gives
        # the measured channel a source on its N pin and the carrier a sink on
        # its P pin.
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        asyncio.run(imp.sweep(session, biasin_config(
            channels=(1,), measure_reference=False)))
        for topology in session.topologies:
            if not topology.is_acquisition():
                self.assertEqual(topology.flip, 0xFF)
        # Restoring puts it back to the OpenBCI acquisition polarity.
        self.assertEqual(session.topologies[-1].flip,
                         proto.LOFF_FLIP_ACQUISITION)

    def test_the_carrier_channel_has_srb2_open_and_the_bias_amp_down(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        asyncio.run(imp.sweep(session, biasin_config(
            channels=(1,), measure_reference=False)))

        carrier = [t for t in session.topologies if not t.is_acquisition()]
        self.assertTrue(carrier)
        for topology in carrier:
            # PD_BIAS off: a live bias amplifier drives BIASOUT hard enough to
            # swallow the 6 nA injection whole.
            self.assertFalse(topology.config3 & proto.CONFIG3_PD_BIAS)
            # SRB2 open on the carrier, or the reference electrode sits in
            # parallel with the BIASIN return and splits the current.
            self.assertFalse(topology.chn_value & proto.CHNSET_SRB2_CLOSED)
            self.assertEqual(topology.chn_value & 0x07,
                             proto.CHNSET_MUX_BIAS_DRP)

    def test_a_channel_reading_excludes_the_reference_impedance(self):
        # A huge reference must not leak into the channel readings: under
        # RETURN_BIASIN it carries no current at all.
        session = FakeSession({ch: 5e3 for ch in range(1, 9)},
                              reference_ohm=400e3)
        result = asyncio.run(imp.sweep(session, biasin_config(
            measure_reference=False)))
        for channel in result.channels:
            if channel.is_bias:
                continue
            self.assertAlmostEqual(channel.impedance_ohm / 5e3, 1.0, delta=0.02)

    def test_the_reference_is_read_against_its_own_channels_electrode(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)},
                              reference_ohm=9e3)
        result = asyncio.run(imp.sweep(session, biasin_config(
            channels=(1, 2), reference_channel=2)))

        reference = [c for c in result.channels if c.is_reference]
        self.assertEqual(len(reference), 1)
        # Source on the SRB2 bus, sink on BIASIN, read on a channel whose own
        # electrode carries no current and so sits at the body potential. That
        # gives Z_ref with nothing subtracted back out -- no error propagated in
        # from a channel measurement.
        self.assertAlmostEqual(reference[0].impedance_ohm / 9e3, 1.0, delta=0.02)
        self.assertEqual(reference[0].channel, 2)
        self.assertEqual(reference[0].label, imp.REFERENCE_LABEL)

        # Both P-side bits, no N-side bit: the loop is
        # SRB2 -> reference -> body -> BIAS -> BIASIN.
        sensp, sensn = injecting_pairs(session)[-1]
        self.assertEqual(sensn, 0x00)
        self.assertEqual(sensp, 0x02 | 0x80)     # reference channel 2, carrier 8

    def test_the_reference_pass_can_be_skipped(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        result = asyncio.run(imp.sweep(session, imp.ImpedanceConfig(
            measure_reference=False)))
        self.assertEqual(len(result.channels), 8)
        self.assertFalse(any(c.is_reference for c in result.channels))

    def test_the_reference_is_measured_after_every_channel(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        result = asyncio.run(imp.sweep(session, imp.ImpedanceConfig()))
        labels = [c.label for c in result.channels]
        self.assertEqual(labels[-1], imp.REFERENCE_LABEL)
        self.assertEqual(labels[:8], [str(ch) for ch in range(1, 9)])

    def test_the_bias_electrode_is_measured_for_free(self):
        # The carrier's column is in every window the sweep already captures,
        # so Z_bias costs no extra pass. Until now it was the one electrode
        # nothing could see, right up to the point where it stopped working.
        session = FakeSession({ch: 5e3 for ch in range(1, 9)}, bias_ohm=11e3)
        result = asyncio.run(imp.sweep(session, biasin_config()))

        bias = [c for c in result.channels if c.is_bias]
        self.assertEqual(len(bias), 1)
        self.assertAlmostEqual(bias[0].impedance_ohm / 11e3, 1.0, delta=0.02)
        # Same pass count as before it existed: 1 baseline + 8 + reference.
        self.assertEqual(len(session.applied) - 1,
                         biasin_config().passes + 6)

    def test_a_merely_high_bias_does_not_block_the_board(self):
        # With the bias amplifier down the BIAS electrode only has to pass 6 nA,
        # and the source's compliance runs to hundreds of megohms. Worth
        # reporting, not worth refusing to record over.
        session = FakeSession({ch: 5e3 for ch in range(1, 9)}, bias_ohm=300e3)
        result = asyncio.run(imp.sweep(session, biasin_config()))
        bias = [c for c in result.channels if c.is_bias][0]
        self.assertEqual(bias.verdict, imp.VERDICT_FAIL)
        self.assertFalse(bias.blocks_readiness)
        self.assertTrue(result.ready)

    def test_a_railed_bias_does_block_the_board(self):
        # Railed means the return path is broken, and then every other reading
        # on the board is meaningless rather than merely pessimistic.
        session = FakeSession({ch: 5e3 for ch in range(1, 9)}, bias_ohm=None)
        result = asyncio.run(imp.sweep(session, biasin_config()))
        bias = [c for c in result.channels if c.is_bias][0]
        self.assertEqual(bias.verdict, imp.VERDICT_OPEN)
        self.assertTrue(bias.blocks_readiness)
        self.assertFalse(result.ready)

    def test_a_bad_reference_blocks_the_board_without_hiding_the_channels(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)},
                              reference_ohm=400e3)
        result = asyncio.run(imp.sweep(session, imp.ImpedanceConfig()))

        self.assertFalse(result.ready)
        self.assertEqual(len(result.channels), 9)   # 8 + SRB2
        reference = [c for c in result.channels if c.is_reference][0]
        self.assertTrue(reference.is_reference)
        self.assertEqual(reference.verdict, imp.VERDICT_FAIL)
        self.assertIsNotNone(result.skipped)
        self.assertIn("reference", result.skipped)
        self.assertIn("SKIPPED", imp.render_table(result))
        # The eight electrodes still read true -- the reference carried no
        # current on their passes -- so the operator knows what to re-seat.
        for channel in result.channels:
            if not channel.is_reference:
                self.assertEqual(channel.verdict, imp.VERDICT_GOOD)
        # The injection is still withdrawn on the way out.
        self.assertEqual(session.applied[-1][1:], (0x00, 0x00, 0x00))

    def test_continue_on_bad_reference_drops_the_blocking_note(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)},
                              reference_ohm=400e3)
        result = asyncio.run(imp.sweep(session, imp.ImpedanceConfig(
            fail_on_bad_reference=False)))

        self.assertEqual(len(result.channels), 9)
        self.assertIsNone(result.skipped)
        self.assertFalse(result.ready)

    def test_default_servo_mode_starts_on_0xff_and_only_withdraws_at_the_end(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)},
                              reference_ohm=9e3)
        session.acquisition_bias = (0x40, 0x40)   # a mask a preflight left
        result = asyncio.run(imp.sweep(session, imp.ImpedanceConfig()))

        # One topology write, at the start: 0xFF/0xFF, everything else as in
        # acquisition. Nothing writes the stored 0x40 back at the end -- the
        # last request just withdraws the injection.
        self.assertEqual(session.topologies, [imp.SERVO_SWEEP_TOPOLOGY])
        self.assertEqual((session.topologies[0].bias_sensp,
                          session.topologies[0].bias_sensn), (0xFF, 0xFF))
        self.assertTrue(session.topologies[0].is_acquisition())
        self.assertEqual(session.applied[-1],
                         (proto.LOFF_DEFAULT, 0x00, 0x00, 0x00))
        self.assertEqual(session.config3, proto.CONFIG3_DEFAULT)
        # One-sided injection: the bias amplifier takes the return.
        self.assertEqual(injecting_pairs(session),
                         [(0x00, 1 << i) for i in range(8)] + [(0x01, 0x00)])
        for channel in result.channels:
            target = 9e3 if channel.is_reference else 5e3
            self.assertAlmostEqual(channel.impedance_ohm / target, 1.0,
                                   delta=0.02)

    def test_unknown_masks_are_asked_for_not_crashed_on(self):
        # The provider's acquisition_bias is None until its first CMD_ACQ_BIAS
        # query (e.g. with --skip-preflight); unpacking None used to raise.
        class Asking(FakeSession):
            acquisition_bias = None
            queries = 0

            async def query_acquisition_bias(self):
                self.queries += 1
                return (0x40, 0x40)

        servo = Asking({ch: 5e3 for ch in range(1, 9)})
        result = asyncio.run(imp.sweep(servo, imp.ImpedanceConfig()))
        self.assertIsNone(result.error)
        self.assertEqual(servo.topologies, [imp.SERVO_SWEEP_TOPOLOGY])
        self.assertEqual(servo.queries, 0)

        biasin = Asking({ch: 5e3 for ch in range(1, 9)})
        asyncio.run(imp.sweep(biasin, biasin_config()))
        self.assertEqual(biasin.queries, 1)
        last = biasin.topologies[-1]
        self.assertEqual((last.bias_sensp, last.bias_sensn), (0x40, 0x40))

    def test_the_topology_is_restored_on_the_way_out(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        asyncio.run(imp.sweep(session, biasin_config()))
        # Leaving CONFIG3 with the bias amplifier down and a channel wired to
        # BIASIN would silently corrupt every recording that followed.
        self.assertTrue(session.topologies[-1].is_acquisition())
        self.assertEqual(session.config3, proto.CONFIG3_DEFAULT)
        self.assertEqual(set(session.chnset.values()),
                         {proto.CHNSET_ACQUISITION})

    def test_the_topology_is_restored_even_when_a_command_is_rejected(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)},
                              fail_status=proto.LEADOFF_STATUS_TIMEOUT)
        result = asyncio.run(imp.sweep(session, biasin_config()))
        self.assertIsNotNone(result.error)
        self.assertEqual(session.config3, proto.CONFIG3_DEFAULT)
        self.assertEqual(set(session.chnset.values()),
                         {proto.CHNSET_ACQUISITION})

    def test_no_current_flows_while_the_topology_moves(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})

        class Recording(FakeSession):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.with_topology = []

            async def apply_leadoff(self, loff, sensp, sensn, config4,
                                    topology=None):
                if topology is not None:
                    self.with_topology.append((sensp, sensn))
                return await super().apply_leadoff(
                    loff, sensp, sensn, config4, topology=topology)

        session = Recording({ch: 5e3 for ch in range(1, 9)})
        asyncio.run(imp.sweep(session, biasin_config()))
        self.assertTrue(session.with_topology)
        # Every request that moves the return path withdraws the injection
        # first, so current never flows through a half-built configuration.
        self.assertEqual(set(session.with_topology), {(0x00, 0x00)})

    def test_injection_is_always_withdrawn(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        asyncio.run(imp.sweep(session, imp.ImpedanceConfig()))
        loff, sensp, sensn, config4 = session.applied[-1]
        self.assertEqual((sensp, sensn, config4), (0x00, 0x00, 0x00))
        self.assertEqual(loff, proto.LOFF_DEFAULT)

    def test_injection_is_withdrawn_even_when_the_board_rejects_a_command(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)},
                              fail_status=proto.LEADOFF_STATUS_TIMEOUT)
        result = asyncio.run(imp.sweep(session, imp.ImpedanceConfig()))
        self.assertIsNotNone(result.error)
        self.assertIn("not sampling", result.error)
        self.assertFalse(result.ready)
        self.assertEqual(session.applied[-1][1:], (0x00, 0x00, 0x00))

    def test_settle_samples_are_discarded(self):
        config = imp.ImpedanceConfig()
        captured = []

        class Counting(FakeSession):
            async def collect(self, n_samples):
                captured.append(n_samples)
                return await FakeSession.collect(self, n_samples)

        asyncio.run(imp.sweep(Counting({ch: 5e3 for ch in range(1, 9)}), config))
        expected = config.settle_samples + config.window_n
        self.assertTrue(all(n == expected for n in captured))
        # one baseline pass, 8 electrodes, one SRB2 reference pass
        self.assertEqual(len(captured), 10)


class FrameWriterTests(unittest.TestCase):
    class _Tty(io.StringIO):
        def isatty(self):
            return True

    def test_a_plain_stream_never_gets_escape_sequences(self):
        # Redirected to a file or a CI log, repainting would just leave
        # terminal control codes in the capture.
        buf = io.StringIO()
        writer = imp.FrameWriter(buf)
        writer.write("a\nb\nc")
        writer.write("x\ny")
        self.assertNotIn("\033", buf.getvalue())
        self.assertEqual(buf.getvalue(), "a\nb\nc\nx\ny\n")

    def test_a_tty_frame_is_repainted_over_the_previous_one(self):
        tty = self._Tty()
        writer = imp.FrameWriter(tty)
        writer.write("a\nb\nc")
        writer.write("x\ny\nz")
        out = tty.getvalue()
        self.assertIn("\033[3A", out)          # back to the top of frame 1
        self.assertEqual(out.count("\033[2K"), 6)

    def test_a_shorter_frame_erases_what_the_taller_one_left(self):
        tty = self._Tty()
        writer = imp.FrameWriter(tty)
        writer.write("a\nb\nc")
        tty.truncate(0), tty.seek(0)
        writer.write("x")
        out = tty.getvalue()
        # One line written, two stale lines cleared, then back up over them.
        self.assertEqual(out.count("\033[2K"), 3)
        self.assertTrue(out.endswith("\033[2A"))


class MonitorTests(unittest.TestCase):
    def _run(self, **kwargs):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)},
                              reference_ohm=9e3)
        frames = []
        rounds = asyncio.run(imp.monitor(
            [session], imp.ImpedanceConfig(
                channels=(1, 2), current_code=proto.LOFF_MAG_24NA),
            on_frame=lambda r, results, elapsed: frames.append((r, results)),
            **kwargs))
        return session, frames, rounds

    def test_it_repeats_for_the_requested_number_of_rounds(self):
        session, frames, rounds = self._run(rounds=3)
        self.assertEqual(rounds, 3)
        self.assertEqual([r for r, _ in frames], [1, 2, 3])
        for _, results in frames:
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].ready)

    def test_every_round_ends_with_the_injection_withdrawn(self):
        # A monitor left running for an hour must not leave current on the
        # electrodes after the last round.
        session, _, _ = self._run(rounds=3)
        self.assertEqual(session.applied[-1],
                         (proto.LOFF_DEFAULT, 0x00, 0x00, 0x00))
        injecting = [a for a in session.applied if a[1] or a[2]]
        # 3 rounds x (1 reference pass + 2 channel passes), nothing extra.
        self.assertEqual(len(injecting), 9)

    def test_should_stop_ends_the_loop_before_the_next_round(self):
        remaining = [2]

        def should_stop():
            if remaining[0] == 0:
                return True
            remaining[0] -= 1
            return False

        _, frames, rounds = self._run(should_stop=should_stop)
        self.assertEqual(rounds, 2)
        self.assertEqual(len(frames), 2)

    def test_the_frame_names_the_round(self):
        _, frames, _ = self._run(rounds=2)
        text = imp.render_monitor_frame(frames[-1][1], 2, 65.0)
        self.assertIn("round 2", text)
        self.assertIn("1m05s", text)
        self.assertIn("SRB2", text)

    def test_loading_frame_does_not_report_empty_measurements(self):
        result = imp.BoardResult(label="Fake", config_summary="cfg")
        text = imp.render_monitor_frame([result], 1, 0.0,
                                        "Refreshing [............]")
        self.assertIn("Refreshing", text)
        self.assertIn("Waiting for first completed sweep", text)
        self.assertNotIn("no measurements", text)


class BiasReturnTests(unittest.TestCase):
    """The bench check that decides whether BIAS really is the current return."""

    def _result(self, amplitudes, railed=()):
        board = imp.BoardResult(label="Fake", config_summary="")
        for label, amp in amplitudes.items():
            name = imp.REFERENCE_LABEL if label == imp.REFERENCE_LABEL else None
            channel = 1 if name else int(label)
            board.channels.append(imp.ChannelResult(
                channel=channel, impedance_ohm=1e4, amplitude_v=amp,
                amplitude_counts=0.0, railed=label in railed,
                verdict=imp.VERDICT_GOOD, name=name))
        return board

    def test_collapsing_readings_confirm_bias_is_the_return(self):
        attached = self._result({str(c): 90e-6 for c in range(1, 9)})
        removed = self._result({str(c): 2e-6 for c in range(1, 9)})
        out = imp.compare_bias_return(attached, removed)
        self.assertEqual(out["verdict"], imp.BIAS_RETURN_CONFIRMED)
        self.assertEqual(out["changed"], 8)

    def test_railing_without_bias_also_confirms_it(self):
        attached = self._result({str(c): 90e-6 for c in range(1, 9)})
        # Amplitude alone can look unchanged while the input is hard against the
        # rail, so railing counts as a change on its own.
        removed = self._result({str(c): 90e-6 for c in range(1, 9)},
                               railed={str(c) for c in range(1, 9)})
        out = imp.compare_bias_return(attached, removed)
        self.assertEqual(out["verdict"], imp.BIAS_RETURN_CONFIRMED)

    def test_unchanged_readings_refute_it(self):
        # This is the outcome that would mean the module's model is wrong.
        attached = self._result({str(c): 90e-6 for c in range(1, 9)})
        removed = self._result({str(c): 88e-6 for c in range(1, 9)})
        out = imp.compare_bias_return(attached, removed)
        self.assertEqual(out["verdict"], imp.BIAS_RETURN_REFUTED)
        self.assertIn("returning somewhere else", out["reason"])

    def test_a_split_result_is_inconclusive_rather_than_guessed(self):
        attached = self._result({str(c): 90e-6 for c in range(1, 9)})
        removed = self._result({"1": 2e-6, "2": 2e-6, "3": 88e-6, "4": 88e-6,
                                "5": 88e-6, "6": 88e-6, "7": 88e-6, "8": 88e-6})
        out = imp.compare_bias_return(attached, removed)
        self.assertEqual(out["verdict"], imp.BIAS_RETURN_INCONCLUSIVE)

    def test_a_row_railed_before_removal_is_not_counted(self):
        attached = self._result({"1": 90e-6, "2": 90e-6},
                                railed={"1"})
        removed = self._result({"1": 90e-6, "2": 2e-6})
        out = imp.compare_bias_return(attached, removed)
        self.assertEqual(out["compared"], 1)
        self.assertEqual(out["verdict"], imp.BIAS_RETURN_CONFIRMED)

    def test_only_rows_present_in_both_sweeps_are_compared(self):
        attached = self._result({"1": 90e-6, "2": 90e-6, "3": 90e-6})
        removed = self._result({"1": 2e-6, "2": 2e-6})
        out = imp.compare_bias_return(attached, removed)
        self.assertEqual([r["label"] for r in out["rows"]], ["1", "2"])

    def test_nothing_usable_is_reported_as_inconclusive(self):
        attached = self._result({"1": 0.0})
        removed = self._result({"1": 0.0})
        out = imp.compare_bias_return(attached, removed)
        self.assertEqual(out["verdict"], imp.BIAS_RETURN_INCONCLUSIVE)

    def test_the_report_names_the_verdict_and_every_row(self):
        attached = self._result({"1": 90e-6, imp.REFERENCE_LABEL: 80e-6})
        removed = self._result({"1": 2e-6, imp.REFERENCE_LABEL: 2e-6})
        text = imp.render_bias_return(
            imp.compare_bias_return(attached, removed), "board1")
        self.assertIn("board1", text)
        self.assertIn(imp.BIAS_RETURN_CONFIRMED, text)
        self.assertIn(imp.REFERENCE_LABEL, text)
        for line in text.splitlines():
            self.assertEqual(line, line.rstrip())


class RenderTests(unittest.TestCase):
    def test_table_lists_every_channel_and_a_verdict(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        table = imp.render_table(asyncio.run(imp.sweep(session)))
        for channel in range(1, 9):
            self.assertIn(f"\n  {channel:>4}  ", table)
        self.assertIn(f"\n  {imp.REFERENCE_LABEL:>4}  ", table)
        self.assertNotIn(f"\n  {imp.BIAS_LABEL:>4}  ", table)
        self.assertIn("9 GOOD", table)

    def test_no_trailing_whitespace(self):
        session = FakeSession({ch: 5e3 for ch in range(1, 9)})
        for line in imp.render_table(asyncio.run(imp.sweep(session))).splitlines():
            self.assertEqual(line, line.rstrip())

    def test_units_scale_with_magnitude(self):
        def fmt(ohms):
            return imp.ChannelResult(1, ohms, 0.0, 0.0, False,
                                     imp.VERDICT_GOOD).format_impedance()
        self.assertIn("kohm", fmt(5_000.0))
        self.assertIn("kohm", fmt(50_000.0))
        self.assertIn("Mohm", fmt(2_000_000.0))


if __name__ == "__main__":
    unittest.main()
