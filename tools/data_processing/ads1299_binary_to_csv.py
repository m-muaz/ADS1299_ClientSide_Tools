#!/usr/bin/env python3
"""
ADS1299 Binary to CSV Converter + Plotter

Binary file layout (new format, written since session-header PR):
  [ADS1299_FileHeader, 36 bytes]
  [ADS1299_Record, 45 bytes] × N

ADS1299_FileHeader (packed):
  uint32  magic            -- 0x41443132 ("AD12")
  uint8   version          -- 1
  double  boot_uptime_s    -- esp_timer seconds when file was opened
  double  unix_time_at_sync -- Unix time received via CMD_SET_TIME (0 = never synced)
  double  uptime_at_sync   -- esp_timer seconds when CMD_SET_TIME was received (0 = never)
  uint8[7] reserved

ADS1299_Record (packed):
  double   timestamp   -- esp_timer seconds + time_offset (absolute if synced, boot-relative if not)
  uint32   counter
  int32[8] channels
  uint8    crc8        -- CRC-8(poly=0x07) over first 44 bytes

Old files (no header) are detected automatically and processed without timestamp correction.

Usage:
    python ads1299_binary_to_csv.py input.bin
    python ads1299_binary_to_csv.py input.bin -o output.csv
    python ads1299_binary_to_csv.py input.bin --plot
    python ads1299_binary_to_csv.py input.bin --plot --uv
    python ads1299_binary_to_csv.py input.bin --plot --filter
    python ads1299_binary_to_csv.py input.bin --plot-only --filter --uv
    python ads1299_binary_to_csv.py *.bin

    # Pick channels, a custom band and notch, zero-phase, and a time window:
    python ads1299_binary_to_csv.py input.bin --plot-only --uv --channels 2,6,8 \
        --band 0.1 10 --notch 50 --zero-phase --tmin 60 --tmax 90
"""

import struct
import sys
import os
from datetime import datetime, timezone
import argparse

FILE_HEADER_MAGIC   = 0x41443132  # "AD12"
FILE_HEADER_SIZE    = 36          # sizeof(ADS1299_FileHeader)
FILE_HEADER_FORMAT  = '<IBddd7s'  # magic(I) version(B) boot_uptime(d) unix_sync(d) uptime_sync(d) reserved(7s)

RECORD_SIZE   = 45
RECORD_FORMAT = '<dI8iB'  # timestamp(d) counter(I) channels(8i) crc8(B)
NUM_CHANNELS  = 8

# ADS1299 voltage conversion (matches ble_data_provider.py)
VREF = 4.5
GAIN = 24
LSB_TO_UV = (2 * VREF / GAIN) / (2**24) * 1e6  # ~0.02235 µV per LSB

# Maximum samples to render per channel; decimates for large files to keep plot responsive
MAX_PLOT_SAMPLES = 20_000

# EEG filter chain parameters
FILTER_ORDER        = 4
BANDPASS_LOW_HZ     = 0.1    # high-pass corner
BANDPASS_HIGH_HZ    = 120.0  # low-pass corner (< Nyquist of 125 Hz at 250 Hz fs)
NOTCH_50_HZ         = 50.0
NOTCH_60_HZ         = 60.0
NOTCH_BW_HZ         = 1.0    # bandwidth for both notches  →  Q = f0 / BW
DISPLAY_LOW_HZ      = 5.0    # final bandpass for the displayed time-domain signal
DISPLAY_HIGH_HZ     = 50.0


ADS1299_DEFAULT_FS = 250.0  # Hz — matches sdkconfig sample rate

# The ADC saturates at +0x7FFFFF / -0x800000; with gain 24 that is ±187.5 mV.
ADC_RAIL = 2**23 - 1


def _estimate_fs(ts_raw):
    if len(ts_raw) < 2:
        return ADS1299_DEFAULT_FS
    duration = ts_raw[-1] - ts_raw[0]
    if duration <= 0:
        return ADS1299_DEFAULT_FS
    fs = (len(ts_raw) - 1) / duration
    # Guard against implausible estimates (e.g. all-zero or unix-epoch timestamps
    # causing a near-zero or astronomically large result)
    if not (10.0 <= fs <= 10000.0):
        print(f"  [filter] fs estimate {fs:.3f} Hz is implausible; defaulting to {ADS1299_DEFAULT_FS} Hz")
        return ADS1299_DEFAULT_FS
    return fs


