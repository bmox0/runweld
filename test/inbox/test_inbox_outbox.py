"""Phase 2: Durable SQLite inbox_outbox, atomic enqueue hooks, coalescing, claiming, and outcomes."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from runweld.core.final_report import FINAL_REPORT_FILENAME
from runweld.core.schema import initial_task_state
from runweld.factory.config import write_factory_config, write_project_file
from runweld.state import db
from runweld.workflow.final_report import (
    publish_final_report_document,
    refresh_final_report_cleanup,
)


def make_task_state(task_id: str, folder: str, goal: str, worktree: Path) -> dict:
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


def make_recorded_facts(*, cleanup_status: str = "pending", cleanup_pending: list[str] | None = None) -> dict:
    return {
        "title": "Test inbox outbox hooks",
        "goal": "Test inbox outbox hooks",
        "phases": [],
        "commits": [
            {
                "sha": "abcdef1234567890abcdef1234567890abcdef12",
                "subject": "feat: add outbox hook",
                "phase_id": 1,
                "round_id": None,
                "files": [
                    {
                        "path": "outbox.py",
                        "old_path": None,
                        "status": "added",
                        "additions": 1,
                        "deletions": 0,
                        "binary": False,
                        "patch": "diff --git a/outbox.py b/outbox.py\n--- /dev/null\n+++ b/outbox.py\n@@ -0,0 +1 @@\n+pass\n",
                    }
                ],
            }
        ],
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


def make_narrative() -> dict:
    return {
        "summary": "Verified atomic outbox enqueue hooks.",
        "scope_note": None,
        "changes_narrative": "Added SQLite inbox_outbox table and repository.",
        "screenshots": [],
        "screenshots_note": "No screenshots captured.",
        "decisions_and_rounds_narrative": "No follow-up rounds.",
        "limitations_summary": "None.",
        "caveats": [],
    }


class TestRunweldInboxOutbox(unittest.TestCase):
    def test_inbox_outbox_hooks_coalescing_claiming_and_outcomes(self) -> None:
        old_state_dir = os.environ.get("RUNWELD_STATE_DIR")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                state_dir = tmp_path / "state"
                os.environ["RUNWELD_STATE_DIR"] = str(state_dir)
                db_file = state_dir / "runweld.db"

                # Reset any prior wake flag
                db.consume_inbox_wake_needed()

                # 1. Disabled factory (no [inbox]) -> zero outbox rows and no wake
                fac_off_root = state_dir / "factories" / "disabled-fac"
                fac_off_root.mkdir(parents=True, exist_ok=True)
                fac_off = db.register_factory("disabled-fac", fac_off_root, db_file=db_file)
                write_factory_config(
                    fac_off,
                    {
                        "name": "disabled-fac",
                    },
                )
                proj_off_checkout = tmp_path / "repo-off"
                proj_off_checkout.mkdir()
                proj_off = db.register_project(fac_off.name, "app-off", proj_off_checkout, db_file=db_file)
                write_project_file(proj_off, {"slug": "app-off"})

                t_off_dir = proj_off.tasks_root / "2026-12-18-off-task"
                t_off_dir.mkdir(parents=True, exist_ok=True)
                t_off = db.insert_task(
                    proj_off,
                    task_id="off-task",
                    folder="2026-12-18-off-task",
                    task_dir=t_off_dir,
                    worktree=proj_off.trees_root / "off-task",
                    state=make_task_state(
                        "off-task",
                        "2026-12-18-off-task",
                        "Goal off",
                        proj_off.trees_root / "off-task",
                    ),
                    db_file=db_file,
                )
                with db.mutate_task_state(t_off.pk, db_file=db_file) as st:
                    st["stage"] = "plan"
                db.upsert_final_report_record(
                    t_off.pk,
                    status="ready",
                    revision=1,
                    mode="deterministic",
                    generated_at="2026-12-18T10:00:00Z",
                    recorded_facts=make_recorded_facts(),
                    db_file=db_file,
                )

                assert db.list_inbox_outbox(db_file=db_file) == []
                assert db.consume_inbox_wake_needed() is False
                assert db.summarize_inbox_outbox(db_file=db_file) == {
                    "total": 0,
                    "pending": 0,
                    "due": 0,
                    "delivered": 0,
                    "paused": 0,
                    "failed": 0,
                }

                # 2. Enabled factory with two projects (proj_a enabled, proj_b opted out)
                fac_on_root = state_dir / "factories" / "personal"
                fac_on_root.mkdir(parents=True, exist_ok=True)
                fac_on = db.register_factory("personal", fac_on_root, db_file=db_file)
                write_factory_config(
                    fac_on,
                    {
                        "name": "personal",
                        "inbox": {
                            "enabled": True,
                            "url": "http://127.0.0.1:9911",
                            "recipient": "oleg",
                            "fields": ["goal", "summary"],
                            "attachments": "inline",
                        },
                    },
                )
                proj_a_checkout = tmp_path / "repo-a"
                proj_b_checkout = tmp_path / "repo-b"
                proj_a_checkout.mkdir()
                proj_b_checkout.mkdir()
                proj_a = db.register_project(fac_on.name, "app-a", proj_a_checkout, db_file=db_file)
                proj_b = db.register_project(fac_on.name, "app-b", proj_b_checkout, db_file=db_file)
                write_project_file(proj_a, {"slug": "app-a"})
                write_project_file(proj_b, {"slug": "app-b", "inbox": {"enabled": False}})

                # Opted-out project B enqueues nothing
                t_b_dir = proj_b.tasks_root / "2026-12-18-task-b"
                t_b_dir.mkdir(parents=True, exist_ok=True)
                t_b = db.insert_task(
                    proj_b,
                    task_id="task-b",
                    folder="2026-12-18-task-b",
                    task_dir=t_b_dir,
                    worktree=proj_b.trees_root / "task-b",
                    state=make_task_state(
                        "task-b",
                        "2026-12-18-task-b",
                        "Opted out task",
                        proj_b.trees_root / "task-b",
                    ),
                    db_file=db_file,
                )
                with db.mutate_task_state(t_b.pk, db_file=db_file) as st:
                    st["stage"] = "build"
                db.upsert_final_report_record(
                    t_b.pk,
                    status="ready",
                    revision=1,
                    mode="deterministic",
                    generated_at="2026-12-18T10:00:00Z",
                    recorded_facts=make_recorded_facts(),
                    db_file=db_file,
                )
                assert db.list_inbox_outbox(task_pk=t_b.pk, db_file=db_file) == []
                assert db.consume_inbox_wake_needed() is False

                # Enabled project A: insert_task enqueues session seq=1 and sets wake flag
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
                        "Enabled task",
                        proj_a.trees_root / "task-a",
                    ),
                    db_file=db_file,
                )
                assert db.consume_inbox_wake_needed() is True
                assert db.consume_inbox_wake_needed() is False

                rows = db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file)
                assert len(rows) == 1
                assert rows[0]["kind"] == "session"
                assert rows[0]["status"] == "pending"
                assert rows[0]["seq"] == 1
                assert rows[0]["delivered_seq"] == 0
                assert rows[0]["factory"] == "personal"
                assert rows[0]["project"] == "personal/app-a"
                assert rows[0]["task_id"] == "task-a"
                assert "factory_path" not in rows[0]

                # Coalescing multiple mutate_task_state calls
                with db.mutate_task_state(t_a.pk, db_file=db_file) as st:
                    st["stage"] = "plan"
                with db.mutate_task_state(t_a.pk, db_file=db_file) as st:
                    st["stage"] = "build"
                assert db.consume_inbox_wake_needed() is True
                rows = db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file)
                assert len(rows) == 1
                assert rows[0]["seq"] == 3

                # Rolled-back mutation must NOT increment seq or set wake flag
                try:
                    with db.mutate_task_state(t_a.pk, db_file=db_file) as st:
                        st["stage"] = "review"
                        raise RuntimeError("simulated rollback")
                except RuntimeError:
                    pass
                assert db.consume_inbox_wake_needed() is False
                rows = db.list_inbox_outbox(task_pk=t_a.pk, db_file=db_file)
                assert rows[0]["seq"] == 3

                # 3. Final report hooks: pending/running/failed do NOT enqueue final_report; ready DOES
                for non_ready in ("pending", "running", "failed"):
                    db.upsert_final_report_record(
                        t_a.pk,
                        status=non_ready,
                        revision=1,
                        recorded_facts=make_recorded_facts(),
                        db_file=db_file,
                    )
                assert db.list_inbox_outbox(task_pk=t_a.pk, kind="final_report", db_file=db_file) == []
                assert db.consume_inbox_wake_needed() is False

                # Refreshing a pending report must NOT enqueue final_report
                refreshed_pending = refresh_final_report_cleanup(
                    t_a,
                    {"status": "merged", "finish": {"cleanup_pending": []}},
                    db_file=db_file,
                )
                assert refreshed_pending is not None
                assert db.list_inbox_outbox(task_pk=t_a.pk, kind="final_report", db_file=db_file) == []

                # Publishing a ready report atomically enqueues final_report (and coalesces session)
                publish_final_report_document(
                    t_a,
                    status="ready",
                    revision=2,
                    recorded_facts=make_recorded_facts(cleanup_status="pending", cleanup_pending=["worktree"]),
                    candidates=[],
                    narrative=make_narrative(),
                    mode="agent",
                    generated_at="2026-12-18T10:05:00Z",
                    db_file=db_file,
                )
                assert (t_a.task_dir / FINAL_REPORT_FILENAME).is_file()
                assert db.consume_inbox_wake_needed() is True
                fr_rows = db.list_inbox_outbox(task_pk=t_a.pk, kind="final_report", db_file=db_file)
                assert len(fr_rows) == 1
                assert fr_rows[0]["seq"] == 1
                assert fr_rows[0]["status"] == "pending"

                # Cleanup refresh on a ready report preserves generated_at and bumps final_report seq
                refreshed_ready = refresh_final_report_cleanup(
                    t_a,
                    {"status": "merged", "finish": {"cleanup_pending": []}},
                    db_file=db_file,
                )
                assert refreshed_ready is not None
                assert refreshed_ready["revision"] == 3
                assert refreshed_ready["generated_at"] == "2026-12-18T10:05:00Z"
                assert db.consume_inbox_wake_needed() is True
                fr_rows = db.list_inbox_outbox(task_pk=t_a.pk, kind="final_report", db_file=db_file)
                assert len(fr_rows) == 1
                assert fr_rows[0]["seq"] == 2

                # 4. Claiming, lease exclusivity, and in-flight mutation race
                # Set explicit next_attempt_at to a deterministic baseline via reset
                reset_count = db.reset_inbox_outbox_backoff(
                    task_pk=t_a.pk,
                    now="2026-12-18T11:00:00Z",
                    db_file=db_file,
                )
                assert reset_count == 2
                assert db.consume_inbox_wake_needed() is True

                claimed = db.claim_due_inbox_items(
                    limit=10,
                    now="2026-12-18T11:00:00Z",
                    lease_seconds=30,
                    db_file=db_file,
                )
                assert [c["kind"] for c in claimed] == ["session", "final_report"]
                sess_seq = claimed[0]["seq"]
                fr_seq = claimed[1]["seq"]

                # Immediate re-claim returns empty while leased
                assert db.claim_due_inbox_items(limit=10, now="2026-12-18T11:00:10Z", db_file=db_file) == []

                # Mutate task while session delivery is in-flight
                with db.mutate_task_state(t_a.pk, db_file=db_file) as st:
                    st["stage"] = "review"
                db.consume_inbox_wake_needed()

                # Complete the stale in-flight session delivery -> must stay pending because seq advanced!
                rec_stale = db.record_inbox_delivery_success(
                    t_a.pk,
                    "session",
                    delivered_seq=sess_seq,
                    http_status=200,
                    notify_key="notify-sess-old",
                    now="2026-12-18T11:00:05Z",
                    db_file=db_file,
                )
                assert rec_stale is not None
                assert rec_stale["status"] == "pending"
                assert rec_stale["delivered_seq"] == sess_seq
                assert rec_stale["seq"] == sess_seq + 1
                assert rec_stale["last_notify_key"] == "notify-sess-old"

                # Complete the up-to-date final_report delivery -> transitions to delivered
                rec_fr = db.record_inbox_delivery_success(
                    t_a.pk,
                    "final_report",
                    delivered_seq=fr_seq,
                    http_status=204,
                    notify_key="final_report:personal/app-a:2026-12-18-task-a:2026-12-18T10:05:00Z",
                    now="2026-12-18T11:00:06Z",
                    db_file=db_file,
                )
                assert rec_fr is not None
                assert rec_fr["status"] == "delivered"
                assert rec_fr["delivered_seq"] == fr_seq
                assert rec_fr["last_http_status"] == 204

                # 5. Retry backoff + secret redaction
                rec_retry = db.record_inbox_delivery_retry(
                    t_a.pk,
                    "session",
                    error_code="http_503",
                    error="HTTP 503 with Authorization: Bearer super-secret-token-999999",
                    next_attempt_at="2026-12-18T11:05:00Z",
                    http_status=503,
                    now="2026-12-18T11:00:15Z",
                    db_file=db_file,
                )
                assert rec_retry is not None
                assert rec_retry["status"] == "pending"
                assert rec_retry["attempts"] == 1
                assert rec_retry["last_http_status"] == 503
                assert "super-secret-token-999999" not in rec_retry["last_error"]
                assert "[redacted]" in rec_retry["last_error"]

                # Not due before 11:05:00Z, due at 11:05:00Z
                assert db.claim_due_inbox_items(now="2026-12-18T11:04:59Z", db_file=db_file) == []
                due_at_5 = db.claim_due_inbox_items(now="2026-12-18T11:05:00Z", lease_seconds=0, db_file=db_file)
                assert len(due_at_5) == 1 and due_at_5[0]["kind"] == "session"

                # 6. Paused & Failed outcomes + summary counts + reset_inbox_outbox_backoff
                rec_paused = db.record_inbox_delivery_paused(
                    t_a.pk,
                    "session",
                    error_code="missing_token",
                    error="local token missing for personal",
                    now="2026-12-18T11:05:01Z",
                    db_file=db_file,
                )
                assert rec_paused is not None and rec_paused["status"] == "paused"
                assert db.claim_due_inbox_items(now="2026-12-18T12:00:00Z", db_file=db_file) == []

                summary = db.summarize_inbox_outbox(factory_name="personal", now="2026-12-18T12:00:00Z", db_file=db_file)
                assert summary == {
                    "total": 2,
                    "pending": 0,
                    "due": 0,
                    "delivered": 1,
                    "paused": 1,
                    "failed": 0,
                }

                rec_failed = db.record_inbox_delivery_failure(
                    t_a.pk,
                    "session",
                    error_code="http_400",
                    error="HTTP 400 bad schema",
                    http_status=400,
                    now="2026-12-18T11:05:02Z",
                    db_file=db_file,
                )
                assert rec_failed is not None and rec_failed["status"] == "failed"
                summary2 = db.summarize_inbox_outbox(project_id=proj_a.id, now="2026-12-18T12:00:00Z", db_file=db_file)
                assert summary2["failed"] == 1 and summary2["delivered"] == 1

                # Resetting backoff revives failed/paused rows without touching delivered rows
                revived = db.reset_inbox_outbox_backoff(
                    factory_name="personal",
                    now="2026-12-18T11:10:00Z",
                    db_file=db_file,
                )
                assert revived == 1
                assert db.consume_inbox_wake_needed() is True
                summary3 = db.summarize_inbox_outbox(factory_name="personal", now="2026-12-18T11:10:00Z", db_file=db_file)
                assert summary3 == {
                    "total": 2,
                    "pending": 1,
                    "due": 1,
                    "delivered": 1,
                    "paused": 0,
                    "failed": 0,
                }

                # 6b. D6: Stale attempted_seq on failure/paused must NOT overwrite newer pending seq
                cur_sess = db.list_inbox_outbox(task_pk=t_a.pk, kind="session", db_file=db_file)[0]
                old_seq = int(cur_sess["seq"])
                # Simulate a newer mutation arriving while old_seq was in-flight
                assert (
                    db.enqueue_inbox_for_task(t_a.pk, kind="session", now="2026-12-18T11:10:05Z", force=True, db_file=db_file)
                    is True
                )
                bumped = db.list_inbox_outbox(task_pk=t_a.pk, kind="session", db_file=db_file)[0]
                assert bumped["seq"] == old_seq + 1
                assert bumped["status"] == "pending"

                stale_fail = db.record_inbox_delivery_failure(
                    t_a.pk,
                    "session",
                    error_code="http_400",
                    error="stale permanent 400",
                    http_status=400,
                    attempted_seq=old_seq,
                    now="2026-12-18T11:10:06Z",
                    db_file=db_file,
                )
                assert stale_fail is not None
                assert stale_fail["status"] == "pending", f"stale failure must keep pending: {stale_fail}"
                assert stale_fail["next_attempt_at"] <= "2026-12-18T11:10:06Z"

                stale_pause = db.record_inbox_delivery_paused(
                    t_a.pk,
                    "session",
                    error_code="http_401",
                    error="stale auth 401",
                    http_status=401,
                    attempted_seq=old_seq,
                    now="2026-12-18T11:10:07Z",
                    db_file=db_file,
                )
                assert stale_pause is not None
                assert stale_pause["status"] == "pending", f"stale pause must keep pending: {stale_pause}"
                assert stale_pause["next_attempt_at"] <= "2026-12-18T11:10:07Z"

                # Matching attempted_seq DOES transition to failed/paused
                fresh_fail = db.record_inbox_delivery_failure(
                    t_a.pk,
                    "session",
                    error_code="http_400",
                    error="current permanent 400",
                    http_status=400,
                    attempted_seq=int(bumped["seq"]),
                    now="2026-12-18T11:10:08Z",
                    db_file=db_file,
                )
                assert fresh_fail is not None and fresh_fail["status"] == "failed"

                # 7. Cascade delete removes outbox rows when task is deleted
                with db.transaction(db_file) as conn:
                    conn.execute("DELETE FROM tasks WHERE pk = ?", (t_a.pk,))
                assert db.list_inbox_outbox(db_file=db_file) == []
        finally:
            if old_state_dir is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_state_dir


if __name__ == "__main__":
    unittest.main()
