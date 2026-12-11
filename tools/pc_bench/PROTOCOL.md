# EXG board BLE protocol (PC <-> firmware)

Source of truth: firmware branch `full_EEG`. File:line references are to that tree.
The bench implements this in `app/devices/protocol.py` (frames, CRC, reassembly, time math),
`app/sync/clock_anchor.py` (anchor, scheduled start) and `app/signal_quality/sweep.py` (lead-off sweep).
Session flag bits 0x02 and 0x04 exist in the working-tree firmware used for bench testing; confirm they are
in the firmware you flashed before relying on them.
Keep this document in step with `components/ble_service/src/ble_module.c` and
`components/data_pipeline/src/sd_writer.c`.

## At a glance

![PC bench and EXG board: commands, replies and data over BLE, SD recording on the board](docs/pc-bench-architecture.svg)

## 1. Link
- Device name prefix `ESP_SPP_SERVER`; service `0000abf0-...`.
- Characteristics: `abf2` data notifications, `abf3` command write, `abf4` command replies (status).
- MTU is forced to 207; the board requests a 7.5 ms connection interval (the host decides what it grants).
- Advertising restarts after every disconnect and has no timeout. The command characteristic is
  unauthenticated: anyone in range can connect and send commands.

## 2. Data stream (abf2)
- Sample rate 250 SPS, 8 channels, 24-bit ADS1299 values in int32.
- One block = 20 samples = 80 ms = 728 bytes: header `0xAAAA` (big-endian), counter u32 LE,
  160 x int32 LE (sample-major, 8 channels per sample), 20 x float32 LE board-uptime timestamps (s),
  CRC16-CCITT (poly 0x1021, init 0xFFFF) over the first 726 bytes, u16 LE.
- A block goes out as 4 notifications. Each starts with `##`, then `total` (4), `index` (1..4), then up to
  200 payload bytes. Reassemble sequentially: index 1 opens a block, every next fragment must be exactly one
  past the last, anything else drops the block in flight. The CRC is the final check.
- Streaming is on after `CMD_START_STREAM`; the board also keeps acquiring and writing to SD when no one is
  connected.

## 3. Commands (written to abf3, replies on abf4)
| Op | Name | Request | Reply |
|----|------|---------|-------|
| 0x01 | START_STREAM | `[01]` | none; sets acquisition and notifications on (idempotent) |
| 0x02 | STOP_STREAM | `[02]` | none; only stops notifications, acquisition and SD keep running |
| 0x03 | TIME_SYNC | `[03]` | `[03][u64 recv_us][u64 send_us]` LE, board esp_timer microseconds (17 B) |
| 0x04 | SET_TIME | `[04][f64 unix]` | board sets its Unix offset |
| 0x05 | SET_TIME_AT | `[05][f64 unix][f64 uptime_s]` | echo of the same 17 bytes; defines Unix = uptime + (unix - uptime_s) |
| 0x06 | LEADOFF | 6 B: `[06][loff][sensp][sensn][config4][flags]` (12 B with topology block when flags bit 0 set) | `[06][status][loff][sensp][sensn][config4][statp][statn]...` readback (>= 9 B, 13 B full) |
| 0x07 | SESSION_STATE | `[07][state][flags][f64 unix][f64 uptime_s]` (19 B) | `[07][status][state][flags][f64 unix][f64 uptime_s]` (20 B) |
| 0x09 | META_IMPEDANCE | `[09][source][channel][verdict][u16 current_na][f32 impedance_ohm]` LE (10 B) | `[09][status]` (2 B) |
| 0x0A | SD_EXPORT | `[0A]` | `[0A][status]` (2 B; 0 ok, 1 bad state, 2 no card, 3 error). PREPARE only: the board drops the BLE link and sends the SD card over its USB UART (SDX1, 3 Mbps), then advertises again. Not sent by the bench; see `tools/sd_reader/`. |

Time sync recipe (NTP style): send TIME_SYNC N times, per round
`offset = ((t2-t1)+(t3-t4))/2`, `delay = (t4-t1)-(t3-t2)` with t1/t4 PC send/receive and t2/t3 the board's
recv/send; keep the minimum-delay round. Then `SET_TIME_AT(t_anchor, t_anchor + offset)`.

### LEADOFF (impedance injection)
- `loff` = comparator threshold bits | current magnitude (0x00 6 nA, 0x04 24 nA, 0x08 6 uA, 0x0C 24 uA) |
  tone (0x02 = 31.25 Hz). Default/restore: `loff=0x02, sensp=0, sensn=0`.
- `sensn` bit k injects into channel k+1's electrode (INxN); `sensp` injects on the SRB2 reference bus.
- Status: 0 ok, 1 bad length, 2 timeout (board not sampling), 3 readback mismatch, 4 error.
- The tone appears in the normal EEG stream (31.25 Hz).
- Refused with status 4 while a recording is running or a scheduled start is pending, for any frame that
  injects current or touches the topology. A frame that only restores (`sensp=sensn=0`, no topology) is
  always accepted.
