"""Phase 4: Inbox CLI commands (`configure`, `status`, `test`, `sync`, `disable`, `schema`),
post-command daemon wake, `daemon status` outbox counts, and secret isolation.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch

from runweld.core.inbox import (
    INBOX_ALLOWED_FIELDS,
    INBOX_ATTACHMENT_MODES,
    INBOX_CONTRACT_VERSION,
    INBOX_DEFAULT_FIELDS,
    INBOX_HEADER_CONTRACT_VERSION,
    INBOX_HEADER_DELIVERY_ID,
    INBOX_NOTIFY_HINTS,
    build_letter_id,
    encode_letter_id_segment,
    validate_final_report_envelope,
    validate_session_payload,
)
from runweld.engine.supervisor import stop_daemon
from runweld.factory.config import write_local_secrets
from runweld.state import db
from runweld.ui.snapshot import build_global_snapshot
from runweld.workflow.final_report import publish_final_report_document

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNWELD_BIN = str(REPO_ROOT / "bin" / "runweld")
TOKEN_1 = "rw_tok_cli_secret_alpha_99112233"
TOKEN_2 = "rw_tok_cli_secret_beta_44556677"

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
PNG_B64 = base64.b64encode(PNG_1X1).decode("ascii")


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class MockInboxServer:
    def __init__(self, port: int = 0) -> None:
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.expected_token: str | None = None
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                body = json.loads(raw.decode("utf-8")) if raw else None
                headers = {k.lower(): v for k, v in self.headers.items()}
                with parent.lock:
                    parent.requests.append(
                        {
                            "method": method,
                            "path": self.path,
                            "headers": headers,
                            "body": body,
                        }
                    )
                    expected = parent.expected_token
                if expected and headers.get("authorization") != f"Bearer {expected}":
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(f"unauthorized {headers.get('authorization', '')}".encode("utf-8"))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"ok": True}).encode("utf-8"))

            def do_GET(self) -> None:
                self._handle("GET")

            def do_PUT(self) -> None:
                self._handle("PUT")

        class ReuseServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True

        self._server = ReuseServer(("127.0.0.1", port), Handler)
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


def make_recorded_facts() -> dict[str, Any]:
    return {
        "title": "Ship inbox CLI commands",
        "goal": "Ship inbox CLI commands",
        "phases": [],
        "commits": [
            {
                "sha": "1234567890abcdef1234567890abcdef12345678",
                "subject": "feat: add inbox CLI commands",
                "phase_id": 1,
                "round_id": 1,
                "files": [
                    {
                        "path": "src/inbox.py",
                        "old_path": None,
                        "status": "added",
                        "additions": 2,
                        "deletions": 0,
                        "binary": False,
                        "patch": "diff --git a/src/inbox.py b/src/inbox.py\n--- /dev/null\n+++ b/src/inbox.py\n@@ -0,0 +1,2 @@\n+def ping():\n+    return True\n",
                    },
                    {
                        "path": "assets/icon.png",
                        "old_path": None,
                        "status": "added",
                        "additions": 0,
                        "deletions": 0,
                        "binary": True,
                        "patch": None,
                    },
                ],
            }
        ],
        "decisions": [],
        "rounds": [],
        "commands": [],
        "done_cases": [],
        "limitations": [],
        "integration": {
            "outcome": "cancelled",
            "at": "2026-12-18T10:00:00Z",
            "stage": "clarify",
            "mode": None,
            "target": None,
            "branch": "runweld/offline-task",
            "merge_sha": None,
            "merge_sha_known": False,
            "request_url": None,
            "cleanup_status": "completed",
            "cleanup_pending": [],
            "by": "tester",
            "reason": "Cancelled while offline",
        },
        "stats": {
            "elapsed_seconds": 5.0,
            "agent_seconds": 0.0,
            "tokens": {"input": 100, "cached": 20, "output": 50, "total": 150},
            "counts": {"phases": 1, "cycles": 0, "rounds": 0, "attempts": 1},
            "models": ["agy / gemini / medium"],
        },
    }


def make_candidates() -> list[dict[str, Any]]:
    return [
        {
            "id": "shot-1",
            "name": "verify.png",
            "kind": "final",
            "status": "available",
            "source_case": "1",
            "unavailable_reason": None,
            "mime_type": "image/png",
            "size_bytes": len(PNG_1X1),
            "sha256": hashlib.sha256(PNG_1X1).hexdigest(),
            "data_base64": PNG_B64,
            "data_bytes": PNG_1X1,
        },
        {
            "id": "proto-1",
            "name": "agreed-proto.png",
            "kind": "prototype",
            "status": "available",
            "source_case": None,
            "unavailable_reason": None,
            "mime_type": "image/png",
            "size_bytes": len(PNG_1X1),
            "sha256": hashlib.sha256(PNG_1X1).hexdigest(),
            "data_base64": PNG_B64,
            "data_bytes": PNG_1X1,
        },
    ]


def make_narrative() -> dict[str, Any]:
    return {
        "summary": "Inbox CLI verified cleanly.",
        "scope_note": None,
        "changes_narrative": "All six inbox subcommands implemented.",
        "screenshots": [
            {"id": "shot-1", "caption": "Inbox CLI verification screenshot"},
            {"id": "proto-1", "caption": "Agreed prototype reference screenshot"},
        ],
        "screenshots_note": None,
        "decisions_and_rounds_narrative": "No follow-up rounds.",
        "limitations_summary": "None.",
        "caveats": [],
    }


class InboxCliTests(unittest.TestCase):
    def test_inbox_cli_commands_wake_and_secret_isolation(self) -> None:
        all_cli_outputs: list[str] = []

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
            all_cli_outputs.append(proc.stdout)
            all_cli_outputs.append(proc.stderr)
            if expect_rc is not None and proc.returncode != expect_rc:
                raise AssertionError(
                    f"Command {args!r} exited {proc.returncode} (expected {expect_rc})\n"
                    f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
                )
            return proc

        with tempfile.TemporaryDirectory(prefix="rw-inbox-cli-") as tmp_str:
            tmp = Path(tmp_str)
            state_dir = tmp / "state"
            env = dict(os.environ)
            env["RUNWELD_STATE_DIR"] = str(state_dir)

            server: MockInboxServer | None = None
            with patch.dict(os.environ, {"RUNWELD_STATE_DIR": str(state_dir)}, clear=False):
                try:
                    # -----------------------------------------------------------------
                    # 1. Offline `runweld inbox schema --json` and human output (no factory)
                    # -----------------------------------------------------------------
                    res = run_cli("inbox", "schema", "--json", env=env)
                    schema = json.loads(res.stdout)
                    assert schema["contract_version"] == INBOX_CONTRACT_VERSION
                    assert schema["endpoints"]["session"]["method"] == "PUT"
                    assert schema["endpoints"]["session"]["path"] == "/v1/ingest/tasks/<encoded_letter_id>/session"
                    assert schema["endpoints"]["final_report"]["method"] == "PUT"
                    assert (
                        schema["endpoints"]["final_report"]["path"]
                        == "/v1/ingest/tasks/<encoded_letter_id>/final-report"
                    )
                    assert schema["endpoints"]["ping"]["method"] == "GET"
                    assert schema["endpoints"]["ping"]["path"] == "/v1/ingest/ping"
                    assert "letter_id" in schema and "percent_encoding" in schema["letter_id"]
                    assert schema["allowed_fields"] == list(INBOX_ALLOWED_FIELDS)
                    assert schema["attachments_modes"] == list(INBOX_ATTACHMENT_MODES)
                    assert schema["notify_hints"] == list(INBOX_NOTIFY_HINTS)
                    assert schema["forbidden_data"]["forbids_local_paths"] is True
                    assert schema["forbidden_data"]["forbids_secrets"] is True
                    progress_schema = schema["session_progress"]
                    assert progress_schema["optional"] is True
                    phases_schema = progress_schema["phases"]
                    assert phases_schema["optional"] is True
                    assert phases_schema["type"] == "array"
                    assert phases_schema["minItems"] == 1
                    item_schema = phases_schema["items"]
                    assert item_schema["required"] == ["id", "title", "status", "waits"]
                    assert item_schema["additionalProperties"] is False
                    waits_schema = item_schema["properties"]["waits"]
                    assert waits_schema["type"] == "array" and waits_schema["uniqueItems"] is True
                    assert waits_schema["items"] == {"type": "integer", "minimum": 1}
                    assert "direct prerequisite" in waits_schema["description"].lower()

                    res_human = run_cli("inbox", "schema", env=env)
                    assert "/v1/ingest/ping" in res_human.stdout
                    assert "/v1/ingest/tasks/<encoded_letter_id>/session" in res_human.stdout

                    # -----------------------------------------------------------------
                    # 2. Setup factory + two projects; verify disabled-by-default enqueues 0
                    # -----------------------------------------------------------------
                    run_cli("factory", "init", "personal", "--json", env=env)
                    run_cli(
                        "profile",
                        "add",
                        "fixture",
                        "--factory",
                        "personal",
                        "--primary",
                        "gpt-5.4-mini",
                        "--primary-provider",
                        "codex",
                        "--secondary",
                        "gpt-5.4-mini",
                        "--secondary-provider",
                        "codex",
                        "--json",
                        env=env,
                    )
                    repo_a = tmp / "proj-a"
                    repo_b = tmp / "proj-b"
                    init_git_repo(repo_a)
                    init_git_repo(repo_b)

                    run_cli(
                        "project",
                        "onboard",
                        "--factory",
                        "personal",
                        "--profile",
                        "fixture",
                        "--slug",
                        "proj-a",
                        "--json",
                        env=env,
                        cwd=repo_a,
                    )
                    run_cli(
                        "project",
                        "onboard",
                        "--factory",
                        "personal",
                        "--profile",
                        "fixture",
                        "--slug",
                        "proj-b",
                        "--json",
                        env=env,
                        cwd=repo_b,
                    )

                    # Default factory has [inbox] disabled -> starting & mutating a task enqueues zero rows
                    run_cli(
                        "task",
                        "start",
                        "default-off",
                        "--goal",
                        "No inbox configured",
                        "-p",
                        "personal/proj-a",
                        "--json",
                        env=env,
                    )
                    run_cli("clarify", "start", "default-off", "-p", "personal/proj-a", "--json", env=env)
                    assert db.list_inbox_outbox() == [], "Disabled factory must enqueue zero outbox rows"

                    # -----------------------------------------------------------------
                    # 3. `runweld inbox configure` validation + secret isolation
                    # -----------------------------------------------------------------
                    # Non-loopback http:// rejected
                    bad_url = run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--url",
                        "http://inbox.example.com",
                        "--recipient",
                        "tester",
                        env=env,
                        expect_rc=1,
                    )
                    assert "https://" in bad_url.stderr

                    # Embedded credentials rejected
                    bad_creds = run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--url",
                        "https://user:pass@inbox.example.com",
                        "--recipient",
                        "tester",
                        env=env,
                        expect_rc=1,
                    )
                    assert "credentials" in bad_creds.stderr.lower()

                    # Missing --token-env rejected
                    bad_env = run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--url",
                        "https://inbox.example.com",
                        "--recipient",
                        "tester",
                        "--token-env",
                        "RUNWELD_NONEXISTENT_TOKEN_VAR",
                        env=env,
                        expect_rc=1,
                    )
                    assert "RUNWELD_NONEXISTENT_TOKEN_VAR" in bad_env.stderr

                    # Configure valid loopback URL + --token-stdin (server not running yet!)
                    offline_port = find_free_port()
                    offline_url = f"http://127.0.0.1:{offline_port}"
                    cfg_res = run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--url",
                        offline_url,
                        "--recipient",
                        "tester",
                        "--fields",
                        "goal,reason,progress,summary",
                        "--attachments",
                        "inline",
                        "--token-stdin",
                        "--json",
                        env=env,
                        stdin_text=f"{TOKEN_1}\n",
                    )
                    cfg_data = json.loads(cfg_res.stdout)
                    assert cfg_data["ok"] is True
                    assert cfg_data["enabled"] is True
                    assert cfg_data["url"] == offline_url
                    assert cfg_data["recipient"] == "tester"
                    assert cfg_data["fields"] == ["goal", "reason", "progress", "summary"]
                    assert cfg_data["attachments"] == "inline"
                    assert cfg_data["token_present"] is True
                    assert cfg_data["token_updated"] is True

                    # Verify factory.toml has no token and local/personal/inbox.toml is 0600
                    fac = db.get_factory("personal")
                    assert fac is not None
                    ftext = fac.config_path.read_text(encoding="utf-8")
                    assert TOKEN_1 not in ftext
                    assert "bearer_token" not in ftext
                    assert fac.local_inbox_path.is_file()
                    mode = stat.S_IMODE(fac.local_inbox_path.stat().st_mode)
                    assert mode == 0o600, f"expected 0600, got {oct(mode)}"

                    # -----------------------------------------------------------------
                    # 4. Offline resilience + coalescing + `daemon status` counts
                    # -----------------------------------------------------------------
                    # Disable auto-wake during offline enqueue check so we inspect pending coalescing cleanly
                    env_nowake = dict(env)
                    env_nowake["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
                    t0 = time.monotonic()
                    run_cli(
                        "task",
                        "start",
                        "offline-task",
                        "--goal",
                        f"Fix {repo_a}/secret.py and {tmp}/local.txt",
                        "-p",
                        "personal/proj-a",
                        "--json",
                        env=env_nowake,
                    )
                    run_cli("clarify", "start", "offline-task", "-p", "personal/proj-a", "--json", env=env_nowake)
                    run_cli(
                        "clarify",
                        "save",
                        "offline-task",
                        "-p",
                        "personal/proj-a",
                        "--result",
                        "Scoped offline task",
                        "--json",
                        env=env_nowake,
                    )
                    run_cli(
                        "task",
                        "cancel",
                        "offline-task",
                        "-p",
                        "personal/proj-a",
                        "--by",
                        "tester",
                        "--reason",
                        "Cancelled while offline",
                        "--json",
                        env=env_nowake,
                    )
                    elapsed = time.monotonic() - t0
                    assert elapsed < 10.0, f"offline CLI commands took too long: {elapsed:.2f}s"

                    # Publish a deterministic ready Final Report with an inline PNG
                    proj_a_ref = db.get_project_by_key("personal", "proj-a")
                    assert proj_a_ref is not None
                    pair = db.get_task(proj_a_ref.id, "offline-task")
                    assert pair is not None
                    tref_off, _st_off = pair
                    publish_final_report_document(
                        tref_off,
                        status="ready",
                        revision=1,
                        recorded_facts=make_recorded_facts(),
                        candidates=make_candidates(),
                        narrative=make_narrative(),
                        mode="agent",
                        generated_at="2026-12-18T10:05:00Z",
                    )

                    rows = db.list_inbox_outbox(factory_name="personal")
                    off_rows = [r for r in rows if r["task_id"] == "offline-task"]
                    assert sorted(r["kind"] for r in off_rows) == ["final_report", "session"]
                    assert all(r["status"] == "pending" for r in off_rows)

                    # `runweld daemon status` surfaces secret-free Inbox outbox counts (JSON + human)
                    ds_json = json.loads(run_cli("daemon", "status", "--json", env=env).stdout)
                    assert ds_json["inbox"]["pending"] >= 2
                    ds_human = run_cli("daemon", "status", env=env).stdout
                    assert "Inbox outbox:" in ds_human
                    assert "pending=" in ds_human

                    # -----------------------------------------------------------------
                    # 5. Start mock server -> `inbox test` + `inbox sync`
                    # -----------------------------------------------------------------
                    server = MockInboxServer(port=offline_port)
                    server.expected_token = TOKEN_1
                    server.start()

                    # `runweld inbox test -f personal --json`
                    test_res = run_cli("inbox", "test", "-f", "personal", "--json", env=env)
                    test_data = json.loads(test_res.stdout)
                    assert test_data["ok"] is True
                    assert test_data["http_status"] == 200
                    assert test_data["token_present"] is True
                    reqs = server.snapshot()
                    assert len(reqs) == 1
                    assert reqs[0]["method"] == "GET"
                    assert reqs[0]["path"] == "/v1/ingest/ping"
                    assert reqs[0]["headers"]["authorization"] == f"Bearer {TOKEN_1}"
                    assert reqs[0]["headers"][INBOX_HEADER_CONTRACT_VERSION.lower()] == str(INBOX_CONTRACT_VERSION)
                    assert reqs[0]["headers"].get(INBOX_HEADER_DELIVERY_ID.lower())

                    server.clear()

                    # `runweld inbox sync -f personal --json`
                    sync_res = run_cli("inbox", "sync", "-f", "personal", "--json", env=env)
                    sync_data = json.loads(sync_res.stdout)
                    assert sync_data["ok"] is True
                    assert sync_data["delivered"] >= 2

                    expected_lid = build_letter_id("personal", "proj-a", tref_off.folder)
                    expected_seg = encode_letter_id_segment(expected_lid)
                    put_reqs = server.snapshot()
                    session_puts = [r for r in put_reqs if r["path"] == f"/v1/ingest/tasks/{expected_seg}/session"]
                    report_puts = [r for r in put_reqs if r["path"] == f"/v1/ingest/tasks/{expected_seg}/final-report"]
                    assert len(session_puts) == 1
                    assert len(report_puts) == 1

                    sess_body = session_puts[0]["body"]
                    assert (
                        validate_session_payload(
                            sess_body,
                            allowed_fields=["goal", "reason", "progress", "summary"],
                            forbidden_roots=[str(tmp)],
                            secrets=[TOKEN_1],
                        )
                        == []
                    )
                    assert str(tmp) not in json.dumps(sess_body)
                    assert sess_body["notify_hint"] == "cancelled"

                    rep_body = report_puts[0]["body"]
                    assert rep_body["attachments_mode"] == "inline"
                    shot_sec = next(s for s in rep_body["final_report"]["sections"] if s["id"] == "screenshots")
                    assert [it["kind"] for it in shot_sec["items"]] == ["final", "prototype"]
                    assert all(it["status"] == "available" and it["data_base64"] == PNG_B64 for it in shot_sec["items"])
                    assert validate_final_report_envelope(rep_body, forbidden_roots=[str(tmp)], secrets=[TOKEN_1]) == []

                    # -----------------------------------------------------------------
                    # 6. `attachments = "none"` vs `"inline"` via `configure` + `sync`
                    # -----------------------------------------------------------------
                    server.clear()
                    run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--attachments",
                        "none",
                        "--json",
                        env=env,
                    )
                    run_cli("inbox", "sync", "offline-task", "-p", "personal/proj-a", "--json", env=env)
                    none_puts = [
                        r for r in server.snapshot() if r["path"] == f"/v1/ingest/tasks/{expected_seg}/final-report"
                    ]
                    assert len(none_puts) == 1
                    none_body = none_puts[0]["body"]
                    assert none_body["attachments_mode"] == "none"
                    none_shot_sec = next(s for s in none_body["final_report"]["sections"] if s["id"] == "screenshots")
                    assert [it["kind"] for it in none_shot_sec["items"]] == ["final", "prototype"]
                    for shot in none_shot_sec["items"]:
                        assert shot["status"] == "unavailable"
                        assert shot["data_base64"] is None
                    # Commit diffs MUST remain intact when attachments = "none"
                    none_changes_sec = next(s for s in none_body["final_report"]["sections"] if s["id"] == "changes")
                    assert none_changes_sec["title"] == "Build Report"
                    assert none_changes_sec["commits"][0]["round_id"] == 1
                    assert "+def ping():" in (none_changes_sec["commits"][0]["files"][0]["patch"] or "")
                    assert none_changes_sec["commits"][0]["files"][1]["binary"] is True
                    assert none_changes_sec["commits"][0]["files"][1]["patch"] is None
                    assert (
                        validate_final_report_envelope(none_body, forbidden_roots=[str(tmp)], secrets=[TOKEN_1]) == []
                    )

                    # Switch back to inline + rotate token via --token-env
                    server.clear()
                    server.expected_token = TOKEN_2
                    env_tok2 = dict(env)
                    env_tok2["RW_NEW_TOKEN"] = TOKEN_2
                    run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--attachments",
                        "inline",
                        "--token-env",
                        "RW_NEW_TOKEN",
                        "--json",
                        env=env_tok2,
                    )
                    run_cli("inbox", "sync", "offline-task", "-p", "personal/proj-a", "--json", env=env)
                    inline_puts = [
                        r for r in server.snapshot() if r["path"] == f"/v1/ingest/tasks/{expected_seg}/final-report"
                    ]
                    assert len(inline_puts) == 1
                    inline_shot_sec = next(
                        s for s in inline_puts[0]["body"]["final_report"]["sections"] if s["id"] == "screenshots"
                    )
                    assert inline_shot_sec["items"][0]["data_base64"] == PNG_B64

                    # -----------------------------------------------------------------
                    # 7. Project opt-out + post-command daemon wake on sibling project
                    # -----------------------------------------------------------------
                    dis_proj = json.loads(
                        run_cli("inbox", "disable", "-p", "personal/proj-a", "--json", env=env).stdout
                    )
                    assert dis_proj["scope"] == "project"
                    assert dis_proj["project_opted_out"] is True

                    # Verify status reports opted_out_projects
                    st_data = json.loads(run_cli("inbox", "status", "-f", "personal", "--json", env=env).stdout)
                    assert st_data["factories"][0]["opted_out_projects"] == ["proj-a"]

                    # Opted-out project enqueues zero rows
                    run_cli(
                        "task",
                        "start",
                        "opted-out-task",
                        "--goal",
                        "Should not enqueue",
                        "-p",
                        "personal/proj-a",
                        "--json",
                        env=env,
                    )
                    assert not [
                        r for r in db.list_inbox_outbox(factory_name="personal") if r["task_id"] == "opted-out-task"
                    ]

                    # Sibling project `proj-b` publishes automatically via post-command daemon wake!
                    server.clear()
                    run_cli(
                        "task",
                        "start",
                        "auto-wake-task",
                        "--goal",
                        "Auto-woken delivery",
                        "-p",
                        "personal/proj-b",
                        "--json",
                        env=env,
                    )
                    deadline = time.monotonic() + 8.0
                    delivered_auto = False
                    while time.monotonic() < deadline:
                        for req in server.snapshot():
                            if req["method"] == "PUT" and "auto-wake-task" in req["path"]:
                                delivered_auto = True
                                break
                        if delivered_auto:
                            break
                        time.sleep(0.1)
                    assert delivered_auto, (
                        "Post-command wake in cli/main.py should trigger daemon delivery for sibling project"
                    )

                    # -----------------------------------------------------------------
                    # 8. Missing token -> pauses cleanly without blocking or leaking secrets
                    # -----------------------------------------------------------------
                    stop_daemon()
                    fac.local_inbox_path.unlink()
                    run_cli("clarify", "start", "auto-wake-task", "-p", "personal/proj-b", "--json", env=env_nowake)
                    sync_miss = run_cli(
                        "inbox", "sync", "auto-wake-task", "-p", "personal/proj-b", "--json", env=env, expect_rc=1
                    )
                    sync_miss_data = json.loads(sync_miss.stdout)
                    assert sync_miss_data["paused"] >= 1

                    st_miss = json.loads(run_cli("inbox", "status", "-f", "personal", "--json", env=env).stdout)
                    fac_st = st_miss["factories"][0]
                    assert fac_st["token_present"] is False
                    assert fac_st["outbox"]["paused"] >= 1
                    assert any(err["error_code"] == "missing_token" for err in fac_st["recent_errors"])

                    # -----------------------------------------------------------------
                    # 9. Factory disable + --clear-token + config preservation regressions (D2, D3, D4)
                    # -----------------------------------------------------------------
                    # D2: re-running `factory init` preserves `[inbox]` in factory.toml
                    run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--token-stdin",
                        "--json",
                        env=env,
                        stdin_text=f"{TOKEN_1}\n",
                    )
                    assert fac.local_inbox_path.is_file()
                    run_cli("factory", "init", "personal", "--json", env=env)
                    st_after_init = json.loads(run_cli("inbox", "status", "-f", "personal", "--json", env=env).stdout)
                    fac_after_init = st_after_init["factories"][0]
                    assert fac_after_init["enabled"] is True, f"factory init wiped [inbox]: {fac_after_init}"
                    assert fac_after_init["url"] == server.url
                    assert fac_after_init["recipient"] == "tester"

                    # D3: re-running `project onboard` preserves `[inbox].enabled = false` in project.toml
                    assert "proj-a" in fac_after_init["opted_out_projects"]
                    run_cli(
                        "project",
                        "onboard",
                        "--factory",
                        "personal",
                        "--slug",
                        "proj-a",
                        "--json",
                        cwd=repo_a,
                        env=env,
                    )
                    st_after_onboard = json.loads(
                        run_cli("inbox", "status", "-f", "personal", "--json", env=env).stdout
                    )
                    assert "proj-a" in st_after_onboard["factories"][0]["opted_out_projects"], (
                        f"project onboard wiped [inbox].enabled = false: {st_after_onboard}"
                    )

                    dis_fac = json.loads(
                        run_cli("inbox", "disable", "-f", "personal", "--clear-token", "--json", env=env).stdout
                    )
                    assert dis_fac["scope"] == "factory"
                    assert dis_fac["enabled"] is False
                    assert dis_fac["token_cleared"] is True
                    assert dis_fac["token_present"] is False
                    assert not fac.local_inbox_path.exists()

                    # D4: configuring attachments/token on a disabled factory without --enabled keeps it disabled
                    cfg_while_dis = json.loads(
                        run_cli(
                            "inbox", "configure", "-f", "personal", "--attachments", "none", "--json", env=env
                        ).stdout
                    )
                    assert cfg_while_dis["enabled"] is False, (
                        f"configure --attachments re-enabled disabled factory: {cfg_while_dis}"
                    )
                    cfg_tok_dis = json.loads(
                        run_cli(
                            "inbox",
                            "configure",
                            "-f",
                            "personal",
                            "--token-stdin",
                            "--json",
                            env=env,
                            stdin_text=f"{TOKEN_2}\n",
                        ).stdout
                    )
                    assert cfg_tok_dis["enabled"] is False, (
                        f"configure --token-stdin re-enabled disabled factory: {cfg_tok_dis}"
                    )
                    assert cfg_tok_dis["token_present"] is True
                    # Explicit --enabled re-enables it, then disable + clear again for clean state
                    cfg_reen = json.loads(
                        run_cli("inbox", "configure", "-f", "personal", "--enabled", "--json", env=env).stdout
                    )
                    assert cfg_reen["enabled"] is True
                    run_cli("inbox", "disable", "-f", "personal", "--clear-token", "--json", env=env)

                    # -----------------------------------------------------------------
                    # 10. Secret isolation across stdout, stderr, UI /api/state, daemon log, SQLite
                    # -----------------------------------------------------------------
                    ui_payload, _etag = build_global_snapshot()
                    ui_snap = json.dumps(ui_payload)
                    log_file = state_dir / "run-daemon.log"
                    log_text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else ""
                    outbox_dump = json.dumps(db.list_inbox_outbox())
                    combined_cli = "\n".join(all_cli_outputs)

                    for secret in (TOKEN_1, TOKEN_2):
                        assert secret not in combined_cli, "Bearer token leaked in CLI stdout/stderr!"
                        assert secret not in ui_snap, "Bearer token leaked in UI /api/state!"
                        assert secret not in log_text, "Bearer token leaked in run-daemon.log!"
                        assert secret not in outbox_dump, "Bearer token leaked in SQLite inbox_outbox!"
                finally:
                    stop_daemon()
                    if server is not None:
                        server.stop()

    def test_inbox_cli_staged_session_schema_configure_and_sync(self) -> None:
        all_cli_outputs: list[str] = []
        local_secret = "rw_cli_local_api_secret_778899"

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
            all_cli_outputs.append(proc.stdout)
            all_cli_outputs.append(proc.stderr)
            if expect_rc is not None and proc.returncode != expect_rc:
                raise AssertionError(
                    f"Command {args!r} exited {proc.returncode} (expected {expect_rc})\n"
                    f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
                )
            return proc

        with tempfile.TemporaryDirectory(prefix="rw-inbox-cli-staged-") as tmp_str:
            tmp = Path(tmp_str)
            state_dir = tmp / "state"
            env = dict(os.environ)
            env["RUNWELD_STATE_DIR"] = str(state_dir)
            env_nowake = dict(env)
            env_nowake["RUNWELD_DISABLE_INBOX_WAKE"] = "1"

            server: MockInboxServer | None = None
            with patch.dict(os.environ, {"RUNWELD_STATE_DIR": str(state_dir)}, clear=False):
                try:
                    # -----------------------------------------------------------------
                    # 1. Offline `runweld inbox schema --json` documents full Session v1
                    # -----------------------------------------------------------------
                    schema_res = run_cli("inbox", "schema", "--json", env=env)
                    schema = json.loads(schema_res.stdout)
                    expected_fields = [
                        "title",
                        "goal",
                        "reason",
                        "progress",
                        "questions",
                        "qa",
                        "summary",
                        "spec",
                        "run_config",
                        "commits",
                        "checks",
                        "screenshots",
                        "integration",
                        "stats",
                    ]
                    assert schema["contract_version"] == INBOX_CONTRACT_VERSION
                    assert len(expected_fields) == 14
                    assert schema["allowed_fields"] == expected_fields
                    assert schema["default_fields"] == expected_fields
                    assert schema["allowed_fields"] == list(INBOX_ALLOWED_FIELDS)
                    assert schema["default_fields"] == list(INBOX_DEFAULT_FIELDS)
                    assert "attachments_mode" in schema["session_optional_envelope_fields"]
                    assert schema["session_attachments_mode"]["optional"] is True
                    assert schema["session_attachments_mode"]["enum"] == list(INBOX_ATTACHMENT_MODES)
                    assert schema["session_attachments_mode"]["default"] == "inline"

                    progress_schema = schema["session_progress"]
                    assert progress_schema["rounds"]["type"] == "integer"
                    assert progress_schema["round_items"]["optional"] is True
                    assert progress_schema["round_items"]["items"]["required"] == [
                        "id",
                        "source",
                        "status",
                        "summary",
                    ]
                    phase_props = progress_schema["phases"]["items"]["properties"]
                    assert phase_props["summary"]["optional"] is True
                    assert phase_props["commits"]["optional"] is True
                    assert phase_props["commits"]["items"] == {"type": "string", "format": "git-sha"}

                    assert schema["session_qa"]["optional"] is True
                    assert schema["session_qa"]["nullable"] is True
                    assert schema["session_qa"]["items"]["required"] == ["question", "status", "body"]
                    assert schema["session_qa"]["items"]["properties"]["status"]["enum"] == ["waiting", "answered"]

                    assert schema["session_spec"]["optional"] is True
                    assert schema["session_spec"]["nullable"] is True
                    assert schema["session_spec"]["items"]["required"] == ["name", "kind", "body"]
                    assert schema["session_spec"]["items"]["properties"]["kind"]["enum"] == [
                        "new",
                        "updated",
                        "removed",
                    ]

                    assert schema["session_run_config"]["optional"] is True
                    assert schema["session_run_config"]["nullable"] is True
                    assert schema["session_run_config"]["required"] == [
                        "profile",
                        "build",
                        "review",
                        "judge",
                        "integration",
                        "max_rounds",
                    ]

                    assert schema["session_commits"]["optional"] is True
                    assert schema["session_commits"]["nullable"] is True
                    assert schema["session_checks"]["optional"] is True
                    assert schema["session_checks"]["nullable"] is True
                    assert schema["session_checks"]["required"] == ["commands", "done_cases"]

                    assert schema["session_screenshots"]["optional"] is True
                    assert schema["session_screenshots"]["nullable"] is True
                    assert schema["session_screenshots"]["required"] == ["items", "note"]
                    assert schema["session_screenshots"]["kinds"] == ["final", "prototype"]
                    assert schema["session_screenshots"]["max_image_bytes"] == 3 * 1024 * 1024

                    assert schema["forbidden_data"]["forbids_shell_commands"] is True
                    assert schema["forbidden_data"]["shell_commands_exceptions"] == [
                        "checks.commands",
                        "checks.commands[*].command",
                    ]

                    # -----------------------------------------------------------------
                    # 2. Setup factory + repo + loopback stub + `inbox configure --fields`
                    # -----------------------------------------------------------------
                    run_cli("factory", "init", "personal", "--json", env=env)
                    run_cli(
                        "profile",
                        "add",
                        "fast",
                        "--factory",
                        "personal",
                        "--primary",
                        "gemini-4-neon",
                        "--primary-provider",
                        "agy",
                        "--primary-effort",
                        "high",
                        "--secondary",
                        "gemini-4-neon",
                        "--secondary-provider",
                        "agy",
                        "--secondary-effort",
                        "medium",
                        "--json",
                        env=env,
                    )
                    repo = tmp / "proj"
                    init_git_repo(repo)
                    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
                    subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
                    subprocess.run(["git", "commit", "-q", "-m", "add app"], cwd=repo, check=True)

                    run_cli(
                        "project",
                        "onboard",
                        "--factory",
                        "personal",
                        "--profile",
                        "fast",
                        "--slug",
                        "proj",
                        "--json",
                        env=env,
                        cwd=repo,
                    )

                    server = MockInboxServer()
                    server.expected_token = TOKEN_1
                    server.start()

                    # Unknown field name rejected
                    bad_fields = run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--url",
                        server.url,
                        "--recipient",
                        "tester",
                        "--fields",
                        "title,qa,not_a_real_field",
                        env=env,
                        expect_rc=1,
                    )
                    assert "not_a_real_field" in bad_fields.stderr

                    # All 14 allowlisted fields accepted and persisted
                    cfg_res = run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--url",
                        server.url,
                        "--recipient",
                        "tester",
                        "--fields",
                        ",".join(expected_fields),
                        "--attachments",
                        "inline",
                        "--token-stdin",
                        "--json",
                        env=env,
                        stdin_text=f"{TOKEN_1}\n",
                    )
                    cfg_data = json.loads(cfg_res.stdout)
                    assert cfg_data["ok"] is True
                    assert cfg_data["fields"] == expected_fields
                    assert cfg_data["attachments"] == "inline"

                    st_data = json.loads(run_cli("inbox", "status", "-f", "personal", "--json", env=env).stdout)
                    assert st_data["factories"][0]["fields"] == expected_fields

                    # -----------------------------------------------------------------
                    # 3. Create task with worktree commit, spec.md, screenshots, Q&A, checks
                    # -----------------------------------------------------------------
                    proj_ref = db.get_project_by_key("personal", "proj")
                    assert proj_ref is not None
                    write_local_secrets(proj_ref, env={"API_KEY": local_secret})

                    run_cli(
                        "task",
                        "start",
                        "staged-cli",
                        "--goal",
                        f"Deliver staged CLI payload without leaking {tmp}/secret.txt",
                        "-p",
                        "personal/proj",
                        "--json",
                        env=env_nowake,
                    )
                    pair = db.get_task(proj_ref.id, "staged-cli")
                    assert pair is not None
                    tref, _st = pair

                    wt = tref.worktree
                    assert wt is not None and wt.is_dir()
                    (wt / "app.py").write_text(f"VALUE = 2  # {local_secret}\n", encoding="utf-8")
                    subprocess.run(["git", "add", "app.py"], cwd=wt, check=True)
                    subprocess.run(["git", "commit", "-q", "-m", "feat: update app"], cwd=wt, check=True)
                    commit_sha = subprocess.run(
                        ["git", "rev-parse", "HEAD"], cwd=wt, check=True, capture_output=True, text=True
                    ).stdout.strip()

                    (tref.task_dir / "artifacts" / "prototypes").mkdir(parents=True, exist_ok=True)
                    (tref.task_dir / "artifacts" / "prototypes" / "proto.png").write_bytes(PNG_1X1)
                    (tref.task_dir / "artifacts" / "final" / commit_sha).mkdir(parents=True, exist_ok=True)
                    (tref.task_dir / "artifacts" / "final" / commit_sha / "final.png").write_bytes(PNG_1X1)
                    (tref.task_dir / "spec.md").write_text(
                        f"""# Staged CLI Spec

