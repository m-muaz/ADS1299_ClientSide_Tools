import asyncio
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass


@dataclass
class SyncRecord:
    device_role: str
    device_id: str
    protocol: str
    sync_time_host_utc: float
    result: str  # "ok" | "error"
    detail: str = ""


class DeviceSyncManager:
    """Syncs every enabled device. `sim` swaps only the transport; the sync code path is the real one."""

    def __init__(self, devices_config: dict, mode: str, clock: Callable[[], float] | None = None, sim_faults: dict | None = None):
        if mode not in ("sim", "real"):
            raise ValueError(f"devices mode must be 'sim' or 'real', got {mode!r}")
        self.devices_config = devices_config
        self.mode = mode
        self.clock = clock
        self.sim_faults = sim_faults or {}
        self.sim_boards: dict = {}
        self.links: dict = {}

    def close_links(self) -> None:
        for link in self.links.values():
            link.stop()

    async def sync_all(self) -> dict:
        records = {}
        for role, cfg in self.devices_config.items():
            if cfg.get("enabled"):
                records[role] = [asdict(await self._sync_one(role, cfg))]
        return records

    async def _sync_one(self, role: str, cfg: dict) -> SyncRecord:
        protocol = cfg["protocol"]
        if self.mode == "sim":
            if protocol != "gatt_struct":
                raise ValueError(f"no simulator for protocol {protocol!r} (device {role!r})")
            from app.devices.sim import sync_sim

            record, board = await sync_sim(role, self.clock, self.sim_faults.get(role))
            self.sim_boards[role] = board
            return record
        if protocol == "gatt_struct":
            from app.sync.ear_eeg_sync import sync_real
        elif protocol == "nus_text":
            from app.sync.wristband_sync import sync_real
        else:
            raise ValueError(f"no real-hardware sync adapter for protocol {protocol!r} (device {role!r})")
        return await sync_real(role, cfg)


BOARD_RECORDING_REASON = "board RECORDING"


def _skip_reason(ack) -> str | None:
    from app.devices import protocol

    if ack.state == protocol.SESSION_RECORDING:
        return BOARD_RECORDING_REASON
    if ack.flags & protocol.SESSION_FLAG_SCHEDULED:
        return "board has a scheduled start pending"
    return None


def build_link(mode: str, role: str, sink, log, *, device=None, board=None, clock=None, sync=None, verbose_steps: bool = False,
               query_timeout_sec: float | None = None):
    """The one DeviceLink constructor for study and bench. With query_timeout_sec the time-set (0x04) is skipped on a board
    that is RECORDING or has a scheduled start: a later 0x04 would rewrite the SD header time pair."""
    from app.devices import protocol
    from app.devices.link import DeviceLink, LinkError

    plain = sync
    guarded_link: list = []

    async def guarded(client):
        if query_timeout_sec is not None:
            try:
                reply = await guarded_link[0].request_async(protocol.encode_session_query(), _is_session_ack, query_timeout_sec)
            except LinkError as exc:
                detail = f"board did not answer the session-state query: firmware without session-state support? ({exc})"
                return SyncRecord(role, client.address, "gatt_struct", (clock or time.time)(), "error", detail)
            ack = protocol.decode_session_ack(reply.data)
            reason = _skip_reason(ack) if ack is not None else None
            if reason is not None:
                return SyncRecord(role, client.address, "gatt_struct", (clock or time.time)(), "ok", f"skipped: {reason}")
        return await plain(client)

    if mode == "sim":
        from app.devices.sim import SIM_ACK_TIMEOUT_SEC, SIM_DATA_CHAR_UUID, SimClient
        from app.sync.ear_eeg_sync import sync_with_client

        if plain is None:
            async def plain(client):
                return await sync_with_client(client, role, client.address, clock=board._clock, ack_timeout_sec=SIM_ACK_TIMEOUT_SEC)

        link = DeviceLink(role, lambda on_disconnect: SimClient(board, on_disconnect), guarded, SIM_DATA_CHAR_UUID, sink, log,
                          clock_utc=clock or time.time, verbose_steps=verbose_steps)
    else:
        from bleak import BleakClient

        from app.sync.ear_eeg_sync import CONNECT_TIMEOUT_SEC, sync_with_client

        if plain is None:
            async def plain(client):
                return await sync_with_client(client, role, device.address)

        link = DeviceLink(role, lambda on_disconnect: BleakClient(device, disconnected_callback=on_disconnect, timeout=CONNECT_TIMEOUT_SEC),
                          guarded, protocol.NOTIFY_CHAR_UUID, sink, log, reassemble=True, min_mtu=protocol.MIN_MTU, verbose_steps=verbose_steps)
    guarded_link.append(link)
    return link


def _is_session_ack(data: bytes) -> bool:
    from app.devices import protocol

    return len(data) >= protocol.SESSION_STATE_ACK_SIZE and data[0] == protocol.CMD_SESSION_STATE


def open_link(manager: "DeviceSyncManager", role: str, cfg: dict, sink, log):
    """Start the single live connection for one device: sync once (QUERY first), then stream into sink."""
    from app.sync.ear_eeg_sync import ACK_TIMEOUT_SEC, PROTOCOL, _find_device

    device = board = None
    if manager.mode == "sim":
        from app.devices.sim import SimBoard

        board = SimBoard(role, clock=manager.clock or time.time, faults=manager.sim_faults.get(role))
        manager.sim_boards[role] = board
    else:
        try:
            device = asyncio.run(_find_device(cfg["name_prefix"], cfg.get("device_mac")))
        except Exception as exc:
            return asdict(SyncRecord(role, "", PROTOCOL, time.time(), "error", repr(exc)))
        if device is None:
            return asdict(SyncRecord(role, "", PROTOCOL, time.time(), "error", f"no device matching prefix {cfg['name_prefix']!r}"))
    link = build_link(manager.mode, role, sink, log, device=device, board=board, clock=manager.clock, query_timeout_sec=ACK_TIMEOUT_SEC)
    manager.links[role] = link
    return asdict(link.start())


def sync_all_blocking(devices_config: dict, mode: str, **kwargs) -> tuple[dict, DeviceSyncManager]:
    manager = DeviceSyncManager(devices_config, mode, **kwargs)
    return asyncio.run(manager.sync_all()), manager
