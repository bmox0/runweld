#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="$ROOT/src:$ROOT/test/cli" python3 -B - <<'PY'
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from v9_helpers import git_run, init_state_env, make_repo

from runweld.engine import worker
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.structured import StructuredValidationError
from runweld.engine.supervisor import _cleanup_pass
from runweld.runners import RunResult, RunnerRegistry
from runweld.runners.base import RunnerCapabilities
from runweld.state import db
from runweld.state.schema import initial_task_state
from runweld.state.store import load_state


RULE = "[build#live-process-recovery]"
ASSIGNMENT = {
    "version": 11, "schema": "implementer_phase", "scope": "approved-scope",
    "subkey": "phase-1", "before_head": "1" * 40,
}


class Rollback(Exception):
    pass


class CleanupTests(unittest.TestCase):
    """[build#live-process-recovery] Terminal cleanup and evidence retention."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.host = init_state_env(self.root) / "fake-hc"
        self.host.mkdir()
        db.register_factory("work", self.root)
        self.project = db.register_project("work", "demo", make_repo(self.root))
        self.task = self.create_task("cleanup")
        timing = patch.object(worker, "_CLEANUP_SECONDS", 0)
        timing.start()
        self.addCleanup(timing.stop)

    def create_task(self, name, status="active", tree=None):
        tree = tree or self.root / "removed-worktree"
        executor = {"provider": "codex", "model": "fixture"}
        state = initial_task_state(
            task_id=name, folder=name, goal="Exercise worker cleanup", bug=False, branch="main",
            base="1" * 40, worktree=str(tree),
            run_config={"executors": {"primary": executor, "secondary": executor}, "finish": {"how": "ff-only"}},
        )
        return db.insert_task(
            self.project, task_id=name, folder=name, task_dir=self.root / name,
            worktree=tree, state={**state, "status": status},
        )

    def attempt(self, *, status="failed", subkey="phase-1", assignment=ASSIGNMENT, rejected=False,
                task=None, stage="build", role="implementer", applied=None):
        task = task or self.task
        row = db.insert_attempt(task.pk, stage=stage, role=role, subkey=subkey, provider="codex", assignment=assignment)
        if status != "running":
            result = {"repair_errors": ["missing evidence"], "text": "{}"} if rejected else None
            if status == "done":
                result = {"status": "done"}
            db.finish_attempt(row["id"], status=status, result_json=result, result_head="2" * 40 if result else None,
                              error="stopped by user" if status == "stopped" else None)
        if applied is not None:
            self.apply(row, applied)
        return row

    def apply(self, attempt, stamp="committed"):
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET applied_at = ? WHERE id = ?", (stamp, attempt["id"]))

    def terminal(self, attempt, *, task=None, raw=None, exit_code=0):
        task = task or self.task
        attempt_id = attempt["id"]
        address = f"t{attempt_id}"
        result = worker.worker_result_path(task, attempt_id)
        result.parent.mkdir(mode=0o700, parents=True)
        nonce = f"nonce-{attempt_id}"
        name = worker.worker_name(task, attempt_id)
        tab = f"tab-{worker.herdr_terminal_name(task)}"
        reservation = {
            "nonce": nonce, "name": name, "task_uid": task.full_id, "attempt_id": attempt_id,
            "provider": "codex", "tab": tab, "core_id": "fixture",
            "argv": ["python3", "worker.py", str(result.parent)], "cwd": str(task.worktree),
        }
        (result.parent / "reservation.json").write_text(json.dumps(reservation))
        (result.parent / "ready.json").write_text(json.dumps({"nonce": nonce, "address": address, "pid": 1700}))
        (result.parent / "events.jsonl").write_text('{"kind":"text","text":"provider evidence"}\n')
        (result.parent.parent / f"attempt-{attempt_id}.log").write_text("attempt evidence\n")
        if raw is not None:
            identity = {"nonce": nonce, "task_uid": task.full_id, "attempt_id": attempt_id}
            result.write_text(json.dumps({"identity": identity, "ok": raw}))
        path = self.host / f"{address}.json"
        path.write_text(json.dumps({
            "address": address, "name": name, "pid": 1700, "state": "live",
            "argv": reservation["argv"], "cwd": reservation["cwd"],
            "labels": {"runweld.worker": nonce, "herdr.space": "runweld", "herdr.tab": tab},
        }))
        if exit_code is not None:
            path.with_suffix(".exit").write_text(str(exit_code))
        return path

    def check_cleanup(self, attempt, path, *, removed, task=None):
        task = task or self.task
        self.assertEqual(worker.cleanup_applied_worker(task, attempt["id"]), removed, RULE)
        self.assertEqual(path.exists(), not removed, RULE)
        directory = worker.worker_result_path(task, attempt["id"]).parent
        self.assertEqual((directory / "events.jsonl").read_text(), '{"kind":"text","text":"provider evidence"}\n')
        self.assertEqual((directory.parent / f"attempt-{attempt['id']}.log").read_text(), "attempt evidence\n")

    def test_explicit_repair_waits_for_committed_application_and_retires_only_its_ancestors(self):
        old = self.attempt(rejected=True)
        rejected = self.attempt(rejected=True)
        repair = self.attempt(subkey="phase-1-repair-1", rejected=True, assignment={**ASSIGNMENT, "repair_of": rejected["id"]})
        done = self.attempt(status="done", subkey="phase-1-repair-2", assignment={**ASSIGNMENT, "repair_of": repair["id"]}, applied="")
        newer = self.attempt(rejected=True)
        paths = {a["id"]: self.terminal(a, raw=True) for a in (old, rejected, repair, newer)}
        with self.assertRaises(Rollback):
            with db.transaction():
                self.apply(done)
                self.check_cleanup(rejected, paths[rejected["id"]], removed=False)
                raise Rollback
        self.check_cleanup(rejected, paths[rejected["id"]], removed=False)
        self.apply(done)
        for row, expected in ((old, False), (rejected, True), (repair, True), (newer, False)):
            self.check_cleanup(row, paths[row["id"]], removed=expected)

    def test_repair_requires_the_same_task_stage_role_assignment_and_numbered_lineage(self):
        rejected = self.attempt(rejected=True)
        path = self.terminal(rejected, raw=True)
        other_task = self.create_task("other")
        for key, value in (
            ("task", other_task), ("stage", "review"), ("role", "fixer"),
            ("subkey", "phase-1-repair-2"), ("subkey", "phase-1-repair-01"),
            ("assignment", {"scope": "unapproved"}), ("assignment", {"before_head": "3" * 40}),
            ("assignment", {"schema": "judge"}), ("assignment", {"subkey": "phase-2"}),
            ("assignment", {"repair_of": str(rejected["id"])}),
        ):
            with self.subTest(field=key, value=value):
                kwargs = {"subkey": "phase-1-repair-1", "assignment": {**ASSIGNMENT, "repair_of": rejected["id"]}}
                if key == "assignment":
                    kwargs[key].update(value)
                else:
                    kwargs[key] = value
                self.attempt(status="done", applied="committed", **kwargs)
                self.check_cleanup(rejected, path, removed=False)

    def test_repair_of_a_non_validation_failure_stays_inspectable(self):
        failed = self.attempt()
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET result_json = ? WHERE id = ?",
                         (json.dumps({"repair_errors": []}), failed["id"]))
        path = self.terminal(failed, raw=False)
        self.attempt(status="done", subkey="phase-1-repair-1", applied="committed",
                     assignment={**ASSIGNMENT, "repair_of": failed["id"]})
        self.check_cleanup(failed, path, removed=False)

    def test_an_older_repair_cannot_retire_a_newer_reservation(self):
        repair = self.attempt(status="done", subkey="phase-1-repair-1", applied="committed")
        rejected = self.attempt(rejected=True)
        path = self.terminal(rejected, raw=True)
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET assignment_json = ? WHERE id = ?",
                         (json.dumps({**ASSIGNMENT, "repair_of": rejected["id"]}), repair["id"]))
        self.check_cleanup(rejected, path, removed=False)

    def test_legacy_repair_succeeds_only_for_an_unambiguous_chain(self):
        root = self.attempt(rejected=True)
        path = self.terminal(root, raw=True)
        repair = self.attempt(subkey="phase-1-repair-1", rejected=True)
        repair_path = self.terminal(repair, raw=True)
        self.attempt(status="done", subkey="phase-1-repair-2", applied="committed")
        self.check_cleanup(root, path, removed=True)
        self.check_cleanup(repair, repair_path, removed=True)

        other_task = self.create_task("ambiguous")
        older = self.attempt(rejected=True, task=other_task)
        retry = self.attempt(rejected=True, task=other_task)
        self.attempt(status="done", subkey="phase-1-repair-1", applied="committed", task=other_task)
        for row in (older, retry):
            self.check_cleanup(row, self.terminal(row, task=other_task), task=other_task, removed=False)

    def test_closed_tasks_wait_for_running_unapplied_and_uncertain_raw_siblings(self):
        task = self.create_task("cancelled", status="cancelled")
        stopped = self.attempt(status="stopped", task=task)
        path = self.terminal(stopped, task=task, exit_code=17)
        sibling = self.attempt(status="running", task=task)
        self.check_cleanup(stopped, path, task=task, removed=False)
        db.finish_attempt(sibling["id"], status="done", result_json={"status": "done"}, result_head="2" * 40)
        self.check_cleanup(stopped, path, task=task, removed=False)
        self.apply(sibling)
        uncertain = self.attempt(status="stopped", task=task)
        uncertain_path = self.terminal(uncertain, task=task, raw=True)
        self.check_cleanup(stopped, path, task=task, removed=False)
        self.check_cleanup(uncertain, uncertain_path, task=task, removed=False)
        db.finish_attempt(uncertain["id"], status="done", recover_stopped=True,
                          result_json={"status": "done"}, result_head="2" * 40)
        self.check_cleanup(stopped, path, task=task, removed=False)
        self.apply(uncertain)
        self.check_cleanup(stopped, path, task=task, removed=True)

    def test_unrepaired_validation_failure_retires_only_after_closure_and_sibling_application_commit(self):
        rejected = self.attempt(rejected=True)
        path = self.terminal(rejected, raw=True)
        self.check_cleanup(rejected, path, removed=False)
        with self.assertRaises(Rollback):
            with db.transaction() as conn:
                conn.execute("UPDATE tasks SET status = 'completed' WHERE pk = ?", (self.task.pk,))
                self.check_cleanup(rejected, path, removed=False)
                raise Rollback
        self.check_cleanup(rejected, path, removed=False)
        with db.transaction() as conn:
            conn.execute("UPDATE tasks SET status = 'completed' WHERE pk = ?", (self.task.pk,))
        sibling = self.attempt(status="done", subkey="phase-2", assignment={**ASSIGNMENT, "subkey": "phase-2"})
        self.check_cleanup(rejected, path, removed=False)
        with self.assertRaises(Rollback):
            with db.transaction():
                self.apply(sibling)
                self.check_cleanup(rejected, path, removed=False)
                raise Rollback
        self.apply(sibling)
        self.check_cleanup(rejected, path, removed=True)

    def test_all_cleanup_requires_the_exact_finished_terminal_and_full_identity(self):
        task = self.create_task("merged", status="merged")
        failed = self.attempt(task=task)
        path = self.terminal(failed, task=task, raw=False, exit_code=None)
        terminal = json.loads(path.read_text())
        self.check_cleanup(failed, path, task=task, removed=False)
        path.write_text(json.dumps({**terminal, "state": "unknown"}))
        self.check_cleanup(failed, path, task=task, removed=False)
        path.with_suffix(".exit").write_text("17")
        path.write_text(json.dumps(terminal))
        with patch.dict(os.environ, {"RUNWELD_TEST_HC_CORE_ID": "foreign-core"}):
            self.check_cleanup(failed, path, task=task, removed=False)
        for key, replacement in (
            ("name", "foreign"), ("address", "t999"), ("pid", 1701), ("pid", True),
            ("cwd", "/foreign"), ("argv", ["foreign"]),
            *[("labels", {**terminal["labels"], key: "foreign"})
              for key in ("runweld.worker", "herdr.space", "herdr.tab")],
        ):
            with self.subTest(field=key, replacement=replacement):
                path.write_text(json.dumps({**terminal, key: replacement}))
                self.check_cleanup(failed, path, task=task, removed=False)
        ready = worker.worker_result_path(task, failed["id"]).with_name("ready.json")
        saved_ready = ready.read_text()
        ready.write_text(json.dumps({**json.loads(saved_ready), "pid": None}))
        path.write_text(json.dumps({**terminal, "pid": None}))
        self.check_cleanup(failed, path, task=task, removed=False)
        ready.write_text(saved_ready)
        path.write_text(json.dumps(terminal))
        self.assertFalse((self.host / "rm.calls").exists(), f"{RULE} an unverified terminal reached hc rm")
        self.check_cleanup(failed, path, task=task, removed=True)

    def test_maintenance_rotates_and_retries_without_the_original_worktree(self):
        task = self.create_task("completed", status="completed")
        blocked = [self.terminal(self.attempt(task=task), task=task, exit_code=None) for _ in range(2)]
        delayed = self.attempt(status="stopped", task=task)
        path = self.terminal(delayed, task=task, exit_code=None)
        stopped = self.attempt(status="stopped")
        active_path = self.terminal(stopped)
        cleaned, cursor = set(), [0]
        _cleanup_pass(cleaned, cursor)
        _cleanup_pass(cleaned, cursor)
        self.assertTrue(path.exists(), RULE)
        path.with_suffix(".exit").write_text("17")
        for _ in range(3):
            for _ in range(2):
                self.terminal(self.attempt(task=task), task=task)
            _cleanup_pass(cleaned, cursor)
        self.assertFalse(path.exists(), RULE)
        self.assertIn(delayed["id"], cleaned, RULE)
        self.assertTrue(all(p.exists() for p in [*blocked, active_path]), RULE)
        self.assertFalse(task.worktree.exists())
        self.check_cleanup(delayed, path, task=task, removed=True)

    def test_success_still_requires_a_verified_success_result_and_zero_exit(self):
        done = self.attempt(status="done", applied="committed")
        path = self.terminal(done, raw=False)
        self.check_cleanup(done, path, removed=False)
        raw_path = worker.worker_result_path(self.task, done["id"])
        raw = json.loads(raw_path.read_text())
        raw_path.write_text(json.dumps({**raw, "ok": True, "identity": {**raw["identity"], "nonce": "foreign"}}))
        self.check_cleanup(done, path, removed=False)
        raw_path.write_text(json.dumps({**raw, "ok": True}))
        path.with_suffix(".exit").write_text("17")
        self.check_cleanup(done, path, removed=False)
        path.with_suffix(".exit").write_text("0")
        self.check_cleanup(done, path, removed=True)

    def test_runner_persists_the_rejected_attempt_ids_across_a_restart(self):
        tree = self.project.checkout
        task = self.create_task("structured", tree=tree)
        head = git_run(["rev-parse", "HEAD"], cwd=tree)
        dispatched = []

        async def run(_task, attempt, _request, _event):
            if attempt["subkey"] == "phase-1-repair-1" and not attempt.get("recovered"):
                worker.worker_result_path(task, attempt["id"]).parent.mkdir(mode=0o700)
                raise Rollback
            dispatched.append(attempt["subkey"])
            result = worker.worker_result_path(task, attempt["id"])
            result.parent.mkdir(mode=0o700, exist_ok=True)
            result.write_text(json.dumps({"output_head": head}))
            return RunResult(ok=True, text=json.dumps({"accepted": len(dispatched) == 3}))

        def validate(parsed, _text):
            if not parsed["accepted"]:
                raise StructuredValidationError(["rejected"])
            return parsed

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(name="codex", binary="true", capabilities=RunnerCapabilities(), run=run))

        def drive():
            return asyncio.run(TaskOrchestrator(registry=registry)._run_structured_attempt(
                task, load_state(task), stage="build", subkey="phase-1", role="implementer",
                schema_kind="implementer_phase", prompt="Implement the phase", validator=validate, max_repairs=2,
            ))

        with patch.object(worker, "run_worker", run):
            with self.assertRaises(Rollback):
                drive()
            done, _, _ = drive()
        root, first, second = db.list_attempts(task.pk)
        self.assertEqual([row["status"] for row in (root, first, second)], ["failed", "failed", "done"], RULE)
        self.assertEqual(done["id"], second["id"])
        self.assertEqual(dispatched, ["phase-1", "phase-1-repair-1", "phase-1-repair-2"])
        self.assertEqual([json.loads(row["assignment_json"]).get("repair_of") for row in (root, first, second)],
                         [None, root["id"], first["id"]], RULE)


if __name__ == "__main__":
    unittest.main()
PY
