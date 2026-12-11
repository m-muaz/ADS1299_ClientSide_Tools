import socket
import struct

import pytest
import yaml

from app.bench.config import DEFAULT_CONFIG, BenchConfig, BenchConfigError
from app.bench.service import BenchError
from app.bench.relay import DATAGRAM_BYTES, RelayFormatter, RelaySettings
from tests.bench.test_service import connect, log_rows, make_service, sweep_done, wait_for

UV_PER_COUNT = 2 * 4.5 / 24 / 2**24 * 1e6


def counts_for(n: int) -> list[int]:
    return [n * 100 + k - 300 for k in range(8)]


def decode(datagram: bytes) -> list[tuple[float, ...]]:
    flat = struct.unpack("<96d", datagram)
    return [flat[i * 32:(i + 1) * 32] for i in range(3)]


def test_formatter_wire_layout_and_carry():
    fmt = RelayFormatter()
    datagrams = []
    for block in range(10):
        samples = [counts_for(block * 20 + j) for j in range(20)]
        stamps = [1000.0 + (block * 20 + j) / 250 for j in range(20)]
        datagrams += fmt.push_block(samples, stamps)
        assert fmt.queued == (block + 1) * 20 % 3
    assert len(datagrams) == 66 and all(len(d) == DATAGRAM_BYTES == 768 for d in datagrams)
    rows = [row for d in datagrams for row in decode(d)]
    assert len(rows) == 198
    for n, row in enumerate(rows):
        assert row[0] == n
        assert row[1:9] == pytest.approx([c * UV_PER_COUNT for c in counts_for(n)], rel=1e-12)
        assert row[9:30] == (0.0,) * 21 and row[31] == 0.0
        assert row[30] == 1000.0 + n / 250


def test_formatter_drop_and_reset_keep_counter_contiguous():
    fmt = RelayFormatter()
    first = fmt.push_block([counts_for(i) for i in range(4)], [1.0] * 4)
    assert [row[0] for row in decode(first[0])] == [0, 1, 2] and fmt.queued == 1
    assert fmt.drop() == 1 and fmt.queued == 0
    assert fmt.push_block([counts_for(9), counts_for(10)], [2.0, 2.0]) == [] and fmt.queued == 2
    after = fmt.push_block([counts_for(11)], [3.0])
    assert [row[0] for row in decode(after[0])] == [3, 4, 5]
    fmt.reset()
    assert [row[0] for row in decode(fmt.push_block([counts_for(0)] * 3, [0.0] * 3)[0])] == [0, 1, 2]


class Recorder:
    def __init__(self, real, service, fail: bool = False):
        self.real, self.service, self.fail = real, service, fail
        self.sweeping_at_send: list[bool] = []

    def send(self, datagram: bytes) -> None:
        if self.fail:
            raise OSError("simulated send failure")
        conn = self.service._conn
        self.sweeping_at_send.append(conn is not None and conn.sweeping())
        self.real.send(datagram)

    def close(self) -> None:
        self.real.close()


def drain(rx: socket.socket) -> list[bytes]:
    out = []
    while True:
        try:
            out.append(rx.recv(4096))
        except socket.timeout:
            return out


def test_relay_udp_stream_sweep_toggle_and_failures(tmp_path):
    rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    rx.bind(("127.0.0.1", 0))
    rx.settimeout(0.05)
    port = rx.getsockname()[1]
    service = make_service(tmp_path, relay={"enabled": True, "host": "127.0.0.1", "port": port, "allow_non_loopback": False})
    recorder = Recorder(service._relay_sender, service)
    service._relay_sender = recorder
    connect(service)
    wait_for(lambda: service.state()["relay"]["sent"] >= 3)
    received = drain(rx)
    assert len(received) >= 3 and all(len(d) == 768 for d in received)
    counters = [row[0] for d in received for row in decode(d)]
    assert counters == list(range(len(counters)))
    assert all(row[30] > 0 and row[31] == 0 for d in received for row in decode(d))
    assert any(not s for s in recorder.sweeping_at_send)

    service.sweep_start(False, False)
    seen_suspended = wait_for(lambda: service.state()["relay"]["suspended_reason"])
    assert seen_suspended == "sweep"
    sweep_done(service)
    assert not any(recorder.sweeping_at_send), "relay sent a datagram while a sweep was running"
    wait_for(lambda: service.state()["relay"]["suspended_reason"] is None)

    recorder.fail = True
    wait_for(lambda: service.state()["relay"]["errors"] >= 3)
    assert service.state()["link"]["phase"] == "streaming" and service.state()["link"]["packets"] > 30
    errors = [r for r in log_rows(service) if r["event"] == "relay_error"]
    assert len(errors) == 1 and errors[0]["level"] == "warn"
    recorder.fail = False
    sent = service.state()["relay"]["sent"]
    wait_for(lambda: service.state()["relay"]["sent"] > sent)

    with pytest.raises(BenchError, match="true or false"):
        service.set_relay({"enabled": "yes"})
    assert service.set_relay({"enabled": False})["relay"]["enabled"] is False
    off, packets = service.state()["relay"]["sent"], service.state()["link"]["packets"]
    wait_for(lambda: service.state()["link"]["packets"] > packets + 20)
    assert service.state()["relay"]["sent"] == off
    service.set_relay({"enabled": True})
    wait_for(lambda: service.state()["relay"]["sent"] > off)
    service._relay_sender = recorder.real
    service.shutdown()
    assert [r["event"] for r in log_rows(service) if r["event"].startswith("relay_")] == ["relay_error", "relay_disabled", "relay_enabled"]
    rx.close()

    closed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    closed.bind(("127.0.0.1", 0))
    dead_port = closed.getsockname()[1]
    closed.close()
    quiet = make_service(tmp_path / "closed", relay={"enabled": True, "host": "127.0.0.1", "port": dead_port, "allow_non_loopback": False})
    connect(quiet)
    packets = quiet.state()["link"]["packets"]
    wait_for(lambda: quiet.state()["link"]["packets"] > packets + 20)
    assert quiet.state()["link"]["phase"] == "streaming" and quiet.state()["link"]["crc_fail"] == 0
    quiet.shutdown()


def test_relay_config_validation():
    raw = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))["bench"]
    assert BenchConfig.from_mapping(raw).relay == RelaySettings(enabled=True, host="127.0.0.1", port=6677)
    remote = {**raw, "relay": {**raw["relay"], "host": "192.168.1.5"}}
    with pytest.raises(BenchConfigError, match="loopback"):
        BenchConfig.from_mapping(remote)
    assert BenchConfig.from_mapping({**remote, "relay": {**remote["relay"], "allow_non_loopback": True}}).relay.host == "192.168.1.5"
    for port in (80, 65536, True, "6677"):
        with pytest.raises(BenchConfigError, match="port"):
            BenchConfig.from_mapping({**raw, "relay": {**raw["relay"], "port": port}})
    with pytest.raises(BenchConfigError, match="enabled"):
        BenchConfig.from_mapping({**raw, "relay": {**raw["relay"], "enabled": "yes"}})
    with pytest.raises(BenchConfigError, match="relay"):
        BenchConfig.from_mapping({k: v for k, v in raw.items() if k != "relay"})
    with pytest.raises(BenchConfigError, match="relay"):
        BenchConfig.from_mapping({**raw, "relay": {**raw["relay"], "extra": 1}})
