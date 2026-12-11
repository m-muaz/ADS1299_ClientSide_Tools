import csv
import struct
import time

import pytest

from app.devices import protocol
from app.devices.link import DeviceLink, LinkError
from app.devices.sim import SIM_ACK_TIMEOUT_SEC, SIM_DATA_CHAR_UUID, SimBoard, SimClient, SimFaults, sim_counts
from app.signal_quality.impedance import ImpedanceConfig, TONE_HZ, goertzel_amplitude
from app.signal_quality.sweep import run_sweep
from app.sync.clock_anchor import anchor_clock, prepare_recording
from app.sync.ear_eeg_sync import sync_with_client
from tests.signal_quality.test_impedance import RAW, UV


def test_protocol_codecs_byte_exact():
    assert protocol.encode_leadoff(0x02, 0, 4, 0) == bytes([6, 2, 0, 4, 0, 0])
    ack = bytes([6, 0, 2, 1, 0, 0, 0, 0, 0xEC, 0xFF, 0xFF, 0xFF, 0x68])
    assert protocol.decode_leadoff_ack(ack) == protocol.LeadoffAck(0, 2, 1, 0) and protocol.decode_leadoff_ack(ack[:9]).status == 0
    assert protocol.decode_leadoff_ack(ack[:8]) is None and protocol.encode_leadoff_ack(0, 2, 1, 0) == ack
    assert protocol.encode_session_query() == bytes([7, 0xFF, 0]) + bytes(16) and len(protocol.encode_session_query()) == 19
    session = struct.pack("<BBBBdd", 7, 0, 1, 1, 1.5, 2.5)
    assert protocol.decode_session_ack(session) == protocol.SessionAck(0, 1, 1, 1.5, 2.5) and len(session) == 20
    assert protocol.decode_session_ack(session).state_name == "RECORDING"
    assert protocol.encode_session_set(1, 1, 1.5, 2.5) == struct.pack("<BBBdd", 7, 1, 1, 1.5, 2.5)
    assert (protocol.SESSION_PREPARE, protocol.SESSION_RECORDING, protocol.SESSION_FAULT) == (0, 1, 2)
    meta = protocol.encode_meta_impedance(protocol.META_SOURCE_MANUAL, 3, protocol.META_VERDICTS["WARN"], 6, 12500.0)
    assert meta == struct.pack("<BBBBHf", 9, 1, 3, 1, 6, 12500.0) and len(meta) == 10
    assert protocol.decode_meta_impedance_ack(bytes([9, 0])) == 0 and protocol.decode_meta_impedance_ack(bytes([7, 0])) is None
    assert protocol.decode_time_sync(struct.pack("<BQQ", 3, 5_000_000, 5_000_200)) == (5_000_000, 5_000_200)
    offset, delay = protocol.ntp_offset_delay(100.0, 5_000_000, 5_000_200, 100.01)
    assert offset == pytest.approx(-95.0049) and delay == pytest.approx(0.0098)
    assert protocol.encode_set_time_at(10.0, 20.0) == struct.pack("<Bdd", 5, 10.0, 20.0)
    assert protocol.decode_set_time_at(protocol.encode_set_time_at(10.0, 20.0)) == (10.0, 20.0)

    block = protocol.build_ads_packet(7, [[1] * 8] * 20, [0.0] * 20)
    parts = [block[i:i + 200] for i in range(0, len(block), 200)]
    frames = [protocol.encode_fragment(len(parts), i + 1, part) for i, part in enumerate(parts)]
    assert frames[0][:4] == b"##\x04\x01" and len(parts) == 4
    buffer = protocol.PacketBuffer()
    done = [buffer.add_chunk(*protocol.decode_fragment(f)) for f in frames]
    assert done[:3] == [(False, b"")] * 3 and done[3] == (True, block)
    for f in (frames[0], frames[2], frames[3]):
        assert buffer.add_chunk(*protocol.decode_fragment(f))[0] is False
    assert buffer.blocks_dropped == 1 and buffer.add_chunk(*protocol.decode_fragment(frames[0]))[0] is False
    assert [buffer.add_chunk(*protocol.decode_fragment(f))[0] for f in frames[1:]] == [False, False, True]


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class BoardTransport:
    def __init__(self, board: SimBoard, clock: Clock):
        self.board, self.clock, self.packets = board, clock, []

    def query_state(self) -> int:
        return protocol.decode_session_ack(self.board.handle_command(protocol.encode_session_query())[0]).state

    def query_leadoff(self):
        return protocol.decode_session_ack(self.board.handle_command(protocol.encode_session_query())[0]).leadoff_active

    def apply(self, loff, sensp, sensn, config4):
        return protocol.decode_leadoff_ack(self.board.handle_command(protocol.encode_leadoff(loff, sensp, sensn, config4))[0])

    def collect(self, n):
        rows = []
        while len(rows) < n:
            self.clock.t += 0.08
            for payload in self.board.packets_until(self.board.uptime()):
                self.packets.append(payload)
                rows += protocol.parse_ads_packet(payload)[1]
        return rows[:n]