def apply_eeg_filters(ch_data_raw, fs, override_fs=None, zero_phase=False):
    """
    Filter chain applied to each channel (list of int/float values):
      1. Bandpass 0.1–120 Hz  (4th-order Butterworth)
      2. Notch  50 Hz, Q=50   (iirnotch)
      3. Notch  60 Hz, Q=60   (iirnotch)
      4. Bandpass 5–50 Hz     (4th-order Butterworth) for display

    Causal (forward-only) filtering, the default, matches OpenBCI's real-time
    pipeline and prevents end-of-session artefacts from bleeding backward
    through filtfilt. Trade-off: a frequency-dependent phase shift that moves
    events in time (later, or earlier below a band-pass centre). Pass
    zero_phase=True to filter forward and backward instead, which is what you
    want when lining EXG up with video or event times.

    Each channel is offset by its first sample first, so a large electrode DC
    offset does not kick off a long high-pass transient at the start.

    Returns a list of lists (one per channel) with the same length as input.
    Requires scipy >= 1.0.
    """
    try:
        import numpy as np
        from scipy.signal import butter, sosfilt, sosfiltfilt, iirnotch, lfilter, filtfilt
    except ImportError:
        print("scipy and numpy are required for filtering: pip install scipy numpy")
        return ch_data_raw

    nyq = fs / 2.0
    n_samples = len(ch_data_raw[0]) if ch_data_raw else 0
    if n_samples < 50:
        print(f"  [filter] Too few samples ({n_samples}) to filter reliably — skipping.")
        return ch_data_raw

    # Design filters once, apply to every channel.
    # Clamp high corners to 99.9 % of Nyquist so filters stay valid when fs < 240 Hz.
    high_bp1 = min(BANDPASS_HIGH_HZ, nyq * 0.999)
    high_bp2 = min(DISPLAY_HIGH_HZ,  nyq * 0.999)
    sos_bp1 = butter(FILTER_ORDER,
                     [BANDPASS_LOW_HZ / nyq, high_bp1 / nyq],
                     btype='band', output='sos')
    b50, a50 = iirnotch(NOTCH_50_HZ, NOTCH_50_HZ / NOTCH_BW_HZ, fs)
    b60, a60 = iirnotch(NOTCH_60_HZ, NOTCH_60_HZ / NOTCH_BW_HZ, fs)
    sos_bp2 = butter(FILTER_ORDER,
                     [DISPLAY_LOW_HZ / nyq, high_bp2 / nyq],
                     btype='band', output='sos')

    run_sos = sosfiltfilt if zero_phase else sosfilt
    run_ba = filtfilt if zero_phase else lfilter

    filtered = []
    for ch in ch_data_raw:
        x = np.array(ch, dtype=np.float64)
        x = x - x[0]
        x = run_sos(sos_bp1, x)
        x = run_ba(b50, a50, x)
        x = run_ba(b60, a60, x)
        x = run_sos(sos_bp2, x)
        filtered.append(x.tolist())

    return filtered


def describe_band(band):
    """'BP 0.1–10 Hz', 'HP 1 Hz' or 'LP 10 Hz' for a (low, high) pair; 0 = that side off."""
    low, high = band
    if low > 0 and high > 0:
        return f"BP {low:g}–{high:g} Hz"
    if low > 0:
        return f"HP {low:g} Hz"
    return f"LP {high:g} Hz"


def apply_custom_filters(ch_data, fs, band=None, notches=(), zero_phase=False):
    """
    User-chosen chain for --band / --notch: an optional Butterworth band-,
    high- or low-pass (order FILTER_ORDER), then one iirnotch per frequency
    (bandwidth NOTCH_BW_HZ, as in the fixed chain).

    band is (low, high) in Hz; low <= 0 gives a low-pass, high <= 0 a
    high-pass. Each channel is offset by its first sample before filtering so
    the electrode DC level (often > 100 mV on this board) does not start a
    long transient; when there is no high-pass the offset is added back, so the
    absolute level -- and with it the distance to full scale -- stays visible.

    Returns a list of numpy arrays. Requires scipy.
    """
    import numpy as np
    from scipy.signal import butter, sosfilt, sosfiltfilt, iirnotch, lfilter, filtfilt

    nyq = fs / 2.0
    sos = None
    has_highpass = False
    if band is not None:
        low, high = band
        if high > 0 and high >= nyq:
            print(f"  [filter] high corner {high:g} Hz is at/above Nyquist ({nyq:.1f} Hz); "
                  f"using {nyq * 0.999:.1f} Hz")
            high = nyq * 0.999
        if low > 0 and high > 0:
            sos = butter(FILTER_ORDER, [low, high], btype='bandpass', fs=fs, output='sos')
        elif low > 0:
            sos = butter(FILTER_ORDER, low, btype='highpass', fs=fs, output='sos')
        elif high > 0:
            sos = butter(FILTER_ORDER, high, btype='lowpass', fs=fs, output='sos')
        has_highpass = low > 0

    notch_ba = []
    for f0 in notches or ():
        if f0 >= nyq:
            print(f"  [filter] notch {f0:g} Hz is at/above Nyquist ({nyq:.1f} Hz); skipped")
            continue
        notch_ba.append(iirnotch(f0, f0 / NOTCH_BW_HZ, fs))

    run_sos = sosfiltfilt if zero_phase else sosfilt
    run_ba = filtfilt if zero_phase else lfilter

    out = []
    for ch in ch_data:
        x = np.asarray(ch, dtype=np.float64)
        if len(x) == 0:
            out.append(x)
            continue
        x0 = x[0]
        x = x - x0
        if sos is not None:
            x = run_sos(sos, x)
        for b, a in notch_ba:
            x = run_ba(b, a, x)
        if not has_highpass:
            x = x + x0
        out.append(x)
    return out


