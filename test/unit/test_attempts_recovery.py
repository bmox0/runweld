"""Behavioral unit tests for unstarted dispatch recovery, stale scope superseding, clear_blocker, and attempt recovery."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any
import unittest
from unittest import mock

from runweld.core.models import TaskRef
from runweld.core.resources import set_slot_limits
from runweld.core.schema import initial_task_state
from runweld.engine.results import assignment_scope, check_result_revision, planner_artifacts, result_payload
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import acknowledged_failed_attempt_ids, read_run_status_record
from runweld.engine.supervisor import (
    defer_unstarted_dispatch,
    is_unstarted_dispatch,
    recover_unlaunched_agents,
    retire_on_prelaunch_error,
)
from runweld.engine.worker import worker_result_path
from runweld.errors import RunweldError
from runweld.git_ops.verify import head_sha
from runweld.runners import RunResult
from runweld.state import db
from runweld.state.repos import resource_slots


def _init_git_repo(repo_dir: Path, branch: str = "task/t-1") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Runweld Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "file.txt").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "add", "file.txt"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "-b", branch], cwd=repo_dir, check=True, capture_output=True)
    return head_sha(repo_dir)


def _commit_change(repo_dir: Path, filename: str, content: str, msg: str) -> str:
    (repo_dir / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=repo_dir, check=True, capture_output=True)
    return head_sha(repo_dir)


def _spawn_dead_pid() -> tuple[int, str]:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    token = db.process_start_token(proc.pid)
    proc.wait(timeout=5)
    deadline = time.monotonic() + 2.0
    while db.pid_alive(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    return proc.pid, token


def _default_run_cfg() -> dict[str, Any]:
    return {
        "tiers": {
            "primary": {"provider": "claude", "model": "claude-opus"},
            "secondary": {"provider": "codex", "model": "gpt-5"},
        },
        "executors": {},
        "checks": {"full": [], "required": [], "phases": {}},
        "runtime": {},
        "requirements": {},
        "verification": {},
        "finish": {"how": "ff-only", "target": "main"},
    }


class _RecoveryTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-recovery-test-")
        self.root = Path(self._tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "RUNWELD_STATE_DIR": str(self.state_dir),
                "RUNWELD_DISABLE_INBOX_WAKE": "1",
                "RUNWELD_DISABLE_FINAL_REPORT_WAKE": "1",
            },
            clear=False,
        )
        self._env_patch.start()
        set_slot_limits(agents=2, checks=1)
        self.factory_root = self.root / "factory"
        self.factory_root.mkdir(parents=True, exist_ok=True)
        db.register_factory("f1", self.factory_root)
        self.checkout = self.root / "repo"
        self.checkout.mkdir(parents=True, exist_ok=True)
        self.project = db.register_project("f1", "demo", self.checkout)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _make_task(self, task_id: str, *, stage: str = "plan", goal: str = "Ship feature") -> tuple[TaskRef, Path, str]:
        tree = self.root / "worktrees" / task_id
        base = _init_git_repo(tree, branch=f"task/{task_id}")
        task_dir = self.factory_root / "projects" / "demo" / "tasks" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        state = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal=goal,
            bug=False,
            branch=f"task/{task_id}",
            base=base,
            worktree=str(tree),
            run_config=_default_run_cfg(),
        )
        state["stage"] = stage
        ref = db.insert_task(
            self.project,
            task_id=task_id,
            folder=task_id,
            task_dir=task_dir,
            worktree=tree,
            state=state,
        )
        return ref, tree, base


class TestUnstartedDispatchAndPrelaunchRecovery(_RecoveryTestBase):
    def _admit_agent(self, task_ref: TaskRef, subkey: str, *, owner_pid: int, owner_token: str) -> tuple[int, dict[str, Any]]:
        ticket_id, attempt = resource_slots.admit(
            task_ref.pk,
            kind="agents",
            stage="plan",
            role="scout",
            subkey=subkey,
            request_id=f"req-{subkey}",
            owner_pid=owner_pid,
            owner_start_token=owner_token,
            reserve=lambda: db.insert_attempt(
                task_ref.pk,
                stage="plan",
                subkey=subkey,
                role="scout",
                provider="codex",
                status="running",
                owner_pid=owner_pid,
                owner_start_token=owner_token,
            ),
        )
        assert attempt is not None
        return ticket_id, attempt

    def test_defer_unstarted_dispatch_marks_unstarted_and_keeps_fifo_slot(self) -> None:
        task_ref, _, _ = self._make_task("t-defer")
        pid = os.getpid()
        tok = db.process_start_token(pid)
        ticket_id, attempt = self._admit_agent(task_ref, "scout-1", owner_pid=pid, owner_token=tok)

        defer_unstarted_dispatch(attempt["id"])

        updated = db.list_attempts(task_ref.pk)[0]
        self.assertEqual(updated["status"], "stopped")
        self.assertTrue(is_unstarted_dispatch(updated))
        self.assertFalse(db.can_recover_stopped_result(updated))

        # The slot row remains queued (attempt_id=NULL) to preserve FIFO queue order.
        slots = resource_slots.tickets(task_ref.pk)
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]["id"], ticket_id)
        self.assertIsNone(slots[0]["attempt_id"])
        self.assertEqual(slots[0]["launch_started"], 0)

    def test_retire_on_prelaunch_error_retires_only_before_launch_started(self) -> None:
        task_ref, _, _ = self._make_task("t-prelaunch")
        pid = os.getpid()
        tok = db.process_start_token(pid)

        # Case 1: Failure before launch_started -> retired as unstarted dispatch & slot released.
        _, att1 = self._admit_agent(task_ref, "scout-pre", owner_pid=pid, owner_token=tok)
        with self.assertRaises(RuntimeError):
            with retire_on_prelaunch_error(att1["id"]):
                raise RuntimeError("failed opening log")

        a1 = next(a for a in db.list_attempts(task_ref.pk) if a["id"] == att1["id"])
        self.assertEqual(a1["status"], "stopped")
        self.assertTrue(is_unstarted_dispatch(a1))
        self.assertEqual(resource_slots.tickets(task_ref.pk), [])

        # Case 2: Failure AFTER mark_launch -> attempt & slot are preserved for recovery!
        _, att2 = self._admit_agent(task_ref, "scout-post", owner_pid=pid, owner_token=tok)
        resource_slots.mark_launch(att2["id"])
        with self.assertRaises(RuntimeError):
            with retire_on_prelaunch_error(att2["id"]):
                raise RuntimeError("transient post-launch error")

        a2 = next(a for a in db.list_attempts(task_ref.pk) if a["id"] == att2["id"])
        self.assertEqual(a2["status"], "running")
        self.assertFalse(is_unstarted_dispatch(a2))
        self.assertEqual(len(resource_slots.tickets(task_ref.pk)), 1)

    def test_recover_unlaunched_agents_settles_only_dead_unlaunched_tickets(self) -> None:
        task_ref, _, _ = self._make_task("t-recover-unlaunched")
        dead_pid, dead_token = _spawn_dead_pid()
        live_pid = os.getpid()
        live_token = db.process_start_token(live_pid)

        # Ticket A: dead owner, launch_started=0 -> must be settled as unstarted dispatch.
        _, att_dead = self._admit_agent(task_ref, "scout-dead", owner_pid=dead_pid, owner_token=dead_token)
        # Ticket B: live owner, launch_started=0 -> must NOT be touched.
        _, att_live = self._admit_agent(task_ref, "scout-live", owner_pid=live_pid, owner_token=live_token)

        recover_unlaunched_agents(task_ref.pk)

        by_id = {a["id"]: a for a in db.list_attempts(task_ref.pk)}
        self.assertEqual(by_id[att_dead["id"]]["status"], "stopped")
        self.assertTrue(is_unstarted_dispatch(by_id[att_dead["id"]]))
        self.assertEqual(by_id[att_live["id"]]["status"], "running")

        # Also test dead unlaunched ticket whose attempt was previously marked `stopped by user`.
        # First withdraw the deferred ticket from att_dead and release att_live so the new ticket is admitted.
        resource_slots.withdraw(task_ref.pk)
        resource_slots.release(att_live["id"])
        _, att_user = self._admit_agent(task_ref, "scout-user", owner_pid=dead_pid, owner_token=dead_token)
        with db.transaction() as conn:
            conn.execute(
                "UPDATE task_attempts SET status = 'stopped', error = 'stopped by user' WHERE id = ?",
                (att_user["id"],),
            )
        recover_unlaunched_agents(task_ref.pk)
        refreshed = next(a for a in db.list_attempts(task_ref.pk) if a["id"] == att_user["id"])
        self.assertTrue(is_unstarted_dispatch(refreshed))
        self.assertFalse(any(t["attempt_id"] == att_user["id"] for t in resource_slots.tickets(task_ref.pk)))

    def test_structured_attempt_ignores_unstarted_dispatches_on_fresh_run(self) -> None:
        task_ref, _, head = self._make_task("t-skip-unstarted", stage="plan")
        st = db.load_task_state(task_ref.pk)
        scope = assignment_scope(task_ref, st, "scout", "scout-1")

        # Insert an unstarted dispatch for scout-1.
        paused_att = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="scout-1",
            role="scout",
            provider="codex",
            status="running",
            owner_pid=os.getpid(),
            assignment={
                "version": 11,
                "schema": "scout",
                "scope": scope,
                "subkey": "scout-1",
                "before_head": head,
            },
        )
        defer_unstarted_dispatch(paused_att["id"])

        orch = TaskOrchestrator()
        fresh_launched = False

        async def fake_run_agent_attempt(tref: TaskRef, state: dict[str, Any], **kwargs: Any) -> tuple[dict[str, Any], RunResult]:
            nonlocal fresh_launched
            del state
            self.assertIsNone(kwargs.get("prior"), "unstarted dispatch must not be passed as prior")
            fresh_launched = True
            att = db.insert_attempt(
                tref.pk,
                stage=kwargs["stage"],
                subkey=kwargs["subkey"],
                role=kwargs["role"],
                provider="codex",
                status="running",
                owner_pid=os.getpid(),
                assignment=kwargs["result_assignment"],
            )
            res_path = worker_result_path(tref, att["id"])
            res_path.parent.mkdir(parents=True, exist_ok=True)
            res_path.write_text(json.dumps({"output_head": head}), encoding="utf-8")
            return att, RunResult(ok=True, text=json.dumps({"summary": "Fresh scan ok"}), session_id="s-fresh")

        with mock.patch.object(orch, "_run_agent_attempt", side_effect=fake_run_agent_attempt):
            saved, res, parsed = asyncio.run(
                orch._run_structured_attempt(
                    task_ref,
                    st,
                    stage="plan",
                    subkey="scout-1",
                    role="scout",
                    schema_kind="scout",
                    prompt="Scan repo",
                    validator=lambda d, _r: dict(d),
                )
            )
        self.assertTrue(fresh_launched)
        self.assertTrue(res.ok)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(parsed, {"summary": "Fresh scan ok"})


class TestStaleScopeSuperseding(_RecoveryTestBase):
    def test_recover_planner_drafts_supersedes_stale_done_and_dead_running_but_keeps_matching_and_live(self) -> None:
        task_ref, _, head = self._make_task("t-stale-scope", stage="plan", goal="Original goal")
        st_original = db.load_task_state(task_ref.pk)
        old_scope = assignment_scope(task_ref, st_original, "scout", "scout-old")
        dead_pid, dead_token = _spawn_dead_pid()

        # 1) Done unapplied scout attempt with old_scope -> should be marked failed when goal changes.
        att_done_stale = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="scout-old",
            role="scout",
            provider="codex",
            status="running",
            owner_pid=dead_pid,
            owner_start_token=dead_token,
            assignment={"version": 11, "schema": "scout", "scope": old_scope, "subkey": "scout-old", "before_head": head},
        )
        db.finish_attempt(
            att_done_stale["id"],
            status="done",
            result_json={"summary": "stale findings"},
            result_head=head,
        )

        # 2) Dead running scout attempt with old_scope -> should be marked failed when goal changes.
        att_dead_running_stale = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="scout-dead",
            role="scout",
            provider="codex",
            status="running",
            owner_pid=dead_pid,
            owner_start_token=dead_token,
            assignment={"version": 11, "schema": "scout", "scope": old_scope, "subkey": "scout-dead", "before_head": head},
        )

        # 3) Live running scout attempt with old_scope -> must NOT be killed/failed while process is alive.
        att_live_running_stale = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="scout-live",
            role="scout",
            provider="codex",
            status="running",
            owner_pid=os.getpid(),
            assignment={"version": 11, "schema": "scout", "scope": old_scope, "subkey": "scout-live", "before_head": head},
        )

        # Change the task goal so the scope changes!
        with db.mutate_task_state(task_ref.pk) as st:
            st["goal"] = "Updated goal"
        st_updated = db.load_task_state(task_ref.pk)
        new_scope = assignment_scope(task_ref, st_updated, "scout", "scout-fresh")

        # 4) Done unapplied scout attempt matching new_scope -> must remain `done` for normal application.
        att_done_fresh = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="scout-fresh",
            role="scout",
            provider="codex",
            status="running",
            owner_pid=dead_pid,
            owner_start_token=dead_token,
            assignment={"version": 11, "schema": "scout", "scope": new_scope, "subkey": "scout-fresh", "before_head": head},
        )
        db.finish_attempt(
            att_done_fresh["id"],
            status="done",
            result_json={"summary": "fresh findings"},
            result_head=head,
        )

        orch = TaskOrchestrator()
        orch._recover_planner_drafts(task_ref, st_updated, db.list_attempts(task_ref.pk))

        by_id = {a["id"]: a for a in db.list_attempts(task_ref.pk)}
        self.assertEqual(by_id[att_done_stale["id"]]["status"], "failed")
        self.assertIn("changed", by_id[att_done_stale["id"]]["error"])
        self.assertEqual(by_id[att_dead_running_stale["id"]]["status"], "failed")
        self.assertEqual(by_id[att_live_running_stale["id"]]["status"], "running")
        self.assertEqual(by_id[att_done_fresh["id"]]["status"], "done")

    def test_check_result_revision_blocks_when_scope_or_draft_artifacts_drifted(self) -> None:
        task_ref, tree, head = self._make_task("t-drift", stage="plan", goal="Goal A")
        (task_ref.task_dir / "plan.md").write_text("# Plan v1\n", encoding="utf-8")
        st = db.load_task_state(task_ref.pk)
        scope = assignment_scope(task_ref, st, "planner_turn", "plan-1")
        arts = planner_artifacts(task_ref, "plan", "draft")
        att = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="plan-1",
            role="planner",
            provider="claude",
            status="running",
            owner_pid=os.getpid(),
            assignment={"version": 11, "schema": "planner_turn", "scope": scope, "subkey": "plan-1", "before_head": head},
        )
        done = db.finish_attempt(
            att["id"],
            status="done",
            result_json={"action": "draft", "_draft_artifacts": arts},
            result_head=head,
        )
        assert done is not None

        # Valid before any drift.
        payload = result_payload(task_ref, done)
        self.assertEqual(payload["action"], "draft")

        # Modifying plan.md on disk invalidates _draft_artifacts check!
        (task_ref.task_dir / "plan.md").write_text("# Plan v2 tampered\n", encoding="utf-8")
        with self.assertRaises(RunweldError) as ctx_art:
            result_payload(task_ref, done)
        self.assertEqual(ctx_art.exception.code, "attempt-recovery-blocked")
        self.assertIn("drafted artifacts changed", ctx_art.exception.message)

        # Restoring plan.md passes again, then advancing git HEAD fails revision check.
        (task_ref.task_dir / "plan.md").write_text("# Plan v1\n", encoding="utf-8")
        _commit_change(tree, "extra.txt", "changed\n", "advance head")
        with self.assertRaises(RunweldError) as ctx_head:
            check_result_revision(task_ref, done, head)
        self.assertEqual(ctx_head.exception.code, "attempt-recovery-blocked")
        self.assertIn("expected revision", ctx_head.exception.message)


class TestClearBlockerAndFailedAttemptAcknowledgment(_RecoveryTestBase):
    def test_resolve_blocker_before_run_guards_max_auto_rounds_and_clears_normal_blockers(self) -> None:
        task_ref, _, _ = self._make_task("t-blk", stage="build")
        orch = TaskOrchestrator()

        # Normal blocker stays active without clear_blocker=True.
        with db.mutate_task_state(task_ref.pk) as st:
            st["build_blocker"] = {"stage": "build", "reason": "question", "question": "Which port?"}
        still = orch._resolve_blocker_before_run(task_ref, clear_blocker=False)
        self.assertIsNotNone(still)
        self.assertEqual(still["reason"], "question")

        # clear_blocker=True clears normal blocker and logs history.
        cleared = orch._resolve_blocker_before_run(task_ref, clear_blocker=True)
        self.assertIsNone(cleared)
        st_after = db.load_task_state(task_ref.pk)
        self.assertIsNone(st_after["build_blocker"])
        self.assertTrue(any(ev["action"] == "build.unblocked" for ev in st_after["history"]))

        # max_auto_rounds blocker MUST NOT be bypassed by clear_blocker=True (requires grant_round=True).
        with db.mutate_task_state(task_ref.pk) as st:
            st["build_blocker"] = {"stage": "judge", "reason": "max_auto_rounds", "question": "Limit hit"}
        still_limit = orch._resolve_blocker_before_run(task_ref, clear_blocker=True, grant_round=False)
        self.assertIsNotNone(still_limit)
        self.assertEqual(still_limit["reason"], "max_auto_rounds")

    def _insert_exhausted_failed_attempt(self, task_ref: TaskRef, head: str, subkey: str = "scout-1") -> dict[str, Any]:
        st = db.load_task_state(task_ref.pk)
        scope = assignment_scope(task_ref, st, "scout", subkey)
        att = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey=subkey,
            role="scout",
            provider="codex",
            status="running",
            owner_pid=os.getpid(),
            assignment={
                "version": 11,
                "schema": "scout",
                "scope": scope,
                "subkey": subkey,
                "before_head": head,
            },
        )
        failed = db.finish_attempt(
            att["id"],
            status="failed",
            error="runner exited 1",
            result_json={"application_error": "runner exited 1"},
            result_head=head,
        )
        assert failed is not None
        return failed

    def test_failed_attempt_blocks_plain_retry_but_clear_blocker_acknowledges_and_retries_cleanly(self) -> None:
        task_ref, tree, head = self._make_task("t-ack-fail", stage="plan")
        failed = self._insert_exhausted_failed_attempt(task_ref, head)
        st = db.load_task_state(task_ref.pk)
        orch = TaskOrchestrator()

        # 1) Plain retry (no _clear_failed_up_to) raises attempt-recovery-blocked.
        with self.assertRaises(RunweldError) as ctx_plain:
            asyncio.run(
                orch._run_structured_attempt(
                    task_ref,
                    st,
                    stage="plan",
                    subkey="scout-1",
                    role="scout",
                    schema_kind="scout",
                    prompt="Scan",
                    validator=lambda d, _r: dict(d),
                )
            )
        self.assertEqual(ctx_plain.exception.code, "attempt-recovery-blocked")

        # 2) With _clear_failed_up_to set, dirty worktree STILL refuses to auto-acknowledge!
        orch._clear_failed_up_to[task_ref.full_id] = failed["id"]
        (tree / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        with self.assertRaises(RunweldError) as ctx_dirty:
            asyncio.run(
                orch._run_structured_attempt(
                    task_ref,
                    st,
                    stage="plan",
                    subkey="scout-1",
                    role="scout",
                    schema_kind="scout",
                    prompt="Scan",
                    validator=lambda d, _r: dict(d),
                )
            )
        self.assertEqual(ctx_dirty.exception.code, "attempt-recovery-blocked")
        self.assertIn("uncommitted changes", ctx_dirty.exception.message)
        (tree / "dirty.txt").unlink()

        # 3) Clean worktree + matching HEAD + _clear_failed_up_to acknowledges failed attempt & launches retry!
        async def fake_run_agent_attempt(tref: TaskRef, state: dict[str, Any], **kwargs: Any) -> tuple[dict[str, Any], RunResult]:
            del state
            att = db.insert_attempt(
                tref.pk,
                stage=kwargs["stage"],
                subkey=kwargs["subkey"],
                role=kwargs["role"],
                provider="codex",
                status="running",
                owner_pid=os.getpid(),
                assignment=kwargs["result_assignment"],
            )
            res_path = worker_result_path(tref, att["id"])
            res_path.parent.mkdir(parents=True, exist_ok=True)
            res_path.write_text(json.dumps({"output_head": head}), encoding="utf-8")
            return att, RunResult(ok=True, text=json.dumps({"summary": "Retry succeeded"}), session_id="s-retry")

        with mock.patch.object(orch, "_run_agent_attempt", side_effect=fake_run_agent_attempt):
            saved, res, parsed = asyncio.run(
                orch._run_structured_attempt(
                    task_ref,
                    st,
                    stage="plan",
                    subkey="scout-1",
                    role="scout",
                    schema_kind="scout",
                    prompt="Scan",
                    validator=lambda d, _r: dict(d),
                )
            )
        self.assertTrue(res.ok)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(parsed, {"summary": "Retry succeeded"})
        acked = acknowledged_failed_attempt_ids(read_run_status_record(task_ref))
        self.assertIn(failed["id"], acked)

    def test_clear_blocker_refuses_acknowledgment_if_branch_head_moved(self) -> None:
        task_ref, tree, old_head = self._make_task("t-ack-moved", stage="plan")
        failed = self._insert_exhausted_failed_attempt(task_ref, old_head)
        _commit_change(tree, "moved.txt", "new commit\n", "move branch head")

        orch = TaskOrchestrator()
        orch._clear_failed_up_to[task_ref.full_id] = failed["id"]
        with self.assertRaises(RunweldError) as ctx:
            asyncio.run(
                orch._run_structured_attempt(
                    task_ref,
                    db.load_task_state(task_ref.pk),
                    stage="plan",
                    subkey="scout-1",
                    role="scout",
                    schema_kind="scout",
                    prompt="Scan",
                    validator=lambda d, _r: dict(d),
                )
            )
        self.assertEqual(ctx.exception.code, "attempt-recovery-blocked")
        self.assertIn("branch HEAD moved", ctx.exception.message)


class TestPendingAttemptRecoveryInvariants(_RecoveryTestBase):
    def test_pending_attempt_from_other_workflow_step_blocks_new_step(self) -> None:
        task_ref, _, head = self._make_task("t-cross-step", stage="plan")
        st = db.load_task_state(task_ref.pk)
        planner_scope = assignment_scope(task_ref, st, "planner_turn", "plan-1")

        # Leave an unapplied done planner_turn attempt pending.
        att = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="plan-1",
            role="planner",
            provider="claude",
            status="running",
            owner_pid=os.getpid(),
            assignment={
                "version": 11,
                "schema": "planner_turn",
                "scope": planner_scope,
                "subkey": "plan-1",
                "before_head": head,
            },
        )
        db.finish_attempt(att["id"], status="done", result_json={"action": "ask"}, result_head=head)

        # Attempting to run a different schema/step (scout) must be blocked by the pending planner attempt.
        orch = TaskOrchestrator()
        with self.assertRaises(RunweldError) as ctx:
            asyncio.run(
                orch._run_structured_attempt(
                    task_ref,
                    st,
                    stage="plan",
                    subkey="scout-1",
                    role="scout",
                    schema_kind="scout",
                    prompt="Scan",
                    validator=lambda d, _r: dict(d),
                )
            )
        self.assertEqual(ctx.exception.code, "attempt-recovery-blocked")
        self.assertIn("different workflow step", ctx.exception.message)

    def test_reuses_matching_unapplied_done_attempt_without_relaunched_worker(self) -> None:
        task_ref, _, head = self._make_task("t-reuse-done", stage="plan")
        st = db.load_task_state(task_ref.pk)
        scope = assignment_scope(task_ref, st, "scout", "scout-1")

        att = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="scout-1",
            role="scout",
            provider="codex",
            status="running",
            owner_pid=os.getpid(),
            assignment={"version": 11, "schema": "scout", "scope": scope, "subkey": "scout-1", "before_head": head},
        )
        db.finish_attempt(
            att["id"],
            status="done",
            session_id="saved-sess",
            result_json={"summary": "Cached validated output"},
            result_head=head,
        )

        orch = TaskOrchestrator()
        with mock.patch.object(orch, "_run_agent_attempt", side_effect=AssertionError("must not spawn duplicate worker")):
            reused, res, parsed = asyncio.run(
                orch._run_structured_attempt(
                    task_ref,
                    st,
                    stage="plan",
                    subkey="scout-1",
                    role="scout",
                    schema_kind="scout",
                    prompt="Scan",
                    validator=lambda d, _r: dict(d),
                )
            )
        self.assertEqual(reused["id"], att["id"])
        self.assertTrue(res.ok)
        self.assertEqual(res.session_id, "saved-sess")
        self.assertEqual(parsed, {"summary": "Cached validated output"})

    def test_recoverable_reservation_survives_crash_cleanup_and_supports_stopped_result_recovery(self) -> None:
        task_ref, _, head = self._make_task("t-recover-stopped", stage="plan")
        dead_pid, dead_token = _spawn_dead_pid()
        st = db.load_task_state(task_ref.pk)
        scope = assignment_scope(task_ref, st, "scout", "scout-1")

        # 1) Legacy unreserved dead attempt vs structured recoverable reservation.
        legacy = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="legacy-1",
            role="scout",
            provider="codex",
            status="running",
            owner_pid=dead_pid,
            owner_start_token=dead_token,
        )
        reserved = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="scout-1",
            role="scout",
            provider="codex",
            status="running",
            owner_pid=dead_pid,
            owner_start_token=dead_token,
            assignment={"version": 11, "schema": "scout", "scope": scope, "subkey": "scout-1", "before_head": head},
        )

        # Crash cleanup (`previous run exited`) stops legacy dead attempt, preserves structured reservation.
        stopped_count = db.mark_running_attempts_stopped(
            task_ref.pk, reason="previous run exited", check_alive=True
        )
        self.assertEqual(stopped_count, 1)
        by_id = {a["id"]: a for a in db.list_attempts(task_ref.pk)}
        self.assertEqual(by_id[legacy["id"]]["status"], "stopped")
        self.assertEqual(by_id[reserved["id"]]["status"], "running")

        # Explicit user stop (`stopped by user`) transitions the dead reservation to recoverable `stopped`.
        stopped_user = db.mark_running_attempts_stopped(
            task_ref.pk, reason="stopped by user", check_alive=True
        )
        self.assertEqual(stopped_user, 1)
        stopped_row = next(a for a in db.list_attempts(task_ref.pk) if a["id"] == reserved["id"])
        self.assertTrue(db.can_recover_stopped_result(stopped_row))

        # Cannot finalize without recover_stopped=True.
        with self.assertRaises(RunweldError) as ctx_no_flag:
            db.finish_attempt(
                reserved["id"],
                status="done",
                result_json={"summary": "Recovered output"},
                result_head=head,
                recover_stopped=False,
            )
        self.assertEqual(ctx_no_flag.exception.code, "attempt-not-running")

        # Finalizing with recover_stopped=True succeeds and stores validated result + head.
        recovered = db.finish_attempt(
            reserved["id"],
            status="done",
            result_json={"summary": "Recovered output"},
            result_head=head,
            recover_stopped=True,
        )
        assert recovered is not None
        self.assertEqual(recovered["status"], "done")
        self.assertEqual(recovered["result_head"], head)
        self.assertFalse(db.can_recover_stopped_result(recovered))


if __name__ == "__main__":
    unittest.main()
