"""Tests for ads1299_binary_to_csv.py plot options: channels, custom filters, time window."""

import argparse
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import struct
import tempfile
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "ads1299_binary_to_csv.py"
SPEC = importlib.util.spec_from_file_location("ads1299_binary_to_csv", MODULE_PATH)
conv = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(conv)

try:
    import numpy as np
except ImportError:
    np = None
try:
    import scipy.signal  # noqa: F401
    HAVE_SCIPY = True
except ImportError:
    HAVE_SCIPY = False
try:
    import matplotlib
    matplotlib.use("Agg")
    HAVE_MPL = True
except ImportError:
    HAVE_MPL = False

FS = 250.0


def write_bin(path, channels, uptime0=100.0, anchor=1_700_000_000.0):
    """Header plus one record per row of `channels` (n x 8 ints), 4 ms apart, boot-relative."""
    with open(path, "wb") as f:
        f.write(struct.pack(conv.FILE_HEADER_FORMAT, conv.FILE_HEADER_MAGIC, 1,
                            uptime0, anchor, uptime0, b"\x00" * 7))
        for i, row in enumerate(channels):
            body = struct.pack("<dI8i", uptime0 + i / FS, i // 20, *[int(v) for v in row])
            f.write(body + bytes([conv.calculate_crc8(body)]))


def run_main(argv):
    """main() with argv; returns (exit_code, stdout+stderr)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            code = conv.main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue()


class ParseChannelsTest(unittest.TestCase):
    def test_list_and_range(self):
        self.assertEqual(conv.parse_channels("2,6,8"), [2, 6, 8])
        self.assertEqual(conv.parse_channels("1-3,8"), [1, 2, 3, 8])
        self.assertEqual(conv.parse_channels("8,2,2"), [2, 8])

    def test_rejects_out_of_range_and_garbage(self):
        for bad in ("0", "9", "1-9", "a", ""):
            with self.assertRaises(argparse.ArgumentTypeError, msg=bad):
                conv.parse_channels(bad)


class ArgumentValidationTest(unittest.TestCase):
    def test_plot_options_need_plot(self):
        code, out = run_main(["x.bin", "--channels", "2"])
        self.assertEqual(code, 2)
        self.assertIn("--plot", out)

    def test_bad_band(self):
        for band in (["10", "1"], ["0", "0"], ["-1", "10"]):
            code, _ = run_main(["x.bin", "--plot-only", "--band", *band])
            self.assertEqual(code, 2, band)

    def test_filter_and_band_are_exclusive(self):
        code, _ = run_main(["x.bin", "--plot-only", "--filter", "--band", "1", "40"])
        self.assertEqual(code, 2)

    def test_zero_phase_needs_a_filter(self):
        code, _ = run_main(["x.bin", "--plot-only", "--zero-phase"])
        self.assertEqual(code, 2)

    def test_tmin_below_tmax(self):
        code, _ = run_main(["x.bin", "--plot-only", "--tmin", "5", "--tmax", "5"])
        self.assertEqual(code, 2)


@unittest.skipIf(np is None, "numpy not installed")
class ReadRecordsNpTest(unittest.TestCase):
    def test_matches_struct_reader(self):
        rows = [[i * 10 + c for c in range(8)] for i in range(50)]
        rows[3][1] = -2**23
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "A1299_00.bin")
            write_bin(path, rows)
            hdr, ts_raw, ts_unix, counts, synced = conv.read_records_np(path)
            hdr2, ts2, tsu2, ch2, _, synced2 = conv.read_records(path)
        self.assertEqual(counts.shape, (50, 8))
        np.testing.assert_array_equal(counts, np.array(ch2))
        np.testing.assert_allclose(ts_raw, ts2)
        np.testing.assert_allclose(ts_unix, tsu2)
        self.assertEqual(synced, synced2)


@unittest.skipUnless(np is not None and HAVE_SCIPY, "numpy/scipy not installed")
class CustomFilterTest(unittest.TestCase):
    t = None

    def setUp(self):
        self.t = np.arange(int(20 * FS)) / FS

    def test_zero_phase_keeps_timing_causal_lags(self):
        x = np.sin(2 * np.pi * 2.0 * self.t)
        mid = slice(int(5 * FS), int(15 * FS))

        def lag_ms(y):
            lags = np.arange(-50, 51)
            cc = [np.dot(x[mid], np.roll(y, -L)[mid]) for L in lags]
            return lags[int(np.argmax(cc))] / FS * 1e3

        for band in ((0.5, 10), (0, 10)):
            zp = conv.apply_custom_filters([x], FS, band=band, zero_phase=True)[0]
            self.assertEqual(lag_ms(zp), 0.0, band)
        # Causal filters shift timing; the sign depends on frequency: a band-pass
        # leads below its centre (2 Hz < sqrt(0.5*10)), a low-pass always lags.
        ca_bp = conv.apply_custom_filters([x], FS, band=(0.5, 10), zero_phase=False)[0]
        ca_lp = conv.apply_custom_filters([x], FS, band=(0, 10), zero_phase=False)[0]
        self.assertNotEqual(lag_ms(ca_bp), 0.0)
        self.assertGreater(lag_ms(ca_lp), 0.0)

    def test_notch_removes_mains_keeps_signal(self):
        sig = np.sin(2 * np.pi * 10.0 * self.t)
        x = sig + np.sin(2 * np.pi * 50.0 * self.t)
        y = conv.apply_custom_filters([x], FS, notches=[50], zero_phase=True)[0]
        mid = slice(int(2 * FS), int(18 * FS))
        self.assertLess(np.std(y[mid] - sig[mid]), 0.05)

    def test_lowpass_keeps_dc_highpass_has_no_startup_transient(self):
        x = -170_000.0 + 50.0 * np.sin(2 * np.pi * 5.0 * self.t)   # µV, big electrode offset
        lp = conv.apply_custom_filters([x], FS, band=(0, 20))[0]
        self.assertAlmostEqual(np.median(lp), -170_000.0, delta=5.0)
        hp = conv.apply_custom_filters([x], FS, band=(1, 0))[0]
        self.assertLess(np.max(np.abs(hp)), 200.0)

    def test_legacy_chain_zero_phase_runs(self):
        x = list(-170_000.0 + 20.0 * np.sin(2 * np.pi * 10.0 * self.t))
        y = np.array(conv.apply_eeg_filters([x], FS, zero_phase=True)[0])
        self.assertEqual(len(y), len(x))
        self.assertLess(np.max(np.abs(y)), 200.0)


@unittest.skipUnless(np is not None and HAVE_SCIPY and HAVE_MPL, "numpy/scipy/matplotlib not installed")
class PlotSmokeTest(unittest.TestCase):
    def test_channels_window_filter_and_saturation(self):
        import matplotlib.pyplot as plt
        n = int(30 * FS)
        rows = np.zeros((n, 8), dtype=np.int64)
        rows[:, 0] = -2**23                                   # pinned channel
        rows[:, 1] = (2000 * np.sin(np.arange(n) / FS * 2 * np.pi * 3)).astype(int)
        rows[: n // 3, 7] = -2**23                            # saturated, then recovers
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "A1299_00.bin")
            write_bin(path, rows)
            code, out = run_main([path, "--plot-only", "--uv", "--channels", "1,2,8",
                                  "--band", "0.1", "10", "--notch", "50",
                                  "--zero-phase", "--tmin", "5", "--tmax", "20"])
            self.assertIn(code, (0, None))
            fig = plt.gcf()
            self.assertEqual(len(fig.axes), 3)
            texts = [t.get_text() for ax in fig.axes for t in ax.texts]
            self.assertTrue(any("saturated 100.0%" in s for s in texts), texts)
            self.assertIn("BP 0.1–10 Hz", fig._suptitle.get_text())
            plt.close("all")

            code, out = run_main([path, "--plot-only", "--tmin", "100"])
            self.assertIn("No samples", out)
            plt.close("all")


@unittest.skipUnless(np is not None and HAVE_MPL, "numpy/matplotlib not installed")
class TimeNavigationTest(unittest.TestCase):
    """Zooming redraws at full resolution; drag / wheel / double-click move the time axis."""

    def setUp(self):
        import matplotlib.pyplot as plt
        from matplotlib.backend_bases import MouseEvent
        self.plt, self.MouseEvent = plt, MouseEvent
        n = int(100 * FS)                                     # 25000 > MAX_PLOT_SAMPLES
        rows = np.zeros((n, 8), dtype=np.int64)
        rows[:, 1] = (1000 * np.sin(np.arange(n) / FS * 2 * np.pi)).astype(int)
        rows[12345, 1] = 3_000_000                            # one-sample spike
        self.tmp = tempfile.TemporaryDirectory()
        path = os.path.join(self.tmp.name, "A1299_00.bin")
        write_bin(path, rows)
        run_main([path, "--plot-only", "--channels", "1,2"])
        self.fig = plt.gcf()
        self.axes = self.fig.axes
        self.line = self.axes[1].lines[0]

    def tearDown(self):
        self.plt.close("all")
        self.tmp.cleanup()

    def send(self, name, xdata, **kw):
        ax = self.axes[1]
        x, y = ax.transData.transform((xdata, np.mean(ax.get_ylim())))
        event = self.MouseEvent(name, self.fig.canvas, x, y, **kw)
        self.fig.canvas.callbacks.process(name, event)

    def test_zoomed_out_envelope_keeps_spike(self):
        self.assertLessEqual(len(self.line.get_xdata()), conv.MAX_PLOT_SAMPLES)
        self.assertEqual(np.max(self.line.get_ydata()), 3_000_000)

    def test_zoom_in_shows_every_sample_on_every_panel(self):
        self.axes[0].set_xlim(10.0, 11.0)
        for ax in self.axes:
            xd = np.asarray(ax.lines[0].get_xdata())
            self.assertAlmostEqual(np.median(np.diff(xd)), 1 / FS, places=6)
            self.assertGreaterEqual(len(xd), int(FS))

    def test_wheel_zooms_around_cursor(self):
        x0, x1 = self.axes[0].get_xlim()
        self.send("scroll_event", 40.0, step=1)
        n0, n1 = self.axes[0].get_xlim()
        self.assertAlmostEqual(n1 - n0, 0.8 * (x1 - x0), places=6)
        self.assertAlmostEqual((40.0 - n0) / (n1 - n0), (40.0 - x0) / (x1 - x0), places=6)

    def test_drag_pans_and_double_click_restores(self):
        self.axes[0].set_xlim(40.0, 50.0)
        self.send("button_press_event", 45.0, button=1)
        self.send("motion_notify_event", 46.0)
        self.send("button_release_event", 46.0, button=1)
        n0, n1 = self.axes[0].get_xlim()
        # dragged right -> earlier time; events carry whole pixels (~10 ms here)
        self.assertAlmostEqual(n0, 39.0, delta=0.03)
        self.assertAlmostEqual(n1, 49.0, delta=0.03)
        self.send("button_press_event", 45.0, button=1, dblclick=True)
        d0, d1 = self.axes[0].get_xlim()
        self.assertAlmostEqual(d0, 0.0, places=6)
        self.assertAlmostEqual(d1, (25000 - 1) / FS, places=6)


if __name__ == "__main__":
    unittest.main()
