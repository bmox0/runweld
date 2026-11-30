"""Local loopback-only stdlib HTTP server for `runweld ui`."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import signal
import socket
import threading
from typing import Any
from urllib.parse import urlparse
import webbrowser

from runweld.errors import RunweldError
from runweld.git_ops.verify import require_project_root
from runweld.state.store import find_task_dir
from runweld.ui.snapshot import build_state_snapshot

DASHBOARD_HTML_PATH = Path(__file__).with_name("dashboard.html")


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def create_ui_server(project: Path, *, port: int | None = None) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer bound strictly to 127.0.0.1."""
    chosen_port = port if port is not None else _pick_free_loopback_port()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                if not DASHBOARD_HTML_PATH.is_file():
                    self._send_bytes(HTTPStatus.INTERNAL_SERVER_ERROR, b"dashboard.html missing", "text/plain; charset=utf-8")
                    return
                html = DASHBOARD_HTML_PATH.read_bytes()
                self._send_bytes(HTTPStatus.OK, html, "text/html; charset=utf-8")
                return

            if path == "/api/state":
                payload, etag = build_state_snapshot(project)
                quoted = f'"{etag}"'
                if_none_match = (self.headers.get("If-None-Match") or "").strip()
                if if_none_match == quoted or if_none_match == etag:
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("ETag", quoted)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send_bytes(
                    HTTPStatus.OK,
                    body,
                    "application/json; charset=utf-8",
                    {"ETag": quoted},
                )
                return

            if path == "/healthz":
                body = json.dumps({"ok": True}).encode("utf-8")
                self._send_bytes(HTTPStatus.OK, body, "application/json; charset=utf-8")
                return

            self._send_bytes(HTTPStatus.NOT_FOUND, b'{"error":"not-found"}', "application/json; charset=utf-8")

        def _reject_mutation(self) -> None:
            self._send_bytes(
                HTTPStatus.METHOD_NOT_ALLOWED,
                b'{"error":"read-only"}',
                "application/json; charset=utf-8",
                {"Allow": "GET"},
            )

        do_POST = _reject_mutation
        do_PUT = _reject_mutation
        do_DELETE = _reject_mutation
        do_PATCH = _reject_mutation

    try:
        server = ThreadingHTTPServer(("127.0.0.1", chosen_port), Handler)
    except OSError as exc:
        raise RunweldError(
            "port-unavailable",
            f"cannot bind 127.0.0.1:{chosen_port}: {exc}",
            "choose another port with `--port N` or omit `--port` for auto-selection",
        ) from None
    server.daemon_threads = True
    return server


def cmd_ui(args: Any) -> int:
    project = require_project_root()
    if args.id and find_task_dir(project, args.id) is None:
        raise RunweldError(
            "no-task",
            f"no task named {args.id!r}",
            "run `runweld task list` or omit TASK_ID to open all tasks",
        )

    server = create_ui_server(project, port=args.port)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}"
    if args.id:
        url += f"?task={args.id}"

    stop_once = threading.Event()

    def _request_shutdown(_signum: int, _frame: Any) -> None:
        if not stop_once.is_set():
            stop_once.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    prev_int = signal.signal(signal.SIGINT, _request_shutdown)
    prev_term = signal.signal(signal.SIGTERM, _request_shutdown)

    print(f"Runweld UI (read-only): {url}", flush=True)
    if not args.no_open:
        webbrowser.open(url)

    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
    return 0