def calculate_crc8(data: bytes) -> int:
    crc = 0x00
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = (crc << 1) ^ 0x07
            else:
                crc <<= 1
            crc &= 0xFF
    return crc


def read_file_header(infile):
    """Try to read and validate the session header. Returns (header_dict, data_offset)."""
    raw = infile.read(FILE_HEADER_SIZE)
    if len(raw) < FILE_HEADER_SIZE:
        return None, 0

    magic = struct.unpack_from('<I', raw, 0)[0]
    if magic != FILE_HEADER_MAGIC:
        return None, 0

    magic, version, boot_uptime_s, unix_time_at_sync, uptime_at_sync, _ = struct.unpack(FILE_HEADER_FORMAT, raw)
    return {
        'version':           version,
        'boot_uptime_s':     boot_uptime_s,
        'unix_time_at_sync': unix_time_at_sync,
        'uptime_at_sync':    uptime_at_sync,
        'synced':            unix_time_at_sync != 0.0,
    }, FILE_HEADER_SIZE


def read_records(input_file):
    """
    Read all records from a .bin file.
    Returns (header_or_None, timestamps_raw, timestamps_unix, channels_2d, time_correction, synced).
    channels_2d shape: (n_samples, 8).
    """
    file_size = os.path.getsize(input_file)
    with open(input_file, 'rb') as f:
        header, data_offset = read_file_header(f)
        if header is None:
            f.seek(0)
            data_offset = 0
            time_correction = 0.0
            synced = False
        else:
            synced = header['synced']
            time_correction = (header['unix_time_at_sync'] - header['uptime_at_sync']) if synced else 0.0

        data_bytes = file_size - data_offset
        n_records = data_bytes // RECORD_SIZE

        ts_raw_list   = []
        ts_unix_list  = []
        channels_list = []

        for _ in range(n_records):
            raw = f.read(RECORD_SIZE)
            if len(raw) != RECORD_SIZE:
                break
            unpacked = struct.unpack(RECORD_FORMAT, raw)
            ts_raw    = unpacked[0]
            channels  = list(unpacked[2:10])
            ts_unix   = ts_raw + time_correction

            ts_raw_list.append(ts_raw)
            ts_unix_list.append(ts_unix)
            channels_list.append(channels)

    return header, ts_raw_list, ts_unix_list, channels_list, time_correction, synced


def read_records_np(input_file):
    """
    numpy version of read_records() for plotting (one frombuffer instead of a
    struct.unpack per record). Returns (header_or_None, ts_raw, ts_unix,
    counts, synced); counts has shape (n_samples, 8). CRCs are not checked.
    """
    import numpy as np

    with open(input_file, 'rb') as f:
        header, data_offset = read_file_header(f)
        f.seek(data_offset)
        body = f.read()

    synced = bool(header and header['synced'])
    time_correction = (header['unix_time_at_sync'] - header['uptime_at_sync']) if synced else 0.0

    record = np.dtype([('ts', '<f8'), ('counter', '<u4'),
                       ('ch', '<i4', (NUM_CHANNELS,)), ('crc', 'u1')])
    assert record.itemsize == RECORD_SIZE
    n = len(body) // RECORD_SIZE
    rec = np.frombuffer(body[:n * RECORD_SIZE], dtype=record)
    ts_raw = rec['ts'].astype(np.float64)
    return header, ts_raw, ts_raw + time_correction, rec['ch'].astype(np.int64), synced


def _true_runs(mask):
    """(start, stop) index pairs, stop exclusive, of the True runs in a 1-D bool array."""
    import numpy as np
    edges = np.diff(np.concatenate(([0], mask.astype(np.int8), [0])))
    return list(zip(np.nonzero(edges == 1)[0], np.nonzero(edges == -1)[0]))


