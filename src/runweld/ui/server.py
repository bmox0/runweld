"""Global loopback-only HTTP + SSE server and daemon CLI for interactive `runweld ui`."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import secrets
import signal
import subprocess
import threading
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
import webbrowser

from runweld.errors import RunweldError
from runweld.factory.models import DEFAULT_UI_PORT, TaskRef
from runweld.state import db
from runweld.state.store import infer_task_from_cwd, resolve_project_ref, resolve_task_ref
from runweld.ui.api import (
    AsyncOrchestratorRuntime,
    api_add_factory,
    api_clone_factory,
    api_create_task,
    api_get_attempt_log,
    api_get_factory_config,
    api_get_project_config,
    api_get_project_env,
    api_get_project_knowledge,
    api_get_tools,
    api_init_factory,
    api_link_project,
    api_onboard_project,
    api_pick_directory,
    api_put_factories_root,
    api_put_factory_config,
    api_put_project_config,
    api_put_project_env,
    api_put_project_knowledge,
    api_run_task,
    api_send_chat,
    api_stop_task,
    api_task_action,
    api_test_tool,
)
from runweld.ui.daemon import clear_daemon_meta, daemon_status, start_daemon, stop_daemon, write_daemon_meta
from runweld.ui.editor import PatchEditor
from runweld.ui.evidence import IMAGE_TYPES, index_evidence, load_ui_task, read_commit_patch
from runweld.ui.icons import discover_project_icon
from runweld.ui.snapshot import build_global_snapshot

UI_DIR = Path(__file__).resolve().parent
DASHBOARD_HTML_PATH = UI_DIR / "dashboard.html"
LOOPBACK_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?$", re.IGNORECASE)
PREVIEW_POLICY = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "img-src data: blob:; font-src data:; media-src data: blob:; frame-src about: data: blob:; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
)
MAX_JSON_BODY = 4 * 1024 * 1024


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


def _inject_csrf_meta(html_bytes: bytes, token: str) -> bytes:
    tag = f'<meta name="runweld-csrf" content="{token}">'.encode("utf-8")
    if b"</head>" in html_bytes:
        return html_bytes.replace(b"</head>", tag + b"\n</head>", 1)
    return tag + b"\n" + html_bytes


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
    """Create a global multi-project ThreadingHTTPServer bound strictly to 127.0.0.1."""
    if port is not None and not (0 <= port <= 65535):
        raise RunweldError(
            "bad-port",
            f"invalid port {port} (expected 0..65535)",
            "pass a port between 0 and 65535 or omit `--port` for default",
        )
    bind_port = DEFAULT_UI_PORT if port is None else port
    editor = PatchEditor()
    runtime = AsyncOrchestratorRuntime()
    csrf_token = secrets.token_hex(24)

    class Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            self.csrf_token = csrf_token
            self.runtime = runtime

        def server_close(self) -> None:
            runtime.close()
            editor.close()
            super().server_close()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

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

        def _send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers)

        def _check_host(self) -> bool:
            if not _is_loopback_host(self.headers.get("Host")):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden-host"})
                return False
            return True

        def _check_mutation_security(self) -> bool:
            if not self._check_host():
                return False
            port_now = self.server.server_port
            allowed_hosts = {f"127.0.0.1:{port_now}", f"localhost:{port_now}"}
            allowed_origins = {f"http://{h}" for h in allowed_hosts}
            host = (self.headers.get("Host") or "").strip()
            origin = (self.headers.get("Origin") or "").strip()
            token = (self.headers.get("X-Runweld-Token") or "").strip()
            if host not in allowed_hosts or origin not in allowed_origins:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "forbidden-origin", "message": "Mutations require a matching loopback Origin."},
                )
                return False
            if not secrets.compare_digest(token, csrf_token):
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"error": "invalid-csrf-token", "message": "Missing or invalid X-Runweld-Token header."},
                )
                return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError:
                raise RunweldError("bad-body", "invalid Content-Length") from None
            if length < 0 or length > MAX_JSON_BODY:
                raise RunweldError("body-too-large", "request body exceeds size limit")
            if length == 0:
                return {}
            data = self.rfile.read(length)
            try:
                parsed = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RunweldError("bad-json", f"invalid JSON payload: {exc}") from None
            if not isinstance(parsed, dict):
                raise RunweldError("bad-json", "JSON body must be an object")
            return parsed

        def _send_evidence(self, query: str) -> None:
            try:
                params = parse_qs(query, max_num_fields=5)
                task_id, = params["task"]
                item_id, = params["id"]
                view, = params.get("view", ["text"])
                project_key = params["project"][0] if "project" in params and len(params["project"]) == 1 else None
                task_ref = _resolve_api_task(project_key, task_id)
                entries, _ = index_evidence(task_ref, load_ui_task(task_ref))
                item = entries[item_id]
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

        def _send_commit(self, query: str, *, launch: bool = False) -> None:
            try:
                params = parse_qs(query, max_num_fields=3 if launch else 4)
                task_id, = params["task"]
                sha, = params["sha"]
                view, = params.get("view", ["text"])
                if view not in ("text", "download"):
                    raise FileNotFoundError
                project_key = params["project"][0] if "project" in params and len(params["project"]) == 1 else None
                task_ref = _resolve_api_task(project_key, task_id)
                patch = read_commit_patch(task_ref.project.checkout, load_ui_task(task_ref), sha)
            except (AttributeError, KeyError, OSError, RunweldError, TypeError, ValueError):
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": "unavailable-commit", "message": "This recorded commit is unavailable."},
                )
                return

            if launch:
                try:
                    editor.open(task_ref.project.checkout, sha, patch)
                except (OSError, subprocess.SubprocessError, ValueError):
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "unavailable-editor", "message": "The Git editor is unavailable. Download the patch instead."},
                    )
                    return
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            headers = {"X-Content-Type-Options": "nosniff"}
            if view == "download":
                headers["Content-Disposition"] = f'attachment; filename="{sha}.patch"'
            self._send_bytes(HTTPStatus.OK, patch, "text/plain; charset=utf-8", headers)

        def _send_sse(self) -> None:
            q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=256)

            def _push(ev: dict[str, Any]) -> None:
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    pass

            unsub = runtime.orchestrator.subscribe(_push)
            try:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(b"event: connected\ndata: {\"ok\":true}\n\n")
                self.wfile.flush()
                while True:
                    try:
                        ev = q.get(timeout=15.0)
                        payload = json.dumps(ev, ensure_ascii=False).encode("utf-8")
                        self.wfile.write(b"event: runweld\ndata: " + payload + b"\n\n")
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            finally:
                unsub()

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_host():
                return
            url = urlparse(self.path)
            path = url.path

            if path in ("/", "/index.html"):
                if not DASHBOARD_HTML_PATH.is_file():
                    self._send_bytes(HTTPStatus.INTERNAL_SERVER_ERROR, b"UI dashboard missing", "text/plain; charset=utf-8")
                    return
                html = _inject_csrf_meta(DASHBOARD_HTML_PATH.read_bytes(), csrf_token)
                self._send_bytes(
                    HTTPStatus.OK,
                    html,
                    "text/html; charset=utf-8",
                    {"Content-Security-Policy": "frame-ancestors 'none'"},
                )
                return

            if path == "/api/state":
                payload, etag = build_global_snapshot()
                payload["running_tasks"] = runtime.running_task_uids()
                quoted = f'"{etag}"'
                if _etag_matches(self.headers.get("If-None-Match"), etag):
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("ETag", quoted)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                self._send_json(HTTPStatus.OK, payload, {"ETag": quoted})
                return

            if path == "/api/events":
                self._send_sse()
                return

            if path == "/api/tools":
                try:
                    self._send_json(HTTPStatus.OK, api_get_tools(runtime))
                except RunweldError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.code, "message": exc.message})
                return

            if path == "/api/attempt-log":
                try:
                    params = parse_qs(url.query, max_num_fields=5)
                    task_id = params["task"][0]
                    attempt_id = int(params["attempt"][0])
                    project_key = params["project"][0] if "project" in params else None
                    self._send_json(HTTPStatus.OK, api_get_attempt_log(project_key, task_id, attempt_id))
                except (KeyError, ValueError, RunweldError) as exc:
                    msg = exc.message if isinstance(exc, RunweldError) else str(exc)
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "unavailable-log", "message": msg})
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
                    self._send_json(HTTPStatus.OK, api_get_project_config(params["project"][0]))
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

            if path == "/api/commit":
                self._send_commit(url.query)
                return

            if path == "/healthz":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not-found"})

        def _handle_mutation(self, method: str) -> None:
            url = urlparse(self.path)
            path = url.path

            # Keep legacy editor endpoint check intact
            if method == "POST" and path == "/api/commit/editor":
                host = f"127.0.0.1:{self.server.server_port}"
                if self.headers.get_all("Host") != [host] or self.headers.get_all("Origin") != [f"http://{host}"]:
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "forbidden-origin", "message": "Open the Git editor from the local dashboard."},
                    )
                    return
                self._send_commit(url.query, launch=True)
                return

            # Read-only endpoints explicitly reject mutations with 405
            if path in ("/api/state", "/api/events", "/api/evidence", "/api/commit", "/healthz"):
                if not self._check_host():
                    return
                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method-not-allowed"}, {"Allow": "GET"})
                return

            if not self._check_mutation_security():
                return

            try:
                body = self._read_json_body()
                if method == "POST" and path == "/api/tools/test":
                    res = api_test_tool(runtime, body)
                elif method == "PUT" and path == "/api/settings/factories-root":
                    res = api_put_factories_root(body)
                elif method == "POST" and path == "/api/factories/init":
                    res = api_init_factory(body)
                elif method == "POST" and path == "/api/factories/clone":
                    res = api_clone_factory(body)
                elif method == "POST" and path == "/api/factories/add":
                    res = api_add_factory(body)
                elif method == "PUT" and path == "/api/factory/config":
                    res = api_put_factory_config(body)
                elif method == "PUT" and path == "/api/project/config":
                    res = api_put_project_config(body)
                elif method == "PUT" and path == "/api/project/env":
                    res = api_put_project_env(body)
                elif method == "PUT" and path == "/api/project/knowledge":
                    res = api_put_project_knowledge(body)
                elif method == "POST" and path == "/api/projects/onboard":
                    res = api_onboard_project(body)
                elif method == "POST" and path == "/api/projects/link":
                    res = api_link_project(body)
                elif method == "POST" and path == "/api/fs/pick-directory":
                    res = api_pick_directory(body)
                elif method == "POST" and path == "/api/tasks":
                    res = api_create_task(runtime, body)
                elif method == "POST" and path == "/api/tasks/chat":
                    res = api_send_chat(runtime, body, manager=False)
                elif method == "POST" and path == "/api/tasks/manager":
                    res = api_send_chat(runtime, body, manager=True)
                elif method == "POST" and path == "/api/tasks/run":
                    res = api_run_task(runtime, body)
                elif method == "POST" and path == "/api/tasks/stop":
                    res = api_stop_task(runtime, body)
                elif method == "POST" and path == "/api/tasks/action":
                    res = api_task_action(runtime, body)
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "not-found"})
                    return
                self._send_json(HTTPStatus.OK, res)
            except RunweldError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.code, "message": exc.message, "recovery": exc.recovery})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "server-error", "message": str(exc)})

        def do_POST(self) -> None:  # noqa: N802
            self._handle_mutation("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._handle_mutation("PUT")

        def do_DELETE(self) -> None:  # noqa: N802
            self._handle_mutation("DELETE")

        def do_PATCH(self) -> None:  # noqa: N802
            self._handle_mutation("PATCH")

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
                else [f"  start with: runweld ui start"]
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
