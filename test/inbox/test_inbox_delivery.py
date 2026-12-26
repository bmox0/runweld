"""Phase 3: Non-blocking HTTPS publisher, transport policies, backoff, and execution daemon integration."""

from __future__ import annotations

import base64
from datetime import datetime
import hashlib
import http.server
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any
import unittest
import urllib.parse

from runweld.core.final_report import FINAL_REPORT_FILENAME
from runweld.core.inbox import (
    INBOX_CONTRACT_VERSION,
    INBOX_HEADER_CONTRACT_VERSION,
    INBOX_HEADER_DELIVERY_ID,
    build_letter_id,
    encode_letter_id_segment,
    validate_final_report_envelope,
    validate_session_payload,
)
from runweld.core.schema import initial_task_state, utc_now
from runweld.engine import supervisor as sup
from runweld.engine.inbox import (
    flush_inbox_outbox,
    get_inbox_status,
    probe_inbox_connection,
    sync_inbox_scope,
)
from runweld.engine.status import write_run_status
from runweld.engine.supervisor import daemon_status, stop_daemon, wake_inbox_daemon
from runweld.factory.config import (
    clear_factory_inbox_secret,
    read_factory_config,
    write_factory_config,
    write_factory_inbox_secret,
    write_local_secrets,
    write_project_file,
)
from runweld.state import db
from runweld.workflow.final_report import (
    build_recorded_facts,
    publish_final_report_document,
    refresh_final_report_cleanup,
    request_final_report_generation,
)

REPO_ROOT = Path(__file__).resolve().parents[2]