## Why
Test staged CLI delivery without leaking {wt} or {local_secret}.

## Spec

+ inbox#cli-added
New rule body referencing {wt}/app.py.
Why: Needed for CLI test.
Done: Works.

~ inbox#cli-updated
Updated rule body with {local_secret}.
Why: Keep updated.

- inbox#cli-removed
Why: Deprecated.
""",
                        encoding="utf-8",
                    )

                    with db.mutate_task_state(tref.pk) as m:
                        m["stage"] = "clarify"
                        m.setdefault("run", {})["checks"] = {
                            "full": ["scripts/check"],
                            "required": ["scripts/check", "scripts/test test/inbox/test_inbox_cli.py"],
                        }
                        m["discovery"]["clarify"]["questions"] = [
                            {
                                "question": f"Confirm path {wt}/app.py?",
                                "context": "Scope check",
                                "options": ["Yes", "No"],
                            }
                        ]
                        m["discovery"]["clarify"]["qa"] = [
                            {"question": "Prior question?", "answer": f"Answered without {local_secret}"}
                        ]
                        m["discovery"]["prototype"]["questions"] = ["Keep compact header?"]
                        m["discovery"]["prototype"]["qa"] = [{"question": "Theme?", "answer": "Dark"}]
                        m["plan"]["questions"] = ["Split phase 2?"]
                        m["plan"]["qa"] = [{"question": "Scope?", "answer": "Session v1 only"}]
                        m["plan"]["phases"] = [
                            {
                                "n": 1,
                                "title": "Core update",
                                "status": "done",
                                "waits": [],
                                "report": {"became": f"Updated {wt}/app.py", "commits": [commit_sha]},
                            },
                            {
                                "n": 2,
                                "title": "Verify CLI",
                                "status": "in progress",
                                "waits": [1],
                            },
                        ]
                        m["plan"]["done_cases"] = [{"n": 1, "text": "CLI sync delivers staged payloads"}]
                        m["decisions"] = [
                            {
                                "question": "Keep v1?",
                                "answer": "Yes",
                                "why": "Backward compatibility",
                                "source": "human",
                            }
                        ]
                        m["rounds"] = [
                            {
                                "n": 1,
                                "kind": "review",
                                "status": "done",
                                "report": {"became": f"Fixed {wt}/app.py with {local_secret}"},
                            }
                        ]
                        m["review"]["cycles"] = [
                            {
                                "id": 1,
                                "round": 1,
                                "head": commit_sha,
                                "checks": [
                                    {"cmd": "scripts/check", "head": commit_sha, "exit_code": 0},
                                    {
                                        "cmd": "scripts/test test/inbox/test_inbox_cli.py",
                                        "head": commit_sha,
                                        "exit_code": 0,
                                    },
                                ],
                                "results": [
                                    {"case": 1, "head": commit_sha, "cycle": 1, "outcome": "passed", "detail": "OK"}
                                ],
                            }
                        ]

                    expected_lid = build_letter_id("personal", "proj", tref.folder)
                    expected_path = f"/v1/ingest/tasks/{encode_letter_id_segment(expected_lid)}/session"

                    def sync_session(allowed_fields: list[str]) -> dict[str, Any]:
                        server.clear()
                        res = run_cli("inbox", "sync", "staged-cli", "-p", "personal/proj", "--json", env=env_nowake)
                        sync_data = json.loads(res.stdout)
                        assert sync_data["ok"] is True
                        assert sync_data["delivered"] >= 1
                        puts = [r for r in server.snapshot() if r["method"] == "PUT" and r["path"] == expected_path]
                        assert len(puts) == 1
                        body = puts[0]["body"]
                        assert (
                            validate_session_payload(
                                body,
                                allowed_fields=allowed_fields,
                                forbidden_roots=[str(tmp)],
                                secrets=[TOKEN_1, local_secret],
                            )
                            == []
                        )
                        wire = json.dumps(body)
                        assert str(tmp) not in wire
                        assert TOKEN_1 not in wire
                        assert local_secret not in wire
                        return body

                    # -----------------------------------------------------------------
                    # 4. Staged delivery across clarify -> prototype -> plan -> build -> human-gate
                    # -----------------------------------------------------------------
                    # 4a. clarify: qa waiting-first then answered; later-stage fields null
                    s_clarify = sync_session(expected_fields)
                    assert s_clarify["attachments_mode"] == "inline"
                    assert [item["status"] for item in s_clarify["qa"]] == ["waiting", "answered"]
                    assert "Options: Yes, No" in s_clarify["qa"][0]["body"]
                    assert s_clarify["spec"] is None
                    assert s_clarify["run_config"] is None
                    assert s_clarify["commits"] is None
                    assert s_clarify["checks"] is None
                    assert s_clarify["screenshots"] is None

                    # 4b. prototype: qa + prototype-only screenshots
                    with db.mutate_task_state(tref.pk) as m:
                        m["stage"] = "prototype"
                    s_proto = sync_session(expected_fields)
                    assert [item["status"] for item in s_proto["qa"]] == ["waiting", "answered"]
                    assert s_proto["spec"] is None
                    assert s_proto["run_config"] is None
                    assert s_proto["commits"] is None
                    assert s_proto["checks"] is None
                    assert s_proto["screenshots"] is not None
                    assert [it["kind"] for it in s_proto["screenshots"]["items"]] == ["prototype"]
                    assert s_proto["screenshots"]["items"][0]["status"] == "available"
                    assert s_proto["screenshots"]["items"][0]["data_base64"] == PNG_B64

                    # 4c. plan: qa + spec + run_config; no commits/checks/screenshots
                    with db.mutate_task_state(tref.pk) as m:
                        m["stage"] = "plan"
                    s_plan = sync_session(expected_fields)
                    assert [item["status"] for item in s_plan["qa"]] == ["waiting", "answered"]
                    assert [(e["name"], e["kind"]) for e in s_plan["spec"]] == [
                        ("inbox#cli-added", "new"),
                        ("inbox#cli-updated", "updated"),
                        ("inbox#cli-removed", "removed"),
                    ]
                    assert s_plan["run_config"]["profile"] == "fast"
                    assert s_plan["run_config"]["build"] == "agy / gemini-4-neon / medium"
                    assert (
                        s_plan["run_config"]["review"]
                        == "full: agy / gemini-4-neon / high; delta: agy / gemini-4-neon / medium"
                    )
                    assert s_plan["run_config"]["judge"] == "agy / gemini-4-neon / high"
                    assert s_plan["run_config"]["integration"] == "ff-only -> main"
                    assert isinstance(s_plan["run_config"]["max_rounds"], int)
                    assert s_plan["commits"] is None
                    assert s_plan["checks"] is None
                    assert s_plan["screenshots"] is None

                    # 4d. build: no qa without blocker, progress extensions populated; blocker populates qa + questions
                    with db.mutate_task_state(tref.pk) as m:
                        m["stage"] = "build"
                    s_build = sync_session(expected_fields)
                    assert s_build["qa"] is None
                    assert s_build["spec"] is not None
                    assert s_build["run_config"] is not None
                    assert s_build["commits"] is None
                    assert s_build["checks"] is None
                    assert s_build["screenshots"] is None
                    assert s_build["progress"]["rounds"] == 1
                    assert len(s_build["progress"]["round_items"]) == 1
                    assert s_build["progress"]["phases"][0]["commits"] == [commit_sha]
                    assert "app.py" in (s_build["progress"]["phases"][0]["summary"] or "")

                    with db.mutate_task_state(tref.pk) as m:
                        m["build_blocker"] = {"reason": "question", "question": "Allow fallback mode?"}
                    s_blocker = sync_session(expected_fields)
                    assert s_blocker["questions"] == ["Allow fallback mode?"]
                    assert [item["status"] for item in s_blocker["qa"]] == ["waiting", "answered"]
                    assert s_blocker["qa"][0]["question"] == "Allow fallback mode?"
                    assert s_blocker["qa"][1]["question"] == "Keep v1?"

                    # 4e. human-gate (attachments = "inline"): commits with diffs, checks, prototype + final screenshots
                    with db.mutate_task_state(tref.pk) as m:
                        m["build_blocker"] = None
                        m["stage"] = "human-gate"
                        m["plan"]["phases"][1]["status"] = "done"
                    s_hg_inline = sync_session(expected_fields)
                    assert s_hg_inline["attachments_mode"] == "inline"
                    assert s_hg_inline["qa"] is None
                    assert len(s_hg_inline["commits"]) == 1
                    assert s_hg_inline["commits"][0]["sha"] == commit_sha
                    assert "+VALUE = 2" in (s_hg_inline["commits"][0]["files"][0]["patch"] or "")
                    assert len(s_hg_inline["checks"]["commands"]) == 2
                    assert s_hg_inline["checks"]["done_cases"][0]["status"] == "passed"
                    assert {it["kind"] for it in s_hg_inline["screenshots"]["items"]} == {"prototype", "final"}
                    assert all(
                        it["status"] == "available" and it["data_base64"] == PNG_B64
                        for it in s_hg_inline["screenshots"]["items"]
                    )

                    # 4f. human-gate (attachments = "none"): strips screenshot bytes, preserves commit diffs
                    run_cli("inbox", "configure", "-f", "personal", "--attachments", "none", "--json", env=env_nowake)
                    s_hg_none = sync_session(expected_fields)
                    assert s_hg_none["attachments_mode"] == "none"
                    assert "+VALUE = 2" in (s_hg_none["commits"][0]["files"][0]["patch"] or "")
                    assert len(s_hg_none["checks"]["commands"]) == 2
                    assert {it["kind"] for it in s_hg_none["screenshots"]["items"]} == {"prototype", "final"}
                    assert all(
                        it["status"] == "unavailable" and it["data_base64"] is None
                        for it in s_hg_none["screenshots"]["items"]
                    )

                    # 4g. Excluding staged fields via `inbox configure --fields` omits them cleanly
                    reduced_fields = ["title", "goal", "summary"]
                    run_cli(
                        "inbox",
                        "configure",
                        "-f",
                        "personal",
                        "--fields",
                        ",".join(reduced_fields),
                        "--json",
                        env=env_nowake,
                    )
                    s_reduced = sync_session(reduced_fields)
                    for omitted in ("qa", "spec", "run_config", "commits", "checks", "screenshots", "progress"):
                        assert omitted not in s_reduced

                    # Verify zero secret leaks in any CLI stdout/stderr
                    combined_cli = "\n".join(all_cli_outputs)
                    assert TOKEN_1 not in combined_cli
                    assert local_secret not in combined_cli
                finally:
                    stop_daemon()
                    if server is not None:
                        server.stop()


if __name__ == "__main__":
    unittest.main()
