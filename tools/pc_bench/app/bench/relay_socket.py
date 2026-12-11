import socket
from collections.abc import Callable, Sequence

from app.bench.relay import RelayFormatter, RelaySettings


class UdpSender:
    def __init__(self, host: str, port: int) -> None:
        self._addr = (host, port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def send(self, datagram: bytes) -> None:
        self._sock.sendto(datagram, self._addr)

    def close(self) -> None:
        self._sock.close()


class RelayTap:
    """Study relay: raw monitor samples to the OpenBCI-format UDP port. Counts sent datagrams and send errors."""

    def __init__(self, settings: RelaySettings, log: Callable[..., None]) -> None:
        self._fmt = RelayFormatter()
        self._sender = UdpSender(settings.host, settings.port)
        self._host, self._port = settings.host, settings.port
        self._log = log
        self.sent = 0
        self.errors = 0
        self._error_streak = False

    def push(self, samples: Sequence[Sequence[int]], timestamps: Sequence[float], hold: str | None) -> None:
        if hold is not None:
            self._fmt.drop()
            return
        for datagram in self._fmt.push_block(samples, timestamps):
            self._send(datagram)

    def _send(self, datagram: bytes) -> None:
        try:
            self._sender.send(datagram)
        except OSError as exc:
            self.errors += 1
            first = not self._error_streak
            self._error_streak = True
            if first:
                self._log("relay_error", error=repr(exc), host=self._host, port=self._port)
            return
        self.sent += 1
        self._error_streak = False

    def close(self) -> None:
        self._sender.close()