def plot_file(input_file, to_uv=False, apply_filter=False, fs_override=None,
              channels=None, band=None, notches=None, zero_phase=False,
              tmin=None, tmax=None):
    """
    Plot channels from a .bin file in stacked subplots.

    channels: 1-based channel numbers (default all 8).
    apply_filter: the fixed EEG chain (see apply_eeg_filters).
    band / notches: a custom chain instead (see apply_custom_filters).
    zero_phase: filter forward and backward, no phase shift.
    tmin / tmax: seconds after the first sample. Filtering runs on the whole
        recording before the crop, so the window does not open on a transient.

    Saturated samples (code ±2^23) are shaded red. After a high-pass a
    saturated channel would otherwise look like a quiet flat line near zero.
    """
    try:
        import numpy as np
        import matplotlib.pyplot as plt
        import matplotlib.ticker as ticker
    except ImportError:
        print("numpy and matplotlib are required for plotting: pip install numpy matplotlib")
        return

    channels = list(channels) if channels else list(range(1, NUM_CHANNELS + 1))
    custom = band is not None or bool(notches)

    print(f"\nPlotting: {input_file}")
    header, ts_raw, ts_unix, counts, synced = read_records_np(input_file)

    n = len(ts_raw)
    if n == 0:
        print("  No records to plot.")
        return

    # Time axis: seconds from first sample
    t0 = ts_raw[0]
    t_rel = ts_raw - t0

    raw = counts[:, [c - 1 for c in channels]]
    railed = np.abs(raw) >= ADC_RAIL

    # Convert to µV before filtering so filter operates in physical units
    ch_data = [raw[:, j].astype(np.float64) for j in range(len(channels))]
    if to_uv:
        ch_data = [x * LSB_TO_UV for x in ch_data]
        unit = "µV"
    else:
        unit = "raw ADC counts"

    filter_note = ""
    if apply_filter or custom:
        fs = fs_override if fs_override else _estimate_fs(ts_raw)
        phase = "zero-phase" if zero_phase else "causal"
        if custom:
            try:
                import scipy.signal  # noqa: F401
            except ImportError:
                raise SystemExit("scipy is required for --band/--notch: pip install scipy")
            parts = []
            if band is not None:
                parts.append(describe_band(band))
            if notches:
                parts.append("notch " + "/".join(f"{f:g}" for f in notches) + " Hz")
            filter_note = f"  |  {', '.join(parts)}, {phase}"
            print(f"  Applying {', '.join(parts)}  ({phase}, fs={fs:.1f} Hz)")
            ch_data = apply_custom_filters(ch_data, fs, band, notches or (), zero_phase)
        else:
            print(f"  Applying EEG filter chain  ({phase}, fs={fs:.1f} Hz): "
                  f"BP {BANDPASS_LOW_HZ}–{BANDPASS_HIGH_HZ} Hz → "
                  f"notch {NOTCH_50_HZ}/{NOTCH_60_HZ} Hz → "
                  f"display BP {DISPLAY_LOW_HZ}–{DISPLAY_HIGH_HZ} Hz")
            ch_data = apply_eeg_filters(ch_data, fs, zero_phase=zero_phase)
            filter_note = (f"  |  BP {BANDPASS_LOW_HZ}–{BANDPASS_HIGH_HZ} Hz, "
                           f"notch {NOTCH_50_HZ}/{NOTCH_60_HZ} Hz, "
                           f"disp {DISPLAY_LOW_HZ}–{DISPLAY_HIGH_HZ} Hz, {phase}")
        ch_data = [np.asarray(x, dtype=np.float64) for x in ch_data]

    # Crop to the requested window (after filtering)
    lo_t = t_rel[0] if tmin is None else tmin
    hi_t = t_rel[-1] if tmax is None else tmax
    win = (t_rel >= lo_t) & (t_rel <= hi_t)
    if not win.any():
        print(f"  No samples between {lo_t:g} s and {hi_t:g} s "
              f"(recording is {t_rel[-1]:.1f} s long).")
        return
    t_win = t_rel[win]
    data_win = [x[win] for x in ch_data]
    railed_win = railed[win]
    n_win = len(t_win)

    # Build title info
    duration = t_rel[-1]
    window_note = ""
    if tmin is not None or tmax is not None:
        window_note = f"  |  window {t_win[0]:.1f}–{t_win[-1]:.1f} s"
    if synced and header:
        start_dt = datetime.fromtimestamp(ts_unix[0], tz=timezone.utc)
        title = (f"{os.path.basename(input_file)}  |  "
                 f"{start_dt.strftime('%Y-%m-%d %H:%M:%S UTC')}  |  "
                 f"{duration:.1f}s  |  {n} samples{window_note}{filter_note}  |  {unit}")
    else:
        title = (f"{os.path.basename(input_file)}  |  boot-relative timestamps  |  "
                 f"{duration:.1f}s  |  {n} samples{window_note}{filter_note}  |  {unit}")
    if n_win > MAX_PLOT_SAMPLES:
        title += "  (min/max envelope until zoomed in)"

    k = len(channels)
    fig, axes = plt.subplots(k, 1, figsize=(14, 1.5 + 1.1 * k), sharex=True, squeeze=False)
    axes = axes[:, 0]
    fig.suptitle(title, fontsize=9)

    colors = plt.rcParams['axes.prop_cycle'].by_key()['color']

    lines = []
    for j, (ax, ch_num) in enumerate(zip(axes, channels)):
        y = data_win[j]
        # Data is filled in by _add_time_navigation for whatever span is visible.
        line, = ax.plot([], [], linewidth=0.6,
                        color=colors[(ch_num - 1) % len(colors)], rasterized=True)
        lines.append(line)
        ax.set_ylabel(f"CH{ch_num}", fontsize=8, rotation=0, labelpad=28, va='center')
        ax.yaxis.set_major_formatter(ticker.FormatStrFormatter('%.0f'))
        ax.tick_params(labelsize=7)
        ax.grid(True, linestyle='--', linewidth=0.3, alpha=0.5)
        # Robust per-channel y-limits using IQR so large artefacts (electrode
        # removal, filtfilt ringing) don't collapse the EEG signal to a flat line.
        # median ± 5×IQR keeps typical EEG visible while ignoring extremes.
        # A flat channel sitting at a large level (e.g. pinned at full scale)
        # gets ±1 % of that level so the tick labels stay readable.
        med = np.median(y)
        q25, q75 = np.percentile(y, [25, 75])
        half = max((q75 - q25) * 5.0, abs(med) * 0.01, 1.0)
        lo, hi = med - half, med + half
        if not filter_note:
            # Unfiltered values cannot go past the ADC rails; don't show that space.
            rail = ADC_RAIL * (LSB_TO_UV if to_uv else 1.0) * 1.02
            lo, hi = max(lo, -rail), min(hi, rail)
        ax.set_ylim(lo, hi)

        # Shade saturated stretches and say how much of the window they cover
        sat = railed_win[:, j]
        if sat.any():
            for a, b in _true_runs(sat):
                ax.axvspan(t_win[a], t_win[b - 1], color='red', alpha=0.12, linewidth=0)
            ax.text(0.995, 0.92, f"saturated {100 * sat.mean():.1f}%",
                    transform=ax.transAxes, ha='right', va='top', fontsize=7, color='darkred')

        # Mark sync event time on all panels
        if synced and header and header['uptime_at_sync'] > 0:
            sync_rel = header['uptime_at_sync'] - t0
            if t_win[0] <= sync_rel <= t_win[-1]:
                ax.axvline(sync_rel, color='red', linewidth=0.8, linestyle=':', alpha=0.7,
                           label='BLE sync' if j == 0 else None)
                if j == 0:
                    ax.legend(fontsize=7, loc='upper left')

    axes[-1].set_xlabel("Time from recording start (s)", fontsize=8)
    _add_time_navigation(fig, list(axes), lines, t_win, data_win)
    plt.tight_layout(rect=[0, 0, 1, 0.97])
    print("  Mouse: drag = pan time, wheel = zoom time, double-click = whole window "
          "(toolbar pan/zoom and 'h' still work)")
    plt.show()


