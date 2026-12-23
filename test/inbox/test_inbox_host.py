"""Host-level Runweld Inbox pairing (default-ON across all factories), multi-host letter_id,
factory catalog sync on connect/register/sync, test, disconnect, and zero secret leaks.
"""

from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any
import unittest

from runweld.core.inbox import (
    INBOX_CONTRACT_VERSION,
    INBOX_HEADER_CONTRACT_VERSION,
    INBOX_HEADER_DELIVERY_ID,
    build_letter_id,
    encode_letter_id_segment,
    validate_session_payload,
)
from runweld.core.models import host_inbox_path
from runweld.engine.supervisor import stop_daemon
from runweld.state import db
from runweld.ui.snapshot import build_global_snapshot

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNWELD_BIN = str(REPO_ROOT / "bin" / "runweld")
PAIR_CODE = "654321"
HOST_ID = "h_macmini01"
HOST_TOKEN = "rw_host_tok_super_secret_88776655"


class MockHostInboxServer:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.valid_code = PAIR_CODE
        self.host_id = HOST_ID
        self.host_token = HOST_TOKEN
        self.disconnected = False
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _read_json(self) -> Any:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                return json.loads(raw.decode("utf-8")) if raw else None

            def _send(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _record(self, method: str, body: Any) -> dict[str, str]:
                headers = {k.lower(): v for k, v in self.headers.items()}
                with parent.lock:
                    parent.requests.append({
                        "method": method,
                        "path": self.path,
                        "headers": headers,
                        "body": body,
                    })
                return headers

            def _check_auth(self, headers: dict[str, str]) -> bool:
                if headers.get("authorization") != f"Bearer {parent.host_token}":
                    self._send(401, {"ok": False, "error": {"message": f"unauthorized {headers.get('authorization', '')}"}})
                    return False
                return True

            def do_POST(self) -> None:
                body = self._read_json()
                headers = self._record("POST", body)
                if self.path == "/v1/hosts/pair":
                    code = (body or {}).get("code")
                    if code != parent.valid_code:
                        self._send(400, {"ok": False, "error": {"message": f"invalid pairing code {code}"}})
                        return
                    self._send(200, {
                        "ok": True,
                        "data": {
                            "host_id": parent.host_id,
                            "label": (body or {}).get("label") or "Runweld Mac",
                            "token": parent.host_token,
                            "factories": (body or {}).get("factories") or [],
                        },
                    })
                    return
                if self.path == "/v1/hosts/disconnect":
                    if not self._check_auth(headers):
                        return
                    with parent.lock:
                        parent.disconnected = True
                    self._send(200, {"ok": True, "data": {"disconnected": True}})
                    return
                self._send(404, {"ok": False, "error": "not_found"})

            def do_PUT(self) -> None:
                body = self._read_json()
                headers = self._record("PUT", body)
                if not self._check_auth(headers):
                    return
                if self.path == "/v1/hosts/factories":
                    self._send(200, {"ok": True, "data": {"factories": (body or {}).get("factories") or []}})
                    return
                if self.path.startswith("/v1/ingest/tasks/"):
                    self._send(200, {"ok": True})
                    return
                self._send(404, {"ok": False, "error": "not_found"})

            def do_GET(self) -> None:
                headers = self._record("GET", None)
                if self.path == "/v1/ingest/ping":
                    if not self._check_auth(headers):
                        return
                    self._send(200, {"ok": True})
                    return
                self._send(404, {"ok": False, "error": "not_found"})

        class ReuseServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True

        self._server = ReuseServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)

    def clear(self) -> None:
        with self.lock:
            self.requests.clear()

    def snapshot(self) -> list[dict[str, Any]]:
        with self.lock:
            return list(self.requests)


def init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)


