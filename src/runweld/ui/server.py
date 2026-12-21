"""Strictly read-only loopback-only HTTP server and daemon CLI for `runweld ui`."""

from __future__ import annotations

from collections import OrderedDict
from datetime import UTC, datetime
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socketserver
import threading
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
import webbrowser

from runweld.core.inbox import redact_inbox_secret
from runweld.errors import RunweldError
from runweld.factory.models import DEFAULT_UI_PORT, TaskRef
from runweld.state import db
from runweld.state.store import infer_task_from_cwd, resolve_project_ref, resolve_task_ref
from runweld.ui.api import (
    api_get_factory_config,
    api_get_inbox_status,
    api_get_project_config,
    api_get_project_env,
    api_get_project_knowledge,
    api_get_tools,
    api_post_inbox_connect,
    api_post_inbox_disconnect,
    api_post_inbox_sync,
    api_post_inbox_test,
)
from runweld.ui.daemon import clear_daemon_meta, daemon_status, start_daemon, stop_daemon, write_daemon_meta
from runweld.ui.evidence import (
    EvidenceIndex,
    IMAGE_TYPES,
    index_evidence,
    load_ui_task,
    read_commit_patch,
    read_task_final_report,
)
from runweld.ui.icons import discover_project_icon
from runweld.ui.snapshot import build_global_snapshot

UI_DIR = Path(__file__).resolve().parent
DASHBOARD_HTML_PATH = UI_DIR / "dashboard.html"
VUE_JS_PATH = UI_DIR / "vendor" / "vue.global.prod.js"
LOOPBACK_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$", re.IGNORECASE)
INBOX_POST_PATHS = frozenset({
    "/api/inbox/connect",
    "/api/inbox/disconnect",
    "/api/inbox/test",
    "/api/inbox/sync",
})
INBOX_POST_MAX_BYTES = 16 * 1024
SNAPSHOT_REUSE_SECONDS = 2
UI_HANDLER_LIMIT = 8
UI_OVERFLOW_LIMIT = 4
PREVIEW_POLICY = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; media-src data: blob:; frame-src about: data: blob:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
)


