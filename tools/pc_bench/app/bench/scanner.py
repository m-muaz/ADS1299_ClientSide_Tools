import asyncio
from dataclasses import dataclass
from typing import Any, Protocol

SIM_TARGET_NAME = "ESP_SPP_SERVER_SIM"


@dataclass(frozen=True)
class ScanEntry:
    name: str
    address: str
    rssi: int | None
    target: bool

    def as_dict(self) -> dict:
        return {"name": self.name, "address": self.address, "rssi": self.rssi, "target": self.target}


class Scanner(Protocol):
    def scan(self, timeout_sec: float) -> list[ScanEntry]: ...

    def device_for(self, address: str) -> Any: ...


def sort_entries(entries: list[ScanEntry]) -> list[ScanEntry]:
    return sorted(entries, key=lambda e: (not e.target, -(e.rssi if e.rssi is not None else -999)))


class BleakScanAdapter:
    def __init__(self, target_prefix: str):
        self._prefix = target_prefix
        self._devices: dict[str, Any] = {}

    def scan(self, timeout_sec: float) -> list[ScanEntry]:
        from bleak import BleakScanner

        found = asyncio.run(BleakScanner.discover(timeout=timeout_sec, return_adv=True))
        named = {address: (device, adv) for address, (device, adv) in found.items() if device.name or adv.local_name}
        self._devices = {address: device for address, (device, _) in named.items()}
        entries = [ScanEntry(device.name or adv.local_name, address, adv.rssi, (device.name or adv.local_name).startswith(self._prefix))
                   for address, (device, adv) in named.items()]
        return sort_entries(entries)

    def device_for(self, address: str) -> Any:
        return self._devices.get(address)


class SimScanner:
    """SIMULATED scan result: one board matching the target prefix and two decoys."""

    def __init__(self, target_prefix: str):
        self._prefix = target_prefix

    def scan(self, timeout_sec: float) -> list[ScanEntry]:
        raw = [(SIM_TARGET_NAME, "SIM:00:00:00", -52), ("Fake Speaker SIM", "SIM:00:00:01", -80), ("SIM Beacon", "SIM:00:00:02", -91)]
        return sort_entries([ScanEntry(name, address, rssi, name.startswith(self._prefix)) for name, address, rssi in raw])

    def device_for(self, address: str) -> Any:
        return None
