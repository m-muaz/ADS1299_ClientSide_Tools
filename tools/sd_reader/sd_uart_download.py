"""Read every SD-card file from the dedicated firmware over UART."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import struct
import time
import zlib

import serial


FRAME_MAGIC = b"SDX1"
ACK_MAGIC = b"ACK1"
FRAME_HEADER = struct.Struct("<IBBHIII")
ACK = struct.Struct("<III")
HELLO = struct.Struct("<IIIQI")
FILE_BEGIN = struct.Struct("<QH")
DONE = struct.Struct("<IQI")

VERSION = 1
FRAME_HELLO = 1
FRAME_FILE_BEGIN = 2
FRAME_FILE_DATA = 3
FRAME_FILE_END = 4
FRAME_DONE = 5
FRAME_ERROR = 6
FRAME_LIST = 7      # repeated [uint64 size][uint16 path length][path]
FRAME_SELECT = 8    # ACKed once the files are picked
LIST_ENTRY = struct.Struct("<QH")

FRAME_MAGIC_VALUE = int.from_bytes(FRAME_MAGIC, "little")
ACK_MAGIC_VALUE = int.from_bytes(ACK_MAGIC, "little")
MAX_PAYLOAD_BYTES = 64 * 1024
# main/sd_uart_reader.c SD_EXPORT_BAUD_RATE; the CP2102N tops out at 3 Mbaud.
DEFAULT_BAUD = 3000000


def safe_output_path(root: Path, relative_name: str) -> Path:
    relative = PurePosixPath(relative_name)
    if (relative.is_absolute() or not relative.parts or
            any(part in ("", ".", "..") for part in relative.parts) or
            "\\" in relative_name):
        raise ValueError(f"unsafe SD path: {relative_name!r}")
    target = root.joinpath(*relative.parts).resolve()
    resolved_root = root.resolve()
    if os.path.commonpath((str(resolved_root), str(target))) != str(resolved_root):
        raise ValueError(f"SD path escapes output directory: {relative_name!r}")
    return target


def parse_hello(payload: bytes) -> dict:
    if len(payload) != HELLO.size:
        raise ValueError(f"invalid HELLO length: {len(payload)}")
    baud_rate, chunk_size, file_count, total_bytes, reset_reason = HELLO.unpack(
        payload
    )
    return {
        "baud_rate": baud_rate,
        "chunk_size": chunk_size,
        "file_count": file_count,
        "total_bytes": total_bytes,
        "reset_reason": reset_reason,
    }


def file_crc32(path: Path) -> int:
    checksum = 0
    with path.open("rb") as file:
        while True:
            chunk = file.read(1024 * 1024)
            if not chunk:
                return checksum & 0xFFFFFFFF
            checksum = zlib.crc32(chunk, checksum)


def read_exact(port: serial.Serial, length: int, timeout_s: float) -> bytes:
    deadline = time.monotonic() + timeout_s
    result = bytearray()
    while len(result) < length:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"UART timeout: wanted {length}, got {len(result)}")
        chunk = port.read(length - len(result))
        if chunk:
            result.extend(chunk)
    return bytes(result)


def find_frame_magic(port: serial.Serial, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    matched = 0
    while time.monotonic() < deadline:
        value = port.read(1)
        if not value:
            continue
        if value[0] == FRAME_MAGIC[matched]:
            matched += 1
            if matched == len(FRAME_MAGIC):
                return
        else:
            matched = 1 if value[0] == FRAME_MAGIC[0] else 0
    raise TimeoutError("SD reader firmware did not send an SDX1 frame")


class FrameError(Exception):
    """A frame that arrived damaged: the firmware sends it again.

    `sequence` is the header's sequence number when the header looked sane
    (the host NACKs it so the resend starts at once); None means the header
    itself was bad and the firmware's 2 s ACK timeout triggers the resend."""

    def __init__(self, message, sequence=None):
        super().__init__(message)
        self.sequence = sequence


# A damaged frame is retried this many times in a row before giving up; the
# firmware itself resends each frame up to SD_EXPORT_FRAME_RETRIES (5) times.
MAX_CONSECUTIVE_BAD_FRAMES = 10


def payload_timeout_s(length: int, baud_rate: int) -> float:
    """Time to wait for a payload: 3x its wire time plus slack, well below the
    firmware's 2 s ACK timeout, so a frame that lost bytes is NACKed (and
    resent) instead of swallowing the resend into its own payload."""
    return 0.3 + 3.0 * length * 10 / baud_rate


