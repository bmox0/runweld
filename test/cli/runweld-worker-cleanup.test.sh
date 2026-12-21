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
from runweld.errors import RunweldError
from runweld.runners import RunResult, RunnerRegistry
from runweld.runners.base import RunnerCapabilities
from runweld.state import db
from runweld.state.repos.resource_slots import mark_launch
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
            run_config={"tiers": {"primary": executor, "secondary": executor}, "finish": {"how": "ff-only"}},
        )
        return db.insert_task(
            self.project, task_id=name, folder=name, task_dir=self.root / name,
            worktree=tree, state={**state, "status": status},
        )

    def attempt(self, *, status="failed", subkey="phase-1", assignment=ASSIGNMENT, rejected=False,
                task=None, stage="build", role="implementer", applied=None, model="", effort=""):
        task = task or self.task
        row = db.insert_attempt(task.pk, stage=stage, role=role, subkey=subkey, provider="codex",
                                model=model, effort=effort, assignment=assignment)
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

    def terminal(self, attempt, *, task=None, raw=None, exit_code=0, name=None,
                 include_role_subkey=False, pid=1700, token=None, full_result=False):
        task = task or self.task
        attempt_id = attempt["id"]
        address = f"t{attempt_id}"
        result = worker.worker_result_path(task, attempt_id)
        result.parent.mkdir(mode=0o700, parents=True)
        nonce = f"nonce-{attempt_id}"
        if name is None:
            name = worker.worker_name(task, attempt_id)
        tab = f"tab-{worker.herdr_terminal_name(task)}"
        reservation = {
            "nonce": nonce, "name": name, "task_uid": task.full_id, "attempt_id": attempt_id,
            "provider": "codex", "tab": tab, "core_id": "fixture",
            "argv": ["python3", "worker.py", str(result.parent)], "cwd": str(task.worktree),
        }
        if include_role_subkey:
            reservation["role"] = str(attempt["role"] or "")
            reservation["subkey"] = str(attempt["subkey"] or "")
        (result.parent / "reservation.json").write_text(json.dumps(reservation))
        ready_record = {"nonce": nonce, "address": address, "pid": pid}
        if token is not None:
            ready_record["token"] = token
        (result.parent / "ready.json").write_text(json.dumps(ready_record))
        (result.parent / "events.jsonl").write_text('{"kind":"text","text":"provider evidence"}\n')
        (result.parent.parent / f"attempt-{attempt_id}.log").write_text("attempt evidence\n")
        if raw is not None:
            identity = {"nonce": nonce, "task_uid": task.full_id, "attempt_id": attempt_id}
            if full_result:
                result.write_text(json.dumps({
                    "identity": identity, "output_head": "2" * 40,
                    "ok": raw, "text": "saved output",
                    "usage": {"input_tokens": 5, "output_tokens": 2, "cached_tokens": 1},
                }))
            else:
                result.write_text(json.dumps({"identity": identity, "ok": raw}))
        path = self.host / f"{address}.json"
        path.write_text(json.dumps({
            "address": address, "name": name, "pid": pid, "state": "live",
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

    def test_legacy_reviewer_cleanup_requires_matching_repair_executor(self):
        subkey = "review-cycle-1-initial"
        legacy = {**ASSIGNMENT, "schema": "reviewer", "subkey": subkey}
        executor = {"provider": "codex", "model": "fixture", "effort": "high"}
        rejected = self.attempt(stage="review", role="reviewer", subkey=subkey, assignment=legacy,
                                rejected=True, model="fixture", effort="high")
        path = self.terminal(rejected, raw=True)
        repair = self.attempt(
            status="done", stage="review", role="reviewer", subkey=f"{subkey}-repair-1",
            model="different", effort="high", applied="committed",
            assignment={**legacy, "repair_of": rejected["id"], "review": {
                "assignment": "cycle-1-initial", "range": f"{'1' * 40}..{'2' * 40}",
                "scope": "full", "executor": executor,
            }},
        )
        self.check_cleanup(rejected, path, removed=False)
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET model = ? WHERE id = ?", ("fixture", repair["id"]))
        self.check_cleanup(rejected, path, removed=True)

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
                mark_launch(attempt["id"])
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

    def test_slugged_and_legacy_worker_names_compat_and_anti_forgery(self):
        # 1. cleanup_applied_worker + saved_worker_result accept slugged and legacy reservations, reject forged
        for mode in ("slugged", "legacy", "fallback"):
            with self.subTest(cleanup_and_result=mode):
                done = self.attempt(status="done", subkey="phase-1", role="implementer", applied="committed")
                if mode == "slugged":
                    expected_name = worker.worker_name(self.task, done["id"], role="implementer", subkey="phase-1")
                    self.assertTrue(expected_name.startswith(f"phase-1-a{done['id']}-"), expected_name)
                elif mode == "legacy":
                    expected_name = worker._legacy_worker_name(self.task, done["id"])
                    self.assertTrue(expected_name.startswith("rw-worker-"), expected_name)
                else:
                    expected_name = worker.worker_name(self.task, done["id"])
                    self.assertTrue(expected_name.startswith(f"worker-a{done['id']}-"), expected_name)

                path = self.terminal(
                    done, raw=True, name=expected_name,
                    include_role_subkey=(mode == "slugged"), full_result=True,
                )
                saved = worker.saved_worker_result(self.task, done, self.task.worktree)
                self.assertIsNotNone(saved)
                self.assertTrue(saved[0].ok and saved[0].text == "saved output" and saved[1] == "2" * 40)
                self.check_cleanup(done, path, removed=True)

        # Forged/mismatched names (wrong subkey slug, wrong digest, foreign, non-string) MUST be rejected
        forged_att = self.attempt(status="done", subkey="phase-1", role="implementer", applied="committed")
        wrong_subkey_name = worker.worker_name(self.task, forged_att["id"], role="implementer", subkey="phase-2")
        wrong_digest_name = f"phase-1-a{forged_att['id']}-000000"
        path = self.terminal(forged_att, raw=True, name=wrong_subkey_name, include_role_subkey=True, full_result=True)
        res_path = worker.worker_result_path(self.task, forged_att["id"]).with_name("reservation.json")
        base_res = json.loads(res_path.read_text())
        base_term = json.loads(path.read_text())
        (self.host / "rm.calls").unlink(missing_ok=True)
        for bad_name in (wrong_subkey_name, wrong_digest_name, "foreign", ["not-a-str"]):
            with self.subTest(forged_cleanup_and_result=bad_name):
                res_path.write_text(json.dumps({**base_res, "name": bad_name}))
                path.write_text(json.dumps({**base_term, "name": bad_name}))
                with self.assertRaises(RunweldError) as ctx:
                    worker.saved_worker_result(self.task, forged_att, self.task.worktree)
                self.assertEqual(ctx.exception.code, "worker-uncertain")
                self.check_cleanup(forged_att, path, removed=False)
        self.assertFalse((self.host / "rm.calls").exists(), f"{RULE} forged reservation name reached hc rm")

        # 2. request_worker_stop + _confirmed_hc_terminal accept slugged and legacy reservations, reject forged
        live_pid = os.getpid()
        live_token = db.process_start_token(live_pid)
        self.assertTrue(live_token)
        for mode in ("slugged", "legacy"):
            with self.subTest(stop_and_confirm=mode):
                running = self.attempt(status="running", subkey="review-cycle-1-initial", role="reviewer")
                if mode == "slugged":
                    valid_name = worker.worker_name(self.task, running["id"], role="reviewer", subkey="review-cycle-1-initial")
                    self.assertTrue(valid_name.startswith(f"review-c1-a{running['id']}-"), valid_name)
                else:
                    valid_name = worker._legacy_worker_name(self.task, running["id"])

                self.terminal(
                    running, raw=None, exit_code=None, name=valid_name,
                    include_role_subkey=(mode == "slugged"), pid=live_pid, token=live_token,
                )
                addr, alive = worker._confirmed_hc_terminal(self.task, running, {})
                self.assertEqual((addr, alive), (f"t{running['id']}", True))
                self.assertTrue(worker.request_worker_stop(self.task, running["id"]))
                self.assertTrue(worker.worker_result_path(self.task, running["id"]).with_name("stop").is_file())

        forged_running = self.attempt(status="running", subkey="phase-1", role="implementer")
        wrong_running_name = worker.worker_name(self.task, forged_running["id"], role="implementer", subkey="phase-2")
        term_path = self.terminal(
            forged_running, raw=None, exit_code=None, name=wrong_running_name,
            include_role_subkey=True, pid=live_pid, token=live_token,
        )
        run_dir = worker.worker_result_path(self.task, forged_running["id"]).parent
        run_res_path = run_dir / "reservation.json"
        run_base_res = json.loads(run_res_path.read_text())
        run_base_term = json.loads(term_path.read_text())
        for bad_name in (wrong_running_name, f"phase-1-a{forged_running['id']}-000000", "foreign", ["not-a-str"]):
            with self.subTest(forged_stop_and_confirm=bad_name):
                run_res_path.write_text(json.dumps({**run_base_res, "name": bad_name}))
                term_path.write_text(json.dumps({**run_base_term, "name": bad_name}))
                self.assertEqual(worker._confirmed_hc_terminal(self.task, forged_running, {}), (None, False))
                self.assertFalse(worker.request_worker_stop(self.task, forged_running["id"]))
                self.assertFalse((run_dir / "stop").exists())


if __name__ == "__main__":
    unittest.main()
PY