def run_board_sweep(board, clock, cfg):
    transport = BoardTransport(board, clock)
    transport.collect(40)
    result = run_sweep(transport, cfg, lambda: False, lambda e, i: None, sweep_id=1, required_channels=range(1, 9), uv_per_count=UV)
    transport.collect(40)
    return result, transport


def test_sim_leadoff_tone_and_isolation(tmp_path):
    cfg = ImpedanceConfig.from_mapping({**RAW, "window_sec": 1.024, "settle_sec": 0.2})
    clock = Clock()
    board = SimBoard("ear", clock=clock, seed=4)
    board.start_stream()
    result, transport = run_board_sweep(board, clock, cfg)
    expected = [8, 12, 15, 10, 9, 14, 11, 13, 6]
    assert result.passed and [r.id for r in result.readings][-1] == "ref"
    assert [r.kohm for r in result.readings] == pytest.approx(expected, rel=0.05)

    faulty = SimBoard("ear", clock=clock, seed=4, faults=SimFaults(electrode_kohm={3: 250.0, 5: None}))
    faulty.start_stream()
    result, _ = run_board_sweep(faulty, clock, cfg)
    by_id = {r.id: r for r in result.readings}
    assert by_id["ch3"].status == "red" and by_id["ch5"].status == "open" and by_id["ch5"].railed and not result.passed
    assert set(result.blocking) == {"ch3", "ch5"}

    faulty.handle_command(protocol.encode_leadoff(cfg.loff, 1, 0, 0))
    rows = BoardTransport(faulty, clock).collect(256)[-128:]
    amplitudes = [abs(goertzel_amplitude([r[c] for r in rows], TONE_HZ, 250.0)) for c in (1, 6)]
    assert amplitudes[0] > 1000 and amplitudes[1] == pytest.approx(amplitudes[0], rel=0.05)

    epochs = board.injection_epochs
    active = [(start, epochs[i + 1][0] if i + 1 < len(epochs) else 10 ** 9) for i, (start, _, sp, sn) in enumerate(epochs) if sp or sn]
    assert len(epochs) == 11 and epochs[-1][2:] == (0, 0) and len(active) == 9
    outside = inside = 0
    for payload in transport.packets:
        counter, samples, _ = protocol.parse_ads_packet(payload)
        for k, row in enumerate(samples):
            n = counter * 20 + k
            if any(a <= n < b for a, b in active):
                inside += 1
            else:
                outside += 1
                assert row == sim_counts(4, n)
    assert outside > 80 and inside > 9 * 200
    sd = board.export_sd(tmp_path)
    exported = list(csv.reader((sd / "SIMULATED_exg.csv").open()))[1:]
    first_active = active[0][0]
    for n in (first_active + 5, first_active + 300):
        assert [int(v) for v in exported[n][1:9]] == sim_counts(4, n)

    recording = SimBoard("ear", clock=clock, faults=SimFaults(session_state=protocol.SESSION_RECORDING))
    assert protocol.decode_leadoff_ack(recording.handle_command(protocol.encode_leadoff(cfg.loff, 0, 1, 0))[0]).status == 4
    refused, _ = run_board_sweep(recording, clock, cfg)
    assert "RECORDING" in refused.error and recording.injection_epochs == []


def session(board: SimBoard, state: int, flags: int = 0, uptime_s: float = 0.0) -> protocol.SessionAck:
    return protocol.decode_session_ack(board.handle_command(protocol.encode_session_set(state, flags, 1.0e9, uptime_s))[0])


