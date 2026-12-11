import dataclasses
import typing
from collections.abc import Collection
from dataclasses import dataclass

from app.bench.relay import LOOPBACK_HOSTS, RELAY_PORT_RANGE, RelaySettings
from app.signal_quality.impedance import ImpedanceConfig

GATE_MODES = ("off", "hard", "traces_only")
RELAY_KEYS = ("enabled", "host", "port")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ImpedancePrecheckConfig:
    max_age_min: float
    pointer_path: str


@dataclass(frozen=True)
class MonitorConfig:
    enabled: bool
    device: str
    gate: str
    required_channels: tuple[int, ...]
    green_hold_sec: float
    hard_gate_timeout_sec: float
    override_min_chars: int
    stale_sec: float
    update_hz: float
    log_interval_sec: float
    log_signal_quality: bool
    open_window: bool
    window_after_release: str
    quality: dict
    impedance: dict
    clock_anchor: dict
    metrics: dict
    relay: dict

    def relay_settings(self) -> RelaySettings:
        raw = self.relay
        if not isinstance(raw, dict) or set(raw) != set(RELAY_KEYS):
            raise ConfigError(f"monitor.relay needs exactly the keys {list(RELAY_KEYS)}")
        enabled, host, port = raw["enabled"], raw["host"], raw["port"]
        if not isinstance(enabled, bool):
            raise ConfigError("monitor.relay.enabled must be true or false")
        if host not in LOOPBACK_HOSTS:
            raise ConfigError(f"monitor.relay.host {host!r} must be loopback ({', '.join(LOOPBACK_HOSTS)}): the study does not relay off-machine")
        if isinstance(port, bool) or not isinstance(port, int) or not RELAY_PORT_RANGE[0] <= port <= RELAY_PORT_RANGE[1]:
            raise ConfigError(f"monitor.relay.port must be an integer in {RELAY_PORT_RANGE[0]}-{RELAY_PORT_RANGE[1]}, got {port!r}")
        return RelaySettings(enabled=enabled, host=host, port=port)


@dataclass(frozen=True)
class DeviceConfig:
    enabled: bool
    protocol: str
    storage: str
    live_stream: bool
    name_prefix: str | None = None
    device_mac: str | None = None


@dataclass(frozen=True)
class DevicesConfig:
    mode: str
    skip_sync: bool
    roster: dict  # device key -> DeviceConfig

    def enabled(self) -> dict:
        return {k: d for k, d in self.roster.items() if d.enabled}


@dataclass(frozen=True)
class StudyView:
    monitor: MonitorConfig
    impedance_precheck: ImpedancePrecheckConfig
    devices: DevicesConfig


def build_section(cls, data, where: str):
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: expected a mapping, got {type(data).__name__}")
    hints = typing.get_type_hints(cls)
    fields = {f.name: f for f in dataclasses.fields(cls) if f.name != "raw"}
    unknown = set(data) - set(fields)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {sorted(unknown)}")
    kwargs = {}
    for name, f in fields.items():
        key = f"{where}.{name}" if where else name
        if name not in data:
            if f.default is not dataclasses.MISSING:
                continue
            raise ConfigError(f"{key}: missing")
        value, hint = data[name], hints[name]
        if dataclasses.is_dataclass(hint):
            value = build_section(hint, value, key)
        elif typing.get_origin(hint) is tuple:
            if not isinstance(value, (list, tuple)):
                raise ConfigError(f"{key}: expected a list")
            value = tuple(value)
        kwargs[name] = value
    return cls(**kwargs)


def build_devices(data) -> DevicesConfig:
    if not isinstance(data, dict):
        raise ConfigError("devices: expected a mapping")
    data = dict(data)
    try:
        mode, skip_sync = data.pop("mode"), data.pop("skip_sync")
    except KeyError as e:
        raise ConfigError(f"devices.{e.args[0]}: missing") from None
    roster = {key: build_section(DeviceConfig, value, f"devices.{key}") for key, value in data.items()}
    return DevicesConfig(mode=mode, skip_sync=skip_sync, roster=roster)


