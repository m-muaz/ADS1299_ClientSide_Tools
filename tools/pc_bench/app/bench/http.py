import json
import secrets
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from app.bench.service import BenchError, BenchService
from app.webui.httputil import MIME, QuietServer

OPERATOR_SHARED = ("panels.js", "operator.css", "electrode_layout.json")


def make_bench_server(service: BenchService, token: str, bench_dir: Path, operator_dir: Path, port: int = 0,
                      on_shutdown: Callable[[], None] | None = None) -> ThreadingHTTPServer:
    prefix = f"/bench/{token}/"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            return None

        def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, status: int = 200) -> None:
            self._send(json.dumps(obj).encode(), "application/json", status)

        def _rest(self, path: str) -> str | None:
            head = f"/bench/{token}"
            candidate = path.split("/", 3)
            given = candidate[2] if len(candidate) > 2 and candidate[1] == "bench" else ""
            if not secrets.compare_digest(given.encode(), token.encode()) or not (path == head or path.startswith(prefix)):
                self._json({"error": "forbidden"}, 403)
                return None
            return path[len(prefix):] if path.startswith(prefix) else ""

        def _static(self, rest: str) -> None:
            name = rest or "index.html"
            file = (bench_dir / name).resolve()
            if bench_dir.resolve() not in file.parents or not file.is_file():
                file = (operator_dir / name).resolve()
                if name not in OPERATOR_SHARED or not file.is_file():
                    return self._json({"error": "not found"}, 404)
            self._send(file.read_bytes(), MIME.get(file.suffix, "application/octet-stream"))

        def do_GET(self) -> None:
            url = urlparse(self.path)
            rest = self._rest(url.path)
            if rest is None:
                return None
            if rest == "api/state":
                return self._json(service.state())
            if rest == "api/log":
                after = int(parse_qs(url.query).get("after", ["0"])[0])
                return self._json(service.log_since(after))
            self._static(rest)

        def _body(self) -> dict:
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0) or b"{}"
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise BenchError("request body must be a JSON object")
            return body

        def _route(self, rest: str, body: dict) -> dict | None:
            if rest == "api/scan":
                return service.scan()
            if rest == "api/select":
                return service.select(str(body.get("address", "")))
            if rest == "api/connect":
                return service.connect()
            if rest == "api/disconnect":
                return service.disconnect(body.get("recording_action"))
            if rest == "api/session/prepare":
                return service.back()
            if rest == "api/session/stop":
                return service.stop()
            if rest == "api/session/detach":
                return service.detach()
            if rest == "api/session/record":
                return service.record(body.get("confirm") is True)
            if rest == "api/sweep/start":
                return service.sweep_start(bool(body.get("repeat", False)), bool(body.get("until_stopped", False)))
            if rest == "api/sweep/stop":
                return service.sweep_stop()
            if rest == "api/display":
                return service.set_display(body)
            if rest == "api/relay":
                return service.set_relay(body)
            if rest == "api/participant":
                return service.set_participant(body)
            if rest == "api/shutdown":
                service.shutdown(body.get("recording_action"))
                return {"ok": True}
            return None

        def do_POST(self) -> None:
            rest = self._rest(urlparse(self.path).path)
            if rest is None:
                return None
            try:
                result = self._route(rest, self._body())
            except (BenchError, json.JSONDecodeError, ValueError) as exc:
                return self._json({"error": str(exc)}, 400)
            except Exception as exc:
                service.log("app_error", error=repr(exc), route=rest)
                return self._json({"error": repr(exc)}, 500)
            if result is None:
                return self._json({"error": "not found"}, 404)
            self._json(result)
            if rest == "api/shutdown" and on_shutdown is not None:
                threading.Thread(target=on_shutdown, daemon=True).start()

    return QuietServer(("127.0.0.1", port), Handler)
