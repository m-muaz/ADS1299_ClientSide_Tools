import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.devices import protocol
from app.devices.packet_log import PacketRx
from app.sync.device_sync import SyncRecord

START_TIMEOUT_SEC = 30.0
CLOCK_NAMES = "host_utc=time.time, host_monotonic=time.perf_counter"


class LinkError(RuntimeError):
    pass


@dataclass(frozen=True)
class Reply:
    data: bytes
    sent_utc: float
    received_utc: float


class DeviceLink:
    """One BLE client for the whole session: connect, sync once, start the stream, hold it until stop().

    A thread runs the asyncio loop so the connection outlives preflight. Sim and real differ only in client_factory.
    """

    def __init__(self, role: str, client_factory: Callable[[Callable[[Any], None]], Any],
                 sync: Callable[[Any], Awaitable[SyncRecord]], data_uuid: str, sink: Callable[[PacketRx], None],
                 log: Callable[..., None], clock_utc: Callable[[], float] = time.time,
                 clock_mono: Callable[[], float] = time.perf_counter, reassemble: bool = False, min_mtu: int | None = None,
                 verbose_steps: bool = False):
        self.role = role
        self._buffer = protocol.PacketBuffer() if reassemble else None
        self._min_mtu = min_mtu
        self._verbose = verbose_steps
        self._stop_stream = True
        self._client: Any = None
        self._request_lock: asyncio.Lock | None = None
        self._factory, self._sync, self._uuid = client_factory, sync, data_uuid
        self._sink, self._log = sink, log
        self._clock_utc, self._clock_mono = clock_utc, clock_mono
        self.record: SyncRecord | None = None
        self.state = "closed"
        self._ready = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._run, name=f"link-{role}", daemon=True)

    def start(self, timeout_sec: float = START_TIMEOUT_SEC) -> SyncRecord:
        self._thread.start()
        if not self._ready.wait(timeout_sec) or self.record is None:
            self.record = SyncRecord(self.role, "", "gatt_struct", self._clock_utc(), "error", "link did not become ready in time")
        return self.record

    def stop(self, stop_stream: bool = True) -> None:
        self._stop_stream = stop_stream
        if self._loop is not None and self._stop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=10.0)

    def _run(self) -> None:
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._main())
        finally:
            self._ready.set()
            self._loop.close()

    def _event(self, name: str, **fields: Any) -> None:
        self._log(name, role=self.role, host_utc=self._clock_utc(), host_monotonic=self._clock_mono(), clock=CLOCK_NAMES, **fields)

    def _step(self, step: str, **fields: Any) -> None:
        if self._verbose:
            self._event("device_link_step", step=step, **fields)

    @property
    def blocks_dropped(self) -> int:
        return self._buffer.blocks_dropped if self._buffer is not None else 0

    def request(self, frame: bytes, accept: Callable[[bytes], bool], timeout_sec: float) -> bytes:
        return self.request_timed(frame, accept, timeout_sec).data

    def request_timed(self, frame: bytes, accept: Callable[[bytes], bool], timeout_sec: float) -> Reply:
        if self.state != "open" or self._loop is None or self._loop.is_closed():
            raise LinkError(f"device link {self.role} is {self.state}, cannot send a command")
        future = asyncio.run_coroutine_threadsafe(self.request_async(frame, accept, timeout_sec), self._loop)
        try:
            return future.result(timeout_sec + 5.0)
        except (asyncio.TimeoutError, TimeoutError):
            future.cancel()
            raise LinkError(f"no reply to command 0x{frame[0]:02x} within {timeout_sec} s") from None
        except LinkError:
            raise
        except Exception as exc:
            raise LinkError(f"command 0x{frame[0]:02x} failed: {exc!r}") from exc

    async def request_async(self, frame: bytes, accept: Callable[[bytes], bool], timeout_sec: float) -> Reply:
        async with self._request_lock:
            loop = asyncio.get_running_loop()
            future: asyncio.Future = loop.create_future()
            received: list[float] = []

            def on_status(_sender, data) -> None:
                payload = bytes(data)
                if not future.done() and accept(payload):
                    received.append(self._clock_utc())
                    future.set_result(payload)

            await self._client.start_notify(protocol.STATUS_CHAR_UUID, on_status)
            try:
                sent = self._clock_utc()
                await self._client.write_gatt_char(protocol.COMMAND_CHAR_UUID, frame)
                data = await asyncio.wait_for(future, timeout_sec)
                return Reply(data, sent, received[0])
            except asyncio.TimeoutError:
                raise LinkError(f"no reply to command 0x{frame[0]:02x} within {timeout_sec} s") from None
            finally:
                await self._client.stop_notify(protocol.STATUS_CHAR_UUID)

    def _on_data(self, _sender, data) -> None:
        try:
            payload = bytes(data)
            if self._buffer is not None:
                fragment = protocol.decode_fragment(payload)
                if fragment is None:
                    return
                complete, payload = self._buffer.add_chunk(*fragment)
                if not complete:
                    return
            self._sink(PacketRx(self._clock_utc(), self._clock_mono(), payload))
        except Exception as exc:
            self._event("device_link_error", error=repr(exc))

    def _on_disconnect(self, _client) -> None:
        if self.state == "open" and self._loop is not None and self._stop is not None:
            self.state = "lost"
            self._event("device_link_lost")
            self._loop.call_soon_threadsafe(self._stop.set)

    def _check_mtu(self, client) -> int | None:
        if self._min_mtu is None:
            return getattr(client, "mtu_size", None)
        mtu = getattr(client, "mtu_size", None)
        if mtu is None:
            raise LinkError("the BLE client does not expose mtu_size, so the 207-byte MTU cannot be verified")
        if mtu < self._min_mtu:
            raise LinkError(f"negotiated MTU {mtu} is below the required {self._min_mtu}; fragments of 204 bytes would be lost")
        return mtu

    async def _main(self) -> None:
        self._stop = asyncio.Event()
        self._request_lock = asyncio.Lock()
        try:
            async with self._factory(self._on_disconnect) as client:
                self._client = client
                self._step("connected")
                self._step("services", uuids=[str(getattr(svc, "uuid", svc)) for svc in (getattr(client, "services", None) or [])])
                mtu = self._check_mtu(client)
                self._step("mtu", mtu_size=mtu)
                self.record = await self._sync(client)
                self._step("sync", result=self.record.result, detail=self.record.detail, skipped=self.record.detail.startswith("skipped"))
                self._ready.set()
                if self.record.result != "ok":
                    return
                await client.start_notify(self._uuid, self._on_data)
                self._step("subscribed")
                await client.write_gatt_char(protocol.COMMAND_CHAR_UUID, bytes([protocol.CMD_START_STREAM]), response=False)
                self._step("start_stream_sent")
                self.state = "open"
                self._event("device_link_open", mtu_size=mtu)
                await self._stop.wait()
                if self.state == "open" and self._stop_stream:
                    await client.write_gatt_char(protocol.COMMAND_CHAR_UUID, bytes([protocol.CMD_STOP_STREAM]), response=False)
                    await client.stop_notify(self._uuid)
        except Exception as exc:
            if self.record is None:
                self.record = SyncRecord(self.role, "", "gatt_struct", self._clock_utc(), "error", repr(exc))
            else:
                self._event("device_link_error", error=repr(exc))
        finally:
            if self.state in ("open", "lost"):
                self._event("device_link_closed", final_state=self.state)
            self.state = "closed"