def _is_loopback_host(host_header: str | None) -> bool:
    if not host_header:
        return True
    return LOOPBACK_HOST_RE.match(host_header.strip()) is not None


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 §13.1.2 If-None-Match weak comparison (supports *, weak W/\"...\", and lists)."""
    if not if_none_match:
        return False
    raw = if_none_match.strip()
    if raw == "*":
        return True
    for part in raw.split(","):
        token = part.strip()
        if token.startswith("W/"):
            token = token[2:].strip()
        if token.startswith('"') and token.endswith('"') and len(token) >= 2:
            token = token[1:-1]
        if token == etag:
            return True
    return False


def _resolve_api_task(project_key: str | None, task_id: str) -> TaskRef:
    if project_key:
        if "/" not in project_key:
            raise FileNotFoundError
        fname, slug = project_key.split("/", 1)
        pref = db.get_project_by_key(fname, slug)
        if pref is None:
            raise FileNotFoundError
        found = db.get_task(pref.id, task_id)
        if found is None:
            raise FileNotFoundError
        return found[0]
    matches = [tref for tref, _st in db.list_tasks() if tref.task_id == task_id]
    if len(matches) != 1:
        raise FileNotFoundError
    return matches[0]


def create_ui_server(*, port: int | None = None) -> ThreadingHTTPServer:
    """Create a strictly read-only global multi-project ThreadingHTTPServer bound to 127.0.0.1."""
    if port is not None and not (0 <= port <= 65535):
        raise RunweldError(
            "bad-port",
            f"invalid port {port} (expected 0..65535)",
            "pass a port between 0 and 65535 or omit `--port` for default",
        )
    bind_port = DEFAULT_UI_PORT if port is None else port
    snapshot_lock = threading.Lock()
    snapshot: tuple[bytes, str, str] | None = None
    snapshot_stale = False
    refresh_after = 0.0
    evidence_lock = threading.Lock()
    evidence_cache: OrderedDict[int, tuple[TaskRef, dict[str, Any], EvidenceIndex]] = OrderedDict()

    def task_evidence(task_ref: TaskRef, *, item_id: str | None = None) -> EvidenceIndex:
        with evidence_lock:
            state = load_ui_task(task_ref)
            cached = evidence_cache.get(task_ref.pk)
            if cached and cached[0] == task_ref and cached[1] == state:
                index = cached[2]
                if item_id in index.entries or index.unchanged():
                    evidence_cache.move_to_end(task_ref.pk)
                    return index
            index = index_evidence(task_ref, state)
            evidence_cache[task_ref.pk] = task_ref, state, index
            evidence_cache.move_to_end(task_ref.pk)
            if len(evidence_cache) > 16:
                evidence_cache.popitem(last=False)
            return index

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        request_queue_size = 32
        handlers = threading.BoundedSemaphore(UI_HANDLER_LIMIT)
        overflow = threading.BoundedSemaphore(UI_OVERFLOW_LIMIT)

        def process_request(self, request, client_address) -> None:
            if self.handlers.acquire(blocking=False):
                slots, handler, timeout = self.handlers, Handler, 5
            elif self.overflow.acquire(blocking=False):
                # Keep health available while ordinary handlers wait for disk work.
                slots, handler, timeout = self.overflow, OverflowHandler, 0.25
            else:
                self.shutdown_request(request)
                return

            def serve_request() -> None:
                try:
                    handler(request, client_address, self)
                except ConnectionError:
                    pass
                except Exception:
                    self.handle_error(request, client_address)
                finally:
                    try:
                        self.shutdown_request(request)
                    finally:
                        slots.release()

            try:
                request.settimeout(timeout)
                threading.Thread(target=serve_request, daemon=True).start()
            except BaseException:
                slots.release()
                raise

        def server_bind(self) -> None:
            # Avoid `HTTPServer.server_bind()` calling blocking reverse DNS (`socket.getfqdn`) on 127.0.0.1.
            socketserver.TCPServer.server_bind(self)
            host, bound_port = self.server_address[:2]
            self.server_name = str(host)
            self.server_port = int(bound_port)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def parse_request(self) -> bool:
            parsed = super().parse_request()
            self.close_connection = True
            return parsed

        def end_headers(self) -> None:
            if self.close_connection:
                self.send_header("Connection", "close")
            super().end_headers()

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
            if status != HTTPStatus.NOT_MODIFIED:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
            has_cache_control = bool(
                extra_headers and any(k.lower() == "cache-control" for k in extra_headers)
            )
            if not has_cache_control:
                self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            head_only = getattr(self, "_head_only", False) or getattr(self, "command", None) == "HEAD"
            if body and not head_only:
                self.wfile.write(body)

        def _send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

        def _check_host(self) -> bool:
            if not _is_loopback_host(self.headers.get("Host")):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden-host"})
                return False
            return True

        def _send_evidence(self, query: str) -> None:
            try:
                params = parse_qs(query, max_num_fields=5)
                task_id, = params["task"]
                item_id, = params["id"]
                view, = params.get("view", ["text"])
                project_key = params["project"][0] if "project" in params and len(params["project"]) == 1 else None
                task_ref = _resolve_api_task(project_key, task_id)
                item = task_evidence(task_ref, item_id=item_id).entries[item_id]
                kind = item.descriptor["type"]
                checkout = task_ref.project.checkout
                if view == "preview" and kind == "html":
                    body = item.read(checkout)
                    content_type = "text/html; charset=utf-8"
                    headers = {
                        "Content-Security-Policy": PREVIEW_POLICY,
                        "Referrer-Policy": "no-referrer",
                        "X-Content-Type-Options": "nosniff",
                    }
                elif view == "image" and kind == "image" and item.path is not None:
                    body = item.read(checkout)
                    content_type = IMAGE_TYPES[item.path.suffix.lower()]
                    headers = {"X-Content-Type-Options": "nosniff"}
                elif view == "text" and kind != "image":
                    content = item.read(checkout).decode("utf-8")
                    if "\0" in content:
                        raise ValueError
                    if kind == "source" and item.descriptor["line"] > len(content.splitlines()):
                        raise FileNotFoundError
                    body = json.dumps({**item.descriptor, "available": True, "text": content}, ensure_ascii=False).encode("utf-8")
                    content_type = "application/json; charset=utf-8"
                    headers = {"X-Content-Type-Options": "nosniff"}
                else:
                    raise FileNotFoundError
            except (KeyError, OSError, RunweldError, ValueError):
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "unavailable-evidence", "message": "This evidence is unavailable."},
                    {"X-Content-Type-Options": "nosniff"},
                )
                return
            self._send_bytes(HTTPStatus.OK, body, content_type, headers)

        def _send_evidence_catalog(self, query: str) -> None:
            try:
                params = parse_qs(query, max_num_fields=2)
                task_id, = params["task"]
                project_key, = params.get("project", [None])
                payload = task_evidence(_resolve_api_task(project_key, task_id)).catalog()
            except (KeyError, OSError, RunweldError, ValueError):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "unavailable-evidence"})
                return
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            etag = sha256(body).hexdigest()[:16]
            headers = {"ETag": f'"{etag}"', "X-Content-Type-Options": "nosniff"}
            if _etag_matches(self.headers.get("If-None-Match"), etag):
                self._send_bytes(HTTPStatus.NOT_MODIFIED, b"", "application/json; charset=utf-8", headers)
                return
            self._send_bytes(HTTPStatus.OK, body, "application/json; charset=utf-8", headers)

        def _send_commit(self, query: str) -> None:
            try:
                params = parse_qs(query, max_num_fields=4)
                task_id, = params["task"]
                sha, = params["sha"]
                view, = params.get("view", ["text"])
                if view not in ("text", "download"):
                    raise FileNotFoundError
                project_key = params["project"][0] if "project" in params and len(params["project"]) == 1 else None
                task_ref = _resolve_api_task(project_key, task_id)
                patch = read_commit_patch(task_ref.project.checkout, load_ui_task(task_ref), sha, task_ref=task_ref)
            except (AttributeError, KeyError, OSError, RunweldError, TypeError, ValueError):
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "unavailable-commit", "message": "This recorded commit is unavailable."},
                )
                return

            headers = {"X-Content-Type-Options": "nosniff"}
            if view == "download":
                headers["Content-Disposition"] = f'attachment; filename="{sha}.patch"'
            self._send_bytes(HTTPStatus.OK, patch, "text/plain; charset=utf-8", headers)

        def _send_final_report(self, query: str) -> None:
            try:
                params = parse_qs(query, max_num_fields=4)
                task_id, = params["task"]
                if not task_id or "/" in task_id or "\\" in task_id or ".." in task_id or "\0" in task_id:
                    raise FileNotFoundError
                project_key = params["project"][0] if "project" in params and len(params["project"]) == 1 else None
                task_ref = _resolve_api_task(project_key, task_id)
                payload = read_task_final_report(task_ref)
            except (KeyError, FileNotFoundError, OSError, RunweldError, ValueError):
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "unavailable-final-report", "message": "This final report is unavailable."},
                    {"X-Content-Type-Options": "nosniff"},
                )
                return
            self._send_json(HTTPStatus.OK, payload, {"X-Content-Type-Options": "nosniff"})

        def _handle_read(self) -> None:
            if not self._check_host():
                return
            url = urlparse(self.path)
            path = url.path

            if path in ("/", "/index.html"):
                if not DASHBOARD_HTML_PATH.is_file():
                    self._send_bytes(HTTPStatus.INTERNAL_SERVER_ERROR, b"UI dashboard missing", "text/plain; charset=utf-8")
                    return
                html = DASHBOARD_HTML_PATH.read_bytes()
                self._send_bytes(
                    HTTPStatus.OK,
                    html,
                    "text/html; charset=utf-8",
                    {"Content-Security-Policy": "frame-ancestors 'none'"},
                )
                return

            if path == "/vendor/vue.global.prod.js":
                if not VUE_JS_PATH.is_file():
                    self._send_bytes(HTTPStatus.INTERNAL_SERVER_ERROR, b"Vue runtime missing", "text/plain; charset=utf-8")
                    return
                self._send_bytes(
                    HTTPStatus.OK,
                    VUE_JS_PATH.read_bytes(),
                    "application/javascript; charset=utf-8",
                    {
                        "Cache-Control": "public, max-age=31536000, immutable",
                        "X-Content-Type-Options": "nosniff",
                    },
                )
                return

            if path == "/api/state":
                self._send_snapshot()
                return

            if path == "/api/tools":
                try:
                    self._send_json(HTTPStatus.OK, api_get_tools())
                except RunweldError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.code, "message": exc.message})
                return

            if path == "/api/inbox/status":
                try:
                    self._send_json(HTTPStatus.OK, api_get_inbox_status())
                except RunweldError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.code, "message": exc.message})
                return

            if path == "/api/factory/config":
                try:
                    params = parse_qs(url.query, max_num_fields=3)
                    self._send_json(HTTPStatus.OK, api_get_factory_config(params["name"][0]))
                except (KeyError, RunweldError) as exc:
                    msg = exc.message if isinstance(exc, RunweldError) else "missing factory name"
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad-request", "message": msg})
                return

            if path == "/api/project/config":
                try:
                    params = parse_qs(url.query, max_num_fields=3)
                    pkey = params["project"][0]
                    payload = api_get_project_config(pkey)
                    self._send_json(HTTPStatus.OK, payload)
                except (KeyError, RunweldError) as exc:
                    msg = exc.message if isinstance(exc, RunweldError) else "missing project"
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad-request", "message": msg})
                return

            if path == "/api/project/env":
                try:
                    params = parse_qs(url.query, max_num_fields=3)
                    self._send_json(HTTPStatus.OK, api_get_project_env(params["project"][0]))
                except (KeyError, RunweldError) as exc:
                    msg = exc.message if isinstance(exc, RunweldError) else "missing project"
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad-request", "message": msg})
                return

            if path == "/api/project/knowledge":
                try:
                    params = parse_qs(url.query, max_num_fields=3)
                    self._send_json(HTTPStatus.OK, api_get_project_knowledge(params["project"][0]))
                except (KeyError, RunweldError) as exc:
                    msg = exc.message if isinstance(exc, RunweldError) else "missing project"
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "bad-request", "message": msg})
                return

            if path == "/api/project/icon":
                try:
                    params = parse_qs(url.query, max_num_fields=4)
                    project_key = params["project"][0]
                    if "/" not in project_key:
                        raise FileNotFoundError
                    fname, slug = project_key.split("/", 1)
                    pref = db.get_project_by_key(fname, slug)
                    if pref is None or not pref.checkout.is_dir():
                        raise FileNotFoundError
                    icon = discover_project_icon(pref.checkout)
                    if icon is None:
                        raise FileNotFoundError
                    headers = {"X-Content-Type-Options": "nosniff"}
                    if icon.content_type == "image/svg+xml":
                        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
                    self._send_bytes(HTTPStatus.OK, icon.data, icon.content_type, headers)
                except (KeyError, FileNotFoundError, OSError):
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "no-icon"})
                return

            if path == "/api/evidence":
                self._send_evidence(url.query)
                return

            if path == "/api/task/evidence":
                self._send_evidence_catalog(url.query)
                return

            if path == "/api/commit":
                self._send_commit(url.query)
                return

            if path == "/api/task/final-report":
                self._send_final_report(url.query)
                return

            if path == "/healthz":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not-found"})

        def _send_snapshot(self) -> None:
            nonlocal snapshot, snapshot_stale, refresh_after
            with snapshot_lock:
                if monotonic() >= refresh_after:
                    try:
                        payload, etag = build_global_snapshot()
                        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                        snapshot = body, etag, datetime.now(UTC).isoformat()
                        snapshot_stale = False
                    except Exception:
                        snapshot_stale = True
                    refresh_after = monotonic() + SNAPSHOT_REUSE_SECONDS
                current, stale = snapshot, snapshot_stale

            if current is None:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "snapshot-unavailable", "message": "Could not refresh dashboard state."},
                )
                return
            body, etag, timestamp = current
            headers = {"ETag": f'"{etag}"', "X-Runweld-Snapshot-At": timestamp}
            if stale:
                headers["X-Runweld-Snapshot-Stale"] = "true"
            if _etag_matches(self.headers.get("If-None-Match"), etag):
                self._send_bytes(HTTPStatus.NOT_MODIFIED, b"", "application/json; charset=utf-8", headers)
                return
            self._send_bytes(HTTPStatus.OK, body, "application/json; charset=utf-8", headers)

        def _check_inbox_post_security(self) -> dict[str, Any] | None:
            if not self._check_host():
                return None
            host_header = (self.headers.get("Host") or "").strip()
            origin = (self.headers.get("Origin") or "").strip()
            if not host_header or not origin:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "forbidden-origin", "message": "Missing Origin header."},
                )
                return None
            parsed_origin = urlparse(origin)
            expected_origin = f"http://{host_header.lower()}"
            if (
                parsed_origin.scheme.lower() != "http"
                or parsed_origin.path
                or parsed_origin.params
                or parsed_origin.query
                or parsed_origin.fragment
                or origin.lower() != expected_origin
            ):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "forbidden-origin", "message": "Origin header must match local Host."},
                )
                return None

            ctype = (self.headers.get("Content-Type") or "").strip().lower()
            if not (ctype == "application/json" or ctype.startswith("application/json;")):
                self._send_json(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {"error": "unsupported-media-type", "message": "Content-Type must be application/json."},
                )
                return None

            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                length = 0
            else:
                try:
                    length = int(raw_len.strip())
                except ValueError:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "bad-request", "message": "Invalid Content-Length header."},
                    )
                    return None
                if length < 0:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "bad-request", "message": "Invalid Content-Length header."},
                    )
                    return None

            if length > INBOX_POST_MAX_BYTES:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": "payload-too-large", "message": "Request body exceeds 16 KiB limit."},
                )
                return None

            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                decoded = json.loads(raw_body.decode("utf-8")) if raw_body.strip() else {}
            except (UnicodeDecodeError, ValueError):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "bad-request", "message": "Request body must be valid JSON."},
                )
                return None
            if not isinstance(decoded, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "bad-request", "message": "Request body must be a JSON object."},
                )
                return None
            return decoded

        def _reject_mutation(self, *, allow: str = "GET, HEAD") -> None:
            self._head_only = False
            self.close_connection = True
            if not self._check_host():
                return
            self._send_json(
                HTTPStatus.METHOD_NOT_ALLOWED,
                {
                    "error": "method-not-allowed",
                    "message": "Runweld UI is read-only. Run commands from your terminal.",
                },
                {"Allow": allow},
            )

        def do_GET(self) -> None:  # noqa: N802
            self._head_only = False
            self._handle_read()

        def do_HEAD(self) -> None:  # noqa: N802
            self._head_only = True
            self._handle_read()

        def do_POST(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            if url.path not in INBOX_POST_PATHS:
                self._reject_mutation()
                return
            self._head_only = False
            body = self._check_inbox_post_security()
            if body is None:
                return
            code_secret = body.get("code") if isinstance(body.get("code"), str) else None
            try:
                if url.path == "/api/inbox/connect":
                    res = api_post_inbox_connect(body)
                elif url.path == "/api/inbox/disconnect":
                    res = api_post_inbox_disconnect(body)
                elif url.path == "/api/inbox/test":
                    res = api_post_inbox_test(body)
                else:
                    res = api_post_inbox_sync(body)
            except RunweldError as exc:
                safe_msg = redact_inbox_secret(exc.message, code_secret)
                err_payload: dict[str, Any] = {"ok": False, "error": exc.code, "message": safe_msg}
                if exc.hint:
                    err_payload["recovery"] = redact_inbox_secret(exc.hint, code_secret)
                self._send_json(HTTPStatus.BAD_REQUEST, err_payload)
                return
            self._send_json(HTTPStatus.OK, res)

        def do_PUT(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            self._reject_mutation(allow="POST" if url.path in INBOX_POST_PATHS else "GET, HEAD")

        def do_DELETE(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            self._reject_mutation(allow="POST" if url.path in INBOX_POST_PATHS else "GET, HEAD")

        def do_PATCH(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            self._reject_mutation(allow="POST" if url.path in INBOX_POST_PATHS else "GET, HEAD")

    class OverflowHandler(Handler):
        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            if urlparse(self.path).path == "/healthz" and self.command in ("GET", "HEAD"):
                return True
            if self._check_host():
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": "server-busy", "message": "The dashboard is busy. Refresh to try again."},
                    {"Retry-After": "2"},
                )
            return False

    try:
        server = Server(("127.0.0.1", bind_port), Handler)
    except (OSError, OverflowError) as exc:
        raise RunweldError(
            "port-unavailable",
            f"cannot bind 127.0.0.1:{bind_port}: {exc}",
            "choose another port with `--port N` or run `runweld ui stop`",
        ) from None
    return server


def _serve_foreground(*, port: int | None) -> int:
    server = create_ui_server(port=port)
    actual_port = server.server_address[1]
    write_daemon_meta(actual_port)
    url = f"http://127.0.0.1:{actual_port}"

    stop_once = threading.Event()

    def _request_shutdown(_signum: int, _frame: Any) -> None:
        if not stop_once.is_set():
            stop_once.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGINT, _request_shutdown)
        signal.signal(signal.SIGTERM, _request_shutdown)
        print(f"Runweld UI: {url}", flush=True)
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        clear_daemon_meta(expected_pid=os.getpid())
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
    return 0


def _emit(payload: dict[str, Any], *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line, flush=True)
    return 0


def cmd_ui(args: Any) -> int:
    action = getattr(args, "ui_action", None)
    as_json = bool(getattr(args, "json", False))

    if action == "serve":
        return _serve_foreground(port=getattr(args, "port", None))

    if action == "status":
        st = daemon_status()
        fp = db.db_fingerprint()
        payload = {**st, "factories": fp["factories"], "projects": fp["projects"], "tasks": fp["tasks"]}
        lines = [
            f"Runweld UI daemon: {'running' if st['running'] else 'stopped'}",
            *(
                [f"  url: {st['url']} (pid {st['pid']})"]
                if st["running"]
                else ["  start with: runweld ui start"]
            ),
            f"  registry: {fp['factories']} factory(ies), {fp['projects']} project(s), {fp['tasks']} task(s)",
        ]
        return _emit(payload, as_json=as_json, lines=lines)

    if action == "start":
        st = start_daemon(port=getattr(args, "port", None))
        verb = "already running" if st.get("already_running") else "started"
        return _emit(st, as_json=as_json, lines=[f"Runweld UI daemon {verb}: {st['url']} (pid {st['pid']})"])

    if action == "stop":
        res = stop_daemon()
        msg = f"Stopped Runweld UI daemon (pid {res['pid']})." if res.get("stopped") else "Runweld UI daemon is not running."
        return _emit(res, as_json=as_json, lines=[msg])

    # Default (`runweld ui`) or `runweld ui open [TASK_ID]`
    task_arg = getattr(args, "id", None)
    factory_arg = getattr(args, "factory", None)
    project_arg = getattr(args, "project", None)
    target_project: str | None = None
    target_task: str | None = None

    if task_arg:
        tref = resolve_task_ref(factory_name=factory_arg, project_slug=project_arg, task_id=task_arg)
        target_project = tref.project.key
        target_task = tref.task_id
    else:
        inferred = infer_task_from_cwd()
        if inferred is not None and not project_arg:
            target_project = inferred.project.key
            target_task = inferred.task_id
        else:
            pref = resolve_project_ref(factory_name=factory_arg, project_slug=project_arg, required=bool(project_arg))
            if pref is not None:
                target_project = pref.key

    st = start_daemon(port=getattr(args, "port", None))
    params: dict[str, str] = {}
    if target_project:
        params["project"] = target_project
    if target_task:
        params["task"] = target_task
    url = st["url"] + (f"?{urlencode(params)}" if params else "")
    if not getattr(args, "no_open", False):
        webbrowser.open(url)
    return _emit({**st, "target_url": url}, as_json=as_json, lines=[f"Runweld UI: {url}"])
