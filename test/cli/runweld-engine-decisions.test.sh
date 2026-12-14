#!/usr/bin/env bash
set -euo pipefail
python3 -B - <<'PY'
import asyncio
from contextlib import chdir, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path("test/cli").resolve()))
sys.path.insert(0, str(Path("src").resolve()))

from v9_helpers import git_run, init_state_env, make_repo, onboard_repo, run_cli
from runweld.cli.main import main
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import read_run_status, write_run_status
from runweld.engine.worker import worker_result_path
from runweld.errors import RunweldError
from runweld.runners import RunResult
from runweld.state import db
from runweld.state.store import load_state, mutate_state, resolve_task_ref


class Decisions(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "RUNWELD_HC_BIN": str(Path("test/cli/fake_hc.py").resolve()),
            "RUNWELD_HERDR_BIN": str(Path("test/cli/disabled-herdr").resolve()),
        }))
        self.state_dir = init_state_env(tmp)
        repo = make_repo(tmp)
        onboard_repo(repo, state_dir=self.state_dir)
        task = json.loads(run_cli(
            ["task", "start", "decisions", "--goal", "Exercise decisions", "--json"],
            cwd=repo, state_dir=self.state_dir, check=True,
        ).stdout)
        self.tree = Path(task["worktree"])
        self.ref = resolve_task_ref(cwd=self.tree, task_id=task["id"])
        self.head = self.git("rev-parse", "HEAD")
        self.engine = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"})
        with mutate_state(self.ref) as state:
            state["stage"] = "review"
            state["alloc"]["setup_done"] = True
            state["plan"]["gate_level"] = "small"
            state["run"]["executors"]["secondary"] = {"provider": "codex", "model": "fixture"}
            state["run"]["checks"] = {"phase": [], "full": [], "required": []}
            state["review"]["cycles"] = [{
                "id": 1, "round": None, "gate_level": "small", "head": self.head,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]

    def cli(self, *args, check=True):
        return run_cli(list(args), cwd=self.tree, state_dir=self.state_dir, check=check)

    def git(self, *args):
        return git_run(list(args), cwd=self.tree)

    def worker_result(self, attempt, payload):
        path = worker_result_path(self.ref, attempt["id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"output_head": self.git("rev-parse", "HEAD")}))
        return RunResult(ok=True, text=json.dumps(payload))

    def review(self):
        brief = json.loads(self.cli("review", "brief", "--json").stdout)
        self.cli("review", "complete", "--assignment", brief["assignment"], "--range", brief["range"])

    def request_round(self, *args):
        self.cli("judge", "verdict", "round", "--report", "Request a fix", "--note", "Fix the edge case", "bug", *args)

    def judge_step(self):
        return asyncio.run(self.engine._drive_judge_step(self.ref, load_state(self.ref), asyncio.Event()))

    def close_round(self):
        self.cli("build", "round", "report", "--became", "Addressed feedback")
        self.cli("build", "round", "done")
        self.review()

    def test_restarted_review_keeps_unanswered_fix_waiting(self):
        """build#live-process-recovery"""
        launches = []
        with mutate_state(self.ref) as state:
            state["review"]["cycles"][-1]["fixes"] = [{
                "n": 1, "status": "open", "before_head": self.head, "items": [], "report": None,
            }]

        async def worker(_task, attempt, _req, _event):
            launches.append(attempt["subkey"])
            return self.worker_result(attempt, {"status": "blocked", "reason": "question", "question": "Which edge case?"})

        with patch("runweld.engine.worker.run_worker", worker):
            self.assertEqual(asyncio.run(self.engine.drive_task(self.ref))["outcome"], "waiting_human")
            for recovered in (True, False):
                if recovered:
                    write_run_status(self.ref, {"outcome": "running", "stage": "review", "step": "review", "prior_attempt_id": 0})
                result = asyncio.run(self.engine.drive_task(self.ref))
                self.assertEqual(result["outcome"], "waiting_human", result)
                self.assertEqual(launches, ["fix-c1-1"])
                self.assertEqual(result["state"], "waiting", result)
                self.assertIn("Which edge case?", result["reason"])
        self.assertTrue(db.list_attempts(self.ref.pk)[0]["applied_at"])
        self.cli("review", "fix", "report", "--became", "Human resolved the fix")
        self.cli("review", "fix", "done")
        self.assertIsNone(load_state(self.ref)["build_blocker"])

    def test_stall_records_failure_and_preserves_sibling_progress_and_question(self):
        """build#run-failure, build#recovery-evidence"""
        with mutate_state(self.ref) as state:
            state["stage"] = "build"
            state["plan"]["phases"] = [{
                "n": n, "title": f"Phase {n}", "status": "in progress",
                "territory": [path], "waits": [], "report": None,
            } for n, path in enumerate(("a.txt", "b.txt", "c.txt"), start=1)]

        async def worker(_task, attempt, _req, _event):
            if attempt["subkey"] == "phase-1":
                raise RunweldError("provider-stalled", "Phase 1 provider stalled")
            if attempt["subkey"] == "phase-2":
                return self.worker_result(attempt, {"status": "blocked", "reason": "question", "question": "Confirm Phase 2?"})
            (self.tree / "c.txt").write_text("Phase 3 work\n")
            self.git("add", "c.txt")
            self.git("commit", "-m", "Complete Phase 3")
            return self.worker_result(attempt, {"status": "done", "became": "Completed Phase 3", "commits": [self.git("rev-parse", "HEAD")]})

        with patch("runweld.engine.worker.run_worker", worker):
            result = asyncio.run(self.engine.drive_task(self.ref))
        state = load_state(self.ref)
        self.assertEqual(state["plan"]["phases"][2]["status"], "done")
        self.assertEqual(state["build_blocker"]["question"], "Confirm Phase 2?")
        self.assertEqual(result["outcome"], "failed", result)
        self.assertEqual(result["state"], "blocked", result)
        self.assertIn("Phase 1 provider stalled", read_run_status(self.ref)["error"])
        notices = [json.loads(p.read_text()) for p in (self.ref.task_dir / ".run-notifications").glob("*.json")]
        self.assertTrue(any("Phase 1 provider stalled" in n["cause"] for n in notices), notices)

    def test_review_pause_drains_an_admitted_shell_check(self):
        """build#live-process-recovery"""
        cmd = "sleep 0.2"
        with mutate_state(self.ref) as state:
            state["run"]["checks"].update(full=[cmd], required=[cmd])

        async def pause_reviewer(*args, **kwargs):
            self.engine._paused_dispatch.add(self.ref.full_id)
            raise asyncio.CancelledError

        with patch.object(self.engine, "_run_structured_attempt", pause_reviewer):
            result = asyncio.run(self.engine.drive_task(self.ref))
        self.assertEqual(result["outcome"], "paused", result)
        self.assertTrue(db.list_attempts(self.ref.pk)[0]["applied_at"], "pause left the admitted check unapplied")

    def test_grant_starts_one_current_round_after_manual_override(self):
        """build#round-limit-decision"""
        self.review()
        self.request_round("--predicted", "round", "--engine", "fixture")
        self.assertEqual(self.judge_step(), "continue")
        self.close_round()
        self.request_round()
        bypass = self.cli("build", "round", "start", check=False)
        self.assertIn("round-limit", bypass.stderr)
        self.assertEqual(self.judge_step(), "waiting_human")
        self.cli("judge", "verdict", "pass", "--report", "Continue to manual review")
        self.cli("judge", "land", "backup")
        self.cli("judge", "land", "record", "--head", self.head)
        self.cli("judge", "land", "verify")
        note = json.loads(self.cli("human-gate", "note", "add", "--text", "Human feedback", "--cause", "bug", "--json").stdout)
        self.cli("build", "round", "start")
        self.cli("human-gate", "note", "edit", str(note["n"]), "--source", "missed")
        self.close_round()

        self.request_round()
        self.assertEqual(self.judge_step(), "waiting_human")
        with patch.object(self.engine, "_drive_build_step", return_value="waiting_human"):
            granted = asyncio.run(self.engine.drive_task(self.ref, grant_round=True))
        self.assertEqual(granted["stage"], "build", granted)
        state = load_state(self.ref)
        self.assertEqual([rnd["kind"] for rnd in state["rounds"]], ["judge", "human", "judge"])
        self.assertEqual(state["rounds"][-1]["notes"], state["judge"]["verdicts"][-1]["notes"])
        self.assertEqual(state["judge"]["auto_rounds_extra"], 1)
        self.assertIsNone(state["build_blocker"])
        self.close_round()
        self.request_round()
        self.assertEqual(self.judge_step(), "waiting_human")
        self.assertEqual(len(load_state(self.ref)["rounds"]), 3)
        self.git("commit", "--allow-empty", "-m", "Unjudged change")
        stale = asyncio.run(self.engine.drive_task(self.ref, grant_round=True))
        self.assertEqual(stale["outcome"], "failed", stale)
        self.assertIn("different judged revision", stale["error"])
        self.assertEqual(load_state(self.ref)["judge"]["auto_rounds_extra"], 1)
        self.assertEqual(load_state(self.ref)["build_blocker"]["reason"], "max_auto_rounds")

        self.git("reset", "--hard", self.head)
        with mutate_state(self.ref) as state:
            legacy_blocker = state["build_blocker"]
            legacy_blocker.pop("verdict_index")
            state["build_blocker"] = None
        self.request_round()
        with mutate_state(self.ref) as state:
            state["build_blocker"] = legacy_blocker
        superseded = asyncio.run(self.engine.drive_task(self.ref, grant_round=True))
        self.assertIn("different judged revision, cycle, or verdict", superseded["error"])
        self.assertEqual(len(load_state(self.ref)["rounds"]), 3)

    def test_nested_failures_exit_nonzero_and_keep_the_recorded_decision(self):
        """build#live-process-recovery"""
        self.review()
        self.request_round("--question", "Confirm the change?", "--predicted", "round", "--engine", "fixture")
        failure = {"ok": False, "outcome": "failed", "stage": "judge", "error": "Worker not confirmed"}
        exit_codes = []
        for args in (
            ["judge", "answer", "--text", "Confirmed", "--run"],
            ["build", "round", "start", "--run", "--detach"],
        ):
            stdout = StringIO()
            with (
                chdir(self.tree), redirect_stdout(stdout),
                patch("runweld.engine.supervisor.run_supervised", return_value=failure),
            ):
                code = main([*args, "--json"])
            exit_codes.append(code)
            self.assertEqual(json.loads(stdout.getvalue())["run"], failure)
        state = load_state(self.ref)
        self.assertEqual(state["judge"]["pending_question"]["answer"], "Confirmed")
        self.assertEqual(state["rounds"][-1]["status"], "open")
        self.assertEqual(exit_codes, [1, 1])

    def test_stopped_verdict_with_failed_required_check_cannot_land(self):
        """run#mandatory-checks"""
        with mutate_state(self.ref) as state:
            state["run"]["checks"]["required"] = ["false"]
        self.cli("review", "checks", "record", "--cmd", "false", "--exit", "1")
        self.review()
        self.request_round("--engine", "fixture", "--predicted", "round", "--decide", "check-1", "round", "Fix")
        for _ in range(3):
            self.request_round("--decide", "check-1", "round", "Fix")
        self.assertTrue(load_state(self.ref)["judge"]["verdicts"][-1]["stopped"])
        backup = self.cli("judge", "land", "backup", check=False)
        self.assertNotEqual(backup.returncode, 0, backup)
        self.assertIn("mandatory-check-failed", backup.stderr)
        self.assertEqual(load_state(self.ref)["judge"]["land"]["backups"], [])
        result = asyncio.run(self.engine.drive_task(self.ref))
        self.assertIn("cannot land without passing", result["error"])
        self.assertEqual(db.list_attempts(self.ref.pk), [])


unittest.main()
PY
