from dataclasses import dataclass, fields
from pathlib import Path

import yaml

from app.bench.relay import LOOPBACK_HOSTS, RELAY_PORT_RANGE, RelaySettings
from app.signal_quality.display_filter import DisplayError, DisplaySettings
from app.signal_quality.monitor_config import StudyView, study_view_from_dict

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "app" / "config" / "bench_config.yaml"
EXIT_ACTIONS = ("detach", "stop")
RELAY_KEYS = {"enabled", "host", "port", "allow_non_loopback"}


class BenchConfigError(ValueError):
    pass


@dataclass(frozen=True)
class BenchConfig:
    study_config: str
    session_root: str
    scan_timeout_sec: float
    command_timeout_sec: float
    state_poll_sec: float
    stats_log_sec: float
    rate_window_sec: float
    log_ring_lines: int
    packet_log: bool
    window_size: tuple[int, int]
    exit_action_if_recording: str
    display: DisplaySettings
    relay: RelaySettings

    @classmethod
    def from_mapping(cls, raw: object) -> "BenchConfig":
        if not isinstance(raw, dict):
            raise BenchConfigError("bench: expected a mapping")
        names = {f.name for f in fields(cls)}
        missing, unknown = sorted(names - set(raw)), sorted(set(raw) - names)
        if missing or unknown:
            raise BenchConfigError(f"bench: missing keys {missing}, unknown keys {unknown}")
        size = raw["window_size"]
        if not (isinstance(size, (list, tuple)) and len(size) == 2 and all(isinstance(v, int) and v > 0 for v in size)):
            raise BenchConfigError("bench.window_size must be [width, height] of positive integers")
        display_raw = raw["display"]
        if not isinstance(display_raw, dict) or set(display_raw) != {"notch_hz", "band", "window_sec"}:
            raise BenchConfigError(f"bench.display must be a mapping with notch_hz, band, window_sec; got {display_raw!r}")
        try:
            display = DisplaySettings(**display_raw)
        except DisplayError as exc:
            raise BenchConfigError(f"bench.display: {exc}") from exc
        cfg = cls(**{**raw, "window_size": (size[0], size[1]), "display": display, "relay": _relay_settings(raw["relay"])})
        cfg.validate()
        return cfg

    def validate(self) -> None:
        for key in ("scan_timeout_sec", "command_timeout_sec", "state_poll_sec", "stats_log_sec", "rate_window_sec"):
            value = getattr(self, key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise BenchConfigError(f"bench.{key} must be a positive number, got {value!r}")
        if self.state_poll_sec > self.stats_log_sec:
            raise BenchConfigError("bench.state_poll_sec must be <= bench.stats_log_sec")
        if isinstance(self.log_ring_lines, bool) or not isinstance(self.log_ring_lines, int) or self.log_ring_lines < 1:
            raise BenchConfigError("bench.log_ring_lines must be an integer >= 1")
        if not isinstance(self.packet_log, bool):
            raise BenchConfigError("bench.packet_log must be true or false")
        if self.exit_action_if_recording not in EXIT_ACTIONS:
            raise BenchConfigError(f"bench.exit_action_if_recording must be one of {EXIT_ACTIONS}, got {self.exit_action_if_recording!r}")
        if not isinstance(self.study_config, str) or not isinstance(self.session_root, str):
            raise BenchConfigError("bench.study_config and bench.session_root must be paths")


def _relay_settings(raw: object) -> RelaySettings:
    if not isinstance(raw, dict) or set(raw) != RELAY_KEYS:
        raise BenchConfigError(f"bench.relay must be a mapping with keys {sorted(RELAY_KEYS)}; got {raw!r}")
    enabled, host, port, allow = raw["enabled"], raw["host"], raw["port"], raw["allow_non_loopback"]
    if not isinstance(enabled, bool) or not isinstance(allow, bool):
        raise BenchConfigError("bench.relay.enabled and bench.relay.allow_non_loopback must be true or false")
    if not isinstance(host, str) or not host:
        raise BenchConfigError(f"bench.relay.host must be a host name or IP, got {host!r}")
    if host not in LOOPBACK_HOSTS and not allow:
        raise BenchConfigError(f"bench.relay.host {host!r} is not loopback; set bench.relay.allow_non_loopback: true to send off-machine")
    if isinstance(port, bool) or not isinstance(port, int) or not RELAY_PORT_RANGE[0] <= port <= RELAY_PORT_RANGE[1]:
        raise BenchConfigError(f"bench.relay.port must be an integer in {RELAY_PORT_RANGE[0]}-{RELAY_PORT_RANGE[1]}, got {port!r}")
    return RelaySettings(enabled=enabled, host=host, port=port)


def resolve(path: str) -> Path:
    p = Path(path)
    return p if p.is_absolute() else ROOT / p


def load_bench(path: str | Path = DEFAULT_CONFIG) -> tuple[BenchConfig, StudyView]:
    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    if not isinstance(raw, dict) or "bench" not in raw:
        raise BenchConfigError(f"{path}: missing the 'bench' section")
    cfg = BenchConfig.from_mapping(raw["bench"])
    study = resolve(cfg.study_config)
    if not study.is_file():
        raise BenchConfigError(f"bench.study_config {study} does not exist")
    with open(study, "r", encoding="utf-8") as f:
        return cfg, study_view_from_dict(yaml.safe_load(f))