# Minimal valid 1x1 PNG bytes
PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
PNG_B64 = base64.b64encode(PNG_1X1).decode("ascii")
TOKEN = "rw_tok_super_secret_phase3_987654321"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class MockInboxServer:
    def __init__(self, port: int = 0) -> None:
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.mode: str = "ok"
        self.retry_after: str | None = None
        self.redirect_target: str = "http://127.0.0.1:1/steal"
        self.delay_seconds: float = 0.0
        self.fail_once_status: int | None = None

        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(length) if length > 0 else b""
                body_json = None
                if raw_body:
                    try:
                        body_json = json.loads(raw_body.decode("utf-8"))
                    except ValueError:
                        body_json = None

                with parent.lock:
                    parent.requests.append(
                        {
                            "method": method,
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": body_json,
                        }
                    )
                    mode = parent.mode
                    retry_after = parent.retry_after
                    redirect_target = parent.redirect_target
                    delay = parent.delay_seconds
                    fail_once = parent.fail_once_status
                    if fail_once is not None:
                        parent.fail_once_status = None

                if delay > 0:
                    time.sleep(delay)

                if fail_once is not None:
                    self.send_response(fail_once)
                    if retry_after:
                        self.send_header("Retry-After", retry_after)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": f"transient {fail_once}"}).encode("utf-8"))
                    return

                if mode == "ok":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"ok": True}).encode("utf-8"))
                elif mode == "401":
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    # Echo token to verify Runweld redacts it everywhere
                    self.wfile.write(f"unauthorized for Bearer {TOKEN}".encode("utf-8"))
                elif mode == "400":
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"bad payload schema"}')
                elif mode == "503":
                    self.send_response(503)
                    if retry_after:
                        self.send_header("Retry-After", retry_after)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"overloaded"}')
                elif mode == "302":
                    self.send_response(302)
                    self.send_header("Location", redirect_target)
                    self.end_headers()
                else:
                    self.send_response(500)
                    self.end_headers()

            def do_GET(self) -> None:
                self._handle("GET")

            def do_PUT(self) -> None:
                self._handle("PUT")

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.port = int(self.httpd.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def clear(self) -> None:
        with self.lock:
            self.requests.clear()


def make_task_state(task_id: str, folder: str, goal: str, worktree: Path) -> dict[str, Any]:
    return initial_task_state(
        task_id=task_id,
        folder=folder,
        goal=goal,
        bug=False,
        branch=f"runweld/{task_id}",
        base="0" * 40,
        worktree=str(worktree),
        run_config={},
    )


def make_recorded_facts(*, cleanup_status: str = "pending", cleanup_pending: list[str] | None = None) -> dict[str, Any]:
    return {
        "goal": "Publish inbox delivery cleanly",
        "phases": [],
        "commits": [],
        "decisions": [],
        "rounds": [],
        "commands": [],
        "done_cases": [],
        "limitations": [],
        "integration": {
            "outcome": "merged",
            "at": "2026-12-18T10:00:00Z",
            "stage": "finish",
            "mode": "ff-only",
            "target": "main",
            "branch": "runweld/task-a",
            "merge_sha": "abcdef1234567890abcdef1234567890abcdef12",
            "merge_sha_known": True,
            "request_url": None,
            "cleanup_status": cleanup_status,
            "cleanup_pending": list(cleanup_pending or []),
            "by": None,
            "reason": None,
        },
        "stats": {
            "elapsed_seconds": 12.0,
            "agent_seconds": 5.0,
            "tokens": {"input": 10, "cached": 0, "output": 5, "total": 15},
            "counts": {"phases": 0, "cycles": 0, "rounds": 0, "attempts": 0},
            "models": [],
        },
    }


def make_candidate() -> dict[str, Any]:
    return {
        "id": "case-1",
        "name": "verify.png",
        "status": "available",
        "source_case": "1",
        "unavailable_reason": None,
        "mime_type": "image/png",
        "size_bytes": len(PNG_1X1),
        "sha256": hashlib.sha256(PNG_1X1).hexdigest(),
        "data_base64": PNG_B64,
        "data_bytes": PNG_1X1,
    }


def make_narrative() -> dict[str, Any]:
    return {
        "summary": "Delivered inbox publisher.",
        "scope_note": None,
        "changes_narrative": "Added non-blocking HTTPS publisher and daemon wake.",
        "screenshots": [{"id": "case-1", "caption": "Verification screenshot"}],
        "screenshots_note": None,
        "decisions_and_rounds_narrative": "No follow-up rounds.",
        "limitations_summary": "None.",
        "caveats": [],
    }


class TestRunweldInboxDelivery(unittest.TestCase):
    def test_inbox_delivery_transport_and_daemon_integration(self) -> None:
        old_state_dir = os.environ.get("RUNWELD_STATE_DIR")
        old_disable_wake = os.environ.get("RUNWELD_DISABLE_INBOX_WAKE")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state_dir = tmp_path / "state"
                os.environ["RUNWELD_STATE_DIR"] = str(state_dir)
                os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
                db_file = state_dir / "runweld.db"

                # Reserve a port while server is STOPPED to test offline behavior first
                offline_port = find_free_port()
                inbox_url = f"http://127.0.0.1:{offline_port}"

                fac_root = state_dir / "factories" / "personal"
                fac_root.mkdir(parents=True, exist_ok=True)
                fac = db.register_factory("personal", fac_root, db_file=db_file)
                write_factory_config(
                    fac,
                    {
                        "name": "personal",
                        "inbox": {
                            "enabled": True,
                            "url": inbox_url,
                            "recipient": "oleg",
                            "fields": ["goal", "reason", "progress", "questions", "summary", "integration", "stats"],
                            "attachments": "inline",
                        },
                    },
                )

                proj_a_checkout = tmp_path / "repo-a"
                proj_b_checkout = tmp_path / "repo-b"
                proj_a_checkout.mkdir()
                proj_b_checkout.mkdir()
                proj_a = db.register_project(fac.name, "app-a", proj_a_checkout, db_file=db_file)
                proj_b = db.register_project(fac.name, "app-b", proj_b_checkout, db_file=db_file)
                write_project_file(proj_a, {"slug": "app-a"})
                write_project_file(proj_b, {"slug": "app-b", "inbox": {"enabled": False}})

                # --- 1. Missing token behavior (probe + flush) ---
                probe_no_tok = probe_inbox_connection(fac)
                assert probe_no_tok["ok"] is False
                assert probe_no_tok["error_code"] == "missing_token"
                assert probe_no_tok["token_present"] is False

                t_a_dir = proj_a.tasks_root / "2026-12-18-task-a"
                t_a_dir.mkdir(parents=True, exist_ok=True)
                t_a = db.insert_task(
                    proj_a,
                    task_id="task-a",
                    folder="2026-12-18-task-a",
                    task_dir=t_a_dir,
                    worktree=proj_a.trees_root / "task-a",
                    state=make_task_state(
                        "task-a",
                        "2026-12-18-task-a",
                        f"Fix secret path {tmp_path}/local/file.py without leaking it",
                        proj_a.trees_root / "task-a",
                    ),
                    db_file=db_file,
                )

                # Flush with missing token -> paused without HTTP
                res_no_tok = flush_inbox_outbox(db_file=db_file)
                assert res_no_tok["paused"] == 1
                assert res_no_tok["delivered"] == 0
                rows = db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file)
                assert rows[0]["status"] == "paused"
                assert rows[0]["last_error_code"] == "missing_token"

                # --- 2. Configure token; test offline unreachable host + write_run_status enqueue ---
                write_factory_inbox_secret(fac, TOKEN)
                write_run_status(t_a, {"outcome": "running", "step": "build"})
                rows = db.list_inbox_outbox(task_pk=t_a.pk, kind="session", db_file=db_file)
                assert rows[0]["status"] == "pending"
                assert rows[0]["seq"] == 2

                # Publish ready Final Report with inline PNG
                publish_final_report_document(
                    t_a,
                    status="ready",
                    revision=1,
                    recorded_facts=make_recorded_facts(cleanup_status="pending", cleanup_pending=["worktree"]),
                    candidates=[make_candidate()],
                    narrative=make_narrative(),
                    mode="agent",
                    generated_at="2026-12-18T10:05:00Z",
                    db_file=db_file,
                )
                assert (t_a.task_dir / FINAL_REPORT_FILENAME).is_file()

                # Flush while server is offline -> bounded retry without raising
                t0 = time.monotonic()
                res_offline = flush_inbox_outbox(timeout_seconds=2.0, db_file=db_file)
                assert time.monotonic() - t0 < 5.0
                assert res_offline["retried"] == 2
                assert res_offline["delivered"] == 0
                for r in db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file):
                    assert r["status"] == "pending"
                    assert r["attempts"] == 1
                    assert r["last_error_code"] in ("network_error", "timeout")
                    assert TOKEN not in r["last_error"]

                # --- 3. Start loopback server on offline_port; test probe, 503 Retry-After, 401, 400, 302 ---
                redirect_sink = MockInboxServer(0)
                redirect_sink.start()
                server = MockInboxServer(offline_port)
                server.redirect_target = f"{redirect_sink.url}/stolen"
                server.start()
                try:
                    # Probe OK
                    probe_ok = probe_inbox_connection(fac)
                    assert probe_ok["ok"] is True
                    assert probe_ok["http_status"] == 200
                    assert TOKEN not in json.dumps(probe_ok)
                    assert len(server.requests) == 1
                    ping_req = server.requests[0]
                    assert ping_req["method"] == "GET"
                    assert ping_req["path"] == "/v1/ingest/ping"
                    assert ping_req["headers"]["authorization"] == f"Bearer {TOKEN}"
                    assert ping_req["headers"][INBOX_HEADER_CONTRACT_VERSION.lower()] == str(INBOX_CONTRACT_VERSION)
                    assert ping_req["headers"].get(INBOX_HEADER_DELIVERY_ID.lower())
                    server.clear()

                    # Probe 401 redacts echoed token
                    server.mode = "401"
                    probe_401 = probe_inbox_connection(fac)
                    assert probe_401["ok"] is False
                    assert probe_401["http_status"] == 401
                    assert probe_401["error_code"] == "http_401"
                    assert TOKEN not in json.dumps(probe_401)
                    server.clear()

                    # Probe 302 refused and redirect sink never touched
                    server.mode = "302"
                    probe_302 = probe_inbox_connection(fac)
                    assert probe_302["ok"] is False
                    assert probe_302["error_code"] == "redirect_blocked"
                    assert redirect_sink.requests == []
                    server.clear()

                    # 503 with Retry-After: 45
                    server.mode = "503"
                    server.retry_after = "45"
                    db.reset_inbox_outbox_backoff(task_pk=t_a.pk, now="2026-12-18T12:00:00Z", db_file=db_file)
                    res_503 = flush_inbox_outbox(now="2026-12-18T12:00:00Z", db_file=db_file)
                    assert res_503["retried"] == 2
                    for r in db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file):
                        assert r["status"] == "pending"
                        assert r["last_http_status"] == 503
                        assert r["next_attempt_at"] >= "2026-12-18T12:00:45Z"
                    first_attempt_session = next(r for r in server.requests if r["path"].endswith("/session"))
                    first_notify_key = first_attempt_session["body"]["notify_key"]
                    server.clear()

                    # 401 pauses outbox and redacts echoed token
                    server.mode = "401"
                    db.reset_inbox_outbox_backoff(task_pk=t_a.pk, now="2026-12-18T12:05:00Z", db_file=db_file)
                    res_401 = flush_inbox_outbox(now="2026-12-18T12:05:00Z", db_file=db_file)
                    assert res_401["paused"] == 2
                    for r in db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file):
                        assert r["status"] == "paused"
                        assert r["last_http_status"] == 401
                        assert r["last_error_code"] == "http_401"
                        assert TOKEN not in r["last_error"]
                    server.clear()

                    # 400 records permanent failure
                    server.mode = "400"
                    db.reset_inbox_outbox_backoff(task_pk=t_a.pk, now="2026-12-18T12:06:00Z", db_file=db_file)
                    res_400 = flush_inbox_outbox(now="2026-12-18T12:06:00Z", db_file=db_file)
                    assert res_400["failed"] == 2
                    for r in db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file):
                        assert r["status"] == "failed"
                        assert r["last_http_status"] == 400
                    server.clear()

                    # 302 records redirect_blocked failure without following redirect
                    server.mode = "302"
                    db.reset_inbox_outbox_backoff(task_pk=t_a.pk, now="2026-12-18T12:07:00Z", db_file=db_file)
                    res_302 = flush_inbox_outbox(now="2026-12-18T12:07:00Z", db_file=db_file)
                    assert res_302["failed"] == 2
                    assert redirect_sink.requests == []
                    for r in db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file):
                        assert r["status"] == "failed"
                        assert r["last_error_code"] == "redirect_blocked"
                    server.clear()

                    # Timeout records transient retry with bounded timeout
                    server.mode = "ok"
                    server.delay_seconds = 1.2
                    db.reset_inbox_outbox_backoff(
                        task_pk=t_a.pk, kind="session", now="2026-12-18T12:08:00Z", db_file=db_file
                    )
                    t_to = time.monotonic()
                    res_timeout = flush_inbox_outbox(
                        task_pk=t_a.pk,
                        kind="session",
                        timeout_seconds=0.5,
                        now="2026-12-18T12:08:00Z",
                        db_file=db_file,
                    )
                    assert time.monotonic() - t_to < 2.0
                    assert res_timeout["retried"] == 1
                    sess_to = db.list_inbox_outbox(task_pk=t_a.pk, kind="session", db_file=db_file)[0]
                    assert sess_to["status"] == "pending"
                    assert sess_to["last_error_code"] == "timeout"
                    server.delay_seconds = 0.0
                    server.clear()

                    # --- 4. Execution daemon non-blocking wake & delivery ---
                    server.mode = "ok"
                    os.environ.pop("RUNWELD_DISABLE_INBOX_WAKE", None)
                    db.reset_inbox_outbox_backoff(task_pk=t_a.pk, db_file=db_file)

                    # Wake daemon (must return quickly without blocking)
                    t_wake = time.monotonic()
                    woke = wake_inbox_daemon()
                    assert woke is True
                    assert time.monotonic() - t_wake < 2.0

                    # Wait for daemon background thread to deliver both session and final_report
                    deadline = time.monotonic() + 12.0
                    while time.monotonic() < deadline:
                        summary = db.summarize_inbox_outbox(db_file=db_file)
                        if summary["delivered"] == 2 and summary["pending"] == 0:
                            break
                        time.sleep(0.15)

                    summary = db.summarize_inbox_outbox(db_file=db_file)
                    assert summary["delivered"] == 2, f"expected 2 delivered, got {summary}"

                    # daemon_status includes secret-free inbox counts
                    dstat = daemon_status()
                    assert dstat["running"] is True
                    assert dstat["inbox"]["delivered"] == 2
                    assert TOKEN not in json.dumps(dstat)

                    # Verify daemon log contains zero token leaks
                    daemon_log = Path(dstat["log_path"])
                    if daemon_log.is_file():
                        assert TOKEN not in daemon_log.read_text(encoding="utf-8", errors="replace")

                    # Verify delivered PUT paths, headers, sanitization, notify_key idempotency, and inline PNG
                    letter_id = build_letter_id("personal", "app-a", "2026-12-18-task-a")
                    enc_lid = encode_letter_id_segment(letter_id)
                    assert "%2F" in enc_lid and "%3A" in enc_lid

                    sess_reqs = [r for r in server.requests if r["path"] == f"/v1/ingest/tasks/{enc_lid}/session"]
                    fr_reqs = [r for r in server.requests if r["path"] == f"/v1/ingest/tasks/{enc_lid}/final-report"]
                    assert len(sess_reqs) == 1, f"unexpected session requests: {[r['path'] for r in server.requests]}"
                    assert len(fr_reqs) == 1, f"unexpected final-report requests: {[r['path'] for r in server.requests]}"

                    sess_body = sess_reqs[0]["body"]
                    assert validate_session_payload(sess_body, secrets=[TOKEN]) == []
                    assert str(tmp_path) not in json.dumps(sess_body)
                    assert sess_body["notify_key"] == first_notify_key

                    fr_body = fr_reqs[0]["body"]
                    assert validate_final_report_envelope(fr_body, secrets=[TOKEN]) == []
                    assert fr_body["attachments_mode"] == "inline"
                    first_fr_notify_key = fr_body["notify_key"]
                    shot_sec = next(s for s in fr_body["final_report"]["sections"] if s["id"] == "screenshots")
                    assert shot_sec["items"][0]["status"] == "available"
                    assert shot_sec["items"][0]["data_base64"] == PNG_B64
                    server.clear()

                    # --- 5. Post-ready cleanup refresh preserves generated_at notify_key ---
                    refresh_final_report_cleanup(
                        t_a,
                        {"status": "merged", "finish": {"cleanup_pending": []}},
                        db_file=db_file,
                    )
                    wake_inbox_daemon()
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        if any(r["path"].endswith("/final-report") for r in server.requests):
                            break
                        time.sleep(0.15)
                    fr_refresh = [r for r in server.requests if r["path"].endswith("/final-report")]
                    assert len(fr_refresh) == 1
                    assert fr_refresh[0]["body"]["notify_key"] == first_fr_notify_key
                    assert fr_refresh[0]["body"]["final_report"]["revision"] == 2
                    server.clear()

                    # --- 6. attachments = "none" strips PNG bytes into valid unavailable entries via sync_inbox_scope ---
                    stop_daemon()
                    os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
                    write_factory_config(
                        fac,
                        {
                            "name": "personal",
                            "inbox": {
                                "enabled": True,
                                "url": inbox_url,
                                "recipient": "oleg",
                                "fields": ["goal", "summary"],
                                "attachments": "none",
                            },
                        },
                    )
                    # Also create a task in opted-out project B to verify sync skips it
                    t_b_dir = proj_b.tasks_root / "2026-12-18-task-b"
                    t_b_dir.mkdir(parents=True, exist_ok=True)
                    db.insert_task(
                        proj_b,
                        task_id="task-b",
                        folder="2026-12-18-task-b",
                        task_dir=t_b_dir,
                        worktree=proj_b.trees_root / "task-b",
                        state=make_task_state(
                            "task-b", "2026-12-18-task-b", "Opted out", proj_b.trees_root / "task-b"
                        ),
                        db_file=db_file,
                    )

                    sync_res = sync_inbox_scope(factory_name="personal", db_file=db_file)
                    assert sync_res["ok"] is True
                    assert sync_res["skipped"] == 1
                    assert sync_res["delivered"] == 2
                    fr_none = [r for r in server.requests if r["path"].endswith("/final-report")]
                    assert len(fr_none) == 1
                    assert fr_none[0]["body"]["attachments_mode"] == "none"
                    assert validate_final_report_envelope(fr_none[0]["body"], secrets=[TOKEN]) == []
                    shot_sec_none = next(
                        s for s in fr_none[0]["body"]["final_report"]["sections"] if s["id"] == "screenshots"
                    )
                    assert shot_sec_none["items"][0]["status"] == "unavailable"
                    assert shot_sec_none["items"][0]["data_base64"] is None

                    # --- 7. get_inbox_status reports policy, opted_out_projects, token_present, counts without secrets ---
                    st_info = get_inbox_status(factory_name="personal", db_file=db_file)
                    assert len(st_info["factories"]) == 1
                    fac_info = st_info["factories"][0]
                    assert fac_info["factory"] == "personal"
                    assert fac_info["enabled"] is True
                    assert fac_info["token_present"] is True
                    assert fac_info["opted_out_projects"] == ["app-b"]
                    assert fac_info["outbox"]["delivered"] == 2
                    assert TOKEN not in json.dumps(st_info)

                    clear_factory_inbox_secret(fac)
                    st_info2 = get_inbox_status(factory_name="personal", db_file=db_file)
                    assert st_info2["factories"][0]["token_present"] is False

                    # --- 8. D7: flush_inbox_outbox samples fresh utc_now() after blocking HTTP timeout ---
                    write_factory_inbox_secret(fac, TOKEN)
                    server.mode = "ok"
                    server.delay_seconds = 1.6
                    assert db.enqueue_inbox_for_task(t_a.pk, kind="session", force=True, db_file=db_file) is True
                    t_pre_utc = utc_now()
                    res_fresh = flush_inbox_outbox(
                        task_pk=t_a.pk,
                        kind="session",
                        timeout_seconds=1.1,
                        db_file=db_file,
                    )
                    t_post_utc = utc_now()
                    server.delay_seconds = 0.0
                    assert res_fresh["retried"] == 1
                    row_fresh = db.list_inbox_outbox(task_pk=t_a.pk, kind="session", db_file=db_file)[0]
                    assert row_fresh["last_attempt_at"] >= t_pre_utc
                    # Backoff is at least 5s from post-timeout clock, so next_attempt_at must be strictly after t_post_utc
                    dt_post = datetime.fromisoformat(t_post_utc.replace("Z", "+00:00"))
                    dt_next = datetime.fromisoformat(row_fresh["next_attempt_at"].replace("Z", "+00:00"))
                    dt_last = datetime.fromisoformat(row_fresh["last_attempt_at"].replace("Z", "+00:00"))
                    dt_pre = datetime.fromisoformat(t_pre_utc.replace("Z", "+00:00"))
                    assert (dt_last - dt_pre).total_seconds() >= 1.0, (
                        f"last_attempt_at was stale pre-timeout timestamp: pre={t_pre_utc}, last={row_fresh['last_attempt_at']}"
                    )
                    assert (dt_next - dt_post).total_seconds() >= 4.0, (
                        f"next_attempt_at bypassed backoff using stale pre-timeout timestamp: post={t_post_utc}, next={row_fresh['next_attempt_at']}"
                    )

                    # --- 8b. D8: sync_inbox_scope uses fresh post-timeout timestamps while not re-claiming retried items ---
                    server.mode = "ok"
                    server.delay_seconds = 1.6
                    t_pre_sync = utc_now()
                    res_sync_to = sync_inbox_scope(
                        task_ref=t_a,
                        timeout_seconds=1.1,
                        db_file=db_file,
                    )
                    t_post_sync = utc_now()
                    server.delay_seconds = 0.0
                    assert res_sync_to["claimed"] == 2, f"expected 2 claimed without re-claim: {res_sync_to}"
                    assert res_sync_to["retried"] == 2, f"expected 2 retried: {res_sync_to}"
                    dt_pre_s = datetime.fromisoformat(t_pre_sync.replace("Z", "+00:00"))
                    dt_post_s = datetime.fromisoformat(t_post_sync.replace("Z", "+00:00"))
                    for row_s in db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file):
                        dt_last_s = datetime.fromisoformat(row_s["last_attempt_at"].replace("Z", "+00:00"))
                        dt_next_s = datetime.fromisoformat(row_s["next_attempt_at"].replace("Z", "+00:00"))
                        assert (dt_last_s - dt_pre_s).total_seconds() >= 1.0, (
                            f"sync_inbox_scope recorded stale pre-timeout last_attempt_at: pre={t_pre_sync}, row={row_s}"
                        )
                        assert (dt_next_s - dt_post_s).total_seconds() >= 2.0, (
                            f"sync_inbox_scope computed stale next_attempt_at: post={t_post_sync}, row={row_s}"
                        )

                    # --- 8c. D9: stale claim_now anchors in-flight lease to wall-clock so concurrent claim cannot double-claim ---
                    stale_ts = "2020-01-01T00:00:00Z"
                    assert (
                        db.enqueue_inbox_for_task(t_a.pk, kind="session", now=stale_ts, force=True, db_file=db_file)
                        is True
                    )
                    db.reset_inbox_outbox_backoff(task_pk=t_a.pk, kind="session", now=stale_ts, db_file=db_file)
                    server.mode = "ok"
                    server.delay_seconds = 0.8
                    server.clear()
                    flush_box: dict[str, Any] = {}

                    def _run_stale_claim_flush() -> None:
                        flush_box["res"] = flush_inbox_outbox(
                            task_pk=t_a.pk,
                            kind="session",
                            claim_now=stale_ts,
                            timeout_seconds=3.0,
                            db_file=db_file,
                        )

                    t_flush = threading.Thread(target=_run_stale_claim_flush)
                    t_flush.start()
                    # Wait until the request is in-flight on the server (so claim_due_inbox_items has committed its lease)
                    deadline_inf = time.monotonic() + 2.0
                    while time.monotonic() < deadline_inf:
                        if any(r["path"].endswith("/session") for r in server.requests):
                            break
                        time.sleep(0.02)
                    in_flight_row = db.list_inbox_outbox(task_pk=t_a.pk, kind="session", db_file=db_file)[0]
                    wall_now = utc_now()
                    assert in_flight_row["next_attempt_at"] > wall_now, (
                        f"in-flight lease was anchored to stale claim_now instead of wall-clock: "
                        f"wall_now={wall_now}, next_attempt_at={in_flight_row['next_attempt_at']}"
                    )
                    concurrent_claims = db.claim_due_inbox_items(
                        task_pk=t_a.pk,
                        kind="session",
                        db_file=db_file,
                    )
                    assert concurrent_claims == [], (
                        f"concurrent wall-clock claim double-claimed in-flight item: {concurrent_claims}"
                    )
                    t_flush.join(timeout=5.0)
                    server.delay_seconds = 0.0
                    assert flush_box.get("res", {}).get("delivered") == 1, f"expected delivery to succeed: {flush_box}"

                    # --- 9. D5: wake_inbox_daemon() inside daemon process does not deadlock or spawn duplicate daemon ---
                    os.environ.pop("RUNWELD_DISABLE_INBOX_WAKE", None)
                    # Create a listening socket that is NOT accepting (simulates main thread inside _reconcile)
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as unaccepted:
                        unaccepted.bind(("127.0.0.1", 0))
                        unaccepted.listen(1)
                        fake_port = int(unaccepted.getsockname()[1])
                        sup._write(
                            sup._daemon_record(),
                            {
                                "pid": os.getpid(),
                                "token": db.process_start_token(os.getpid()),
                                "port": fake_port,
                                "auth": "self-auth-token",
                            },
                        )
                        spawned = []
                        orig_popen = subprocess.Popen

                        def _fail_popen(*args, **kwargs):
                            spawned.append((args, kwargs))
                            raise AssertionError(
                                "wake_inbox_daemon() must not spawn a duplicate daemon from inside daemon PID"
                            )

                        subprocess.Popen = _fail_popen
                        try:
                            t_self = time.monotonic()
                            ok_self = sup.wake_inbox_daemon()
                            elapsed_self = time.monotonic() - t_self
                        finally:
                            subprocess.Popen = orig_popen
                            sup._daemon_record().unlink(missing_ok=True)
                        assert ok_self is True
                        assert spawned == [], f"spurious daemon spawned: {spawned}"
                        assert elapsed_self < 0.25, f"wake_inbox_daemon() deadlocked on self-ping ({elapsed_self:.3f}s)"

                    # --- 10. Full branching plan snapshots over Session PUT ---
                    os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
                    cfg = read_factory_config(fac)
                    selected_fields = cfg["inbox"]["fields"]
                    cfg["inbox"]["fields"] = [*selected_fields, "progress"]
                    write_factory_config(fac, cfg)
                    account_password = "fixture-account-password"
                    short_password = "Q7xP9"
                    numeric_password = 82731
                    secrets_path = write_local_secrets(
                        proj_a,
                        env={"TEST_PASSWORD": short_password},
                        accounts={"admin": f" / {account_password}"},
                    )
                    secrets_path.write_text(
                        secrets_path.read_text(encoding="utf-8").replace(
                            "[env]\n",
                            f'[env]\nTEST_PIN = {numeric_password}\nCI = "1"\nWORKER_COUNT = 2\n'
                            "NO_COLOR = 1\nPYTHONUNBUFFERED = 1\n"
                            'FORCE_COLOR = 1\nPYTHONDONTWRITEBYTECODE = "1"\n',
                        ),
                        encoding="utf-8",
                    )

                    graph_id = "task-graph-23"  # Both color levels occur in the delivery identity.
                    graph_folder = f"2026-12-18-{graph_id}"
                    graph_dir = proj_a.tasks_root / graph_folder
                    graph_tree = proj_a.trees_root / graph_id
                    graph_dir.mkdir(parents=True)
                    graph_state = make_task_state(graph_id, graph_folder, "Deliver a branching plan", graph_tree)
                    graph_state["stage"] = "plan"
                    graph_state["review"]["cycles"] = [{"id": 1}, {"id": 2, "round": 1}]
                    graph_state["rounds"] = [{"n": 1, "status": "done"}]
                    t_graph = db.insert_task(
                        proj_a,
                        task_id=graph_id,
                        folder=graph_folder,
                        task_dir=graph_dir,
                        worktree=graph_tree,
                        state=graph_state,
                        db_file=db_file,
                    )
                    for stage, role in (
                        ("plan", "planner"),
                        ("build", "implementer"),
                        ("build", "implementer"),
                        ("finish", "reporter"),
                    ):
                        db.insert_attempt(t_graph.pk, stage=stage, role=role, status="done", db_file=db_file)
                    (graph_dir / "plan.md").write_text(
                        f"""# Branching plan

## Phases

### Phase 1: Prepare {graph_tree}/seed.py with {TOKEN}
Territory: seed.py
Waits: none

### Phase 2: Build left branch with {numeric_password}
Territory: left.py
Waits: 1

### Phase 3: Build right branch with {account_password}
Territory: right.py
Waits: 1

### Phase 4: Join branches with {short_password}
Territory: join.py
Waits: 2, 3

## Done

1. Join both completed branches.
""",
                        encoding="utf-8",
                    )
                    subprocess.run(
                        [REPO_ROOT / "bin/runweld", "plan", "compile", graph_id, "-f", "personal", "-p", "app-a"],
                        check=True,
                    )
                    graph_letter = build_letter_id("personal", "app-a", graph_folder)
                    graph_path = f"/v1/ingest/tasks/{encode_letter_id_segment(graph_letter)}"

                    valid_secrets = secrets_path.read_bytes()
                    secrets_path.write_bytes(valid_secrets + b"\n[unterminated\n")
                    server.clear()
                    blocked = flush_inbox_outbox(task_pk=t_graph.pk, db_file=db_file)
                    assert blocked["paused"] == 1 and server.requests == [], blocked
                    assert blocked["results"][0]["error_code"] == "bad_local_secrets"
                    assert short_password not in json.dumps(blocked)
                    secrets_path.write_bytes(valid_secrets)
                    assert db.reset_inbox_outbox_backoff(task_pk=t_graph.pk, db_file=db_file) == 1

                    def graph_request_body(request: dict[str, Any], endpoint: str) -> dict[str, Any]:
                        assert (request["method"], request["path"]) == ("PUT", f"{graph_path}/{endpoint}")
                        body = request["body"]
                        assert urllib.parse.unquote(request["path"].split("/")[-2]) == body["letter_id"] == graph_letter
                        assert (body["factory"], body["project"], body["task_id"], body["folder"]) == (
                            "personal",
                            proj_a.key,
                            graph_id,
                            graph_folder,
                        )
                        wire_body = json.dumps(body)
                        assert all(
                            value not in wire_body
                            for value in (
                                str(tmp_path),
                                TOKEN,
                                account_password,
                                short_password,
                                str(numeric_password),
                            )
                        )
                        return body

                    def capture_graph_session() -> dict[str, Any]:
                        server.clear()
                        result = flush_inbox_outbox(task_pk=t_graph.pk, db_file=db_file)
                        assert result["delivered"] == 1, result
                        assert len(server.requests) == 1
                        body = graph_request_body(server.requests[0], "session")
                        assert validate_session_payload(body, secrets=[TOKEN]) == []
                        return body

                    titles = (
                        "Prepare seed.py with [redacted]",
                        "Build left branch with [redacted]",
                        "Build right branch with [redacted]",
                        "Join branches with [redacted]",
                    )
                    waits = ([], [1], [1], [2, 3])
                    waiting, running, done = "waiting", "in progress", "done"
                    graph_steps = (
                        ((waiting, waiting, waiting, waiting), 0, 1),
                        ((running, waiting, waiting, waiting), 0, 1),
                        ((done, running, running, waiting), 1, 2),
                        ((done, done, running, waiting), 2, 3),
                        ((done, done, done, running), 3, 4),
                        ((done, done, done, done), 4, None),
                    )
                    previous_seq = 0
                    graph_session: dict[str, Any] = {}
                    for step, (statuses, done_count, current_id) in enumerate(graph_steps):
                        if step:
                            with db.mutate_task_state(t_graph.pk, db_file=db_file) as state:
                                state["stage"] = "build"
                                for phase, status in zip(state["plan"]["phases"], statuses, strict=True):
                                    phase["status"] = status
                        graph_session = capture_graph_session()
                        assert graph_session["seq"] > previous_seq
                        previous_seq = graph_session["seq"]
                        expected_phases = [
                            {
                                "id": n,
                                "title": title,
                                "status": status,
                                "waits": deps,
                                "summary": None,
                                "commits": [],
                            }
                            for n, (title, status, deps) in enumerate(zip(titles, statuses, waits, strict=True), start=1)
                        ]
                        current = (
                            None
                            if current_id is None
                            else {
                                "n": current_id,
                                "title": titles[current_id - 1],
                                "status": statuses[current_id - 1],
                            }
                        )
                        assert graph_session["progress"] == {
                            "phases": expected_phases,
                            "phases_total": 4,
                            "phases_done": done_count,
                            "current_phase": current,
                            "review_cycles": 2,
                            "rounds": 1,
                            "round_items": [
                                {
                                    "id": 1,
                                    "source": "human",
                                    "status": "done",
                                    "summary": "Round 1 (human, done)",
                                }
                            ],
                            "attempts": 3,
                        }, graph_session["progress"]

                    # --- 11. Compare the branching task's Session and Final Report PUTs ---
                    phase_commit = "a" * 40
                    phase_summary = "Prepared the shared input."
                    with db.mutate_task_state(t_graph.pk, db_file=db_file) as state:
                        state["stage"] = "finish"
                        state["status"] = "merged"
                        state["finish"].update(merged_commit=phase_commit, cleanup_pending=["worktree"])
                        state["plan"]["phases"][0]["report"] = {"became": phase_summary, "commits": [phase_commit]}

                    def publish_graph_report(revision: int) -> None:
                        closed_state = db.load_task_state(t_graph.pk, db_file=db_file)
                        publish_final_report_document(
                            t_graph,
                            status="ready",
                            revision=revision,
                            recorded_facts=build_recorded_facts(t_graph, closed_state),
                            candidates=[make_candidate()],
                            narrative={
                                **make_narrative(),
                                "changes_narrative": "Completed both branches and joined their work.",
                            },
                            mode="agent",
                            generated_at="2026-12-18T10:05:00Z",
                            db_file=db_file,
                        )

                    cfg["inbox"]["attachments"] = "inline"
                    write_factory_config(fac, cfg)
                    publish_graph_report(revision=1)
                    server.clear()
                    unsafe = flush_inbox_outbox(task_pk=t_graph.pk, kind="final_report", db_file=db_file)
                    assert unsafe["failed"] == 1 and server.requests == [], unsafe
                    assert unsafe["results"][0]["error_code"] == "invalid-inbox-payload"
                    assert "contains forbidden secret value" in unsafe["results"][0]["error"]
                    assert TOKEN not in json.dumps(unsafe)

                    with db.mutate_task_state(t_graph.pk, db_file=db_file) as state:
                        for index, secret in enumerate((TOKEN, str(numeric_password), account_password, short_password)):
                            phase = state["plan"]["phases"][index]
                            phase["title"] = phase["title"].replace(secret, "[redacted]")
                    publish_graph_report(revision=2)

                    session_phases = {
                        phase["id"]: (phase["status"], phase["waits"])
                        for phase in graph_session["progress"]["phases"]
                    }

                    def capture_graph_pair(revision: int, attachments: str) -> tuple[dict[str, Any], dict[str, Any]]:
                        server.clear()
                        result = flush_inbox_outbox(task_pk=t_graph.pk, db_file=db_file)
                        assert result["delivered"] == len(server.requests) == 2, result
                        requests = {r["path"].rsplit("/", 1)[-1]: r for r in server.requests}
                        assert set(requests) == {"session", "final-report"}
                        session = graph_request_body(requests["session"], "session")
                        report = graph_request_body(requests["final-report"], "final-report")
                        assert validate_session_payload(session, secrets=[TOKEN]) == []
                        assert validate_final_report_envelope(report, secrets=[TOKEN]) == []
                        assert (session["final_report_status"], session["final_report_revision"]) == ("ready", revision)
                        assert report["attachments_mode"] == attachments
                        document = report["final_report"]
                        assert (document["task_id"], document["project"], document["revision"]) == (
                            graph_id,
                            proj_a.key,
                            revision,
                        )

                        sections = {section["id"]: section for section in document["sections"]}
                        facts = db.get_final_report_record(t_graph.pk, db_file=db_file)["recorded_facts"]
                        changes = sections["changes"]
                        assert changes["phases"] == facts["phases"]
                        phases_by_id = {phase["id"]: phase for phase in changes["phases"]}
                        assert len(changes["phases"]) == len(phases_by_id)
                        assert {
                            n: (phase["status"], phase["waits"]) for n, phase in phases_by_id.items()
                        } == session_phases
                        assert (phases_by_id[1]["summary"], phases_by_id[1]["commits"]) == (
                            phase_summary,
                            [phase_commit],
                        )
                        assert [(commit["sha"], commit["phase_id"]) for commit in changes["commits"]] == [
                            (phase_commit, 1)
                        ]
                        return session, sections

                    secrets_path.write_bytes(valid_secrets.replace(b"FORCE_COLOR = 1", b"FORCE_COLOR = 2"))
                    closed_session, inline_sections = capture_graph_pair(revision=2, attachments="inline")
                    assert closed_session["seq"] > graph_session["seq"]
                    expected_closed_progress = json.loads(json.dumps(graph_session["progress"]))
                    expected_closed_progress["phases"][0]["summary"] = phase_summary
                    expected_closed_progress["phases"][0]["commits"] = [phase_commit]
                    assert closed_session["progress"] == expected_closed_progress
                    assert inline_sections["integration"]["cleanup_status"] == "pending"
                    inline_shot = inline_sections["screenshots"]["items"][0]
                    assert (inline_shot["status"], inline_shot["data_base64"]) == ("available", PNG_B64)

                    with db.mutate_task_state(t_graph.pk, db_file=db_file) as state:
                        state["finish"]["cleanup_pending"] = ["ignored.tmp"]
                    refresh_final_report_cleanup(t_graph, state, db_file=db_file)
                    secrets_path.write_bytes(valid_secrets.replace(b"FORCE_COLOR = 1", b"FORCE_COLOR = 3"))
                    refreshed_session, refreshed_sections = capture_graph_pair(revision=3, attachments="inline")
                    assert refreshed_session["seq"] > closed_session["seq"]
                    assert refreshed_session["progress"] == expected_closed_progress
                    assert refreshed_sections["changes"] == inline_sections["changes"]
                    assert refreshed_sections["screenshots"] == inline_sections["screenshots"]
                    assert refreshed_sections["integration"]["cleanup_status"] == "pending"
                    assert refreshed_sections["integration"]["cleanup_pending"] == ["ignored.tmp"]

                    cfg["inbox"].update(fields=selected_fields, attachments="none")
                    write_factory_config(fac, cfg)
                    assert db.enqueue_inbox_for_task(t_graph.pk, kind="session", db_file=db_file)
                    assert db.enqueue_inbox_for_task(t_graph.pk, kind="final_report", db_file=db_file)
                    hidden_session, hidden_sections = capture_graph_pair(revision=3, attachments="none")
                    assert hidden_session["seq"] > refreshed_session["seq"]
                    assert "progress" not in hidden_session
                    assert hidden_session["goal"] == "Deliver a branching plan"
                    assert hidden_sections["changes"] == refreshed_sections["changes"]
                    hidden_shot = hidden_sections["screenshots"]["items"][0]
                    assert (hidden_shot["status"], hidden_shot["data_base64"]) == ("unavailable", None)

                    graph_report_path = graph_dir / FINAL_REPORT_FILENAME
                    tampered_report = json.loads(graph_report_path.read_bytes())
                    tampered_report["sections"][2]["phases"][3]["waits"] = [2]
                    graph_report_path.write_text(json.dumps(tampered_report), encoding="utf-8")
                    with db.mutate_task_state(t_graph.pk, db_file=db_file) as state:
                        state["finish"]["cleanup_pending"] = []
                        state["plan"]["phases"][3]["waits"] = [2]
                    outbox_before = db.list_inbox_outbox(task_pk=t_graph.pk, db_file=db_file)
                    refresh_final_report_cleanup(t_graph, state, db_file=db_file)
                    assert db.list_inbox_outbox(task_pk=t_graph.pk, db_file=db_file) == outbox_before
                    assert db.get_final_report_meta(t_graph.pk, db_file=db_file)["revision"] == 3
                    assert json.loads(graph_report_path.read_bytes()) == tampered_report

                    assert db.enqueue_inbox_for_task(t_graph.pk, kind="final_report", db_file=db_file)
                    server.clear()
                    rejected = flush_inbox_outbox(task_pk=t_graph.pk, kind="final_report", db_file=db_file)
                    assert rejected["failed"] == 1 and server.requests == [], rejected
                    assert "sections[2].phases" in rejected["results"][0]["error"]

                    request_final_report_generation(t_graph, state, db_file=db_file)
                    pending_report = json.loads(graph_report_path.read_bytes())
                    facts = pending_report["recorded_facts"]
                    assert pending_report["status"] == "pending" and pending_report["revision"] == 4
                    assert facts["phases"][3]["waits"] == [2, 3]
                    assert facts["integration"]["cleanup_status"] == "completed"
                    assert facts["integration"]["cleanup_pending"] == []
                finally:
                    stop_daemon()
                    server.stop()
                    redirect_sink.stop()
        finally:
            if old_state_dir is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_state_dir
            if old_disable_wake is None:
                os.environ.pop("RUNWELD_DISABLE_INBOX_WAKE", None)
            else:
                os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = old_disable_wake

    def test_inbox_ingest_v1_contract_session_title_delivery(self) -> None:
        old_state_dir = os.environ.get("RUNWELD_STATE_DIR")
        old_disable_wake = os.environ.get("RUNWELD_DISABLE_INBOX_WAKE")
        server = MockInboxServer()
        server.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state_dir = tmp_path / "state"
                os.environ["RUNWELD_STATE_DIR"] = str(state_dir)
                os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
                db_file = state_dir / "runweld.db"

                fac_root = state_dir / "factories" / "personal"
                fac_root.mkdir(parents=True, exist_ok=True)
                fac = db.register_factory("personal", fac_root, db_file=db_file)
                write_factory_config(
                    fac,
                    {
                        "name": "personal",
                        "inbox": {
                            "enabled": True,
                            "url": server.url,
                            "recipient": "oleg",
                            "attachments": "inline",
                        },
                    },
                )
                write_factory_inbox_secret(fac, TOKEN)

                checkout = tmp_path / "repo"
                checkout.mkdir()
                proj = db.register_project(fac.name, "app", checkout, db_file=db_file)
                write_project_file(proj, {"slug": "app"})

                task_dir = state_dir / "tasks" / "personal" / "app" / "2026-12-23-title-delivery"
                wt = tmp_path / "wt-title"
                task_dir.mkdir(parents=True, exist_ok=True)
                wt.mkdir(parents=True, exist_ok=True)

                st = make_task_state(
                    "title-delivery",
                    "2026-12-23-title-delivery",
                    f"Short title line for {checkout}\nSecond paragraph with full goal details.",
                    wt,
                )
                tref = db.insert_task(
                    proj,
                    task_id="title-delivery",
                    folder="2026-12-23-title-delivery",
                    task_dir=task_dir,
                    worktree=wt,
                    state=st,
                    db_file=db_file,
                )

                # Default [inbox].fields includes sanitized title
                res = flush_inbox_outbox(task_pk=tref.pk, kind="session", db_file=db_file)
                self.assertEqual(res["delivered"], 1, res)
                self.assertEqual(len(server.requests), 1)
                body = server.requests[0]["body"]
                self.assertIn("title", body)
                self.assertNotIn(str(checkout), body["title"])
                self.assertLessEqual(len(body["title"]), 100)
                self.assertNotIn("\n", body["title"])

                # Restricted [inbox].fields without `title` omits it
                cfg = read_factory_config(fac)
                cfg["inbox"]["fields"] = ["goal", "summary"]
                write_factory_config(fac, cfg)
                server.clear()
                assert db.enqueue_inbox_for_task(tref.pk, kind="session", db_file=db_file)
                res2 = flush_inbox_outbox(task_pk=tref.pk, kind="session", db_file=db_file)
                self.assertEqual(res2["delivered"], 1, res2)
                self.assertEqual(len(server.requests), 1)
                body2 = server.requests[0]["body"]
                self.assertNotIn("title", body2)
                self.assertIn("goal", body2)
        finally:
            server.stop()
            if old_state_dir is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_state_dir
            if old_disable_wake is None:
                os.environ.pop("RUNWELD_DISABLE_INBOX_WAKE", None)
            else:
                os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = old_disable_wake

    def test_inbox_staged_session_assembly_and_attachments(self) -> None:
        old_state_dir = os.environ.get("RUNWELD_STATE_DIR")
        old_disable_wake = os.environ.get("RUNWELD_DISABLE_INBOX_WAKE")
        server = MockInboxServer()
        server.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state_dir = tmp_path / "state"
                os.environ["RUNWELD_STATE_DIR"] = str(state_dir)
                os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
                db_file = state_dir / "runweld.db"

                fac_root = state_dir / "factories" / "personal"
                fac_root.mkdir(parents=True, exist_ok=True)
                fac = db.register_factory("personal", fac_root, db_file=db_file)
                write_factory_config(
                    fac,
                    {
                        "name": "personal",
                        "pipeline": {"max_auto_rounds": 2},
                        "inbox": {
                            "enabled": True,
                            "url": server.url,
                            "recipient": "oleg",
                            "attachments": "inline",
                        },
                    },
                )
                write_factory_inbox_secret(fac, TOKEN)

                # Real git repo so commit diff extraction runs end-to-end
                repo = tmp_path / "repo"
                repo.mkdir()
                git_env = {
                    **os.environ,
                    "GIT_AUTHOR_NAME": "Tester",
                    "GIT_AUTHOR_EMAIL": "tester@example.com",
                    "GIT_COMMITTER_NAME": "Tester",
                    "GIT_COMMITTER_EMAIL": "tester@example.com",
                }
                subprocess.run(["git", "init", "-b", "main"], cwd=repo, env=git_env, check=True, stdout=subprocess.DEVNULL)
                (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
                subprocess.run(["git", "add", "app.py"], cwd=repo, env=git_env, check=True)
                subprocess.run(["git", "commit", "-m", "init"], cwd=repo, env=git_env, check=True, stdout=subprocess.DEVNULL)
                base_sha = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=repo, env=git_env, check=True, capture_output=True, text=True
                ).stdout.strip()

                proj = db.register_project(fac.name, "app", repo, db_file=db_file)
                write_project_file(proj, {"slug": "app"})
                local_secret = "super_local_secret_xyz987"
                write_local_secrets(proj, env={"API_KEY": local_secret})

                wt = tmp_path / "wt-staged"
                subprocess.run(
                    ["git", "worktree", "add", "-b", "runweld/staged-task", str(wt), "main"],
                    cwd=repo,
                    env=git_env,
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                (wt / "app.py").write_text(f"VALUE = 2  # {local_secret}\n", encoding="utf-8")
                subprocess.run(["git", "add", "app.py"], cwd=wt, env=git_env, check=True)
                subprocess.run(
                    ["git", "commit", "-m", f"feat: update {wt}/app.py"],
                    cwd=wt,
                    env=git_env,
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
                commit_sha = subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=wt, env=git_env, check=True, capture_output=True, text=True
                ).stdout.strip()

                task_dir = proj.tasks_root / "2026-12-26-staged-task"
                task_dir.mkdir(parents=True, exist_ok=True)
                (task_dir / "artifacts" / "prototypes").mkdir(parents=True, exist_ok=True)
                (task_dir / "artifacts" / "prototypes" / "proto.png").write_bytes(PNG_1X1)
                (task_dir / "artifacts" / "final" / commit_sha).mkdir(parents=True, exist_ok=True)
                (task_dir / "artifacts" / "final" / commit_sha / "final.png").write_bytes(PNG_1X1)
                (task_dir / "spec.md").write_text(
                    f"""# Staged Session Spec

## Why
Deliver staged fields without leaking {wt} or {local_secret}.

## Spec

+ inbox#new-rule
New rule body referencing {wt}/app.py.
Why: Needed for tests.
Done: Works.

~ inbox#updated-rule
Updated rule body with {local_secret}.
Why: Keep updated.

- inbox#removed-rule
Why: Deprecated.
""",
                    encoding="utf-8",
                )

                run_cfg = {
                    "profile": "fast",
                    "tiers": {
                        "primary": {"provider": "agy", "model": "gemini-4-neon", "effort": "high"},
                        "secondary": {"provider": "agy", "model": "gemini-4-neon", "effort": "medium"},
                    },
                    "checks": {
                        "full": ["scripts/check"],
                        "required": ["scripts/check", "scripts/test test/inbox/test_inbox_delivery.py"],
                    },
                    "finish": {"how": "ff-only", "target": "main"},
                }
                st = initial_task_state(
                    task_id="staged-task",
                    folder="2026-12-26-staged-task",
                    goal="Verify staged Session assembly",
                    bug=False,
                    branch="runweld/staged-task",
                    base=base_sha,
                    worktree=str(wt),
                    run_config=run_cfg,
                )
                st["discovery"]["clarify"]["questions"] = [
                    {"question": f"Use {wt}/config?", "context": "Need target path", "options": ["A", "B"]}
                ]
                st["discovery"]["clarify"]["qa"] = [
                    {"question": "Earlier question?", "answer": f"Answered without {local_secret}"}
                ]
                st["discovery"]["prototype"]["questions"] = ["Keep mobile layout?"]
                st["discovery"]["prototype"]["qa"] = [{"question": "Theme?", "answer": "Dark"}]
                st["plan"]["questions"] = ["Split phase 2?"]
                st["plan"]["qa"] = [{"question": "Scope?", "answer": "Session v1 only"}]
                st["plan"]["phases"] = [
                    {
                        "n": 1,
                        "title": "Build core",
                        "status": "done",
                        "waits": [],
                        "report": {"became": f"Finished {wt}/app.py", "commits": [commit_sha]},
                    },
                    {
                        "n": 2,
                        "title": "Verify",
                        "status": "in progress",
                        "waits": [1],
                    },
                ]
                st["plan"]["done_cases"] = [{"n": 1, "text": "Renders staged screens"}]
                st["decisions"] = [
                    {"question": "Keep v1?", "answer": "Yes", "why": "Backward compatibility", "source": "human"}
                ]
                st["rounds"] = [
                    {
                        "n": 1,
                        "kind": "review",
                        "status": "done",
                        "report": {"became": f"Fixed {wt}/app.py with {local_secret}"},
                    }
                ]
                st["review"]["cycles"] = [
                    {
                        "id": 1,
                        "round": 1,
                        "head": commit_sha,
                        "checks": [
                            {"cmd": "scripts/check", "head": commit_sha, "exit_code": 0},
                            {"cmd": "scripts/test test/inbox/test_inbox_delivery.py", "head": commit_sha, "exit_code": 0},
                        ],
                        "results": [
                            {"case": 1, "head": commit_sha, "cycle": 1, "outcome": "passed", "detail": "All good"}
                        ],
                    }
                ]
                st["judge"]["auto_rounds_extra"] = 1

                tref = db.insert_task(
                    proj,
                    task_id="staged-task",
                    folder="2026-12-26-staged-task",
                    task_dir=task_dir,
                    worktree=wt,
                    state=st,
                    db_file=db_file,
                )

                def flush_session() -> dict[str, Any]:
                    server.clear()
                    assert db.enqueue_inbox_for_task(tref.pk, kind="session", force=True, db_file=db_file)
                    res = flush_inbox_outbox(task_pk=tref.pk, kind="session", db_file=db_file)
                    self.assertEqual(res["delivered"], 1, res)
                    self.assertEqual(len(server.requests), 1)
                    body = server.requests[0]["body"]
                    self.assertEqual(validate_session_payload(body, secrets=[TOKEN, local_secret]), [])
                    wire = json.dumps(body)
                    self.assertNotIn(str(tmp_path), wire)
                    self.assertNotIn(TOKEN, wire)
                    self.assertNotIn(local_secret, wire)
                    return body

                # 1. clarify (feature): qa waiting-first then answered; later-stage fields are null
                s_clarify = flush_session()
                self.assertEqual(s_clarify["attachments_mode"], "inline")
                self.assertEqual([item["status"] for item in s_clarify["qa"]], ["waiting", "answered"])
                self.assertIn("Options: A, B", s_clarify["qa"][0]["body"])
                self.assertIsNone(s_clarify["spec"])
                self.assertIsNone(s_clarify["run_config"])
                self.assertIsNone(s_clarify["commits"])
                self.assertIsNone(s_clarify["checks"])
                self.assertIsNone(s_clarify["screenshots"])

                # 1b. clarify (bug task) reads discovery.bug bucket
                with db.mutate_task_state(tref.pk, db_file=db_file) as m:
                    m["bug"] = True
                    m["discovery"]["bug"]["questions"] = ["Does repro fail on main?"]
                    m["discovery"]["bug"]["qa"] = [{"question": "Logs?", "answer": "Attached"}]
                s_bug = flush_session()
                self.assertEqual(
                    s_bug["qa"],
                    [
                        {"question": "Does repro fail on main?", "status": "waiting", "body": None},
                        {"question": "Logs?", "status": "answered", "body": "Attached"},
                    ],
                )

                # 2. prototype: qa + prototype-only screenshots (no final screenshot)
                with db.mutate_task_state(tref.pk, db_file=db_file) as m:
                    m["bug"] = False
                    m["stage"] = "prototype"
                s_proto = flush_session()
                self.assertEqual([item["status"] for item in s_proto["qa"]], ["waiting", "answered"])
                self.assertIsNone(s_proto["spec"])
                self.assertIsNone(s_proto["run_config"])
                self.assertIsNone(s_proto["commits"])
                self.assertIsNone(s_proto["checks"])
                self.assertIsNotNone(s_proto["screenshots"])
                proto_items = s_proto["screenshots"]["items"]
                self.assertEqual(len(proto_items), 1)
                self.assertEqual(proto_items[0]["kind"], "prototype")
                self.assertEqual(proto_items[0]["status"], "available")
                self.assertEqual(proto_items[0]["data_base64"], PNG_B64)
                self.assertNotIn("data_bytes", proto_items[0])

                # 3. plan: qa + spec + run_config; no commits/checks/screenshots
                with db.mutate_task_state(tref.pk, db_file=db_file) as m:
                    m["stage"] = "plan"
                s_plan = flush_session()
                self.assertEqual([item["status"] for item in s_plan["qa"]], ["waiting", "answered"])
                self.assertEqual(
                    [(e["name"], e["kind"]) for e in s_plan["spec"]],
                    [
                        ("inbox#new-rule", "new"),
                        ("inbox#updated-rule", "updated"),
                        ("inbox#removed-rule", "removed"),
                    ],
                )
                self.assertEqual(s_plan["run_config"]["profile"], "fast")
                self.assertEqual(s_plan["run_config"]["build"], "agy / gemini-4-neon / medium")
                self.assertEqual(
                    s_plan["run_config"]["review"],
                    "full: agy / gemini-4-neon / high; delta: agy / gemini-4-neon / medium",
                )
                self.assertEqual(s_plan["run_config"]["judge"], "agy / gemini-4-neon / high")
                self.assertEqual(s_plan["run_config"]["integration"], "ff-only -> main")
                self.assertEqual(s_plan["run_config"]["max_rounds"], 3)
                self.assertIsNone(s_plan["commits"])
                self.assertIsNone(s_plan["checks"])
                self.assertIsNone(s_plan["screenshots"])

                # 4. build without blocker: qa is None, progress has summary/commits/round_items
                with db.mutate_task_state(tref.pk, db_file=db_file) as m:
                    m["stage"] = "build"
                s_build = flush_session()
                self.assertIsNone(s_build["qa"])
                self.assertIsNotNone(s_build["spec"])
                self.assertIsNotNone(s_build["run_config"])
                self.assertIsNone(s_build["commits"])
                self.assertIsNone(s_build["checks"])
                self.assertIsNone(s_build["screenshots"])
                self.assertEqual(s_build["progress"]["rounds"], 1)
                self.assertEqual(len(s_build["progress"]["round_items"]), 1)
                self.assertEqual(
                    s_build["progress"]["round_items"][0]["summary"],
                    "Fixed app.py with [redacted]",
                )
                self.assertEqual(s_build["progress"]["phases"][0]["commits"], [commit_sha])
                self.assertIn("app.py", s_build["progress"]["phases"][0]["summary"])

                # 4b. build with build_blocker: qa has waiting blocker first, then decisions; questions preserved
                with db.mutate_task_state(tref.pk, db_file=db_file) as m:
                    m["build_blocker"] = {"reason": "question", "question": "Allow fallback mode?"}
                s_blocker = flush_session()
                self.assertEqual(s_blocker["questions"], ["Allow fallback mode?"])
                self.assertEqual([item["status"] for item in s_blocker["qa"]], ["waiting", "answered"])
                self.assertEqual(s_blocker["qa"][0]["question"], "Allow fallback mode?")
                self.assertEqual(s_blocker["qa"][1]["question"], "Keep v1?")

                # 5. judge with unanswered pending_question: qa has waiting judge question first, then decisions
                with db.mutate_task_state(tref.pk, db_file=db_file) as m:
                    m["build_blocker"] = None
                    m["stage"] = "judge"
                    m["judge"]["pending_question"] = {
                        "text": "Accept minor deviation?",
                        "asked_at": "2026-12-26T10:00:00Z",
                        "answer": None,
                        "answered_at": None,
                    }
                s_judge = flush_session()
                self.assertEqual([item["status"] for item in s_judge["qa"]], ["waiting", "answered"])
                self.assertEqual(s_judge["qa"][0]["question"], "Accept minor deviation?")
                self.assertEqual(s_judge["qa"][1]["question"], "Keep v1?")

                # 6. human-gate (attachments = inline): commits with diffs, checks, both prototype & final screenshots
                with db.mutate_task_state(tref.pk, db_file=db_file) as m:
                    m["judge"]["pending_question"] = None
                    m["stage"] = "human-gate"
                    m["plan"]["phases"][1]["status"] = "done"
                s_hg = flush_session()
                self.assertIsNone(s_hg["qa"])
                self.assertEqual(len(s_hg["commits"]), 1)
                self.assertEqual(s_hg["commits"][0]["sha"], commit_sha)
                self.assertEqual(s_hg["commits"][0]["files"][0]["path"], "app.py")
                self.assertIn("+VALUE = 2", s_hg["commits"][0]["files"][0]["patch"])
                self.assertEqual(len(s_hg["checks"]["commands"]), 2)
                self.assertEqual(s_hg["checks"]["done_cases"][0]["status"], "passed")
                hg_kinds = {item["kind"] for item in s_hg["screenshots"]["items"]}
                self.assertEqual(hg_kinds, {"prototype", "final"})
                self.assertTrue(all(item["status"] == "available" for item in s_hg["screenshots"]["items"]))

                # 6b. human-gate (attachments = none): strips screenshot bytes, keeps commit diffs
                cfg = read_factory_config(fac)
                cfg["inbox"]["attachments"] = "none"
                write_factory_config(fac, cfg)
                s_hg_none = flush_session()
                self.assertEqual(s_hg_none["attachments_mode"], "none")
                self.assertIn("+VALUE = 2", s_hg_none["commits"][0]["files"][0]["patch"])
                self.assertTrue(all(item["status"] == "unavailable" for item in s_hg_none["screenshots"]["items"]))
                self.assertTrue(all(item["data_base64"] is None for item in s_hg_none["screenshots"]["items"]))

                # 7. finish before Final Report ready (with worktree removed): falls back to frozen recorded_facts
                cfg["inbox"]["attachments"] = "inline"
                write_factory_config(fac, cfg)
                with db.mutate_task_state(tref.pk, db_file=db_file) as m:
                    m["stage"] = "finish"
                    m["status"] = "merged"
                    m["finish"]["merged_commit"] = commit_sha
                live_state = db.load_task_state(tref.pk, db_file=db_file)
                frozen_facts = build_recorded_facts(tref, live_state)
                publish_final_report_document(
                    tref,
                    status="pending",
                    revision=1,
                    recorded_facts=frozen_facts,
                    candidates=[],
                    narrative=None,
                    mode=None,
                    generated_at=None,
                    db_file=db_file,
                )
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(wt)],
                    cwd=repo,
                    env=git_env,
                    check=True,
                )
                self.assertFalse(wt.exists())

                s_fin_pending = flush_session()
                self.assertEqual(s_fin_pending["final_report_status"], "pending")
                self.assertIsNone(s_fin_pending["screenshots"])
                self.assertEqual(len(s_fin_pending["commits"]), 1)
                self.assertIn("+VALUE = 2", s_fin_pending["commits"][0]["files"][0]["patch"])
                self.assertEqual(len(s_fin_pending["checks"]["commands"]), 2)

                # 7b. finish once Final Report is ready: commits, checks, screenshots are all None
                publish_final_report_document(
                    tref,
                    status="ready",
                    revision=2,
                    recorded_facts=frozen_facts,
                    candidates=[],
                    narrative={**make_narrative(), "screenshots": []},
                    mode="agent",
                    generated_at="2026-12-26T10:15:00Z",
                    db_file=db_file,
                )
                s_fin_ready = flush_session()
                self.assertEqual(s_fin_ready["final_report_status"], "ready")
                self.assertIsNone(s_fin_ready["commits"])
                self.assertIsNone(s_fin_ready["checks"])
                self.assertIsNone(s_fin_ready["screenshots"])

                # 8. [inbox].fields filtering omits excluded staged fields cleanly
                cfg["inbox"]["fields"] = ["title", "goal", "summary"]
                write_factory_config(fac, cfg)
                s_filtered = flush_session()
                for omitted in ("qa", "spec", "run_config", "commits", "checks", "screenshots", "progress"):
                    self.assertNotIn(omitted, s_filtered)
        finally:
            server.stop()
            if old_state_dir is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_state_dir
            if old_disable_wake is None:
                os.environ.pop("RUNWELD_DISABLE_INBOX_WAKE", None)
            else:
                os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = old_disable_wake


if __name__ == "__main__":
    unittest.main()