def read_frame(port: serial.Serial, timeout_s: float,
               baud_rate: int = DEFAULT_BAUD) -> tuple[int, int, bytes]:
    find_frame_magic(port, timeout_s)
    try:
        remainder = read_exact(port, FRAME_HEADER.size - len(FRAME_MAGIC), 1.0)
    except TimeoutError as exc:
        raise FrameError(f"truncated frame header: {exc}") from exc
    header = FRAME_MAGIC + remainder
    magic, version, frame_type, _reserved, sequence, length, expected_crc = (
        FRAME_HEADER.unpack(header)
    )
    if magic != FRAME_MAGIC_VALUE or version != VERSION:
        raise FrameError("invalid SD reader frame header")
    if length > MAX_PAYLOAD_BYTES:
        raise FrameError(f"unreasonable payload length: {length}")
    try:
        payload = read_exact(port, length, payload_timeout_s(length, baud_rate))
    except TimeoutError as exc:
        raise FrameError(f"frame {sequence} lost bytes: {exc}", sequence) from exc
    actual_crc = zlib.crc32(payload) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        raise FrameError(
            f"frame CRC mismatch at sequence {sequence}: "
            f"expected {expected_crc:08x}, got {actual_crc:08x}",
            sequence,
        )
    return frame_type, sequence, payload


def acknowledge(port: serial.Serial, sequence: int, status: int = 0) -> None:
    port.write(ACK.pack(ACK_MAGIC_VALUE, sequence, status))
    port.flush()


def open_port(port_name: str, baud_rate: int) -> serial.Serial:
    """Open the port without resetting an ESP32 board.

    The auto-reset circuit pulls EN low (reset) while RTS is asserted and DTR
    is not. The OS raises both lines on open; releasing them DTR first (what
    pyserial does when dtr/rts are set False before open) passes through
    RTS=1, DTR=0 and resets the board -- on macOS that reboot dropped the BLE
    link mid CMD_SD_EXPORT. Both asserted is harmless, so open with the
    defaults and release RTS before DTR.
    """
    port = serial.Serial()
    port.port = port_name
    port.baudrate = baud_rate
    port.timeout = 0.2
    port.write_timeout = 2.0
    port.open()
    port.rts = False
    port.dtr = False
    return port


class PushbackPort:
    """A serial port whose first bytes were already read (while finding which
    port the exporting board is on); they are served again before the port."""

    def __init__(self, port, pending: bytes):
        self.port = port
        self._pending = bytearray(pending)

    def read(self, size=1):
        if self._pending:
            out = bytes(self._pending[:size])
            del self._pending[:size]
            return out
        return self.port.read(size)

    def reset_input_buffer(self):
        self._pending.clear()
        self.port.reset_input_buffer()

    def __getattr__(self, name):
        return getattr(self.port, name)


def find_exporting_port(ports, timeout_s: float = 30.0):
    """Watch several open ports until one carries an SDX1 frame; returns
    (index, port) with that port wrapped so the frame is read from its start.

    With several boards plugged in, only the one that got CMD_SD_EXPORT sends
    frames; the others print console text, which never contains the magic.
    """
    tails = [bytearray() for _ in ports]
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        idle = True
        for i, port in enumerate(ports):
            waiting = port.in_waiting
            if not waiting:
                continue
            idle = False
            tails[i] += port.read(waiting)
            at = tails[i].find(FRAME_MAGIC)
            if at >= 0:
                return i, PushbackPort(port, bytes(tails[i][at:]))
            del tails[i][:-(len(FRAME_MAGIC) - 1)]   # keep a split magic
        if idle:
            time.sleep(0.005)
    raise TimeoutError("no USB-UART port carried SD export frames")


# USB-UART bridges used on ESP32 boards: CP210x, CH34x, FTDI.
USB_UART_VIDS = {0x10C4, 0x1A86, 0x0403}


def find_serial_ports() -> list:
    """Device names of the USB-UART bridges that are plugged in."""
    from serial.tools import list_ports
    found = []
    for info in list_ports.comports():
        name = info.device
        if info.vid in USB_UART_VIDS or any(
                key in name for key in ("usbserial", "wchusbserial",
                                        "SLAB_USBtoUART", "ttyUSB")):
            if name.startswith("/dev/tty.") and name.replace(
                    "/dev/tty.", "/dev/cu.") in [p.device for p in list_ports.comports()]:
                continue            # macOS lists each port as tty.* and cu.*
            found.append(name)
    return sorted(found)


