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


def apply_eeg_filters(ch_data_raw, fs, override_fs=None):
    """
    Filter chain applied to each channel (list of int/float values):
      1. Bandpass 0.1–120 Hz  (4th-order Butterworth, causal)
      2. Notch  50 Hz, Q=50   (iirnotch, causal)
      3. Notch  60 Hz, Q=60   (iirnotch, causal)
      4. Bandpass 5–50 Hz     (4th-order Butterworth, causal) for display

    Causal (forward-only) filtering matches OpenBCI's real-time pipeline and
    prevents end-of-session artefacts from bleeding backward through filtfilt.
    Trade-off: introduces a small phase delay (~1/f_corner samples) vs zero-phase.

    Returns a list of lists (one per channel) with the same length as input.
    Requires scipy >= 1.0.
    """
    try:
        import numpy as np
        from scipy.signal import butter, sosfilt, iirnotch, lfilter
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

    filtered = []
    for ch in ch_data_raw:
        x = np.array(ch, dtype=np.float64)
        x = sosfilt(sos_bp1, x)
        x = lfilter(b50, a50, x)
        x = lfilter(b60, a60, x)
        x = sosfilt(sos_bp2, x)
        filtered.append(x.tolist())

    return filtered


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


def plot_file(input_file, to_uv=False, apply_filter=False, fs_override=None):
    """Plot all 8 channels from a .bin file in stacked subplots."""
    try:
        import matplotlib.pyplot as plt
        import matplotlib.ticker as ticker
    except ImportError:
        print("matplotlib is required for plotting: pip install matplotlib")
        return

    print(f"\nPlotting: {input_file}")
    header, ts_raw, ts_unix, channels_list, time_correction, synced = read_records(input_file)

    n = len(ts_raw)
    if n == 0:
        print("  No records to plot.")
        return

    # Build time axis: seconds from first sample
    t0 = ts_raw[0]
    t_rel = [t - t0 for t in ts_raw]

    # Transpose to per-channel lists (full resolution) before filtering
    ch_data = [[row[ch] for row in channels_list] for ch in range(NUM_CHANNELS)]

    # Convert to µV before filtering so filter operates in physical units
    if to_uv:
        ch_data = [[v * LSB_TO_UV for v in ch] for ch in ch_data]
        y_label = f"Amplitude (µV)"
    else:
        y_label = "Raw ADC counts"

    filter_note = ""
    if apply_filter:
        fs = fs_override if fs_override else _estimate_fs(ts_raw)
        print(f"  Applying EEG filter chain  (fs={fs:.1f} Hz): "
              f"BP {BANDPASS_LOW_HZ}–{BANDPASS_HIGH_HZ} Hz → "
              f"notch {NOTCH_50_HZ}/{NOTCH_60_HZ} Hz → "
              f"display BP {DISPLAY_LOW_HZ}–{DISPLAY_HIGH_HZ} Hz")
        ch_data = apply_eeg_filters(ch_data, fs)
        filter_note = (f"  |  BP {BANDPASS_LOW_HZ}–{BANDPASS_HIGH_HZ} Hz, "
                       f"notch {NOTCH_50_HZ}/{NOTCH_60_HZ} Hz, "
                       f"disp {DISPLAY_LOW_HZ}–{DISPLAY_HIGH_HZ} Hz")
        if to_uv:
            y_label = f"Amplitude (µV)  [{DISPLAY_LOW_HZ}–{DISPLAY_HIGH_HZ} Hz]"

    # Decimate after filtering to avoid aliasing in the plot
    step = max(1, n // MAX_PLOT_SAMPLES)
    t_plot  = t_rel[::step]
    ch_data = [ch[::step] for ch in ch_data]

    # Build title info
    duration = t_rel[-1] if t_rel else 0
    if synced and header:
        start_dt = datetime.fromtimestamp(ts_unix[0], tz=timezone.utc)
        title = (f"{os.path.basename(input_file)}  |  "
                 f"{start_dt.strftime('%Y-%m-%d %H:%M:%S UTC')}  |  "
                 f"{duration:.1f}s  |  {n} samples{filter_note}")
        if step > 1:
            title += f"  (1:{step} decimated)"
    else:
        title = (f"{os.path.basename(input_file)}  |  boot-relative timestamps  |  "
                 f"{duration:.1f}s  |  {n} samples{filter_note}")
        if step > 1:
            title += f"  (1:{step} decimated)"

    fig, axes = plt.subplots(NUM_CHANNELS, 1, figsize=(14, 10), sharex=True)
    fig.suptitle(title, fontsize=9)

    colors = plt.rcParams['axes.prop_cycle'].by_key()['color']

    for ch_idx, ax in enumerate(axes):
        ch = ch_data[ch_idx]
        ax.plot(t_plot, ch, linewidth=0.6,
                color=colors[ch_idx % len(colors)], rasterized=True)
        ax.set_ylabel(f"CH{ch_idx + 1}", fontsize=8, rotation=0, labelpad=28, va='center')
        ax.yaxis.set_major_formatter(ticker.FormatStrFormatter('%.0f'))
        ax.tick_params(labelsize=7)
        ax.grid(True, linestyle='--', linewidth=0.3, alpha=0.5)
        # Robust per-channel y-limits using IQR so large artefacts (electrode
        # removal, filtfilt ringing) don't collapse the EEG signal to a flat line.
        # median ± 5×IQR keeps typical EEG visible while ignoring extremes.
        try:
            import numpy as np
            arr = np.array(ch)
            med = np.median(arr)
            q25, q75 = np.percentile(arr, [25, 75])
            iqr = q75 - q25
            half = max(iqr * 5.0, 1.0)   # fallback of 1 unit if signal is truly flat
            ax.set_ylim(med - half, med + half)
        except Exception:
            pass

        # Mark sync event time on all panels
        if synced and header and header['uptime_at_sync'] > 0:
            sync_rel = header['uptime_at_sync'] - t0
            if t_rel[0] <= sync_rel <= t_rel[-1]:
                ax.axvline(sync_rel, color='red', linewidth=0.8, linestyle=':', alpha=0.7,
                           label='BLE sync' if ch_idx == 0 else None)
                if ch_idx == 0:
                    ax.legend(fontsize=7, loc='upper right')

    axes[-1].set_xlabel("Time from recording start (s)", fontsize=8)
    plt.tight_layout(rect=[0, 0, 1, 0.97])
    plt.show()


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


def main():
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
    args = parser.parse_args()

    do_convert = not args.plot_only
    do_plot    = args.plot or args.plot_only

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
                      fs_override=args.fs)

    if do_convert:
        converter.print_summary()
        print(f"\n{ok}/{total} file(s) converted successfully.")

    return 0 if (not do_convert or ok == total) else 1


if __name__ == "__main__":
    sys.exit(main())
