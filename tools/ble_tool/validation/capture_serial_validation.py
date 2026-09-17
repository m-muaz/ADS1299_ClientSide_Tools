"""Capture a short, redacted firmware log for automated BLE validation."""

import argparse
import re
import time

import serial


MAC_PATTERN = re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b")
RELEVANT_PATTERNS = (
    "BLE",
    "GATTS",
    "Time sync",
    "Time set",
    "ADS header sync",
    "SD_UART_READER",
    "SD_WRITER",
    "ERROR",
    "FATAL",
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", default="COM7")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--duration", type=float, default=40.0)
    parser.add_argument(
        "--reset", action="store_true",
        help="Pulse RTS after opening the port to reset the ESP32",
    )
    args = parser.parse_args()

    port = serial.Serial(args.port, args.baud, timeout=0.2)
    port.dtr = False
    port.rts = False
    if args.reset:
        port.rts = True
        time.sleep(0.1)
        port.rts = False
    deadline = time.monotonic() + args.duration
    try:
        while time.monotonic() < deadline:
            raw = port.readline()
            if not raw:
                continue
            line = raw.decode("utf-8", "replace").rstrip()
            if any(pattern in line for pattern in RELEVANT_PATTERNS):
                print(MAC_PATTERN.sub("<redacted-mac>", line), flush=True)
    finally:
        port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