def download(port_name: str, baud_rate: int, output_dir: Path,
             frame_timeout_s: float, reset: bool = True,
             resume: bool = False, port: serial.Serial = None,
             progress=None, verbose: bool = True, choose=None) -> dict:
    """Receive the whole card into output_dir. `port`, when given, is an
    already open port (open_port) that this call takes over and closes.
    `progress(received_bytes, total_bytes)` is called after every data frame;
    verbose=False drops the per-file prints."""
    say = print if verbose else (lambda *a, **k: None)
    # choose(entries) -> paths to receive (None = all); entries are
    # [{"path", "size"}] from the LIST frames. Firmware without LIST never
    # calls it, and every file is received.
    listing = []
    selected = None
    skipped = []
    if output_dir.exists() and any(output_dir.iterdir()) and not resume:
        raise FileExistsError(f"output directory is not empty: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)

    manifest_files = []
    current = None
    last_sequence = None
    last_ack_status = 0
    expected_sequence = 0
    received_total = 0
    total_expected = 0
    bad_frames = 0
    consecutive_bad = 0

    if port is None:
        port = open_port(port_name, baud_rate)
    if reset:
        port.rts = True
        time.sleep(0.1)
        port.rts = False

    try:
        while True:
            try:
                frame_type, sequence, payload = read_frame(
                    port, frame_timeout_s, baud_rate)
            except FrameError as exc:
                bad_frames += 1
                consecutive_bad += 1
                if consecutive_bad > MAX_CONSECUTIVE_BAD_FRAMES:
                    raise ValueError(f"{consecutive_bad} damaged frames in a row; "
                                     f"last: {exc}") from exc
                say(f"\nDamaged frame, asking for a resend: {exc}", flush=True)
                # The firmware is waiting for this frame's ACK: whatever is
                # still buffered is the rest of the damaged frame.
                time.sleep(0.02)
                port.reset_input_buffer()
                if exc.sequence is not None:
                    acknowledge(port, exc.sequence, 1)
                continue
            consecutive_bad = 0
            if sequence == last_sequence:
                acknowledge(port, sequence, last_ack_status)
                continue
            if (resume and sequence == 0 and frame_type == FRAME_HELLO and
                    expected_sequence != 0):
                if current is not None:
                    current["handle"].close()
                    current = None
                manifest_files = []
                received_total = 0
                hello = parse_hello(payload)
                say(
                    "Firmware restarted during export; "
                    f"reset_reason={hello['reset_reason']}. Resuming...",
                    flush=True,
                )
                acknowledge(port, sequence)
                last_sequence = sequence
                last_ack_status = 0
                expected_sequence = 1
                continue
            if sequence != expected_sequence:
                # The header has no CRC: a damaged sequence number lands here.
                # No ACK, so the firmware resends the real frame after 2 s.
                bad_frames += 1
                consecutive_bad += 1
                if consecutive_bad > MAX_CONSECUTIVE_BAD_FRAMES:
                    raise ValueError(
                        f"unexpected sequence {sequence}, expected {expected_sequence}"
                    )
                say(f"\nIgnoring frame with sequence {sequence} "
                    f"(expected {expected_sequence})", flush=True)
                port.reset_input_buffer()
                continue

            if frame_type == FRAME_HELLO:
                hello = parse_hello(payload)
                if hello["baud_rate"] != baud_rate:
                    raise ValueError(
                        f"firmware exports at {hello['baud_rate']} baud, this "
                        f"port is at {baud_rate}; flash the matching firmware "
                        f"or pass that baud rate")
                total_expected = hello["total_bytes"]
                say(
                    f"SD reader: {hello['file_count']} files, "
                    f"{hello['total_bytes']} bytes, chunk={hello['chunk_size']}, "
                    f"reset_reason={hello['reset_reason']}",
                    flush=True,
                )
            elif frame_type == FRAME_LIST:
                offset = 0
                while offset < len(payload):
                    size, length = LIST_ENTRY.unpack_from(payload, offset)
                    offset += LIST_ENTRY.size
                    listing.append({"path": payload[offset:offset + length]
                                    .decode("utf-8"), "size": size})
                    offset += length
            elif frame_type == FRAME_SELECT:
                if choose is not None:
                    picked = choose(listing)
                    selected = None if picked is None else set(picked)
                    if selected is not None:
                        total_expected = sum(e["size"] for e in listing
                                             if e["path"] in selected)
                # The firmware resent SELECT while the operator chose: drop
                # the copies, then ACK.
                port.reset_input_buffer()
            elif frame_type == FRAME_FILE_BEGIN:
                if current is not None or len(payload) < FILE_BEGIN.size:
                    raise ValueError("invalid FILE_BEGIN state")
                file_size, path_length = FILE_BEGIN.unpack_from(payload)
                encoded_path = payload[FILE_BEGIN.size:]
                if len(encoded_path) != path_length:
                    raise ValueError("FILE_BEGIN path length mismatch")
                relative_name = encoded_path.decode("utf-8")
                if selected is not None and relative_name not in selected:
                    skipped.append({"path": relative_name, "size": file_size})
                    acknowledge(port, sequence, 2)
                    last_sequence = sequence
                    last_ack_status = 2
                    expected_sequence += 1
                    continue
                target = safe_output_path(output_dir, relative_name)
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(target.name + ".part")
                if target.exists() and resume:
                    if target.stat().st_size != file_size:
                        raise ValueError(f"resume size mismatch for {target}")
                    checksum = file_crc32(target)
                    manifest_files.append({
                        "path": relative_name,
                        "size": file_size,
                        "crc32": f"{checksum:08x}",
                    })
                    received_total += file_size
                    say(f"Skipping completed {relative_name}", flush=True)
                    acknowledge(port, sequence, 2)
                    last_sequence = sequence
                    last_ack_status = 2
                    expected_sequence += 1
                    continue
                if target.exists():
                    raise FileExistsError(f"refusing to overwrite {target}")
                if temporary.exists():
                    if not resume:
                        raise FileExistsError(f"refusing to overwrite {temporary}")
                    temporary.unlink()
                current = {
                    "name": relative_name,
                    "target": target,
                    "temporary": temporary,
                    "expected_size": file_size,
                    "received_size": 0,
                    "crc32": 0,
                    "handle": temporary.open("wb"),
                }
                say(f"Receiving {relative_name} ({file_size} bytes)", flush=True)
            elif frame_type == FRAME_FILE_DATA:
                if current is None:
                    raise ValueError("FILE_DATA without FILE_BEGIN")
                if current["received_size"] + len(payload) > current["expected_size"]:
                    raise ValueError("file data exceeds declared size")
                current["handle"].write(payload)
                current["received_size"] += len(payload)
                current["crc32"] = zlib.crc32(payload, current["crc32"]) & 0xFFFFFFFF
                if progress is not None:
                    progress(received_total + current["received_size"], total_expected)
            elif frame_type == FRAME_FILE_END:
                if current is None or len(payload) != 4:
                    raise ValueError("invalid FILE_END state")
                expected_crc = struct.unpack("<I", payload)[0]
                if current["received_size"] != current["expected_size"]:
                    raise ValueError(f"size mismatch for {current['name']}")
                if current["crc32"] != expected_crc:
                    raise ValueError(f"file CRC mismatch for {current['name']}")
                current["handle"].flush()
                os.fsync(current["handle"].fileno())
                current["handle"].close()
                current["temporary"].replace(current["target"])
                manifest_files.append({
                    "path": current["name"],
                    "size": current["received_size"],
                    "crc32": f"{current['crc32']:08x}",
                })
                received_total += current["received_size"]
                current = None
            elif frame_type == FRAME_ERROR:
                message = payload.decode("utf-8", "replace")
                acknowledge(port, sequence)
                raise RuntimeError(f"firmware export error: {message}")
            elif frame_type == FRAME_DONE:
                if current is not None or len(payload) != DONE.size:
                    raise ValueError("invalid DONE state")
                file_count, total_bytes, error_count = DONE.unpack(payload)
                if error_count != 0:
                    raise RuntimeError(f"firmware reported {error_count} errors")
                skipped_bytes = sum(e["size"] for e in skipped)
                if (file_count != len(manifest_files) + len(skipped) or
                        total_bytes != received_total + skipped_bytes):
                    raise ValueError(
                        "final manifest mismatch: "
                        f"firmware={file_count}/{total_bytes}, "
                        f"host={len(manifest_files)}+{len(skipped)} skipped/"
                        f"{received_total}+{skipped_bytes}"
                    )
                acknowledge(port, sequence)
                result = {
                    "passed": True,
                    "port": port_name,
                    "baud_rate": baud_rate,
                    "file_count": file_count,
                    "total_bytes": total_bytes,
                    "received_files": len(manifest_files),
                    "received_bytes": received_total,
                    "resent_frames": bad_frames,
                    "skipped": skipped,
                    "files": manifest_files,
                }
                manifest_path = output_dir / "manifest.json"
                manifest_path.write_text(
                    json.dumps(result, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                return result
            else:
                raise ValueError(f"unknown frame type: {frame_type}")

            acknowledge(port, sequence)
            last_sequence = sequence
            last_ack_status = 0
            expected_sequence += 1
    finally:
        if current is not None and not current["handle"].closed:
            current["handle"].close()
        port.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read every file from the ESP32 SD reader firmware",
    )
    parser.add_argument("--port", default="COM7")
    parser.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    parser.add_argument("--output-dir", default="sd_card_export")
    parser.add_argument("--frame-timeout", type=float, default=60.0)
    parser.add_argument("--no-reset", action="store_true")
    parser.add_argument(
        "--resume", action="store_true",
        help="Reuse files completed by an interrupted earlier export",
    )
    args = parser.parse_args()

    result = download(
        args.port,
        args.baud,
        Path(args.output_dir),
        args.frame_timeout,
        reset=not args.no_reset,
        resume=args.resume,
    )
    print(
        f"SD read complete: {result['file_count']} files, "
        f"{result['total_bytes']} bytes -> {Path(args.output_dir).resolve()}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