def test_sim_session_transitions():
    clock = Clock()
    board = SimBoard("ear", clock=clock)
    ok, bad_state, bad_time = protocol.SESSION_STATUS_OK, protocol.SESSION_STATUS_BAD_STATE, protocol.SESSION_STATUS_BAD_TIME
    prepare, recording, fault, scheduled = protocol.SESSION_PREPARE, protocol.SESSION_RECORDING, protocol.SESSION_FAULT, protocol.SESSION_FLAG_SCHEDULED
    assert board.session_state == prepare
    assert session(board, recording, 0, board.uptime() + 1).status == bad_time
    assert session(board, recording, scheduled, board.uptime() + 120).status == bad_time
    ack = session(board, recording, scheduled, board.uptime() + 1)
    assert (ack.status, ack.state, ack.flags & scheduled) == (ok, prepare, scheduled)
    again = session(board, recording, scheduled, board.uptime() + 2)
    assert (again.status, again.state, again.flags & scheduled) == (bad_state, prepare, scheduled)
    assert protocol.decode_leadoff_ack(board.handle_command(protocol.encode_leadoff(0x02, 0, 1, 0))[0]).status == 4
    cancel = session(board, prepare)
    assert (cancel.status, cancel.state, cancel.flags) == (ok, prepare, 0) and board.pending_start is None
    session(board, recording, scheduled, board.uptime() + 1)
    clock.t += 1.5
    assert session(board, protocol.SESSION_QUERY).state == recording
    assert session(board, recording, scheduled, board.uptime() + 1).status == bad_state
    assert session(board, prepare).state == prepare and board.meta_lines == ["close SIMULATED_exg.csv"]
    assert session(board, fault).state == fault and session(board, recording, scheduled, board.uptime() + 1).status == bad_state
    assert session(board, prepare).status == ok and session(board, 3).status == bad_state and session(board, 4).status == bad_state

    board.handle_command(protocol.encode_leadoff(0x02, 1, 0, 0))
    assert session(board, prepare).leadoff_active and not session(board, fault).leadoff_active

    replies = [board.handle_command(protocol.encode_meta_impedance(0, ch, v, 6, ohm))[0]
               for ch, v, ohm in ((1, 0, 8000.0), (0, 3, -1.0), (9, 0, 1.0))]
    assert replies == [bytes([9, 0]), bytes([9, 0]), bytes([9, 2])] and board.handle_command(bytes([9, 0, 1]))[0] == bytes([9, 1])
    assert board.meta_lines[-2:] == ["impedance source=preflight ch=1 kohm=8.0 verdict=GOOD current_na=6",
                                     "impedance source=preflight ch=REF kohm=railed verdict=OPEN current_na=6"]


def make_link(board: SimBoard, clients: list, sink: list, log: list) -> DeviceLink:
    def factory(on_disconnect):
        clients.append(SimClient(board, on_disconnect))
        return clients[-1]

    async def sync(client):
        return await sync_with_client(client, "ear", client.address, clock=board._clock, ack_timeout_sec=SIM_ACK_TIMEOUT_SEC)

    return DeviceLink("ear", factory, sync, SIM_DATA_CHAR_UUID, sink.append, lambda name, **f: log.append((name, f)))


def test_link_request_and_anchor_one_connection():
    board, clients, sink, log = SimBoard("ear"), [], [], []
    link = make_link(board, clients, sink, log)
    assert link.start().result == "ok"
    time.sleep(0.3)
    query = lambda d: len(d) >= 20 and d[0] == 7
    ack = protocol.decode_session_ack(link.request(protocol.encode_session_query(), query, 1.0))
    assert ack.state == protocol.SESSION_PREPARE and sink
    with pytest.raises(LinkError, match="no reply"):
        link.request(protocol.encode_session_query(), lambda d: False, 0.3)
    anchor = anchor_clock(link.request_timed, 5, time.time, 1.0)
    assert anchor.echo_ok and anchor.probes == 5 and 0 <= anchor.min_rtt_sec < 1.0
    assert board.anchor == (anchor.requested_unix, anchor.requested_uptime)
    events = []
    log_fn = lambda name, **f: events.append((name, f))
    release = lambda: prepare_recording(link.request_timed, 3, 1.0, 0.2, 2.0, time.time, time.perf_counter, time.sleep, log_fn)
    first = release()
    assert not first["skipped"] and board.session_state == protocol.SESSION_RECORDING and board.recording_request["flags"] == 1
    assert [n for n, _ in events] == ["device_clock_anchor", "device_recording_start"]
    assert events[0][1]["echo_ok"] is True and events[1][1]["verified_state"] == "RECORDING"
    assert release()["skipped"] is True
    link.stop()
    assert len(clients) == 1 and clients[0].connects == 1
    with pytest.raises(LinkError, match="cannot send"):
        link.request(protocol.encode_session_query(), query, 0.3)

    lost_board, clients, sink, log = SimBoard("ear", faults=SimFaults(drop_stream_after_s=0.2)), [], [], []
    lost = make_link(lost_board, clients, sink, log)
    lost.start()
    time.sleep(0.8)
    with pytest.raises(LinkError, match="cannot send"):
        lost.request(protocol.encode_session_query(), query, 0.3)
    lost.stop()
