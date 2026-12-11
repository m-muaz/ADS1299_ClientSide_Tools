# EXG board tools

PC-side tools (Windows) for the ADS1299 EXG boards: connect over Bluetooth,
check electrode impedance, record to the board's SD card, stream live data,
and convert the recordings afterwards. This repo has no firmware.

The boards must run the matching EXG firmware (the `full_EEG` branch of the
firmware repo). Each board advertises over BLE with a name starting with
`ESP_SPP_SERVER`.

## Which tool do I want?

| I want to... | Use | Section |
|---|---|---|
| Look at one board in a window (live signal, impedance, record) | **PC bench GUI** | [GUI](#1-pc-bench-gui-one-board) |
| Drive one board from the terminal | `ble_data_provider.py` | [One board, terminal](#2-one-board-in-the-terminal) |
| Record 2-4 boards on one shared clock | `multi_exg_recorder.py` | [Several boards](#3-several-boards-at-once) |
| Turn a `.bin` recording into CSV or a plot | `ads1299_binary_to_csv.py` | [After recording](#4-after-recording) |
| Copy the SD card to the PC | menu `d` in `ble_data_provider.py` | [After recording](#4-after-recording) |

## Setup (once)

You need Windows 10/11 with Bluetooth on, and either conda (Miniconda) or
Python 3.10+.

**With conda** (open "Anaconda Prompt" or PowerShell, go to this folder):

```powershell
conda create -n exg_env --override-channels -c conda-forge python=3.11 -y
conda activate exg_env
python -m pip install -r tools/requirements.txt
python -m pip install "setuptools<81"   # brainflow still needs pkg_resources
```

**Without conda** (plain Python):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r tools/requirements.txt
python -m pip install "setuptools<81"
```

After that, each new terminal only needs `conda activate exg_env` (or
`.\.venv\Scripts\Activate.ps1`). **Run every command below from this repo's
top folder**, unless the command says `cd` somewhere.

Check that it worked, without a board:

```powershell
python -m unittest discover -s tools/ble_tool/tests
```

## 1. PC bench GUI (one board)

Opens its own window. Scan, connect, watch the raw signal and signal quality,
run the impedance check, record, and optionally relay the data to the
OpenBCI GUI.

```powershell
cd tools/pc_bench
python -m app.bench            # real board, opens in its own window
python -m app.bench --sim      # no board: a simulated one, to try the UI
```

`--ui browser` opens it in your web browser instead of a separate window.
Bench logs go to `tools/pc_bench/bench_sessions/`. Details:
[`tools/pc_bench/README.md`](tools/pc_bench/README.md); commands and frame
formats: [`tools/pc_bench/PROTOCOL.md`](tools/pc_bench/PROTOCOL.md).

## 2. One board in the terminal

```powershell
python tools/ble_tool/ble_data_provider.py
```

1. A list of nearby boards appears. Type the number of yours.
2. It connects, sets the board's clock, and runs a ~30 s **preflight**
   (electrode impedance check). If the check fails, recording is still
   allowed (override turns on) so you can fix electrodes while watching.
3. Then you get a menu. The main keys:

| Key | What it does |
|---|---|
| `6` | Measure electrode impedance once, per channel |
| `m` | Repeat the impedance measurement until Enter (use while placing electrodes) |
| `r` | Start recording to the board's SD card (keeps going if you disconnect) |
| `s` | Stop the recording |
| `3` / `4` | Also save / stop saving a CSV copy on this PC |
| `1` / `2` | Start / stop the UDP stream (for the OpenBCI GUI) |
| `d` | Copy the SD card's files to this PC over the USB cable |
| `p` / `o` | Re-run the preflight / allow recording without it |
| `5` | Show the live log (Enter to go back) |
| `q` | Disconnect (a running recording continues on the board) |

ESC in any question takes you back to the menu. PC-side CSV files go to
`./test/<YYYYMMDD>/` (change it with the `OUTPUT_BASE_DIR` environment
variable).

Useful options:

```powershell
python tools/ble_tool/ble_data_provider.py --impedance-only     # check impedance and exit
python tools/ble_tool/ble_data_provider.py --impedance-monitor  # live impedance table, Ctrl-C to stop
python tools/ble_tool/ble_data_provider.py --skip-preflight     # no check on connect
python tools/ble_tool/ble_data_provider.py --help               # everything else
```

## 3. Several boards at once

`multi_exg_recorder.py` connects to up to four boards, gives them **one
shared time anchor**, and records them together.

```powershell
# Step 1 (once): find the boards and write their addresses to boards.json
python tools/ble_tool/multi_exg_recorder.py --discover > tools/ble_tool/boards.json

# Step 2: record all boards for 5 minutes (300 s)
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --duration 300
```

Open `boards.json` after step 1 and delete any device that isn't one of your
boards (the format is in `tools/ble_tool/boards.example.json`). The file holds
your boards' addresses and is not committed.

Common additions:

```powershell
# check every board's impedance first, then record
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --impedance --duration 300
# only check impedance, then exit
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --impedance-only
# also stream to the OpenBCI GUI: board N goes to UDP port 6677+N
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --udp --duration 300
```

Recordings go to `recordings/<timestamp>/` (`--out-dir` to change). If you
later connect `ble_data_provider.py` to a board that `multi_exg_recorder.py`
already anchored, add `--no-set-time`, or the shared anchor is overwritten.

## 4. After recording

**Get the files off the SD card**: connect the board with its USB cable, run
`ble_data_provider.py`, and press `d` (the board must not be recording). The
files are copied into a timestamped folder. Alternatively take the card out
and use a card reader. Files are named `A1299_NN.bin`.

**Convert or plot a recording:**

```powershell
python tools/data_processing/ads1299_binary_to_csv.py A1299_00.bin                 # -> CSV
python tools/data_processing/ads1299_binary_to_csv.py A1299_00.bin --plot --uv     # CSV + plot in µV
python tools/data_processing/ads1299_binary_to_csv.py A1299_00.bin --plot-only --uv --filter   # filtered EEG view
```

**Check that several boards' files share the same time anchor:**

```powershell
python tools/data_processing/verify_ads_anchor.py board1/A1299_00.bin board2/A1299_00.bin
```

## Troubleshooting

- **No board in the scan list**: is the board on and close? Is Windows
  Bluetooth on? Close any other program (or the GUI) that is connected to the
  board; a board accepts one connection at a time.
- **`--ui window needs pywebview`**: run
  `python -m pip install -r tools/requirements.txt` again, or use
  `--ui browser`.
- **`No module named pkg_resources`**: `python -m pip install "setuptools<81"`.
- **Impedance shows OPEN on every channel**: check the reference (SRB2) and
  BIAS electrodes first; every reading goes through them.

## What's in this repo

```
tools/
  pc_bench/          GUI for one board (own README and PROTOCOL.md)
  ble_tool/          terminal tools: ble_data_provider.py, multi_exg_recorder.py,
                     impedance.py and exg_ble_protocol.py (shared code),
                     verify_bias_return.py and validation/ (hardware bench tests)
  data_processing/   ads1299_binary_to_csv.py, verify_ads_anchor.py, compare_data.py
  sd_reader/         sd_uart_download.py: SD download with the separate
                     SD-reader firmware (only needed if BLE is not available)
  requirements.txt   everything the tools need, GUI included
requirements.txt, environment.yml
                     a larger optional environment (PsychoPy, etc.) for other
                     experiment work; not needed for the tools
```

Each folder's own `README.md` has the full option list and the protocol and
impedance details (some are in Chinese).

## Tests (no hardware needed)

```powershell
python -m unittest discover -s tools/ble_tool/tests
python -m unittest discover -s tools/data_processing/tests
python -m unittest discover -s tools/sd_reader/tests
cd tools/pc_bench; python -m pytest -q    # needs: pip install pytest
```
