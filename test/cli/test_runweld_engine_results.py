"""Tests for engine attempt results, atomic application, reviewer tiering, recovery, and --clear-blocker."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from runweld.engine import worker as engine_worker
from runweld.engine.results import apply_result, assignment_scope
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import read_run_status_record, write_run_status
from runweld.engine.task_terminal import task_timeline_path
from runweld.engine.worker import worker_result_path
from runweld.errors import RunweldError
from runweld.factory.models import db_path
from runweld.runners import RunResult, RunnerRegistry
from runweld.runners.base import RunnerCapabilities
from runweld.state import db
from runweld.state.repos.resource_slots import mark_launch
from runweld.state.store import load_state, mutate_state, write_task_run_toml
from runweld.workflow import build as wf_build, review as wf_review
from v9_helpers import REPO_ROOT, clean_env, git_run, init_state_env, make_repo, onboard_repo, run_cli


class Crash(Exception):
    pass


class ResultsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        state_dir = init_state_env(root)
        self.repo = make_repo(root)
        onboard_repo(self.repo, state_dir=state_dir)
        run_cli(["task", "start", "results", "--goal", "Test recovery"], cwd=self.repo, state_dir=state_dir, check=True)
        project = db.get_project_by_checkout(self.repo)
        self.task, _ = db.get_task(project.id, "results")
        self.tree = self.task.worktree
        self.head = git_run(["rev-parse", "HEAD"], cwd=self.tree)

    def test_done_requires_validation_build_attempt_result(self):
        result = {"status": "done", "commits": [], "became": "Round changes"}

        async def run(*args, **kwargs):
            return RunResult(ok=True, text=json.dumps(result))

        def validate(parsed, _text):
            self.assertEqual(db.list_attempts(self.task.pk)[0]["status"], "running")
            return parsed

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(name="openai", binary="true", capabilities=RunnerCapabilities(), run=run))
        orchestrator = TaskOrchestrator(registry=registry)
        fake_worker = SimpleNamespace(run_worker=run, worker_result_path=lambda *_args: self.task.task_dir / "raw.json")
        (self.task.task_dir / "raw.json").write_text(json.dumps({"output_head": self.head}))
        with patch.dict(sys.modules, {"runweld.engine.worker": fake_worker}):
            attempt, _, parsed = asyncio.run(orchestrator._run_structured_attempt(
                self.task, load_state(self.task), stage="clarify", subkey="draft-clarify", role="planner",
                schema_kind="planner_turn", prompt="Test", validator=validate,
            ))
        self.assertEqual(parsed, result)
        self.assertEqual(attempt["status"], "done")
        self.assertEqual(json.loads(attempt["result_json"]), result)

    def test_round_close_is_atomic_after_saved_result_build_attempt_result(self):
        with mutate_state(self.task) as state:
            state["stage"] = "build"
            state["alloc"]["setup_done"] = True
            state["rounds"] = [{
                "n": 1, "kind": "conflict", "notes": [], "status": "open",
                "before_head": self.head, "report": None,
            }]

        dispatched = []

        async def run(*args, **kwargs):
            dispatched.append(True)
            return RunResult(ok=True, text='{"status":"done","became":"Round changes","commits":[]}')

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(name="openai", binary="true", capabilities=RunnerCapabilities(), run=run))
        orchestrator = TaskOrchestrator(registry=registry)
        worker_path = self.task.task_dir / "raw.json"
        worker_path.write_text(json.dumps({"output_head": self.head}))
        cleaned = []

        def cleanup(task, attempt_id):
            with closing(sqlite3.connect(db_path())) as conn:
                row = conn.execute(
                    "SELECT applied_at FROM task_attempts WHERE id = ? AND task_pk = ?", (attempt_id, task.pk),
                ).fetchone()
            cleaned.append(row[0])
            raise OSError("host unavailable")

        worker = SimpleNamespace(run_worker=run, worker_result_path=lambda *_args: worker_path, cleanup_applied_worker=cleanup)
        real_cli = orchestrator._run_cli

        async def interrupt_cli(args, **kwargs):
            if args[:3] == ["build", "round", "done"]:
                raise Crash()
            return await real_cli(args, **kwargs)

        with patch.dict(sys.modules, {"runweld.engine.worker": worker}):
            with patch.object(wf_build, "build_round_done", side_effect=Crash), patch.object(
                orchestrator, "_run_cli", interrupt_cli,
            ):
                with self.assertRaises(Crash):
                    asyncio.run(orchestrator._drive_build_step(self.task, load_state(self.task), asyncio.Event()))
            self.assertIsNone(load_state(self.task)["rounds"][0]["report"])
            saved = db.list_attempts(self.task.pk)[0]
            self.assertEqual(saved["status"], "done")
            self.assertFalse(saved.get("applied_at"))
            self.assertEqual(cleaned, [])

            restarted = TaskOrchestrator(registry=registry)
            self.assertEqual(
                asyncio.run(restarted._drive_build_step(self.task, load_state(self.task), asyncio.Event())),
                "continue",
            )
        state = load_state(self.task)
        self.assertEqual(state["stage"], "review")
        self.assertEqual(len(state["review"]["cycles"]), 1)
        self.assertEqual(len(dispatched), 1)
        self.assertFalse(apply_result(self.task, saved, [["build", "round", "done", self.task.task_id]]))
        self.assertEqual(cleaned, [db.list_attempts(self.task.pk)[0]["applied_at"]])
        self.assertTrue(cleaned[0])

    def test_review_findings_and_completion_roll_back_together_build_attempt_result(self):
        with mutate_state(self.task) as state:
            state["stage"] = "review"
            state["run"]["checks"] = {"phase": [], "full": [], "required": []}
            state["review"]["cycles"] = [{
                "id": 1, "head": self.head, "checks": [],
                "reviews": [], "findings": [], "results": [], "fixes": [],
            }]
        texts = ["First issue", "Second issue", "Third issue"]
        result = {"summary": "Review complete", "findings": [
            {"kind": "observation", "text": text} for text in texts
        ]}
        dispatched = []

        async def run(*args, **kwargs):
            dispatched.append(True)
            return RunResult(ok=True, text=json.dumps(result))

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(name="openai", binary="true", capabilities=RunnerCapabilities(), run=run))
        orchestrator = TaskOrchestrator(registry=registry)
        worker_path = self.task.task_dir / "raw.json"
        worker_path.write_text(json.dumps({"output_head": self.head}))
        worker = SimpleNamespace(run_worker=run, worker_result_path=lambda *_args: worker_path)
        real_finding = wf_review.review_finding
        real_cli = orchestrator._run_cli

        def interrupt_finding(args):
            if args.text == texts[2]:
                raise Crash()
            return real_finding(args)

        async def interrupt_cli(args, **kwargs):
            if args[:2] == ["review", "finding"] and texts[2] in args:
                raise Crash()
            return await real_cli(args, **kwargs)

        def review(orchestrator):
            return asyncio.run(orchestrator._drive_review_step(self.task, load_state(self.task), asyncio.Event()))

        with patch.dict(sys.modules, {"runweld.engine.worker": worker}):
            with patch.object(wf_review, "review_finding", interrupt_finding), patch.object(
                orchestrator, "_run_cli", interrupt_cli,
            ):
                with self.assertRaises(Crash):
                    review(orchestrator)
            self.assertEqual(load_state(self.task)["review"]["cycles"][0]["findings"], [])
            saved = db.list_attempts(self.task.pk)[0]
            self.assertEqual(
                json.loads(saved["assignment_json"])["review"]["executor"],
                {"provider": "openai", "model": "gpt-5"},
            )
            self.assertEqual(review(TaskOrchestrator(registry=registry)), "continue")
        state = load_state(self.task)
        cycle = state["review"]["cycles"][0]
        self.assertEqual([finding["text"] for finding in cycle["findings"]], texts)
        self.assertEqual(len(cycle["reviews"]), 1)
        self.assertEqual(len(dispatched), 1)
        with db.readonly() as conn:
            counts = dict(conn.execute(
                "SELECT action, count(*) FROM task_events WHERE task_pk = ? GROUP BY action", (self.task.pk,),
            ))
        self.assertEqual(counts["review.finding"], 3)
        self.assertEqual(counts["review.complete"], 1)

    def test_tiered_reviewer_dispatch_follows_range_build_reviewer_by_range(self):
        base = self.head
        git_run(["commit", "--allow-empty", "-m", "Initial change"], cwd=self.tree)
        initial = git_run(["rev-parse", "HEAD"], cwd=self.tree)
        requests = []

        async def run(_task, attempt, request, _on_event):
            requests.append((attempt, request))
            raw.write_text(json.dumps({"output_head": git_run(["rev-parse", "HEAD"], cwd=self.tree)}))
            return RunResult(ok=True, text='{"summary":"Reviewed","findings":[]}')

        registry = RunnerRegistry()
        registry.register(
            SimpleNamespace(name="codex", binary="true", capabilities=RunnerCapabilities(), run=run),
            aliases=("openai",),
        )
        orchestrator = TaskOrchestrator(registry=registry)
        raw = self.task.task_dir / "raw.json"
        worker = SimpleNamespace(run_worker=run, worker_result_path=lambda *_args: raw)

        with mutate_state(self.task) as state:
            state["stage"] = "review"
            state["run"]["tiers"] = {
                "primary": {"provider": "openai", "model": "large", "effort": "high"},
                "secondary": {"provider": "openai", "model": "small", "effort": "high"},
            }
            state["run"]["executors"] = {}
            state["run"]["checks"] = {"phase": [], "full": [], "required": []}
            write_task_run_toml(self.task.task_dir, state["run"])

        def review(assignment, baseline, scope, model):
            head = git_run(["rev-parse", "HEAD"], cwd=self.tree)
            commit_range = f"{baseline}..{head}"
            args = SimpleNamespace(id=self.task.task_id, project=self.task.project.key)
            guided = wf_review.review_brief(args).data
            self.assertEqual((guided["assignment"], guided["range"]), (assignment, commit_range))
            self.assertEqual(guided["executor"]["model"], model)
            if assignment == "cycle-2-initial":
                routed = json.loads(run_cli(["next", "--json"], cwd=self.tree, check=True).stdout)
                self.assertEqual(routed["executors"]["reviewer"], "openai / small / high")
                self.assertTrue(any(commit_range in action.get("command", "") for action in routed["actions"]))
            brief = Path(guided["brief"]).read_text()
            self.assertIn(commit_range, brief)
            self.assertIn(scope.title(), brief)
            self.assertEqual(
                asyncio.run(orchestrator._drive_review_step(self.task, load_state(self.task), asyncio.Event())),
                "continue",
            )
            attempt, request = requests[-1]
            self.assertEqual((attempt["provider"], attempt["model"], attempt["effort"]), ("codex", model, "high"))
            self.assertEqual((request.model, request.effort, request.resume_session), (model, "high", None))
            self.assertIn(commit_range, request.prompt)
            self.assertIn(scope.title(), request.prompt)
            events = map(json.loads, task_timeline_path(self.task).read_text().splitlines())
            event = [event for event in events if event["kind"] == "worker.started"][-1]
            self.assertEqual(
                (event["assignment"], event["range"], event["review_scope"], event["model"]),
                (assignment, commit_range, scope, model),
            )
            cycle = load_state(self.task)["review"]["cycles"][-1]
            completion = cycle["reviews"][-1]
            self.assertEqual(
                (completion["range"], completion["scope"], completion["executor"]),
                (commit_range, scope, guided["executor"]),
            )

        def open_cycle():
            with mutate_state(self.task) as state:
                cycles = state["review"]["cycles"]
                cycles.append({"id": len(cycles) + 1, "checks": [], "reviews": [], "findings": [],
                               "results": [], "fixes": []})

        with patch.dict(sys.modules, {"runweld.engine.worker": worker}):
            open_cycle()
            review("cycle-1-initial", base, "full", "large")
            git_run(["commit", "--allow-empty", "-m", "Fix"], cwd=self.tree)
            fixed = git_run(["rev-parse", "HEAD"], cwd=self.tree)
            with mutate_state(self.task) as state:
                state["review"]["cycles"][-1]["fixes"].append({"status": "done", "before_head": initial})
            review("cycle-1-fix-1", initial, "delta", "small")
            git_run(["commit", "--allow-empty", "-m", "Feedback"], cwd=self.tree)
            open_cycle()
            review("cycle-2-initial", fixed, "delta", "small")
            git_run(["reset", "--hard", base], cwd=self.tree)
            git_run(["commit", "--allow-empty", "-m", "Rewrite"], cwd=self.tree)
            open_cycle()
            review("cycle-3-initial", base, "full", "large")
            with mutate_state(self.task) as state:
                state["run"]["executors"]["reviewer"] = {"model": "pinned"}
                write_task_run_toml(self.task.task_dir, state["run"])
                state["review"]["cycles"][-1]["fixes"].append({
                    "status": "done", "before_head": git_run(["rev-parse", "HEAD"], cwd=self.tree),
                })
            review("cycle-3-fix-1", base, "full", "pinned")
            git_run(["commit", "--allow-empty", "-m", "More feedback"], cwd=self.tree)
            open_cycle()
            review(
                "cycle-4-initial",
                load_state(self.task)["review"]["cycles"][-2]["reviews"][-1]["head"],
                "delta",
                "pinned",
            )
        self.assertEqual(len(requests), 6)

    def test_reviewer_repair_and_replay_keep_delta_build_reviewer_by_range(self):
        git_run(["commit", "--allow-empty", "-m", "Prior review"], cwd=self.tree)
        baseline = git_run(["rev-parse", "HEAD"], cwd=self.tree)
        git_run(["commit", "--allow-empty", "-m", "Feedback"], cwd=self.tree)
        head = git_run(["rev-parse", "HEAD"], cwd=self.tree)
        commit_range = f"{baseline}..{head}"
        with mutate_state(self.task) as state:
            state["stage"] = "review"
            state["run"]["tiers"] = {
                "primary": {"provider": "team-codex", "model": "large"},
                "secondary": {"provider": "team-codex", "model": "small"},
            }
            state["run"]["executors"] = {"reviewer": {"model": "pinned"}}
            state["run"]["checks"] = {"phase": [], "full": [], "required": []}
            write_task_run_toml(self.task.task_dir, state["run"])
            state["review"]["cycles"] = [
                {"id": 1, "reviews": [{"head": baseline}], "findings": []},
                {"id": 2, "checks": [], "reviews": [], "findings": [], "results": [], "fixes": []},
            ]

        requests = []

        async def run(_task, attempt, request, _on_event):
            requests.append((attempt, request))
            raw.write_text(json.dumps({"output_head": head}))
            response = '{"summary":"Reviewed","findings":[]}' if len(requests) > 1 else 'try again'
            return RunResult(ok=True, text=response, session_id="review-session")

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(
            name="codex", binary="true", capabilities=RunnerCapabilities(supports_resume=True), run=run,
        ), aliases=("team-codex",))
        raw = self.task.task_dir / "raw.json"

        def review():
            orchestrator = TaskOrchestrator(registry=registry)
            return asyncio.run(orchestrator._drive_review_step(self.task, load_state(self.task), asyncio.Event()))

        with patch.object(engine_worker, "run_worker", run), patch.object(
            engine_worker, "worker_result_path", return_value=raw,
        ):
            with patch.object(wf_review, "review_complete", side_effect=Crash), self.assertRaises(Crash):
                review()
            saved = db.list_attempts(self.task.pk)[-1]
            self.assertEqual(saved["status"], "done")
            self.assertEqual(saved["subkey"], "review-cycle-2-initial-repair-1")
            self.assertFalse(saved["applied_at"])
            with mutate_state(self.task) as state:
                state["review"]["cycles"][0]["reviews"][-1]["head"] = head
            for status in ("running", "done"):
                with db.transaction() as conn:
                    conn.execute("UPDATE task_attempts SET status = ? WHERE id = ?", (status, saved["id"]))
                with self.assertRaisesRegex(RunweldError, "review assignment, range or executor changed"):
                    review()
            with self.assertRaisesRegex(RunweldError, "review assignment, range or executor changed"):
                apply_result(self.task, saved, [], registry=registry)
            with patch("runweld.engine.supervisor.require_hc"), patch(
                "runweld.engine.supervisor.has_unresolved_hc_worker", return_value=False,
            ):
                outcome = asyncio.run(TaskOrchestrator(registry=registry).drive_task(self.task))
            self.assertEqual(outcome["outcome"], "failed")
            self.assertIn(
                "review assignment, range or executor changed",
                read_run_status_record(self.task)["inspection"]["error"],
            )
            brief = self.task.task_dir / "briefs" / "reviewer-cycle-2-initial.md"
            self.assertIn(commit_range, brief.read_text())
            self.assertFalse(db.list_attempts(self.task.pk)[-1]["applied_at"])
            self.assertEqual(load_state(self.task)["review"]["cycles"][-1]["reviews"], [])
            with mutate_state(self.task) as state:
                state["review"]["cycles"][0]["reviews"][-1]["head"] = baseline
            self.assertEqual(review(), "continue")
            self.assertFalse(apply_result(self.task, saved, [], registry=registry))
        self.assertEqual(len(requests), 2)
        for attempt, request in requests:
            self.assertEqual(attempt["provider"], "codex")
            self.assertEqual(request.model, "pinned")
            self.assertIsNone(request.resume_session)
            self.assertIn(commit_range, request.prompt)
            self.assertEqual(json.loads(attempt["assignment_json"])["review"]["range"], commit_range)
        reviews = load_state(self.task)["review"]["cycles"][-1]["reviews"]
        self.assertEqual([item["range"] for item in reviews], [commit_range])

    def test_orphaned_agent_and_shell_reservations_remain_recoverable_build_live_process_recovery(self):
        dead_owner = 2**30
        acquired, _ = db.acquire_task_lease(self.task.pk, owner_pid=dead_owner, worktree_path=str(self.tree))
        self.assertTrue(acquired)
        worker = os.getpid()
        db.insert_attempt(
            self.task.pk, stage="build", subkey="phase-1", owner_pid=dead_owner,
            worker_pid=worker, assignment={"version": 11},
        )
        db.update_task_lease_worker(self.task.pk, worker_pid=worker, worker_pgid=None)
        db.insert_attempt(self.task.pk, stage="review", subkey="check-v11-command", provider="shell", owner_pid=dead_owner)
        db.insert_attempt(self.task.pk, stage="review", subkey="check-c1", provider="shell", owner_pid=dead_owner)
        self.assertEqual(db.mark_running_attempts_stopped(self.task.pk), 1)

        acquired, _ = db.acquire_task_lease(self.task.pk, owner_pid=worker, worktree_path=str(self.tree))
        self.assertTrue(acquired)
        self.assertEqual([row["status"] for row in db.list_attempts(self.task.pk)], ["running", "running", "stopped"])

    def test_lost_worker_after_commit_never_starts_replacement_build_recovery_evidence(self):
        with mutate_state(self.task) as state:
            state["stage"] = "build"
            state["alloc"]["setup_done"] = True
            state["rounds"] = [{
                "n": 1, "kind": "conflict", "notes": [], "status": "open",
                "before_head": self.head, "report": None,
            }]
        calls = []

        async def lose_worker(_task, attempt, _request, _event):
            mark_launch(attempt["id"])
            calls.append(True)
            git_run(["commit", "--allow-empty", "-m", "Worker committed before interruption"], cwd=self.tree)
            raise Crash()

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(name="openai", binary="true", capabilities=RunnerCapabilities(), run=lose_worker))
        worker = SimpleNamespace(
            run_worker=lose_worker,
            worker_result_path=lambda *_args: self.task.task_dir / "logs" / "absent.worker" / "result.json",
        )
        with patch.dict(sys.modules, {"runweld.engine.worker": worker}):
            with self.assertRaises(Crash):
                asyncio.run(TaskOrchestrator(registry=registry)._drive_build_step(self.task, load_state(self.task), asyncio.Event()))
            head_after_crash = git_run(["rev-parse", "HEAD"], cwd=self.tree)
            with self.assertRaisesRegex(RunweldError, "previous launch has no worker reservation"):
                asyncio.run(TaskOrchestrator(registry=registry)._drive_build_step(self.task, load_state(self.task), asyncio.Event()))
        self.assertNotEqual(head_after_crash, self.head)
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=self.tree), head_after_crash)
        self.assertEqual(len(calls), 1)
        self.assertEqual([attempt["status"] for attempt in db.list_attempts(self.task.pk)], ["running"])

    def test_raw_result_reuses_the_same_reservation_after_interruption_build_attempt_result(self):
        worker_path = self.task.task_dir / "logs" / "confirmed.worker" / "result.json"
        payload = {"status": "done", "became": "Saved worker output"}
        launched = []

        async def run(_task, attempt, _request, _event):
            if worker_path.is_file():
                return RunResult(ok=True, text=json.dumps(payload))
            mark_launch(attempt["id"])
            launched.append(True)
            worker_path.parent.mkdir()
            worker_path.write_text(json.dumps({"output_head": self.head}))
            raise Crash()

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(name="openai", binary="true", capabilities=RunnerCapabilities(), run=run))
        worker = SimpleNamespace(run_worker=run, worker_result_path=lambda *_args: worker_path)

        def orchestrate():
            return asyncio.run(TaskOrchestrator(registry=registry)._run_structured_attempt(
                self.task, load_state(self.task), stage="clarify", subkey="draft-clarify", role="planner",
                schema_kind="planner_turn", prompt="Test", validator=lambda parsed, _text: parsed,
            ))

        with patch.dict(sys.modules, {"runweld.engine.worker": worker}):
            with self.assertRaises(Crash):
                orchestrate()
            reserved = db.list_attempts(self.task.pk)[0]
            self.assertEqual(reserved["status"], "running")
            saved, _, result = orchestrate()
        self.assertEqual(len(launched), 1)
        self.assertEqual(saved["id"], reserved["id"])
        self.assertEqual(result, payload)
        self.assertEqual(len(db.list_attempts(self.task.pk)), 1)

    def test_explicit_resume_applies_finished_worker_saved_before_stop_build_attempt_result(self):
        with mutate_state(self.task) as state:
            state["stage"] = "build"
            state["alloc"]["setup_done"] = True
            state["rounds"] = [{
                "n": 1, "kind": "conflict", "notes": [], "status": "open",
                "before_head": self.head, "report": None,
            }]

        calls = self.task.task_dir / "calls"
        provider = self.task.task_dir / "fake-codex"
        provider.write_text(f"""#!/usr/bin/env python3
