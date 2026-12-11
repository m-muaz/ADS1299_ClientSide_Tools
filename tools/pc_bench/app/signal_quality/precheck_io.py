"""File adapter for the bench impedance pre-check: atomic save, pointer resolution and load (plan X21)."""

import hashlib
import json
from pathlib import Path

from app.eventlog.store import SessionStore
from app.signal_quality.precheck import POINTER_SCHEMA, PrecheckError

PRECHECK_NAME = "impedance_precheck.json"
POINTER_FILE_NAME = "latest_impedance.json"


def pointer_location(pointer_path: str, root: Path) -> Path:
    path = Path(pointer_path)
    return path if path.is_absolute() else root / path


def save(record: dict, session_dir: Path, pointer: Path, simulated: bool, now_utc: float) -> Path:
    prefix = "SIMULATED_" if simulated else ""
    path = Path(session_dir) / (prefix + PRECHECK_NAME)
    SessionStore(path.parent).write_json(path.name, record)
    SessionStore(pointer.parent).write_json(pointer.name, {
        "schema_version": POINTER_SCHEMA, "path": str(path.resolve()), "saved_host_utc": now_utc,
        "simulated": simulated, "sweep_id": record["sweep_id"]})
    return path


def load(spec: str, pointer_path: str, root: Path) -> tuple[dict, Path, str]:
    if spec == "latest":
        pointer_file = pointer_location(pointer_path, root)
        if not pointer_file.is_file():
            raise PrecheckError(f"no pointer file at {pointer_file}: run the bench impedance check first, then rerun")
        pointer = _read_json(pointer_file)
        if pointer.get("schema_version") != POINTER_SCHEMA or not isinstance(pointer.get("path"), str):
            raise PrecheckError(f"pointer file {pointer_file} is not a {POINTER_SCHEMA} record")
        path = Path(pointer["path"])
    else:
        path = Path(spec)
    if not path.is_file():
        raise PrecheckError(f"bench pre-check file not found: {path}")
    raw = path.read_bytes()
    try:
        record = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise PrecheckError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(record, dict):
        raise PrecheckError(f"{path} does not hold a JSON object")
    return record, path, hashlib.sha256(raw).hexdigest()


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PrecheckError(f"cannot read {path}: {exc}") from exc

