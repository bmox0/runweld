"""Tests for engine decisions, round grants, owner comments, recovery, and mandatory check guards."""
from __future__ import annotations

import asyncio
from contextlib import chdir, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from runweld.cli.main import main
from runweld.core.structured import format_output_schema
from runweld.engine import supervisor
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import read_run_status, write_run_status
from runweld.engine.worker import worker_result_path
from runweld.errors import RunweldError
from runweld.guides.loader import load_role_guide
from runweld.runners import RunResult
from runweld.state import db
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from runweld.workflow.build import start_feedback_round
from v9_helpers import git_run, init_state_env, make_repo, onboard_repo, run_cli


class Decisions(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cli_dir = Path(__file__).resolve().parent
        self.enterContext(patch.dict(os.environ, {
            "RUNWELD_HC_BIN": str((cli_dir / "fake_hc.py").resolve()),
            "RUNWELD_HERDR_BIN": str((cli_dir / "disabled-herdr").resolve()),
        }))
        self.state_dir = init_state_env(tmp)
        repo = make_repo(tmp)
        onboard_repo(repo, state_dir=self.state_dir)
        task = json.loads(run_cli(
            ["task", "start", "decisions", "--goal", "Exercise decisions",
             "--primary", "fixture", "--primary-provider", "codex",
             "--secondary", "fixture", "--secondary-provider", "codex", "--json"],
            cwd=repo, state_dir=self.state_dir, check=True,
        ).stdout)
        self.tree = Path(task["worktree"])
        self.ref = resolve_task_ref(cwd=self.tree, task_id=task["id"])
        self.head = self.git("rev-parse", "HEAD")
        self.engine = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"})
        with mutate_state(self.ref) as state:
            state["stage"] = "review"
            state["alloc"]["setup_done"] = True
            state["run"]["checks"] = {"phase": [], "full": [], "required": []}
            state["review"]["cycles"] = [{
                "id": 1, "round": None, "head": self.head,
                "checks": [], "reviews": [], "findings": [], "results": [], "fixes": [],
            }]

    def cli(self, *args, check=True):
        return run_cli(list(args), cwd=self.tree, state_dir=self.state_dir, check=check)

    def git(self, *args):
        return git_run(list(args), cwd=self.tree)

    def worker_result(self, attempt, payload, *, cwd=None):
        path = worker_result_path(self.ref, attempt["id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        head = git_run(["rev-parse", "HEAD"], cwd=cwd) if cwd is not None else self.git("rev-parse", "HEAD")
        path.write_text(json.dumps({"output_head": head}))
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

    def capped_round(self):
        self.request_round("--note", "Preserve the public behavior", "off-plan")
        self.assertEqual(self.judge_step(), "waiting_human")
        return load_state(self.ref)

    def reach_round_cap(self):
        self.review()
        self.request_round("--predicted", "round", "--engine", "fixture")
        self.assertEqual(self.judge_step(), "continue")
        self.close_round()
        return json.loads(self.cli(
            "human-gate", "note", "add", "--text", "Separate human feedback", "--cause", "bug", "--json",
        ).stdout)

    def check_granted_round_briefs(self, state, owner_comment=None):
        rnd = state["rounds"][-1]
        first, second = rnd["notes"]
        expected = (
            f"## Items to address\n\n- Note #{first} [bug]: Fix the edge case\n"
            f"- Note #{second} [off-plan]: Preserve the public behavior\n\n"
        )
        if owner_comment is not None:
            expected += f"## Owner comment\n\n{owner_comment}\n\n"
        expected += (
            "Keep each note's original author. A human grant for another judge round leaves the notes "
            "attributed to the judge. Supply `note_sources` only for the human note IDs required below.\n\n"
        )
        suffix = f"\n\n---\n\n{load_role_guide('implementer').strip()}\n"
        guided = json.loads(self.cli("build", "round", "brief", "--json").stdout)
        brief = Path(guided["brief"])
        guided_expected = (
            f'Report with: `runweld build round report {self.ref.task_id} --became "..." [--commit <sha>]`'
        )
        self.assertEqual(
            brief.read_bytes().split(b"## Items to address", 1)[1],
            (expected + guided_expected + suffix).removeprefix("## Items to address").encode(),
        )
        seen = []

        async def worker(_task, attempt, req, _event):
            seen.append(req.prompt)
            self.assertEqual(brief.read_bytes(), req.prompt.encode())
            return self.worker_result(attempt, {"status": "done", "became": "Applied Judge notes", "commits": []})

        with patch("runweld.engine.worker.run_worker", worker):
            self.assertEqual(asyncio.run(self.engine._drive_build_step(self.ref, state, asyncio.Event())), "continue")
        worker_expected = format_output_schema("implementer_round", human_note_ids=[]).rstrip("\n")
        self.assertEqual([p.partition("## Items to address")[2] for p in seen], [
            (expected + worker_expected + suffix).removeprefix("## Items to address"),
        ])

    def test_commented_grant_validates_before_submission(self):
        comment = "  Owner guidance\n"
        for args, error in (
            (("--owner-comment", comment), "requires --grant-round"),
            (("--grant-round", "--owner-comment", " \t\n"), "must be non-empty"),
            (("--grant-round", "--owner-comment", comment, "--prep"), "--prep/--message"),
            (("--grant-round", "--owner-comment", comment, "--message", "plan"), "--prep/--message"),
            (("--grant-round", "--owner-comment", comment), "no pending Judge round limit"),
        ):
            with self.subTest(args=args):
                result = self.cli("run", *args, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
        self.assertFalse(supervisor._intent_path(self.ref).exists())

        self.reach_round_cap()
        capped = self.capped_round()
        self.addCleanup(self.cli, "daemon", "stop", check=False)
        self.cli("daemon", "start")
        record = supervisor._daemon_record()
        meta = supervisor._read(record)
        supervisor._write(record, {k: v for k, v in meta.items() if k != "owner_comment"})
        try:
            result = self.cli("run", "--grant-round", "--owner-comment", comment, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("daemon does not support --owner-comment", result.stderr)
        finally:
            supervisor._write(record, meta)
        with self.assertRaisesRegex(RunweldError, "exceeds the daemon message limit"):
            supervisor.run_supervised(self.ref, grant_round=True, owner_comment="🍀" * 90_000)
        request = {"id": "a" * 32, "project": self.ref.project.key, "task_id": self.ref.task_id,
                   "env": {}, "grant_round": True, "owner_comment": comment}
        for options, error in (
            ({"grant_round": False}, "requires --grant-round"),
            ({"message": "plan"}, "--prep/--message"),
            ({"owner_comment": None}, "must be non-empty"),
            ({"owner_comment": " \n"}, "must be non-empty"),
            ({"owner_comment": "left\0right"}, "must be non-empty"),
            ({"owner_comment": "\ud800"}, "must contain valid UTF-8"),
            ({}, "round-limit decision changed before submission"),
        ):
            with socket.create_connection(("127.0.0.1", meta["port"]), timeout=5) as client:
                supervisor._send(client, {"token": meta["auth"], "request": {**request, **options}})
                ack = supervisor._receive(client)
            self.assertFalse(ack["ok"], ack)
            self.assertIn(error, ack["error"])
        self.assertFalse(supervisor._intent_path(self.ref).exists())
        self.assertEqual(load_state(self.ref), capped)
        with mutate_state(self.ref) as state:
            state["judge"]["pending_question"] = {"text": "Proceed?", "answer": None}
        result = self.cli("run", "--grant-round", "--owner-comment", comment, check=False)
        self.assertIn("answer the pending judge question", result.stderr)
        with mutate_state(self.ref) as state:
            state["judge"]["pending_question"] = None
            state["judge"]["verdicts"][-1]["stopped"] = True
        result = self.cli("run", "--grant-round", "--owner-comment", comment, check=False)
        self.assertIn("different judged revision", result.stderr)
        self.assertFalse(supervisor._intent_path(self.ref).exists())

    def test_bare_grant_preserves_round_briefs_and_separate_human_feedback(self):
        """build#round-authorship, build#round-limit-decision"""
        human_note = self.reach_round_cap()
        capped = self.capped_round()
        with patch.object(self.engine, "_drive_build_step", return_value="waiting_human"):
            result = asyncio.run(self.engine.drive_task(self.ref, grant_round=True))
        self.assertEqual(result["stage"], "build", result)
        state = load_state(self.ref)
        self.assertEqual(state["rounds"][-1]["notes"], capped["judge"]["verdicts"][-1]["notes"])
        self.assertNotIn("owner_comment", state["rounds"][-1])
        self.assertEqual(state["notes"][human_note["n"] - 1], human_note)
        self.check_granted_round_briefs(state)

    def test_owner_comment_stays_on_its_granted_judge_round(self):
        """build#round-limit-decision"""
        human_note = self.reach_round_cap()
        capped = self.capped_round()
        blocker = capped["build_blocker"]
        comment = "  Review café and {{items_block}}.  \n\n\n\tKeep this indentation.  \n"

        for options in ({}, {"grant": {**blocker, "verdict_index": -1}}, {"grant": blocker, "conflict": "merge"}):
            with self.assertRaises(RunweldError):
                start_feedback_round(self.ref, owner_comment=comment, **options)
            self.assertEqual(load_state(self.ref), capped)
        with self.assertRaises(RunweldError):
            start_feedback_round(self.ref, grant=blocker, owner_comment=" \n\t")
        self.assertEqual(load_state(self.ref), capped)

        start_feedback_round(self.ref, grant=blocker, owner_comment=comment)
        state = json.loads(self.cli("task", "status", "--json").stdout)
        rnd = state["rounds"][-1]
        self.assertEqual((rnd["n"], rnd["kind"], rnd["owner_comment"]), (2, "judge", comment))
        self.assertEqual(rnd["notes"], capped["judge"]["verdicts"][-1]["notes"])
        self.assertEqual(state["judge"]["auto_rounds_extra"], 1)
        self.assertEqual(state["judge"]["judge_rounds_streak"], capped["judge"]["judge_rounds_streak"])
        self.assertIsNone(state["build_blocker"])
        expected_notes = [
            dict(note, status="in-round", round=rnd["n"]) if note["n"] in rnd["notes"] else note
            for note in capped["notes"]
        ]
        self.assertEqual(state["notes"], expected_notes)
        self.check_granted_round_briefs(load_state(self.ref), comment)

        (self.ref.task_dir / "briefs" / "round-2.md").unlink()
        self.review()
        later = self.capped_round()
        start_feedback_round(self.ref, grant=later["build_blocker"])
        state = load_state(self.ref)
        self.assertNotIn("owner_comment", state["rounds"][-1])
        self.assertEqual(state["notes"][human_note["n"] - 1], human_note)
        self.check_granted_round_briefs(state)
        history = json.loads(self.cli("task", "status", "--json").stdout)["rounds"]
        self.assertEqual(history[1]["owner_comment"], comment)
        self.assertEqual(history[1]["status"], "done")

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
            paths = {1: "a.txt", 2: "b.txt", 3: "c.txt"}
            state["run"]["checks"]["phases"] = {str(n): [f"test -f {path}"] for n, path in paths.items()}
            state["plan"]["phases"] = [{
                "n": n, "title": f"Phase {n}", "status": "in progress",
                "territory": [path], "waits": [], "report": None,
            } for n, path in paths.items()]

        async def worker(_task, attempt, req, _event):
            if attempt["subkey"] == "phase-1":
                raise RunweldError("provider-stalled", "Phase 1 provider stalled")
            if attempt["subkey"] == "phase-2":
                return self.worker_result(attempt, {"status": "blocked", "reason": "question", "question": "Confirm Phase 2?"}, cwd=req.cwd)
            (req.cwd / "c.txt").write_text("Phase 3 work\n")
            git_run(["add", "c.txt"], cwd=req.cwd)
            git_run(["commit", "-m", "Complete Phase 3"], cwd=req.cwd)
            return self.worker_result(attempt, {
                "status": "done", "became": "Completed Phase 3", "commits": [git_run(["rev-parse", "HEAD"], cwd=req.cwd)],
                "checks": {"test -f c.txt": "passed"},
            }, cwd=req.cwd)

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


if __name__ == "__main__":
    unittest.main()
