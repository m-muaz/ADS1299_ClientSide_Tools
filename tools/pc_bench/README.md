# PC device bench

Desktop-window tool (or browser page) for the EXG board: scan, connect, watch the raw counts and signal quality, run the impedance pre-check, and record a bench session. It can relay the raw counts over UDP to the OpenBCI GUI.

## At a glance

![PC bench and EXG board: commands, replies and data over BLE, SD recording on the board](docs/pc-bench-architecture.svg)

The bench talks to the board over three BLE characteristics. A typical run, step by step:

![Typical run: query state, impedance sweep, clock anchor, scheduled recording, verify](docs/typical-run-sequence.svg)

The board has three session states (PREPARE, RECORDING, FAULT): Record schedules a start from PREPARE, Stop returns to PREPARE, and Back to PREPARE leaves FAULT; see [PROTOCOL.md](PROTOCOL.md) for the state diagram, the command table and the frame layouts.

## Provenance

The protocol and decoding code (`app/devices/`, `app/sync/`) was copied from the PC study repo's working tree. That copy is uncommitted in the study repo. Flag bits 0x02 and 0x04 are not yet in committed firmware.

The bench does not read the SD card (`CMD_SD_EXPORT 0x0A`); `tools/ble_tool/ble_data_provider.py` does (menu `d`).

## Run

Python 3.10+. Install the requirements:

    pip install -r requirements.txt

Real board, in its own window (the default; needs `bleak` and `pywebview`; the scanner matches advertised names by prefix):

    python -m app.bench

Simulated board (no hardware, writes `SIMULATED_*` files):

    python -m app.bench --sim

Add `--ui browser` to open the page in your web browser instead of a separate window. `--sim-fault <preset>` injects a simulated fault and needs `--sim`. `--no-packet-log` turns off the packet log.

## Config

- `app/config/bench_config.yaml`, key `bench`: session root, timeouts, display filter defaults, window size, and the relay settings.
- `bench.study_config` points to `app/config/study_subset.yaml`. It holds only the study sections the bench uses: `monitor` (quality, impedance, metrics, clock anchor, relay), `impedance_precheck`, and `devices`. The scanner's name prefix is `devices.<monitor.device>.name_prefix` (`ear_eeg_out`, `ESP_SPP_SERVER`). The scanner matches by name prefix only; it does not filter by service UUID. The characteristic UUIDs are in `app/devices/protocol.py`.
- `bench.relay`: UDP copy of the raw counts for the OpenBCI GUI, default `127.0.0.1:6677`. A non-loopback host needs `allow_non_loopback: true`.

## Output

Session data goes to `bench_sessions/` (gitignored). It contains the bench log, the packet log and the impedance pre-check pointer. Nothing in this tool reads or writes participant data.

## Tests

    python -m pytest -q

## Layout

- `app/bench/`: bench service, HTTP server, CLI, relay, scanner.
- `app/signal_quality/`: quality monitor, impedance sweep, display filter, pre-check I/O, monitor and impedance services, `monitor_config.py` (the config subset and validation).
- `app/devices/`, `app/sync/`, `app/eventlog/store.py`: link, protocol, simulator, clock anchor, sync adapters, session store.
- `app/webui/bench/`: bench page. `app/webui/operator/` holds the three shared files the bench page loads.
