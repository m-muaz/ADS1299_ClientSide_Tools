import argparse
import importlib.util
import secrets
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path

from app.bench.config import DEFAULT_CONFIG, ROOT, BenchConfigError, load_bench, resolve
from app.bench.http import make_bench_server
from app.bench.scanner import BleakScanAdapter, SimScanner
from app.bench.service import BenchService
from app.devices.sim import FAULT_PRESETS, SimFaults
from app.signal_quality.monitor_config import ConfigError
from app.webui.single_window import run_single_window

BENCH_DIR = ROOT / "app" / "webui" / "bench"
OPERATOR_DIR = ROOT / "app" / "webui" / "operator"
TITLE = "Device bench"


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m app.bench", description="Device bench: scan, connect, watch and step the EXG board")
    ap.add_argument("--sim", action="store_true", help="run against the simulated board (no hardware); the default is the real board")
    ap.add_argument("--sim-fault", choices=tuple(FAULT_PRESETS), help="inject a simulated board fault (needs --sim)")
    ap.add_argument("--ui", choices=("window", "browser"), default="window")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--token", help="URL token (default: random)")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--session-root", type=Path)
    ap.add_argument("--no-packet-log", action="store_true")
    ap.add_argument("--participant-id", help="initial participant ID for the pre-check file (the bench page can change it)")
    ap.add_argument("--no-open", action="store_true", help="with --ui browser: print the URL but do not open a browser")
    return ap


def _close_windows() -> None:
    import webview

    for w in list(webview.windows):
        w.destroy()


def _serve(service: BenchService, args, url_ready: Callable[[str], None], cfg, open_browser: Callable[[str], object],
           on_ready: Callable[[str], None] | None) -> None:
    stop = threading.Event()
    token = args.token or secrets.token_urlsafe(16)
    server = make_bench_server(service, token, BENCH_DIR, OPERATOR_DIR, args.port, on_shutdown=stop.set)
    threading.Thread(target=server.serve_forever, name="bench-http", daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/bench/{token}/"
    url_ready(url)
    if on_ready is not None:
        on_ready(url)
    try:
        if args.ui == "window":
            title = TITLE + (" [SIMULATED]" if service.simulated else "")
            threading.Thread(target=lambda: (stop.wait(), _close_windows()), daemon=True).start()
            run_single_window(title, url, cfg.window_size, on_closed=lambda: service.shutdown(None))
        else:
            if not args.no_open:
                open_browser(url)
            while not stop.wait(0.5):
                pass
    except KeyboardInterrupt:
        pass
    finally:
        service.shutdown(None)
        server.shutdown()
        server.server_close()


def main(argv: list[str] | None = None, *, open_browser: Callable[[str], object] = webbrowser.open,
         on_ready: Callable[[str], None] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.sim_fault and not args.sim:
        print("error: --sim-fault needs --sim", file=sys.stderr)
        return 2
    if not args.sim and importlib.util.find_spec("bleak") is None:
        print("error: the real board needs bleak (pip install bleak); use --sim to run without hardware", file=sys.stderr)
        return 2
    try:
        cfg, pv = load_bench(args.config)
    except (BenchConfigError, ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    prefix = pv.devices.roster[pv.monitor.device].name_prefix or ""
    root = args.session_root or resolve(cfg.session_root)
    session_dir = root / time.strftime("bench_%Y%m%d_%H%M%S")
    scanner = SimScanner(prefix) if args.sim else BleakScanAdapter(prefix)
    faults = SimFaults(**FAULT_PRESETS[args.sim_fault]) if args.sim_fault else None
    service = BenchService(cfg, pv, scanner, session_dir, simulated=args.sim, sim_faults=faults,
                           packet_log=False if args.no_packet_log else None, participant_id=args.participant_id)
    try:
        _serve(service, args, lambda url: print(f"bench: {url}", flush=True), cfg, open_browser, on_ready)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"bench session data: {session_dir}")
    return 0
