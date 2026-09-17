# ADS1299_ExG tools

Host-side (Windows) tooling for the ADS1299-based multi-board ExG/EEG BLE
system. This repo holds only the PC-side tools and their Python environment
definitions — no ESP-IDF firmware.

## What's here

- `tools/ble_tool/` — BLE connection, time sync, live streaming, CSV/UDP
  forwarding, and lead-off impedance checks.
  - `ble_data_provider.py` — single-board client.
  - `multi_exg_recorder.py` — synchronized recording across up to four boards
    sharing one time anchor.
  - `impedance.py`, `exg_ble_protocol.py` — shared impedance/protocol code
    used by both clients.
  - `verify_bias_return.py` — bench test for the impedance current return path.
  - `validation/` — hardware acceptance scripts.
- `tools/data_processing/` — offline analysis of recorded data.
  - `ads1299_binary_to_csv.py` — BIN → CSV/µV conversion, filtering, plotting.
  - `verify_ads_anchor.py` — checks that multiple boards' BIN files share the
    same recording time anchor.
  - `compare_data.py` — compares two recordings.
- `tools/sd_reader/` — `sd_uart_download.py` bulk-downloads a board's SD card
  over UART (requires the firmware's SD-UART-reader mode; see
  `tools/sd_reader/README.md`).
- `tools/requirements.txt` — minimal dependencies to run everything above.
- `requirements.txt` / `environment.yml` (repo root) — a broader
  `exg_collection` conda environment used for other experiment work alongside
  these tools. It is **not required** to run anything in `tools/`; use it only
  if you specifically need that wider environment.

Each subfolder under `tools/` has its own `README.md` with full command
references, protocol/state-machine details, and the impedance derivation —
read those before running anything against real hardware.

## Installing the environment

### Recommended: minimal `exg_env` for the tools

```powershell
conda create -n exg_env --override-channels -c conda-forge python=3.11 -y
conda activate exg_env
python -m pip install -r tools/requirements.txt
# brainflow 5.20.0 still imports pkg_resources, removed in newer setuptools —
# pin it back down.
python -m pip install "setuptools<81"
```

Every new terminal after that only needs:

```powershell
conda activate exg_env
```

### Alternative: broader `exg_collection` environment

The root `environment.yml` / `requirements.txt` capture a larger Python 3.10
environment (adds things like PsychoPy, matplotlib, pandas, etc. for other
experiment work). To use it instead:

```powershell
conda env create -f environment.yml
conda activate exg_collection
```

or, with an existing environment:

```powershell
python -m pip install -r requirements.txt
```

### Without conda: plain `venv`

If you don't use conda, a standard Python 3.11 virtual environment works too
(use whichever `python` on your PATH is 3.10+):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r tools/requirements.txt
# brainflow 5.20.0 still imports pkg_resources, removed in newer setuptools —
# pin it back down.
python -m pip install "setuptools<81"
```

Every new terminal after that only needs:

```powershell
.\.venv\Scripts\Activate.ps1
```

(On cmd.exe, activate with `.\.venv\Scripts\activate.bat` instead. Deactivate
either way with `deactivate`.)

## Using the tools

Activate your environment first (`conda activate exg_env`), then run from the
repo root.

### Multi-board recording (`ble_tool/multi_exg_recorder.py`)

```powershell
# 1) Discover boards and write a boards.json template
python tools/ble_tool/multi_exg_recorder.py --discover > tools/ble_tool/boards.json
# 2) Record for 5 minutes across all boards listed in boards.json
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --duration 300
# 3) Check electrode impedance first, then record
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --impedance --duration 300
```

`boards.json` holds real MAC addresses and is gitignored — copy
`tools/ble_tool/boards.example.json` and fill in your boards' MACs to create
your own.

### Single-board client (`ble_tool/ble_data_provider.py`)

```powershell
python tools/ble_tool/ble_data_provider.py
# Against a board already time-anchored by multi_exg_recorder.py:
python tools/ble_tool/ble_data_provider.py --no-set-time
```

### Impedance / lead-off checks

```powershell
python tools/ble_tool/ble_data_provider.py --impedance
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --impedance-only
```

### Offline data processing

```powershell
python tools/data_processing/ads1299_binary_to_csv.py A1299_00.bin --plot --uv
python tools/data_processing/verify_ads_anchor.py board1/A1299_00.bin board2/A1299_00.bin
```

### SD card download over UART

```powershell
python tools/sd_reader/sd_uart_download.py --port COM7 --baud 2000000 --output-dir sd_card_export
```

Requires the firmware to be flashed with `APP_ENABLE_SD_UART_READER` set to
`ON` (see `tools/sd_reader/README.md` for the full procedure).

## Running the test suite

Unit tests are hardware-free (they don't need BLE or a serial port):

```powershell
python -m unittest discover -s tools/ble_tool/tests -v
python -m unittest discover -s tools/data_processing/tests -v
python -m unittest discover -s tools/sd_reader/tests -v
```
