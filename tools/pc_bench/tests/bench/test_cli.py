import json
import threading

from app.bench.cli import main
from app.devices.sim import FAULT_PRESETS
from tests.bench.test_service import call, wait_for, write_configs


def test_cli_sim_and_flags(tmp_path, capsys):
    assert main(["--sim-fault", "boot_recording"]) == 2
    assert "--sim-fault needs --sim" in capsys.readouterr().err

    urls, result = [], []
    config = write_configs(tmp_path)
    args = ["--sim", "--ui", "browser", "--port", "0", "--token", "T", "--config", str(config), "--session-root", str(tmp_path / "out"), "--no-open"]
    thread = threading.Thread(target=lambda: result.append(main(args, on_ready=urls.append)), daemon=True)
    thread.start()
    base = wait_for(lambda: urls[0].rstrip("/").rsplit("/bench/", 1)[0] if urls else None)
    assert urls[0] == f"{base}/bench/T/" and f"bench: {urls[0]}" in capsys.readouterr().out
    state = call(base, "/bench/T/api/state")[1]
    assert state["simulated"] is True and state["link"]["phase"] == "disconnected"
    assert call(base, "/bench/T/api/shutdown", {})[0] == 200
    thread.join(timeout=15)
    assert result == [0]
    summaries = list((tmp_path / "out").glob("bench_*/SIMULATED_bench_summary.json"))
    assert len(summaries) == 1 and json.loads(summaries[0].read_text())["simulated"] is True

    assert {"connect_fail", "no_ack", "high_impedance", "open_electrode", "boot_recording", "sd_fail"} == set(FAULT_PRESETS)