import json
from pathlib import Path
import subprocess
import sys

sys.stdin.read()
with Path({str(calls)!r}).open("a") as out:
    out.write("called" + chr(10))
subprocess.run(["git", "commit", "--allow-empty", "-m", "Recovered round changes"], check=True, stdout=subprocess.DEVNULL)
text = json.dumps({{"status": "done", "became": "Recovered round changes"}})
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": text}}}}))
""")
        provider.chmod(0o700)
        env = clean_env({"RUNWELD_HC_BIN": str(REPO_ROOT / "test/cli/fake_hc.py")})

        def orchestrator():
            return TaskOrchestrator(binary_overrides={"codex": str(provider)})

        def resume():
            return asyncio.run(orchestrator()._drive_build_step(self.task, load_state(self.task), asyncio.Event()))

        kwargs = {
            "stage": "build", "subkey": "round-1", "role": "implementer",
            "schema_kind": "implementer_round", "prompt": "Implement the round.",
            "validator": lambda *_: self.fail("the driver exited before validation"),
        }
        with patch.dict(os.environ, env):
            with patch("runweld.engine.runner.extract_json_object", side_effect=Crash), self.assertRaises(Crash):
                asyncio.run(orchestrator()._run_structured_attempt(self.task, load_state(self.task), **kwargs))
            reserved = db.list_attempts(self.task.pk)[0]
            raw = worker_result_path(self.task, reserved["id"])
            self.assertTrue(raw.is_file())
            self.assertEqual(reserved["status"], "running")
            with db.transaction() as conn:
                conn.execute("UPDATE task_attempts SET owner_pid = NULL, owner_start_token = '' WHERE id = ?", (reserved["id"],))
            write_run_status(self.task, {"outcome": "running", "stage": "build", "step": "build", "prior_attempt_id": 0})
            stopped = json.loads(run_cli(["stop", self.task.task_id, "--json"], cwd=self.tree, env=env, check=True).stdout)
            self.assertTrue(stopped["stopped"])
            self.assertEqual(stopped["state"], "idle")
            self.assertEqual(db.list_attempts(self.task.pk)[0]["status"], "stopped")
            self.assertIsNone(load_state(self.task)["rounds"][0]["report"])

            withheld = raw.with_name("withheld.json")
            raw.rename(withheld)
            with self.assertRaisesRegex(RunweldError, "stopped worker left no saved result"):
                resume()
            withheld.rename(raw)

            ready_path = raw.with_name("ready.json")
            ready = ready_path.read_text()
            ready_path.write_text(json.dumps({**json.loads(ready), "nonce": "wrong-nonce"}))
            with self.assertRaisesRegex(RunweldError, "identity|nonce"):
                resume()
            ready_path.write_text(ready)

            saved_head = git_run(["rev-parse", "HEAD"], cwd=self.tree)
            git_run(["commit", "--allow-empty", "-m", "Advance after worker finished"], cwd=self.tree)
            with self.assertRaisesRegex(RunweldError, "expected revision"):
                resume()
            git_run(["reset", "--keep", saved_head], cwd=self.tree)

            self.assertEqual(db.list_attempts(self.task.pk)[0]["status"], "stopped")
            self.assertIsNone(load_state(self.task)["rounds"][0]["report"])
            try:
                outcome = resume()
            except RunweldError as exc:
                self.fail(f"Explicit resume could not use the saved result: {exc}")
        self.assertEqual(outcome, "continue")
        state = load_state(self.task)
        self.assertEqual(state["rounds"][0]["report"]["became"], "Recovered round changes")
        self.assertEqual(len(state["review"]["cycles"]), 1)
        [saved] = db.list_attempts(self.task.pk)
        self.assertEqual(saved["id"], reserved["id"])
        self.assertTrue(saved["applied_at"])
        self.assertEqual(calls.read_text().splitlines(), ["called"])

    def test_exclusive_result_cannot_apply_to_a_new_revision_build_recovery_evidence(self):
        with mutate_state(self.task) as state:
            state["stage"] = "build"
            state["rounds"] = [{
                "n": 1, "kind": "conflict", "notes": [], "status": "open",
                "before_head": self.head, "report": None,
            }]
        attempt = db.insert_attempt(
            self.task.pk, stage="build", subkey="round-1", role="implementer",
            assignment={
                "version": 11, "schema": "implementer_round", "subkey": "round-1",
                "before_head": self.head,
                "scope": assignment_scope(self.task, load_state(self.task), "implementer_round", "round-1"),
            },
        )
        saved = db.finish_attempt(
            attempt["id"], status="done", result_head=self.head,
            result_json={"status": "done", "commits": [], "became": "Round changes"},
        )
        git_run(["commit", "--allow-empty", "-m", "Advance HEAD after worker completion"], cwd=self.tree)
        with self.assertRaisesRegex(RunweldError, "expected revision"):
            apply_result(self.task, saved, [["build", "round", "report", self.task.task_id, "--became", "Round changes"]])
        self.assertIsNone(load_state(self.task)["rounds"][0]["report"])
        rejected = db.list_attempts(self.task.pk)[0]
        self.assertIsNone(rejected["applied_at"])
        self.assertIn("expected revision", rejected["error"])
        self.assertEqual(json.loads(rejected["result_json"])["became"], "Round changes")

    def run_phase_report(self, outside_file, *, sibling=False, granted=False, explicit=False, late=False):
        with mutate_state(self.task) as state:
            state["stage"] = "build"
            state["alloc"]["setup_done"] = True
            state["run"]["checks"]["phases"] = {"1": ["test -f a.txt"]}
            state["plan"]["phases"] = [
                {"n": 1, "title": "Phase A", "status": "in progress", "territory": ["a.txt"], "waits": [],
                 "grants": [outside_file] if granted else []},
            ]
            if sibling:
                state["run"]["checks"]["phases"]["2"] = [f"test -f {outside_file}"]
                state["plan"]["phases"].append(
                    {"n": 2, "title": "Phase B", "status": "in progress", "territory": [outside_file], "waits": []},
                )
        worker_path = self.task.task_dir / "raw.json"
        commits = []

        async def run(*_args, **_kwargs):
            if not commits:
                for n, filename in enumerate(("a.txt", outside_file), start=1):
                    (self.tree / filename).write_text(f"{filename} version {n}")
                    git_run(["add", filename], cwd=self.tree)
                    git_run(["commit", "-m", f"Add {filename}"], cwd=self.tree)
                    commits.append(git_run(["rev-parse", "HEAD"], cwd=self.tree))
            worker_path.write_text(json.dumps({"output_head": commits[0] if late else commits[-1]}))
            return RunResult(ok=True, text=json.dumps({
                "status": "done", "became": "Phase A changes", "commits": commits[:1] if explicit else [],
                "checks": {"test -f a.txt": "passed"},
            }))

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(name="openai", binary="true", capabilities=RunnerCapabilities(), run=run))
        worker = SimpleNamespace(run_worker=run, worker_result_path=lambda *_: worker_path)
        orchestrator = TaskOrchestrator(registry=registry, max_parallel_phases=1)
        with patch.dict(sys.modules, {"runweld.engine.worker": worker}):
            outcome = asyncio.run(orchestrator._drive_build_step(self.task, load_state(self.task), asyncio.Event()))
        phase = load_state(self.task)["plan"]["phases"][0]
        return outcome, phase, commits, orchestrator._last_errors.get(self.task.full_id, "")

    def test_inference_rejects_unowned_commits_build_recovery_evidence(self):
        outcome, phase, _, error = self.run_phase_report("unowned.txt")
        self.assertEqual(outcome, "failed")
        self.assertIn("unowned.txt", error)
        self.assertIsNone(phase.get("report"))

    def test_inference_keeps_active_sibling_commits_separate_build_recovery_evidence(self):
        outcome, phase, commits, _ = self.run_phase_report("b.txt", sibling=True)
        self.assertEqual(outcome, "continue")
        self.assertEqual(phase["report"]["commits"], [commits[0]])

    def test_explicit_partial_report_rejects_unowned_commits_build_recovery_evidence(self):
        outcome, phase, _, error = self.run_phase_report("unowned.txt", explicit=True)
        self.assertEqual(outcome, "failed")
        self.assertIn("unowned.txt", error)
        self.assertIsNone(phase.get("report"))

    def test_explicit_report_allows_omitted_sibling_commit_build_recovery_evidence(self):
        outcome, phase, commits, _ = self.run_phase_report("b.txt", sibling=True, explicit=True)
        self.assertEqual(outcome, "continue")
        self.assertEqual(phase["report"]["commits"], [commits[0]])

    def test_explicit_report_allows_omitted_granted_commit_build_recovery_evidence(self):
        outcome, phase, commits, _ = self.run_phase_report("extra.txt", granted=True, explicit=True)
        self.assertEqual(outcome, "continue")
        self.assertEqual(phase["report"]["commits"], commits)

    def test_phase_cannot_absorb_later_own_commit_build_recovery_evidence(self):
        outcome, phase, commits, error = self.run_phase_report("a.txt", explicit=True, late=True)
        self.assertEqual(outcome, "failed")
        self.assertIn(commits[1][:12], error)
        self.assertEqual(phase["status"], "in progress")
        self.assertIsNone(phase.get("report"))
        attempt, = db.list_attempts(self.task.pk)
        self.assertEqual(attempt["status"], "done")
        self.assertEqual(attempt["result_head"], commits[0])
        self.assertIsNone(attempt["applied_at"])
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=self.tree), commits[1])

    def test_manual_phase_done_checks_omitted_commits_build_recovery_evidence(self):
        with mutate_state(self.task) as state:
            state["stage"] = "build"
            state["alloc"]["setup_done"] = True
            state["run"]["checks"]["phases"] = {"1": ["test -f a.txt"]}
            state["plan"]["phases"] = [
                {"n": 1, "title": "Phase A", "status": "waiting", "territory": ["a.txt"], "waits": [], "grants": []},
            ]

        def cli(*args, check=True):
            return run_cli(["build", *args], cwd=self.tree, check=check)

        cli("phase", "start", "1")
        for filename in ("a.txt", "unowned.txt"):
            (self.tree / filename).write_text(filename)
            git_run(["add", filename], cwd=self.tree)
            git_run(["commit", "-m", f"Add {filename}"], cwd=self.tree)
        owned = git_run(["rev-parse", "HEAD^"], cwd=self.tree)
        cli("phase", "report", "1", "--became", "Add a.txt", "--commit", owned,
            "--check", "test -f a.txt", "passed")
        rejected = cli("phase", "done", "1", check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("unowned.txt", rejected.stderr)
        cli("grant", "1", "unowned.txt")
        cli("phase", "done", "1")

    def test_phase_can_apply_after_sibling_commit_but_checks_reported_territory_build_recovery_evidence(self):
        with mutate_state(self.task) as state:
            state["stage"] = "build"
            state["plan"]["phases"] = [
                {"n": 1, "title": "Phase A", "status": "in progress", "territory": ["a.txt"], "waits": []},
                {"n": 2, "title": "Phase B", "status": "in progress", "territory": ["b.txt"], "waits": []},
            ]
            state["run"]["checks"]["phases"] = {"1": ["test -f a.txt"], "2": ["test -f b.txt"]}
        state = load_state(self.task)
        commits = {}
        for path in ("a.txt", "b.txt"):
            (self.tree / path).write_text(path)
            git_run(["add", path], cwd=self.tree)
            git_run(["commit", "-m", f"Add {path}"], cwd=self.tree)
            commits[path] = git_run(["rev-parse", "HEAD"], cwd=self.tree)

        def save_phase(commit, head):
            attempt = db.insert_attempt(
                self.task.pk, stage="build", subkey="phase-1", role="implementer",
                assignment={
                    "version": 11, "schema": "implementer_phase", "subkey": "phase-1",
                    "before_head": self.head,
                    "scope": assignment_scope(self.task, state, "implementer_phase", "phase-1"),
                },
            )
            return db.finish_attempt(
                attempt["id"], status="done", result_head=head,
                result_json={"status": "done", "commits": [commit], "became": "Phase A result",
                             "checks": {"test -f a.txt": "passed"}},
            )

        def apply_phase(attempt, commit):
            return apply_result(self.task, attempt, [
                ["build", "phase", "report", "1", self.task.task_id, "--became", "Phase A result", "--commit", commit,
                 "--check", "test -f a.txt", "passed"],
                ["build", "phase", "done", "1", self.task.task_id],
            ])

        wrong = save_phase(commits["b.txt"], commits["b.txt"])
        with self.assertRaisesRegex(RunweldError, "outside Phase 1 territory"):
            apply_phase(wrong, commits["b.txt"])
        self.assertIsNone(load_state(self.task)["plan"]["phases"][0].get("report"))

        right = save_phase(commits["a.txt"], commits["a.txt"])
        self.assertTrue(apply_phase(right, commits["a.txt"]))
        self.assertEqual(load_state(self.task)["plan"]["phases"][0]["status"], "done")
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=self.tree), commits["b.txt"])

    def test_clear_blocker_resumes_exhausted_failed_reviewer_series(self):
        with mutate_state(self.task) as state:
            state["stage"] = "review"
            state["plan"]["done_cases"] = []
            state["run"]["checks"] = {"phase": [], "full": [], "required": []}
            write_task_run_toml(self.task.task_dir, state["run"])
            state["review"]["cycles"] = [
                {"id": 1, "checks": [], "reviews": [], "findings": [], "results": [], "fixes": []},
            ]
            # Park judge with a pending question so drive_task stops right after review finishes.
            state["judge"]["pending_question"] = {"question": "Confirm?", "answer": ""}

        calls = []
        raw = self.task.task_dir / "raw-clear.json"

        async def run(_task, attempt, _request, _on_event):
            calls.append(attempt["subkey"])
            raw.write_text(json.dumps({"output_head": self.head}))
            # First two attempts (initial + repair-1) return non-JSON to exhaust max_repairs.
            if len(calls) <= 2:
                return RunResult(ok=True, text="not json at all", session_id="rev-s1")
            return RunResult(ok=True, text='{"summary":"Clean review","findings":[]}', session_id="rev-s2")

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(
            name="codex", binary="true", capabilities=RunnerCapabilities(supports_resume=True), run=run,
        ), aliases=("openai",))

        with patch.object(engine_worker, "run_worker", run), patch.object(
            engine_worker, "worker_result_path", return_value=raw,
        ), patch("runweld.engine.supervisor.require_hc"), patch(
            "runweld.engine.supervisor.has_unresolved_hc_worker", return_value=False,
        ):
            orch = TaskOrchestrator(registry=registry)
            first = asyncio.run(orch.drive_task(self.task))
            self.assertEqual(first["outcome"], "failed", first)
            self.assertIn("--clear-blocker", first["next_action"])
            self.assertEqual(calls, ["review-cycle-1-initial", "review-cycle-1-initial-repair-1"])
            failed_ids = [a["id"] for a in db.list_attempts(self.task.pk)]
            self.assertEqual(len(failed_ids), 2)

            # Plain run stays safely blocked without dispatching another worker.
            plain = asyncio.run(orch.drive_task(self.task))
            self.assertEqual(plain["outcome"], "failed", plain)
            self.assertIn("--clear-blocker", plain["next_action"])
            self.assertEqual(len(calls), 2)

            # Explicit --clear-blocker on clean worktree and unchanged HEAD supersedes and succeeds.
            cleared = asyncio.run(orch.drive_task(self.task, clear_blocker=True))
            self.assertEqual(cleared["outcome"], "waiting_human", cleared)
            self.assertEqual(calls, ["review-cycle-1-initial", "review-cycle-1-initial-repair-1", "review-cycle-1-initial"])
            ack = read_run_status_record(self.task).get("inspection_ack") or {}
            self.assertEqual(ack.get("failed_attempt_ids"), failed_ids)
            reviews = load_state(self.task)["review"]["cycles"][-1]["reviews"]
            self.assertEqual(len(reviews), 1)
            self.assertEqual(reviews[0]["assignment"], "cycle-1-initial")

    def test_clear_blocker_guards_dirty_worktree_and_moved_head_for_failed_attempt(self):
        with mutate_state(self.task) as state:
            state["stage"] = "review"
            state["plan"]["done_cases"] = []
            state["run"]["checks"] = {"phase": [], "full": [], "required": []}
            write_task_run_toml(self.task.task_dir, state["run"])
            state["review"]["cycles"] = [
                {"id": 1, "checks": [], "reviews": [], "findings": [], "results": [], "fixes": []},
            ]
            state["judge"]["pending_question"] = {"question": "Confirm?", "answer": ""}

        calls = []
        raw = self.task.task_dir / "raw-guard.json"

        async def run(_task, attempt, _request, _on_event):
            calls.append(attempt["subkey"])
            raw.write_text(json.dumps({"output_head": self.head}))
            if len(calls) == 1:
                return RunResult(ok=False, error="runner timed out after 1800s")
            return RunResult(ok=True, text='{"summary":"Clean after retry","findings":[]}', session_id="rev-ok")

        registry = RunnerRegistry()
        registry.register(SimpleNamespace(
            name="codex", binary="true", capabilities=RunnerCapabilities(supports_resume=True), run=run,
        ), aliases=("openai",))

        with patch.object(engine_worker, "run_worker", run), patch.object(
            engine_worker, "worker_result_path", return_value=raw,
        ), patch("runweld.engine.supervisor.require_hc"), patch(
            "runweld.engine.supervisor.has_unresolved_hc_worker", return_value=False,
        ):
            orch = TaskOrchestrator(registry=registry)
            first = asyncio.run(orch.drive_task(self.task))
            self.assertEqual(first["outcome"], "failed", first)
            self.assertIn("--clear-blocker", first["next_action"])
            self.assertEqual(len(calls), 1)

            # Dirty worktree blocks even --clear-blocker.
            dirty_file = self.tree / "leftover.txt"
            dirty_file.write_text("uncommitted\n", encoding="utf-8")
            blocked_dirty = asyncio.run(orch.drive_task(self.task, clear_blocker=True))
            self.assertEqual(blocked_dirty["outcome"], "failed", blocked_dirty)
            self.assertIn("uncommitted changes", blocked_dirty["error"])
            self.assertEqual(len(calls), 1)
            dirty_file.unlink()

            # Moved HEAD blocks even --clear-blocker.
            (self.tree / "moved.txt").write_text("moved\n", encoding="utf-8")
            git_run(["add", "moved.txt"], cwd=self.tree)
            git_run(["commit", "-m", "Unexpected commit"], cwd=self.tree)
            blocked_head = asyncio.run(orch.drive_task(self.task, clear_blocker=True))
            self.assertEqual(blocked_head["outcome"], "failed", blocked_head)
            self.assertIn("branch HEAD moved", blocked_head["error"])
            self.assertEqual(len(calls), 1)

            # After restoring expected HEAD and clean worktree, --clear-blocker resumes cleanly.
            git_run(["reset", "--hard", self.head], cwd=self.tree)
            resumed = asyncio.run(orch.drive_task(self.task, clear_blocker=True))
            self.assertEqual(resumed["outcome"], "waiting_human", resumed)
            self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