class TestRunweldInboxHost(unittest.TestCase):
    def test_host_inbox_pairing_catalog_sync_and_secret_isolation(self) -> None:
        all_outputs: list[str] = []

        def run_cli(
            *args: str,
            env: dict[str, str],
            cwd: Path | None = None,
            stdin_text: str | None = None,
            expect_rc: int | None = 0,
        ) -> subprocess.CompletedProcess[str]:
            proc = subprocess.run(
                [RUNWELD_BIN, *args],
                cwd=str(cwd) if cwd else None,
                env=env,
                input=stdin_text,
                text=True,
                capture_output=True,
                timeout=20,
            )
            all_outputs.append(proc.stdout)
            all_outputs.append(proc.stderr)
            if expect_rc is not None and proc.returncode != expect_rc:
                raise AssertionError(
                    f"Command {args!r} exited {proc.returncode} (expected {expect_rc})\n"
                    f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
                )
            return proc

        old_state_dir = os.environ.get("RUNWELD_STATE_DIR")
        try:
            with tempfile.TemporaryDirectory(prefix="rw-inbox-host-") as td:
                tmp = Path(td)
                state_dir = tmp / "state"
                env = dict(os.environ)
                env["RUNWELD_STATE_DIR"] = str(state_dir)
                os.environ["RUNWELD_STATE_DIR"] = str(state_dir)
                env_nowake = {**env, "RUNWELD_DISABLE_INBOX_WAKE": "1"}

                server = MockHostInboxServer()
                server.start()
                try:
                    # 1. Create two factories with ZERO [inbox] in factory.toml + projects + active task
                    for factory in ("work", "personal"):
                        run_cli("factory", "init", factory, "--json", env=env_nowake)
                        run_cli(
                            "profile", "add", "fixture", "--factory", factory,
                            "--primary", "gpt-5", "--primary-provider", "codex",
                            "--secondary", "gpt-5", "--secondary-provider", "codex",
                            "--json", env=env_nowake,
                        )

                    repo_w = tmp / "repo-work"
                    repo_p = tmp / "repo-personal"
                    repo_p_off = tmp / "repo-personal-off"
                    for r in (repo_w, repo_p, repo_p_off):
                        init_git_repo(r)

                    run_cli(
                        "project", "onboard", "--factory", "work", "--profile", "fixture", "--slug", "api", "--json",
                        cwd=repo_w, env=env_nowake,
                    )
                    run_cli(
                        "project", "onboard", "--factory", "personal", "--profile", "fixture", "--slug", "web", "--json",
                        cwd=repo_p, env=env_nowake,
                    )
                    run_cli(
                        "project", "onboard", "--factory", "personal", "--profile", "fixture", "--slug", "private", "--json",
                        cwd=repo_p_off, env=env_nowake,
                    )
                    run_cli("inbox", "disable", "-p", "personal/private", "--json", env=env_nowake)

                    # Start an active task BEFORE connecting -> zero outbox rows yet
                    t_pre = json.loads(
                        run_cli(
                            "task", "start", "pre-connect", "--goal", "Created before pairing",
                            "-p", "work/api", "--json", env=env_nowake,
                        ).stdout
                    )
                    assert db.list_inbox_outbox() == []

                    # Bad connect code fails cleanly and NEVER leaks the code
                    bad_code = "999888"
                    bad_res = run_cli(
                        "inbox", "connect", "--url", server.url, "--code", bad_code, "--label", "Mac Mini",
                        env=env_nowake, expect_rc=1,
                    )
                    assert bad_code not in bad_res.stderr and bad_code not in bad_res.stdout

                    # 2. Pair via `runweld inbox connect` (--code-stdin)
                    server.clear()
                    conn_res = json.loads(
                        run_cli(
                            "inbox", "connect", "--url", server.url, "--code-stdin", "--label", "Mac Mini", "--json",
                            env=env, stdin_text=f"{PAIR_CODE}\n",
                        ).stdout
                    )
                    assert conn_res["ok"] is True
                    assert conn_res["connected"] is True
                    assert conn_res["host_id"] == HOST_ID
                    assert conn_res["host_label"] == "Mac Mini"
                    assert conn_res["enqueued_active_tasks"] == 1
                    assert conn_res["host"]["connected"] is True
                    assert conn_res["host"]["token_present"] is True
                    assert "bearer_token" not in json.dumps(conn_res)
                    assert HOST_TOKEN not in json.dumps(conn_res)

                    # Verify local/inbox.toml mode 0600
                    hpath = host_inbox_path()
                    assert hpath.is_file()
                    assert stat.S_IMODE(hpath.stat().st_mode) == 0o600

                    # Verify POST /v1/hosts/pair sent sorted path-free factory catalog
                    pair_reqs = [r for r in server.snapshot() if r["method"] == "POST" and r["path"] == "/v1/hosts/pair"]
                    assert len(pair_reqs) == 1
                    pair_body = pair_reqs[0]["body"]
                    assert pair_body["code"] == PAIR_CODE
                    assert pair_body["label"] == "Mac Mini"
                    assert pair_body["factories"] == [
                        {"name": "personal", "projects": ["private", "web"]},
                        {"name": "work", "projects": ["api"]},
                    ], pair_body
                    assert str(tmp) not in json.dumps(pair_body), "Local path leaked in /v1/hosts/pair!"

                    # Wait for daemon wake from connect to deliver the active pre-connect task with host-scoped letter_id
                    folder_pre = Path(t_pre["task_dir"]).name
                    expected_lid = build_letter_id("work", "api", folder_pre, host_id=HOST_ID)
                    expected_path = f"/v1/ingest/tasks/{encode_letter_id_segment(expected_lid)}/session"
                    deadline = time.monotonic() + 8.0
                    delivered_req = None
                    while time.monotonic() < deadline:
                        for req in server.snapshot():
                            if req["method"] == "PUT" and req["path"] == expected_path:
                                delivered_req = req
                                break
                        if delivered_req is not None:
                            break
                        time.sleep(0.1)
                    assert delivered_req is not None, (
                        f"Expected host-scoped delivery at {expected_path}, got: {server.snapshot()}"
                    )
                    assert delivered_req["headers"].get("authorization") == f"Bearer {HOST_TOKEN}"
                    assert delivered_req["headers"].get(INBOX_HEADER_CONTRACT_VERSION.lower()) == str(
                        INBOX_CONTRACT_VERSION
                    )
                    assert delivered_req["headers"].get(INBOX_HEADER_DELIVERY_ID.lower())
                    assert delivered_req["body"]["letter_id"] == expected_lid
                    assert f"{HOST_ID}@" in delivered_req["body"]["notify_key"]
                    assert validate_session_payload(delivered_req["body"]) == []

                    # 3. Sibling factory (`personal/web`) with NO [inbox] in factory.toml publishes automatically,
                    #    while opted-out `personal/private` enqueues 0 rows
                    run_cli(
                        "task", "start", "auto-on", "--goal", "Auto enabled across factories",
                        "-p", "personal/web", "--json", env=env_nowake,
                    )
                    run_cli(
                        "task", "start", "opted-out", "--goal", "Should not publish",
                        "-p", "personal/private", "--json", env=env_nowake,
                    )
                    outbox_rows = db.list_inbox_outbox()
                    assert any(r["task_id"] == "auto-on" for r in outbox_rows)
                    assert not any(r["task_id"] == "opted-out" for r in outbox_rows)

                    # 4. `runweld inbox test --json` works WITHOUT `-f` in host mode
                    test_res = json.loads(run_cli("inbox", "test", "--json", env=env).stdout)
                    assert test_res["ok"] is True
                    assert test_res["mode"] == "host"
                    assert test_res["host_id"] == HOST_ID

                    # 5. Registering a new factory while connected triggers daemon catalog push `PUT /v1/hosts/factories`
                    server.clear()
                    run_cli("factory", "init", "labs", "--json", env=env)
                    deadline = time.monotonic() + 8.0
                    cat_req = None
                    while time.monotonic() < deadline:
                        for req in server.snapshot():
                            if req["method"] == "PUT" and req["path"] == "/v1/hosts/factories":
                                fac_names = [f["name"] for f in (req["body"] or {}).get("factories", [])]
                                if "labs" in fac_names:
                                    cat_req = req
                                    break
                        if cat_req is not None:
                            break
                        time.sleep(0.1)
                    assert cat_req is not None, (
                        f"Expected PUT /v1/hosts/factories with 'labs', got: {server.snapshot()}"
                    )
                    assert cat_req["body"]["label"] == "Mac Mini"
                    assert str(tmp) not in json.dumps(cat_req["body"])

                    # 6. `runweld inbox sync --json` pushes catalog and delivers pending tasks
                    server.clear()
                    sync_res = json.loads(run_cli("inbox", "sync", "--json", env=env).stdout)
                    assert sync_res["ok"] is True
                    assert sync_res["catalog_sync"]["ok"] is True
                    assert sync_res["catalog_sync"]["synced"] is True
                    assert any(r["method"] == "PUT" and r["path"] == "/v1/hosts/factories" for r in server.snapshot())

                    # 7. `runweld inbox status --json` exposes top-level host object and factory statuses without secrets
                    st_res = json.loads(run_cli("inbox", "status", "--json", env=env).stdout)
                    assert st_res["host"]["connected"] is True
                    assert st_res["host"]["host_id"] == HOST_ID
                    assert st_res["host"]["host_label"] == "Mac Mini"
                    assert [f["name"] for f in st_res["host"]["factories"]] == ["labs", "personal", "work"]
                    assert all(f["mode"] == "host" and f["enabled"] is True for f in st_res["factories"])

                    # 8. `runweld inbox disconnect --json` calls POST /v1/hosts/disconnect and removes local/inbox.toml
                    disc_res = json.loads(run_cli("inbox", "disconnect", "--json", env=env).stdout)
                    assert disc_res["ok"] is True
                    assert disc_res["disconnected"] is True
                    assert disc_res["remote_revoked"] is True
                    assert disc_res["previous_host_id"] == HOST_ID
                    assert server.disconnected is True
                    assert not hpath.exists()

                    st_after = json.loads(run_cli("inbox", "status", "--json", env=env).stdout)
                    assert st_after["host"]["connected"] is False
                    assert all(f["enabled"] is False for f in st_after["factories"])

                    # 9. Secret isolation check across CLI outputs, UI snapshot, daemon log, SQLite
                    ui_snap = json.dumps(build_global_snapshot()[0])
                    log_file = state_dir / "run-daemon.log"
                    log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
                    outbox_dump = json.dumps(db.list_inbox_outbox())
                    combined = "\n".join(all_outputs)
                    for secret in (HOST_TOKEN, PAIR_CODE):
                        assert secret not in combined, "Secret leaked in CLI output!"
                        assert secret not in ui_snap, "Secret leaked in UI snapshot!"
                        assert secret not in log_text, "Secret leaked in daemon log!"
                        assert secret not in outbox_dump, "Secret leaked in outbox!"
                finally:
                    stop_daemon()
                    server.stop()
        finally:
            if old_state_dir is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_state_dir


if __name__ == "__main__":
    unittest.main()
