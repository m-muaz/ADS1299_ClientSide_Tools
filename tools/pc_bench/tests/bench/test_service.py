import json
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from app.bench.config import DEFAULT_CONFIG, load_bench
from app.bench.http import make_bench_server
from app.bench.scanner import SimScanner
from app.bench.service import BenchError, BenchService
from app.devices import protocol
from app.devices.sim import FAULT_PRESETS, SimFaults
STUDY_CONFIG = Path(__file__).resolve().parents[2] / "app" / "config" / "study_subset.yaml"

ROOT = Path(__file__).resolve().parents[2]


def write_configs(tmp_path: Path, **bench_overrides) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    study = yaml.safe_load(STUDY_CONFIG.read_text(encoding="utf-8"))
    study["monitor"]["impedance"].update(window_sec=0.256, settle_sec=0.04, post_clear_discard_sec=0.2)
    study["monitor"]["clock_anchor"].update(start_lead_sec=0.2, verify_timeout_sec=2.0)
    study["monitor"]["log_interval_sec"] = 0.5
    study["impedance_precheck"]["pointer_path"] = str(tmp_path / "latest_impedance.json")
    study_path = tmp_path / "study.yaml"
    study_path.write_text(yaml.safe_dump(study), encoding="utf-8")
    bench = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    bench["bench"].update(study_config=str(study_path), session_root=str(tmp_path / "sessions"), state_poll_sec=0.2, stats_log_sec=0.5,
                          command_timeout_sec=2.0, scan_timeout_sec=0.1, **bench_overrides)
    path = tmp_path / "bench.yaml"
    path.write_text(yaml.safe_dump(bench), encoding="utf-8")
    return path


def make_service(tmp_path: Path, fault: str | None = None, participant_id: str | None = None, **bench_overrides) -> BenchService:
    cfg, pv = load_bench(write_configs(tmp_path, **bench_overrides))
    faults = SimFaults(**FAULT_PRESETS[fault]) if fault else None
    prefix = pv.devices.roster[pv.monitor.device].name_prefix
    return BenchService(cfg, pv, SimScanner(prefix), tmp_path / "bench_run", simulated=True, sim_faults=faults,
                        participant_id=participant_id)


