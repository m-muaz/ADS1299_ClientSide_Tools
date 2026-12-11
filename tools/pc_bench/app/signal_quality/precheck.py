"""Bench impedance pre-check record: build and validate (pure; no I/O, clock or randomness)."""

from dataclasses import asdict

from .impedance import ImpedanceConfig, SweepResult

SCHEMA_VERSION = "imp-precheck-0.2"
POINTER_SCHEMA = "imp-precheck-ptr-0.1"
PARTICIPANT_MAX_CHARS = 64
CLOCKS = "finished_host_utc and saved_host_utc are time.time on the bench PC"
REQUIRED_KEYS = ("schema_version", "simulated", "clocks", "finished_host_utc", "saved_host_utc", "sweep_id", "participant_id",
                 "board", "bench_session_dir", "connection", "board_session_state", "config", "passed", "blocking", "incomplete",
                 "error", "clear_ok", "electrodes", "readings")
CONFIG_KEYS = ("current", "series_ohm", "green_max_kohm", "amber_max_kohm", "pass_max", "measure_reference", "required_channels",
               "window_sec", "settle_sec")


class PrecheckError(ValueError):
    pass


def validate_participant_id(value: object) -> str:
    if not isinstance(value, str):
        raise PrecheckError("participant ID must be text")
    text = value.strip()
    if not text:
        raise PrecheckError("participant ID is empty")
    if len(text) > PARTICIPANT_MAX_CHARS or not text.isprintable():
        raise PrecheckError(f"participant ID must be at most {PARTICIPANT_MAX_CHARS} printable characters")
    return text


def study_config(icfg: ImpedanceConfig, required_channels: tuple[int, ...]) -> dict:
    return {"current": icfg.current, "series_ohm": icfg.series_ohm, "green_max_kohm": icfg.green_max_kohm,
            "amber_max_kohm": icfg.amber_max_kohm, "pass_max": icfg.pass_max, "measure_reference": icfg.measure_reference,
            "required_channels": list(required_channels), "window_sec": icfg.window_sec, "settle_sec": icfg.settle_sec}


def build_record(result: SweepResult, electrodes: list[dict], icfg: ImpedanceConfig, required_channels: tuple[int, ...],
                 finished_utc: float, saved_utc: float, simulated: bool, participant_id: str | None) -> dict:
    return {
        "schema_version": SCHEMA_VERSION, "simulated": simulated, "clocks": CLOCKS,
        "finished_host_utc": finished_utc, "saved_host_utc": saved_utc, "sweep_id": result.sweep_id,
        "participant_id": participant_id, "board": None, "bench_session_dir": None, "connection": None,
        "board_session_state": result.board_state, "config": study_config(icfg, required_channels),
        "passed": result.passed, "blocking": list(result.blocking), "incomplete": result.incomplete, "error": result.error,
        "clear_ok": result.clear_ok, "electrodes": [dict(e) for e in electrodes],
        "readings": [{k: v for k, v in asdict(r).items() if k != "side"} for r in result.readings],
    }


def age_sec(record: dict, now_utc: float) -> float:
    return now_utc - record["finished_host_utc"]


def validate_record(record: dict, *, now_utc: float, max_age_sec: float, run_simulated: bool, icfg: ImpedanceConfig,
                    required_channels: tuple[int, ...], participant_id: str) -> None:
    missing = [k for k in REQUIRED_KEYS if k not in record]
    if missing:
        raise PrecheckError(f"precheck is missing {missing}")
    if record["schema_version"] != SCHEMA_VERSION:
        raise PrecheckError(f"precheck schema_version {record['schema_version']!r} is not {SCHEMA_VERSION!r}")
    if record["simulated"] != run_simulated:
        if record["simulated"]:
            raise PrecheckError("precheck is simulated (SIMULATED) but this run uses real devices")
        raise PrecheckError("precheck is real but this run uses simulated devices: a real precheck is refused in a sim run")
    if record["error"] is not None or record["incomplete"] or not record["clear_ok"]:
        raise PrecheckError("precheck sweep did not complete cleanly (error, incomplete or lead-off not cleared)")
    board = record["board"]
    if not isinstance(board, dict) or not isinstance(board.get("address"), str) or not board["address"]:
        raise PrecheckError("precheck has no board address")
    age = age_sec(record, now_utc)
    if age < 0:
        raise PrecheckError("precheck finished_host_utc is in the future: check the clocks, then measure again")
    if age > max_age_sec:
        raise PrecheckError(f"precheck is older than {max_age_sec / 60:g} min (age {age / 60:.1f} min): measure again at the bench")
    if record["participant_id"] is None:
        raise PrecheckError("precheck has no participant_id: set the participant ID in the bench before measuring")
    if record["participant_id"] != participant_id:
        raise PrecheckError(f"precheck was measured for participant {record['participant_id']!r}, this run is for {participant_id!r}")
    expected = study_config(icfg, required_channels)
    for key in CONFIG_KEYS:
        if record["config"].get(key) != expected[key]:
            raise PrecheckError(f"precheck was measured with {key}={record['config'].get(key)!r}, this run uses {expected[key]!r}")


def check_board(record: dict, address: str) -> None:
    precheck_address = record["board"]["address"]
    if precheck_address.casefold() != address.casefold():
        raise PrecheckError(f"board address {address} is not the board the precheck was measured on ({precheck_address})")