def validate_monitor(m: MonitorConfig, device_keys: Collection[str]) -> list[str]:
    errors: list[str] = []

    def check(cond, msg):
        if not cond:
            errors.append(msg)

    check(m.gate in GATE_MODES, f"monitor.gate must be one of {GATE_MODES}")
    check(m.window_after_release in ("minimize", "keep"), "monitor.window_after_release must be 'minimize' or 'keep'")
    check(m.device in device_keys, f"monitor.device {m.device!r} is not a devices entry")
    check(len(m.required_channels) >= 1 and len(set(m.required_channels)) == len(m.required_channels), "monitor.required_channels must be a non-empty list without duplicates")
    check(m.hard_gate_timeout_sec >= 0, "monitor.hard_gate_timeout_sec must be >= 0 (0 = no limit)")
    check(all(v > 0 for v in (m.green_hold_sec, m.stale_sec, m.update_hz, m.log_interval_sec))
          and m.override_min_chars >= 1, "monitor timing and count values must be positive")
    check(isinstance(m.log_signal_quality, bool), "monitor.log_signal_quality must be true or false")
    try:
        m.relay_settings()
    except ConfigError as exc:
        errors.append(str(exc))
    try:
        from app.signal_quality import QualityConfig, QualityConfigError
        from app.signal_quality.band_metrics import MetricsConfig, MetricsError

        quality = QualityConfig.from_mapping(m.quality)
        check(all(1 <= ch <= quality.n_channels for ch in m.required_channels), "monitor.required_channels must lie within 1..quality.n_channels")
        try:
            metrics = MetricsConfig.from_mapping(m.metrics, quality.sample_rate_hz, quality.n_channels)
        except MetricsError as exc:
            errors.append(f"monitor.metrics: {exc}")
        else:
            check(metrics.mains_hz in quality.line_freqs_hz, "monitor.metrics.mains_hz must be one of monitor.quality.line_freqs_hz")
    except QualityConfigError as exc:
        errors.append(f"monitor.quality: {exc}")
    else:
        try:
            ImpedanceConfig.from_mapping(m.impedance).check_channels(quality.n_channels)
        except QualityConfigError as exc:
            errors.append(f"monitor.impedance: {exc}")
    anchor = m.clock_anchor if isinstance(m.clock_anchor, dict) else {}
    number = lambda key: isinstance(anchor.get(key), (int, float)) and not isinstance(anchor.get(key), bool)
    check(set(anchor) == {"enabled", "probes", "start_lead_sec", "verify_timeout_sec"} and isinstance(anchor.get("probes"), int)
          and anchor["probes"] >= 1 and number("start_lead_sec") and anchor["start_lead_sec"] >= 0
          and number("verify_timeout_sec") and anchor["verify_timeout_sec"] > 0,
          "monitor.clock_anchor needs exactly enabled, probes (integer >= 1), start_lead_sec (>= 0) and verify_timeout_sec (> 0)")
    return errors


def validate_impedance_precheck(ip: ImpedancePrecheckConfig) -> list[str]:
    errors: list[str] = []
    if not (isinstance(ip.max_age_min, (int, float)) and not isinstance(ip.max_age_min, bool) and ip.max_age_min > 0):
        errors.append("impedance_precheck.max_age_min must be a number > 0")
    if not (isinstance(ip.pointer_path, str) and ip.pointer_path.strip() != ""):
        errors.append("impedance_precheck.pointer_path must be a non-empty string")
    return errors


def study_view_from_dict(raw: object) -> StudyView:
    if not isinstance(raw, dict):
        raise ConfigError("study config: expected a mapping")
    for name in ("monitor", "impedance_precheck", "devices"):
        if name not in raw:
            raise ConfigError(f"{name}: missing")
    monitor = build_section(MonitorConfig, raw["monitor"], "monitor")
    precheck = build_section(ImpedancePrecheckConfig, raw["impedance_precheck"], "impedance_precheck")
    devices = build_devices(raw["devices"])
    errors = validate_monitor(monitor, devices.roster) + validate_impedance_precheck(precheck)
    if errors:
        raise ConfigError("invalid monitor config:\n  - " + "\n  - ".join(errors))
    return StudyView(monitor=monitor, impedance_precheck=precheck, devices=devices)