def wait_for(fn, timeout: float = 15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting for the condition")


def connect(service: BenchService) -> None:
    entries = service.scan()["entries"]
    service.select(next(e["address"] for e in entries if e["target"]))
    service.connect()
    wait_for(lambda: service.state()["board"]["state"] != "unknown" and service.state()["link"]["packets"] > 30)


def sweep_done(service: BenchService) -> dict:
    return wait_for(lambda: (lambda sig: sig if sig["impedance"]["sweep"]["state"] == "done" else None)(service.state()["signal"]))


def log_rows(service: BenchService) -> list[dict]:
    return [json.loads(line) for line in service.log_file.read_text(encoding="utf-8").splitlines()]


def frames(service: BenchService) -> list[bytes]:
    return service.sim_board.command_log


def test_bench_sim_flow_end_to_end(tmp_path):
    service = make_service(tmp_path)
    entries = service.scan()["entries"]
    assert len(entries) == 3 and [e["name"] for e in entries if e["target"]] == ["ESP_SPP_SERVER_SIM"]
    service.select(entries[0]["address"])
    service.connect()
    state = wait_for(lambda: (lambda s: s if s["link"]["packets"] > 40 and s["link"]["rate_pps"] > 0 else None)(service.state()))
    assert state["link"]["phase"] == "streaming" and state["board"]["state"] == "PREPARE" and state["link"]["crc_fail"] == 0
    assert 10 <= state["link"]["rate_pps"] <= 14 and len(state["signal"]["channels"]) == 8 and len(state["latest"]["raw"]) == 8
    service.sweep_start(False, False)
    with pytest.raises(BenchError, match="running"):
        service.sweep_start(False, False)
    signal = sweep_done(service)
    assert len(signal["impedance"]["electrodes"]) == 10 and service.state()["signal"]["impedance"]["clear_ok"] is True
    meta = [line for line in service.sim_board.meta_lines if line.startswith("impedance source=manual")]
    assert len(meta) == 9 and meta[-1].startswith("impedance source=manual ch=REF") and "current_na=" in meta[0]

    with pytest.raises(BenchError, match="already PREPARE"):
        service.back()
    with pytest.raises(BenchError, match="confirm"):
        service.record(False)
    assert service.record(True)["board"] == "RECORDING"
    assert service.sim_board.session_state == protocol.SESSION_RECORDING and service.state()["board"]["state"] == "RECORDING"
    with pytest.raises(BenchError, match="RECORDING"):
        service.sweep_start(False, False)
    first_record = next(i for i, f in enumerate(frames(service)) if f[0] == 7 and f[1] == protocol.SESSION_RECORDING)
    assert not [f for f in frames(service)[first_record:] if f[0] == protocol.CMD_LEADOFF and (f[3] or f[4])]

    with pytest.raises(BenchError, match="choose stop or detach"):
        service.disconnect(None)
    service.disconnect("stop")
    state = service.state()
    assert state["link"]["phase"] == "disconnected" and service.sim_board.session_state == protocol.SESSION_PREPARE
    service.shutdown()

    rows = log_rows(service)
    assert service.log_file.name == "SIMULATED_bench_log.jsonl" and all(r["schema_version"] == "bench-0.1" and r["simulated"] for r in rows)
    seqs = [r["seq"] for r in rows]
    assert seqs == sorted(set(seqs))
    events = [r["event"] for r in rows]
    link_steps = [r["fields"]["step"] for r in rows if r["event"] == "device_link_step"]
    assert link_steps == ["connected", "services", "mtu", "sync", "subscribed", "start_stream_sent"]
    order = [events.index(n) for n in ("scan_result", "device_selected", "connect_start", "device_link_step", "device_link_open", "board_state",
                                       "record_confirmed", "device_recording_start")]
    assert order == sorted(order) and "stream_stats" in events and "bench_exit" in events
    assert not [r for r in rows if r["level"] == "error"]
    names = sorted(p.name for p in (tmp_path / "bench_run").iterdir())
    assert names == sorted(["SIMULATED_bench_log.jsonl", "SIMULATED_ble_packets_1.bin", "SIMULATED_ble_packets_1_meta.json",
                            "SIMULATED_signal_quality.jsonl", "SIMULATED_impedance_sweeps.jsonl", "SIMULATED_bench_summary.json",
                            "SIMULATED_impedance_precheck.json"])
    assert (tmp_path / "bench_run" / "SIMULATED_ble_packets_1.bin").read_bytes().startswith(b"EXGPKT01")


def test_bench_connect_to_recording_board_never_writes(tmp_path):
    service = make_service(tmp_path / "a", fault="boot_recording")
    connect(service)
    board = service.sim_board
    sync = next(r for r in log_rows(service) if r["event"] == "device_link_step" and r["fields"]["step"] == "sync")
    assert sync["fields"]["skipped"] is True and board.unix_time_at_sync is None
    assert all(f[0] == protocol.CMD_START_STREAM or (f[0] == 7 and f[1] == 0xFF) for f in frames(service))
    actions = service.state()["actions"]
    assert service.state()["board"]["state"] == "RECORDING"
    assert all(not actions[a]["enabled"] for a in ("impedance", "monitor", "back", "record")) and "RECORDING" in actions["impedance"]["reason"]
    assert actions["detach"]["enabled"] and actions["disconnect"]["needs_choice"]
    service.detach()
    assert service.state()["link"]["phase"] == "disconnected" and board.session_state == protocol.SESSION_RECORDING
    assert protocol.CMD_STOP_STREAM not in [f[0] for f in frames(service)]
    service.connect()
    wait_for(lambda: service.state()["board"]["state"] == "RECORDING")
    assert board.unix_time_at_sync is None
    service.shutdown()
    assert board.session_state == protocol.SESSION_RECORDING
    assert json.loads((tmp_path / "a" / "bench_run" / "SIMULATED_bench_summary.json").read_text())["exit_action"] == "detach"

    stopping = make_service(tmp_path / "b", fault="boot_recording", exit_action_if_recording="stop")
    connect(stopping)
    stopping.shutdown()
    assert stopping.sim_board.session_state == protocol.SESSION_PREPARE

    sweeping = make_service(tmp_path / "c")
    connect(sweeping)
    sweeping.sweep_start(True, True)
    wait_for(lambda: sweeping.state()["signal"]["impedance"]["sweep"]["state"] == "running")
    sweeping.shutdown()
    assert sweeping.sim_board.leadoff == (0x02, 0, 0)
    summary = json.loads((tmp_path / "c" / "bench_run" / "SIMULATED_bench_summary.json").read_text())
    assert summary["leadoff_clear_ok"] is True and summary["sim_command_log"] and summary["connections"][0]["packets"] > 0


def call(base: str, path: str, body=None, raw: bytes | None = None) -> tuple[int, dict | bytes]:
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    request = urllib.request.Request(base + path, data=data, method="GET" if data is None and body is None else "POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = response.read()
            return response.status, json.loads(payload) if response.headers["Content-Type"].startswith("application/json") else payload
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def test_bench_http_routes(tmp_path):
    service = make_service(tmp_path)
    server = make_bench_server(service, "T1", ROOT / "app" / "webui" / "bench", ROOT / "app" / "webui" / "operator")
    import threading

    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        for path in ("/bench/wrong/", "/bench/wrong/api/state", "/bench/wrong/api/log"):
            assert call(base, path)[0] == 403
        for path in ("api/scan", "api/connect", "api/session/record", "api/shutdown"):
            assert call(base, f"/bench/wrong/{path}", {})[0] == 403
        status, page = call(base, "/bench/T1/")
        assert status == 200 and b"Device bench" in page and b"SIMULATED" in page
        assert call(base, "/bench/T1/panels.js")[0] == 200 and call(base, "/bench/T1/operator.js")[0] == 404
        assert call(base, "/bench/T1/../../etc/passwd")[0] == 404
        state = call(base, "/bench/T1/api/state")[1]
        assert {"schema_version", "simulated", "link", "scan", "board", "actions", "diagram", "latest", "signal", "flags_hint"} <= set(state)
        assert state["simulated"] is True and state["link"]["phase"] == "disconnected" and state["scan"]["state"] == "idle"
        assert state["actions"]["connect"] == {"enabled": False, "reason": "select a device", "needs_choice": False}
        assert call(base, "/bench/T1/api/select", {"address": "nope"})[0] == 400
        assert call(base, "/bench/T1/api/scan", raw=b"{not json")[0] == 400
        assert call(base, "/bench/T1/api/session/record", {"confirm": True})[0] == 400
        entries = call(base, "/bench/T1/api/scan", {})[1]["entries"]
        assert len(entries) == 3 and sum(e["target"] for e in entries) == 1
        target = next(e for e in entries if e["target"])
        assert call(base, "/bench/T1/api/select", {"address": target["address"]})[0] == 200
        assert call(base, "/bench/T1/api/connect", {})[0] == 200
        wait_for(lambda: call(base, "/bench/T1/api/state")[1]["link"]["packets"] > 20)
        assert call(base, "/bench/T1/api/session/arm", {})[0] == 404
        assert call(base, "/bench/T1/api/session/prepare", {})[0] == 400
        status, err = call(base, "/bench/T1/api/session/record", {})
        assert status == 400 and "confirm" in err["error"]
        everything = call(base, "/bench/T1/api/log?after=0")[1]
        later = call(base, f"/bench/T1/api/log?after={everything['last_seq'] - 2}")[1]
        assert len(later["rows"]) <= 3 and all(r["seq"] > everything["last_seq"] - 2 for r in later["rows"])
        assert call(base, "/bench/T1/api/disconnect", {})[0] == 200
    finally:
        service.shutdown()
        server.shutdown()
        server.server_close()


def test_bench_display_filter_settings(tmp_path):
    service = make_service(tmp_path)
    connect(service)
    display = wait_for(lambda: (lambda d: d if len(d["traces"]) == 8 and len(d["traces"][0]) >= 100 else None)(service.state()["display"]))
    assert display["settings"] == {"notch_hz": 60, "band": "1-50", "window_sec": 10, "sample_rate_hz": 250}
    assert all(len(t) <= 600 for t in display["traces"])
    before = service.state()
    assert len(before["latest"]["raw"]) == 8 and len(before["signal"]["channels"]) == 8

    assert service.set_display({"notch_hz": 50, "band": "off", "window_sec": 1})["settings"]["notch_hz"] == 50
    one_sec = wait_for(lambda: (lambda d: d if len(d["traces"][0]) == 250 else None)(service.state()["display"]))
    assert one_sec["settings"]["window_sec"] == 1 and one_sec["stride"] == 1 and len(one_sec["traces"]) == 8
    for bad in ({"notch_hz": 25, "band": "off", "window_sec": 1}, {"notch_hz": 60, "band": "2-40", "window_sec": 1},
                {"notch_hz": 60, "band": "off", "window_sec": 3}, {"notch_hz": 60, "band": "off"}):
        with pytest.raises(BenchError):
            service.set_display(bad)
    assert service.state()["display"]["settings"]["notch_hz"] == 50
    service.shutdown()
    assert make_service(tmp_path / "idle").state()["display"]["traces"] == []


def test_bench_saves_precheck_and_pointer(tmp_path):
    service = make_service(tmp_path, participant_id="P01")
    with pytest.raises(BenchError, match="participant ID is empty"):
        service.set_participant({"participant_id": "  "})
    connect(service)
    service.sweep_start(False, False)
    signal = sweep_done(service)
    service.shutdown()
    session = tmp_path / "bench_run"
    record = json.loads((session / "SIMULATED_impedance_precheck.json").read_text(encoding="utf-8"))
    assert record["schema_version"] == "imp-precheck-0.2" and record["simulated"] is True
    assert record["participant_id"] == "P01" and record["board"]["address"] == "SIM:00:00:00"
    assert len(record["electrodes"]) == 10 and record["electrodes"] == signal["impedance"]["electrodes"]
    assert record["passed"] is signal["impedance"]["result"]["passed"] and record["clear_ok"] is True
    pointer = json.loads((tmp_path / "latest_impedance.json").read_text(encoding="utf-8"))
    assert pointer["schema_version"] == "imp-precheck-ptr-0.1" and Path(pointer["path"]) == (session / "SIMULATED_impedance_precheck.json").resolve()
    assert not list(session.glob("*.tmp"))
    assert any(r["event"] == "impedance_precheck_saved" for r in log_rows(service))