- A disconnect, or a request to enter RECORDING or FAULT, restores the normal front-end first (a request for
  PREPARE does not).
  A graceful client exit does NOT; send the restore frame yourself.

### SESSION_STATE
Request state: 0 PREPARE, 1 RECORDING, 2 FAULT, 0xFF QUERY (read only).
Request flags: bit 0 = SCHEDULED (only meaningful with RECORDING).
Reply status: 0 ok, 1 bad state, 2 bad time, 3 storage error, 4 timeout.
Reply flags (in every reply, including QUERY):
- bit 0 (0x01) a scheduled RECORDING start is pending
- bit 1 (0x02) lead-off injection or a non-standard front-end topology is active
- bit 2 (0x04) the ADS data file has an error (latched until reboot)

### META_IMPEDANCE
Writes one host-measured electrode impedance to the board's `meta.txt`, so a recording's contact quality sits
on the card next to its data:
`impedance source=<preflight|manual> ch=<1..8|REF> kohm=<x|railed> verdict=<GOOD|WARN|FAIL|OPEN> current_na=<n>`.
- `source` 0 preflight, 1 manual. `channel` 1..8, 0 = reference electrode. `verdict` 0 GOOD, 1 WARN, 2 FAIL,
  3 OPEN. `impedance_ohm` < 0 means railed.
- Reply status: 0 ok, 1 bad length, 2 bad value. Accepted in every session state; the firmware does not
  interpret the values.
- The bench sends one frame per measured electrode (8 channels + REF, source manual) after the last completed
  sweep of an Impedance or Monitor run (`app/signal_quality/impedance_service.py`). Verdicts map
  green/amber/red/open to GOOD/WARN/FAIL/OPEN. Best effort: the first failure is logged and the rest skipped.

## 4. Session state machine

![Board session state machine: PREPARE, RECORDING, FAULT](docs/session-state-machine.svg)

The table defines each state; the diagram shows how the board moves between them.
The state describes what the board does with the samples it is already acquiring. The ADS1299 always
samples; the state only decides whether samples go to the SD data file.

| State | Meaning |
|-------|---------|
| PREPARE (0) | Boot default. The board is on, acquiring and streaming, but nothing is saved to SD. Use it to check signal quality, run impedance sweeps and set the acquisition BIAS mask. Lead-off injection is allowed unless a scheduled start is pending. The only state from which a scheduled RECORDING can be accepted. |
| RECORDING (1) | Samples are written to the SD data file. Entered only when a scheduled start's board-uptime is reached, not at request time. While in RECORDING (or with a start pending) lead-off injection and BIAS changes are refused. Persists across BLE disconnects. |
| FAULT (2) | The board could not create the SD data file at the scheduled start. Nothing is saved. A client leaves it by requesting PREPARE; the bench refuses to record out of FAULT. |
| QUERY (0xFF) | Not a state. A request value that returns the current state without changing it. |

Transitions
- Boot -> PREPARE. State is not persisted across reboot or power cycle.
- PREPARE and FAULT can be requested from any state. A request from RECORDING closes the SD file and stops
  recording (`meta.txt` gets `close <path>`). Either request also cancels a pending scheduled start.
- RECORDING can be requested only from PREPARE with no start already pending, with the SCHEDULED flag and a
  start uptime inside [now - 1 s, now + 60 s] (otherwise status 1 bad state or 2 bad time). The reply keeps
  the state PREPARE, sets flag bit 0 and echoes the scheduled times. The board then becomes RECORDING when its
  uptime reaches the scheduled time, or FAULT if the file cannot be created.
- The pending start is what locks the front end: from the accepted request on, lead-off injection and BIAS
  changes are refused. Several boards that must start together each stay in PREPARE with the same scheduled
  Unix time pending; there is no separate "armed" state.
- Typical run: PREPARE (impedance sweeps) -> SET_TIME_AT anchor -> scheduled RECORDING -> verify with QUERY ->
  ... -> PREPARE (stop).
- Disconnecting does not change state. After a reconnect, send START_STREAM and QUERY to learn where the board is.

A typical run end to end (`RECORD AT T+1` is a scheduled RECORDING request one second after the clock anchor):

![Typical run: query state, impedance sweep, clock anchor, scheduled recording, verify](docs/typical-run-sequence.svg)

## 5. Things that bite
- A RECORDING board on connect usually means a previous run is still going. Stop it (request PREPARE) or
  power-cycle it before starting a new one.
- STOP_STREAM does not stop recording.
- Lead-off flag bit 0x02 stays set until a restore frame is applied.
- Apply/restore of lead-off can drop one sample block (re-alignment).