def _visible_trace(t, y_list, x0, x1, max_points=MAX_PLOT_SAMPLES):
    """
    The samples in [x0, x1] (plus one on each side, so lines reach the edges)
    for every channel. Above max_points, each bin is reduced to its min and
    max, so spikes and saturation stay visible however far you zoom out.
    """
    import numpy as np
    i0 = max(int(np.searchsorted(t, x0, side='left')) - 1, 0)
    i1 = min(int(np.searchsorted(t, x1, side='right')) + 1, len(t))
    ts = t[i0:i1]
    n = len(ts)
    if n <= max_points:
        return ts, [y[i0:i1] for y in y_list]
    nb = max_points // 2
    edges = np.linspace(0, n, nb + 1).astype(np.int64)
    starts = edges[:-1]
    tx = np.empty(2 * nb)
    tx[0::2] = ts[starts]
    tx[1::2] = ts[edges[1:] - 1]
    out = []
    for y in y_list:
        seg = y[i0:i1]
        yy = np.empty(2 * nb)
        yy[0::2] = np.minimum.reduceat(seg, starts)
        yy[1::2] = np.maximum.reduceat(seg, starts)
        out.append(yy)
    return tx, out


def _add_time_navigation(fig, axes, lines, t, y_list):
    """
    MATLAB-style time navigation on top of the matplotlib toolbar: drag pans
    time, the wheel zooms time around the cursor, double-click shows the whole
    window. Whenever the time span changes -- by mouse, toolbar or code -- the
    visible part is redrawn from the full-resolution data, so zooming in
    shows every sample. The axes share x, so axes[0] stands for all of them.
    """
    full = (float(t[0]), float(t[-1]))
    if full[1] <= full[0]:
        full = (full[0] - 0.5, full[0] + 0.5)
    min_span = 10.0 * (full[1] - full[0]) / max(len(t) - 1, 1)   # ~10 samples
    ax0 = axes[0]

    def refresh(_ax=None):
        x0, x1 = ax0.get_xlim()
        tx, ys = _visible_trace(t, y_list, x0, x1)
        for line, yy in zip(lines, ys):
            line.set_data(tx, yy)
        fig.canvas.draw_idle()

    def toolbar_idle():
        toolbar = getattr(fig.canvas, 'toolbar', None)
        return toolbar is None or not toolbar.mode

    def push_history():
        toolbar = getattr(fig.canvas, 'toolbar', None)
        if toolbar is not None:
            toolbar.push_current()   # so the toolbar's back arrow undoes it

    def set_view(x0, x1):
        if x1 - x0 < min_span:
            mid = (x0 + x1) / 2
            x0, x1 = mid - min_span / 2, mid + min_span / 2
        ax0.set_xlim(x0, x1)

    def on_scroll(event):
        if event.inaxes not in axes or event.xdata is None:
            return
        push_history()
        factor = 0.8 ** event.step           # wheel up (step > 0) zooms in
        x0, x1 = ax0.get_xlim()
        x = event.xdata
        set_view(x - (x - x0) * factor, x + (x1 - x) * factor)

    drag = {}

    def on_press(event):
        if event.inaxes not in axes or event.button != 1 or not toolbar_idle():
            return
        if event.dblclick:
            drag.clear()
            push_history()
            ax0.set_xlim(*full)
            return
        drag.update(x=event.x, lim=ax0.get_xlim(), width=event.inaxes.bbox.width,
                    pushed=False)

    def on_motion(event):
        if not drag or event.x is None:
            return
        if not drag['pushed']:
            push_history()
            drag['pushed'] = True
        x0, x1 = drag['lim']
        shift = (event.x - drag['x']) * (x1 - x0) / drag['width']
        ax0.set_xlim(x0 - shift, x1 - shift)

    def on_release(event):
        drag.clear()

    ax0.set_xlim(*full)
    ax0.callbacks.connect('xlim_changed', refresh)
    fig.canvas.mpl_connect('scroll_event', on_scroll)
    fig.canvas.mpl_connect('button_press_event', on_press)
    fig.canvas.mpl_connect('motion_notify_event', on_motion)
    fig.canvas.mpl_connect('button_release_event', on_release)
    refresh()


