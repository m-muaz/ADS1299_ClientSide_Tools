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

FRAME_MAGIC_VALUE = int.from_bytes(FRAME_MAGIC, "little")
ACK_MAGIC_VALUE = int.from_bytes(ACK_MAGIC, "little")
MAX_PAYLOAD_BYTES = 64 * 1024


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


def read_frame(port: serial.Serial, timeout_s: float) -> tuple[int, int, bytes]:
    find_frame_magic(port, timeout_s)
    remainder = read_exact(port, FRAME_HEADER.size - len(FRAME_MAGIC), timeout_s)
    header = FRAME_MAGIC + remainder
    magic, version, frame_type, _reserved, sequence, length, expected_crc = (
        FRAME_HEADER.unpack(header)
    )
    if magic != FRAME_MAGIC_VALUE or version != VERSION:
        raise ValueError("invalid SD reader frame header")
    if length > MAX_PAYLOAD_BYTES:
        raise ValueError(f"unreasonable payload length: {length}")
    payload = read_exact(port, length, timeout_s)
    actual_crc = zlib.crc32(payload) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        port.write(ACK.pack(ACK_MAGIC_VALUE, sequence, 1))
        port.flush()
        raise ValueError(
            f"frame CRC mismatch at sequence {sequence}: "
            f"expected {expected_crc:08x}, got {actual_crc:08x}"
        )
    return frame_type, sequence, payload


def acknowledge(port: serial.Serial, sequence: int, status: int = 0) -> None:
    port.write(ACK.pack(ACK_MAGIC_VALUE, sequence, status))
    port.flush()


def download(port_name: str, baud_rate: int, output_dir: Path,
             frame_timeout_s: float, reset: bool = True,
             resume: bool = False) -> dict:
    if output_dir.exists() and any(output_dir.iterdir()) and not resume:
        raise FileExistsError(f"output directory is not empty: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)

    manifest_files = []
    current = None
    last_sequence = None
    last_ack_status = 0
    expected_sequence = 0
    received_total = 0

    port = serial.Serial(port_name, baud_rate, timeout=0.2, write_timeout=2.0)
    port.dtr = False
    port.rts = False
    if reset:
        port.rts = True
        time.sleep(0.1)
        port.rts = False

    try:
        while True:
            frame_type, sequence, payload = read_frame(port, frame_timeout_s)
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
                print(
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
                acknowledge(port, sequence, 1)
                raise ValueError(
                    f"unexpected sequence {sequence}, expected {expected_sequence}"
                )

            if frame_type == FRAME_HELLO:
                hello = parse_hello(payload)
                print(
                    f"SD reader: {hello['file_count']} files, "
                    f"{hello['total_bytes']} bytes, chunk={hello['chunk_size']}, "
                    f"reset_reason={hello['reset_reason']}",
                    flush=True,
                )
            elif frame_type == FRAME_FILE_BEGIN:
                if current is not None or len(payload) < FILE_BEGIN.size:
                    raise ValueError("invalid FILE_BEGIN state")
                file_size, path_length = FILE_BEGIN.unpack_from(payload)
                encoded_path = payload[FILE_BEGIN.size:]
                if len(encoded_path) != path_length:
                    raise ValueError("FILE_BEGIN path length mismatch")
                relative_name = encoded_path.decode("utf-8")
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
                    print(f"Skipping completed {relative_name}", flush=True)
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
                print(f"Receiving {relative_name} ({file_size} bytes)", flush=True)
            elif frame_type == FRAME_FILE_DATA:
                if current is None:
                    raise ValueError("FILE_DATA without FILE_BEGIN")
                if current["received_size"] + len(payload) > current["expected_size"]:
                    raise ValueError("file data exceeds declared size")
                current["handle"].write(payload)
                current["received_size"] += len(payload)
                current["crc32"] = zlib.crc32(payload, current["crc32"]) & 0xFFFFFFFF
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
                if file_count != len(manifest_files) or total_bytes != received_total:
                    raise ValueError(
                        "final manifest mismatch: "
                        f"firmware={file_count}/{total_bytes}, "
                        f"host={len(manifest_files)}/{received_total}"
                    )
                acknowledge(port, sequence)
                result = {
                    "passed": True,
                    "port": port_name,
                    "baud_rate": baud_rate,
                    "file_count": file_count,
                    "total_bytes": total_bytes,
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
    parser.add_argument("--baud", type=int, default=2000000)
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
