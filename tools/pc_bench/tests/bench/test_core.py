import pytest
import yaml

from app.bench.config import DEFAULT_CONFIG, BenchConfig, BenchConfigError
from app.bench.core import (BOARD_EDGES, FAULT, PREPARE, RECORDING, BenchContext, BenchLog, allowed_actions,
                            check_link_edge, latest_row, level_for, rate_per_sec, source_for)
from app.devices import protocol


def ctx(**changes) -> BenchContext:
    base = dict(link_phase="streaming", selected=True, board=PREPARE, pending=False, sweep_running=False, clear_ok=True, busy=None)
    return BenchContext(**{**base, **changes})


CASES = [
    (dict(), {"impedance": None, "monitor": None, "record": None, "stop": "not RECORDING",
              "detach": "only allowed in RECORDING", "back": "already PREPARE", "disconnect": None, "scan": "disconnect first",
              "connect": "disconnect first", "sweep_stop": "no sweep running"}),
    (dict(board=RECORDING), {"impedance": "RECORDING", "monitor": "RECORDING", "record": "already RECORDING", "stop": None,
                             "detach": None, "back": "use Stop"}),
    (dict(pending=True), {"impedance": "pending", "record": "already scheduled", "stop": None, "back": None}),
    (dict(board=FAULT), {"impedance": "Back to PREPARE", "record": "Back to PREPARE", "stop": "not RECORDING", "back": None}),
    (dict(link_phase="disconnected", board=None), {"scan": None, "connect": None, "impedance": "not streaming", "disconnect": "not connected"}),
    (dict(link_phase="disconnected", board=None, selected=False), {"connect": "select a device"}),
    (dict(link_phase="lost", board=None), {"scan": None, "connect": None, "disconnect": None, "back": "not streaming", "detach": "not streaming"}),
    (dict(board=None), {"back": "unknown", "record": "unknown", "impedance": "unknown"}),
    (dict(clear_ok=False), {"record": "not confirmed"}),
    (dict(sweep_running=True), {"impedance": "running", "record": "stop the sweep", "back": "stop the sweep", "sweep_stop": None}),
    (dict(busy="record"), {name: "busy: record" for name in allowed_actions(ctx())}),
]


def test_action_table_and_edges():
    for changes, expected in CASES:
        actions = allowed_actions(ctx(**changes))
        for name, reason in expected.items():
            action = actions[name]
            assert action.enabled == (reason is None), (changes, name, action)
            assert reason is None or reason in action.reason, (changes, name, action)
    assert allowed_actions(ctx(board=RECORDING))["disconnect"].needs_choice and not allowed_actions(ctx())["disconnect"].needs_choice
    assert "arm" not in allowed_actions(ctx()) and "settling" not in allowed_actions(ctx())

    check_link_edge("connecting", "connected")
    with pytest.raises(AssertionError):
        check_link_edge("disconnected", "streaming")
    firmware = {(e["from"], e["to"]) for e in BOARD_EDGES if e["firmware"]}
    assert firmware == {("PREPARE", "RECORDING"), ("RECORDING", "PREPARE"), ("FAULT", "PREPARE"), ("PREPARE", "FAULT"), ("RECORDING", "FAULT")}
    assert not any(e["bench"] and e["to"] == "FAULT" for e in BOARD_EDGES)
    assert {(e["from"], e["to"]) for e in BOARD_EDGES if e["bench"]} == {("PREPARE", "RECORDING"), ("RECORDING", "PREPARE"), ("FAULT", "PREPARE")}

    ring = BenchLog(3)
    rows = [ring.append("info", "app", f"e{i}", {"i": i, "xs": [1, 2]}, 10.0 + i, 20.0 + i) for i in range(5)]
    assert [r["seq"] for r in rows] == [1, 2, 3, 4, 5] and [r["seq"] for r in ring.since(0)] == [3, 4, 5]
    assert [r["seq"] for r in ring.since(4)] == [5] and rows[0]["message"] == "i=0 xs=[2]"
    assert (level_for("device_link_error"), level_for("impedance_sweep_failed"), level_for("state_poll_failed"), level_for("session_detach"),
            level_for("device_link_lost"), level_for("impedance_sweep_refused"), level_for("board_state")) == (
        "error", "error", "warn", "warn", "warn", "warn", "info")
    assert (source_for("scan_result"), source_for("device_link_step"), source_for("device_recording_start"), source_for("stream_gap"),
            source_for("impedance_sweep_end"), source_for("bench_start")) == ("scan", "link", "session", "stream", "impedance", "app")

    assert rate_per_sec([100 + 0.08 * i for i in range(63)], 105.0, 5.0) == pytest.approx(12.5)
    assert rate_per_sec([1.0], 2.0, 5.0) == 0.0 and rate_per_sec([], 2.0, 5.0) == 0.0
    packet = protocol.build_ads_packet(7, [[i + k for k in range(8)] for i in range(20)], [0.0] * 20)
    row = latest_row(packet, 0.5)
    assert row["counter"] == 7 and row["raw"] == [19 + k for k in range(8)] and row["uv"][0] == pytest.approx(9.5)
    assert latest_row(packet[:-1] + b"\x00", 0.5) is None

    raw = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))["bench"]
    assert BenchConfig.from_mapping(raw).window_size == (1280, 900)
    bad = [({k: v for k, v in raw.items() if k != "scan_timeout_sec"}, "scan_timeout_sec"), ({**raw, "extra": 1}, "extra"),
           ({**raw, "state_poll_sec": 9.0}, "state_poll_sec"), ({**raw, "exit_action_if_recording": "quit"}, "exit_action_if_recording"),
           ({**raw, "log_ring_lines": 0}, "log_ring_lines"), ({**raw, "window_size": [1280]}, "window_size")]
    for mapping, key in bad:
        with pytest.raises(BenchConfigError, match=key):
            BenchConfig.from_mapping(mapping)


def test_bench_display_config_fails_loud():
    raw = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))["bench"]
    assert BenchConfig.from_mapping(raw).display.as_dict() == {"notch_hz": 60, "band": "1-50", "window_sec": 10}
    bad = [({**raw, "display": {"notch_hz": 25, "band": "1-50", "window_sec": 10}}, "notch_hz"),
           ({**raw, "display": {"notch_hz": 60, "band": "2-40", "window_sec": 10}}, "band"),
           ({**raw, "display": {"notch_hz": 60, "band": "1-50"}}, "window_sec"),
           ({**raw, "display": {"notch_hz": 60, "band": "1-50", "window_sec": 10, "x": 1}}, "display"),
           ({k: v for k, v in raw.items() if k != "display"}, "display")]
    for mapping, key in bad:
        with pytest.raises(BenchConfigError, match=key):
            BenchConfig.from_mapping(mapping)
