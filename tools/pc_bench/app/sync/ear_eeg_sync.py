import asyncio
import time
from collections.abc import Callable

from app.devices import protocol
from app.sync.device_sync import SyncRecord

SCAN_TIMEOUT_SEC = 5.0
CONNECT_TIMEOUT_SEC = 10.0
ACK_TIMEOUT_SEC = 3.0
PROTOCOL = "gatt_struct"


async def sync_with_client(
    client,
    role: str,
    device_id: str,
    clock: Callable[[], float] = time.time,
    ack_timeout_sec: float = ACK_TIMEOUT_SEC,
) -> SyncRecord:
    """Legacy-firmware sync: one CMD_SET_TIME write, ACK echoes the sent time.

    The host time is read immediately before the write so connect latency is not baked into the offset.
    """
    ack = asyncio.Event()
    echoed: list[float] = []

    def on_status(_, data: bytearray) -> None:
        value = protocol.decode_set_time(data)
        if value is not None:
            echoed.append(value)
            ack.set()

    sync_time = clock()
    try:
        await client.start_notify(protocol.STATUS_CHAR_UUID, on_status)
        sync_time = clock()
        await client.write_gatt_char(protocol.COMMAND_CHAR_UUID, protocol.encode_set_time(sync_time))
        await asyncio.wait_for(ack.wait(), timeout=ack_timeout_sec)
        await client.stop_notify(protocol.STATUS_CHAR_UUID)
    except Exception as exc:
        return SyncRecord(role, device_id, PROTOCOL, sync_time, "error", repr(exc))
    if abs(echoed[0] - sync_time) > 1e-6:
        return SyncRecord(role, device_id, PROTOCOL, sync_time, "error", f"ack echo {echoed[0]!r} != sent {sync_time!r}")
    return SyncRecord(role, device_id, PROTOCOL, sync_time, "ok", f"device echoed {echoed[0]:.6f}")


async def _find_device(name_prefix: str, device_mac: str | None):
    from bleak import BleakScanner

    devices = await BleakScanner.discover(timeout=SCAN_TIMEOUT_SEC)
    if device_mac:
        return next((d for d in devices if d.address.upper() == device_mac.upper()), None)
    matches = [d for d in devices if (d.name or "").startswith(name_prefix)]
    if len(matches) > 1:
        raise RuntimeError(f"multiple devices match prefix {name_prefix!r}: {[d.name for d in matches]}; set device_mac")
    return matches[0] if matches else None


async def sync_real(role: str, cfg: dict) -> SyncRecord:
    from bleak import BleakClient

    device = await _find_device(cfg["name_prefix"], cfg.get("device_mac"))
    if device is None:
        return SyncRecord(role, "", PROTOCOL, time.time(), "error", f"no device matching prefix {cfg['name_prefix']!r}")
    try:
        async with BleakClient(device, timeout=CONNECT_TIMEOUT_SEC) as client:
            return await sync_with_client(client, role, device.address)
    except Exception as exc:
        return SyncRecord(role, device.address, PROTOCOL, time.time(), "error", repr(exc))