class ADS1299BinaryConverter:
    def __init__(self, verbose=False):
        self.verbose = verbose
        self.total_records = 0
        self.converted_records = 0
        self.error_records = 0
        self.crc_errors = 0

    def convert_file(self, input_file, output_file):
        if not os.path.exists(input_file):
            print(f"Error: Input file '{input_file}' not found.")
            return False

        file_size = os.path.getsize(input_file)

        try:
            with open(input_file, 'rb') as infile, \
                 open(output_file, 'w', newline='', encoding='utf-8') as outfile:

                header, data_offset = read_file_header(infile)
                if header is None:
                    infile.seek(0)
                    data_offset = 0
                    print("  [!] No session header found — treating file as legacy format (timestamps are boot-relative).")
                    time_correction = 0.0
                    synced = False
                else:
                    synced = header['synced']
                    if synced:
                        time_correction = header['unix_time_at_sync'] - header['uptime_at_sync']
                        sync_dt = datetime.fromtimestamp(header['unix_time_at_sync'], tz=timezone.utc)
                        print(f"  Session header v{header['version']}  boot_uptime={header['boot_uptime_s']:.3f}s")
                        print(f"  BLE time sync at uptime={header['uptime_at_sync']:.3f}s → unix={header['unix_time_at_sync']:.3f} ({sync_dt.isoformat()})")
                    else:
                        time_correction = 0.0
                        print(f"  Session header v{header['version']}  boot_uptime={header['boot_uptime_s']:.3f}s")
                        print("  [!] No BLE time sync recorded — timestamps are boot-relative seconds.")

                data_bytes = file_size - data_offset
                expected_records = data_bytes // RECORD_SIZE
                if data_bytes % RECORD_SIZE != 0:
                    print(f"  Warning: data region ({data_bytes} bytes) not a multiple of {RECORD_SIZE}. "
                          f"Trailing {data_bytes % RECORD_SIZE} bytes ignored.")

                print(f"  Records expected: {expected_records}")

                outfile.write("counter,ch1,ch2,ch3,ch4,ch5,ch6,ch7,ch8,timestamp_raw,timestamp_unix,timestamp_utc\n")

                record_num = 0
                while True:
                    data = infile.read(RECORD_SIZE)
                    if len(data) == 0:
                        break
                    if len(data) != RECORD_SIZE:
                        print(f"  Warning: incomplete record #{record_num + 1} ({len(data)}/{RECORD_SIZE} bytes)")
                        self.error_records += 1
                        break

                    try:
                        unpacked = struct.unpack(RECORD_FORMAT, data)
                        ts_raw       = unpacked[0]
                        counter      = unpacked[1]
                        channels     = unpacked[2:10]
                        received_crc = unpacked[10]

                        calc_crc = calculate_crc8(data[:44])
                        if received_crc != calc_crc:
                            if self.verbose:
                                print(f"  CRC error record #{record_num + 1}: got {received_crc:02X}, expected {calc_crc:02X}")
                            self.crc_errors += 1

                        ts_unix = ts_raw + time_correction if synced else ts_raw
                        utc_str = datetime.fromtimestamp(ts_unix, tz=timezone.utc).isoformat() if synced else "N/A"

                        row = (f"{counter},"
                               f"{','.join(map(str, channels))},"
                               f"{ts_raw:.9f},"
                               f"{ts_unix:.9f},"
                               f"{utc_str}\n")
                        outfile.write(row)
                        self.converted_records += 1
                        record_num += 1

                        if record_num % 1000 == 0 and self.verbose:
                            print(f"  ... {record_num} records processed")

                    except struct.error as e:
                        print(f"  Error unpacking record #{record_num + 1}: {e}")
                        self.error_records += 1
                        record_num += 1

                self.total_records += record_num

        except IOError as e:
            print(f"File I/O error: {e}")
            return False
        except Exception as e:
            print(f"Unexpected error: {e}")
            return False

        return True

    def print_summary(self):
        print("\n" + "=" * 50)
        print("CONVERSION SUMMARY")
        print("=" * 50)
        print(f"Total records:     {self.total_records}")
        print(f"Converted:         {self.converted_records}")
        print(f"Errors:            {self.error_records}")
        print(f"CRC errors:        {self.crc_errors}")
        if self.total_records > 0:
            print(f"Success rate:      {self.converted_records / self.total_records * 100:.2f}%")
        print("=" * 50)


def parse_channels(text):
    """'2,6,8' or '1-4,8' -> sorted 1-based channel numbers."""
    chans = set()
    try:
        for part in text.split(','):
            part = part.strip()
            if not part:
                continue
            if '-' in part:
                lo, hi = (int(v) for v in part.split('-', 1))
                chans.update(range(lo, hi + 1))
            else:
                chans.add(int(part))
    except ValueError:
        raise argparse.ArgumentTypeError(f"bad channel list {text!r}; use e.g. 2,6,8 or 1-4")
    bad = sorted(c for c in chans if not 1 <= c <= NUM_CHANNELS)
    if not chans or bad:
        raise argparse.ArgumentTypeError(
            f"channels must be 1–{NUM_CHANNELS}; got {text!r}")
    return sorted(chans)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Convert ADS1299 binary data files to CSV format, with optional plotting',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python ads1299_binary_to_csv.py data.bin
    python ads1299_binary_to_csv.py data.bin -o output.csv
    python ads1299_binary_to_csv.py data.bin --plot
    python ads1299_binary_to_csv.py data.bin --plot --uv
    python ads1299_binary_to_csv.py data.bin --plot --uv --filter
    python ads1299_binary_to_csv.py data.bin --plot-only --filter
    python ads1299_binary_to_csv.py *.bin --plot

    # channels 2, 6, 8 only; 0.1–10 Hz (eye movements) + 50 Hz notch,
    # zero-phase, 60–90 s after the first sample
    python ads1299_binary_to_csv.py data.bin --plot-only --uv --channels 2,6,8 \\
        --band 0.1 10 --notch 50 --zero-phase --tmin 60 --tmax 90
    # EEG view of one channel: 1–40 Hz
    python ads1299_binary_to_csv.py data.bin --plot-only --uv --channels 8 --band 1 40 --notch 50
    # range check: unfiltered, low-pass only (keeps the DC level)
    python ads1299_binary_to_csv.py data.bin --plot-only --uv --band 0 5
        """
    )
    parser.add_argument('input_files', nargs='+', help='Input binary file(s)')
    parser.add_argument('-o', '--output',    help='Output CSV file (single input only)')
    parser.add_argument('-v', '--verbose',   action='store_true', help='Verbose output')
    parser.add_argument('--plot',            action='store_true', help='Plot all 8 channels after converting')
    parser.add_argument('--plot-only',       action='store_true', help='Plot without writing CSV')
    parser.add_argument('--uv',              action='store_true', help='Convert to µV before plotting (does not affect CSV)')
    parser.add_argument('--filter', '-f',    action='store_true',
                        help=(f'Apply EEG filter chain before plotting: '
                              f'BP {BANDPASS_LOW_HZ}–{BANDPASS_HIGH_HZ} Hz → '
                              f'notch {NOTCH_50_HZ}/{NOTCH_60_HZ} Hz → '
                              f'display BP {DISPLAY_LOW_HZ}–{DISPLAY_HIGH_HZ} Hz '
                              f'(requires scipy)'))
    parser.add_argument('--fs', type=float, default=None,
                        help=f'Sample rate in Hz (default: auto-detect from timestamps, '
                             f'fallback {ADS1299_DEFAULT_FS} Hz)')
    plot_opts = parser.add_argument_group('plot options (need --plot or --plot-only)')
    plot_opts.add_argument('--channels', type=parse_channels, metavar='LIST',
                           help='Channels to plot, 1-based: 2,6,8 or 1-4 (default: all 8)')
    plot_opts.add_argument('--band', type=float, nargs=2, metavar=('LOW', 'HIGH'),
                           help='Custom filter instead of --filter: band-pass LOW–HIGH Hz; '
                                'LOW 0 = low-pass only, HIGH 0 = high-pass only '
                                '(eye movements: 0.1 10, EEG: 1 40; requires scipy)')
    plot_opts.add_argument('--notch', type=float, nargs='+', metavar='HZ',
                           help=f'Notch filter(s) for the custom chain, e.g. 50 or 50 60 '
                                f'({NOTCH_BW_HZ:g} Hz wide; requires scipy)')
    plot_opts.add_argument('--zero-phase', action='store_true',
                           help='Filter forward and backward: no phase shift, so events stay '
                                'where they happened (use when comparing with video/events). '
                                'Default is causal, like OpenBCI')
    plot_opts.add_argument('--tmin', type=float, metavar='S',
                           help='Plot from S seconds after the first sample')
    plot_opts.add_argument('--tmax', type=float, metavar='S',
                           help='Plot up to S seconds after the first sample')
    args = parser.parse_args(argv)

    do_convert = not args.plot_only
    do_plot    = args.plot or args.plot_only

    plot_only_flags = [name for name, used in (
        ('--channels', args.channels is not None), ('--band', args.band is not None),
        ('--notch', args.notch is not None), ('--zero-phase', args.zero_phase),
        ('--tmin', args.tmin is not None), ('--tmax', args.tmax is not None)) if used]
    if plot_only_flags and not do_plot:
        parser.error(f"{', '.join(plot_only_flags)} only affect the plot; add --plot or --plot-only")
    if args.filter and (args.band is not None or args.notch):
        parser.error("--filter is the fixed chain; use either --filter or --band/--notch")
    if args.band is not None:
        low, high = args.band
        if low < 0 or high < 0 or (low == 0 and high == 0):
            parser.error("--band LOW HIGH: both >= 0 and not both 0")
        if low > 0 and high > 0 and low >= high:
            parser.error(f"--band LOW HIGH: LOW ({low:g}) must be below HIGH ({high:g})")
    if args.notch and any(f <= 0 for f in args.notch):
        parser.error("--notch frequencies must be > 0")
    if args.zero_phase and not (args.filter or args.band is not None or args.notch):
        parser.error("--zero-phase needs --filter, --band or --notch")
    if args.tmin is not None and args.tmax is not None and args.tmin >= args.tmax:
        parser.error(f"--tmin ({args.tmin:g}) must be below --tmax ({args.tmax:g})")

    converter = ADS1299BinaryConverter(verbose=args.verbose)
    total, ok = 0, 0

    for input_file in args.input_files:
        print(f"\nProcessing: {input_file}")

        if do_convert:
            if args.output and len(args.input_files) == 1:
                output_file = args.output
            else:
                output_file = os.path.splitext(input_file)[0] + '.csv'

            success = converter.convert_file(input_file, output_file)
            total += 1
            if success:
                ok += 1
                print(f"  -> {output_file}")
            else:
                print(f"  FAILED")

        if do_plot:
            plot_file(input_file, to_uv=args.uv, apply_filter=args.filter,
                      fs_override=args.fs, channels=args.channels, band=args.band,
                      notches=args.notch, zero_phase=args.zero_phase,
                      tmin=args.tmin, tmax=args.tmax)

    if do_convert:
        converter.print_summary()
        print(f"\n{ok}/{total} file(s) converted successfully.")

    return 0 if (not do_convert or ok == total) else 1


if __name__ == "__main__":
    sys.exit(main())
