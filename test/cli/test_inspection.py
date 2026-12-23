"""Tests for inspection blockers, superseding run status, and recovery acknowledgment."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import record_run_failure, write_run_status
from runweld.runners import RunResult
from runweld.state import db
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from runweld.ui.snapshot import build_global_snapshot
from cli_helpers import complete_clarify, git_run, init_state_env, make_repo, onboard_repo, run_cli, write_run_contract


class TestRunweldInspection(unittest.TestCase):
    def test_inspection_and_run_failure_superseding(self) -> None:
        with ExitStack() as cleanup:
            tmp = Path(cleanup.enter_context(tempfile.TemporaryDirectory())).resolve()
            sdir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=sdir)

            def cli(*args, cwd=repo, check=True):
                return run_cli(list(args), cwd=cwd, state_dir=sdir, check=check)

            cleanup.callback(cli, "daemon", "stop", check=False)

            def task(tid):
                started = json.loads(cli("task", "start", tid, "--goal", tid, "--json").stdout)
                return resolve_task_ref(task_id=tid, cwd=Path(started["worktree"]))

            def at(ref, *args, check=True):
                return cli(*args, cwd=ref.worktree, check=check)

            def views(ref):
                snapshot, _ = build_global_snapshot()
                card = next(t for p in snapshot["projects"] for t in p["tasks"] if t["uid"] == ref.full_id)
                return [
                    payload["display_status"]
                    for payload in (
                        json.loads(at(ref, "next", "--json").stdout),
                        json.loads(at(ref, "task", "status", "--json").stdout),
                        card,
                    )
                ]

            def run(ref, *flags, ok=True):
                proc = at(ref, "run", *flags, "--json", check=False)
                assert (proc.returncode == 0) == ok, (proc.stdout, proc.stderr)
                assert proc.stdout, proc.stderr
                return json.loads(proc.stdout)

            def checked_review(ref):
                git_run(["commit", "--allow-empty", "-m", "Working commit"], cwd=ref.worktree)
                head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
                with mutate_state(ref) as st:
                    st["stage"] = "review"
                    st["run"]["checks"] = {"full": ["true"], "required": ["true"]}
                    st["review"]["cycles"] = [{
                        "id": 1,
                        "round": None,
                        "head": head,
                        "checks": [],
                        "reviews": [],
                        "findings": [],
                        "results": [],
                        "fixes": [],
                    }]
                at(ref, "review", "checks", "record", "--cmd", "true", "--exit", "0")
                brief = json.loads(at(ref, "review", "brief", "--json").stdout)
                at(ref, "review", "complete", "--assignment", brief["assignment"], "--range", brief["range"])
                return head

            # A same-stage CLI decision supersedes old run status across all views [build#run-failure].
            status = task("manual-progress")
            head = checked_review(status)
            verdict = ["judge", "verdict"]
            at(
                status,
                *verdict,
                "pass",
                "--report",
                "Reviewed",
                "--engine",
                "fixture",
                "--predicted",
                "pass",
                "--retro",
                "no",
                "--changes-json",
                json.dumps([{"behavior": "Working commit", "plan_ref": None, "unplanned_ok": True, "why": "Fixture review"}]),
            )
            record_run_failure(status, "judge run", "Fixture failure")
            for view in views(status):
                assert view["state"] == "blocked" and "Fixture failure" in view["reason"], view

            at(status, *verdict, "question", "--report", "Ask first", "--question", "Which behavior should we ship?")
            for view in views(status):
                assert (view["stage"], view["state"], view["checkpoint"]) == ("judge", "waiting", "judge-question"), view

            record_run_failure(status, "judge run", "A separate step failed")
            for view in views(status):
                assert view["state"] == "blocked" and "A separate step failed" in view["reason"], view

            for status_record in (
                {"outcome": "stopped", "step": "judge run"},
                {"outcome": "running", "stage": "judge", "step": "judge run", "pid": os.getpid(), "token": "expired"},
            ):
                write_run_status(status, status_record)
                if status_record["outcome"] == "stopped":
                    for view in views(status):
                        assert (view["state"], view["outcome"]) == ("idle", "stopped"), view
                at(status, *verdict, "question", "--report", "Updated question", "--question", "Which result should we keep?")
                for view in views(status):
                    assert (view["stage"], view["state"], view["checkpoint"]) == (
                        "judge",
                        "waiting",
                        "judge-question",
                    ), view

            record_run_failure(status, "judge run", "Old judge failure")
            at(status, "judge", "answer", "--text", "Keep the reviewed behavior")
            at(
                status,
                *verdict,
                "pass",
                "--report",
                "Ready to land",
                "--retro",
                "no",
                "--changes-json",
                json.dumps([{"behavior": "Working commit", "plan_ref": None, "unplanned_ok": True, "why": "Fixture review"}]),
            )
            at(status, "judge", "land", "backup")
            at(status, "judge", "land", "record", "--head", head)
            at(status, "judge", "land", "verify")
            at(status, "human-gate", "page", "write", "--guide", "Review the change.")
            for view in views(status):
                assert (view["stage"], view["state"], view["checkpoint"]) == (
                    "human-gate",
                    "waiting",
                    "human-acceptance",
                ), view
            assert load_state(status)["human_gate"]["acceptance"] is None

            # A question opened during a lander call supersedes its late outcome [build#run-failure].
            def make_lander(target, expected_outcome, ask_question):
                async def lander(_ref, attempt, _request, _event):
                    assert attempt["role"] == "lander", attempt
                    if ask_question:
                        at(
                            target,
                            *verdict,
                            "question",
                            "--report",
                            "New decision",
                            "--question",
                            "Which change should we land?",
                        )
                    return RunResult(ok=False, stopped=expected_outcome == "stopped", error="Late lander failure")

                return lander

            for tid, outcome, question in (
                ("late-failed", "failed", True),
                ("late-stopped", "stopped", True),
                ("current-failure", "failed", False),
            ):
                late = task(tid)
                checked_review(late)
                at(
                    late,
                    *verdict,
                    "pass",
                    "--report",
                    "Reviewed",
                    "--engine",
                    "fixture",
                    "--predicted",
                    "pass",
                    "--retro",
                    "no",
                    "--changes-json",
                    json.dumps([{"behavior": "Working commit", "plan_ref": None, "unplanned_ok": True, "why": "Fixture review"}]),
                )

                with patch("runweld.engine.worker.run_worker", make_lander(late, outcome, question)):
                    engine = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"})
                    result = asyncio.run(engine.drive_task(late))
                assert result["outcome"] == outcome, result
                for view in views(late):
                    if question:
                        assert (view["stage"], view["state"], view["checkpoint"]) == (
                            "judge",
                            "waiting",
                            "judge-question",
                        ), view
                    else:
                        assert view["state"] == "blocked" and "Late lander failure" in view["reason"], view
                if outcome == "failed":
                    assert "Late lander failure" in Path(result["log_path"]).read_text(encoding="utf-8")

            def questioned(tid):
                ref = task(tid)
                checked_review(ref)
                at(
                    ref,
                    *verdict,
                    "question",
                    "--report",
                    "Need direction",
                    "--question",
                    "Which result should we keep?",
                    "--engine",
                    "fixture",
                    "--predicted",
                    "pass",
                )
                return ref

            def inspection_required(ref, cause):
                failed = run(ref, ok=False)
                assert failed["outcome"] == "failed" and cause in failed["error"], failed
                assert cause in Path(failed["log_path"]).read_text(encoding="utf-8")
                for view in views(ref):
                    assert view["state"] == "blocked" and cause in view["reason"], view
                    assert view["next_action"] == f"runweld run {ref.task_id} --clear-blocker", view

            # A note and a daemon restart do not authorize replay of a lost step [build#run-failure].
            lost = questioned("lost-step")
            write_run_status(
                lost,
                {
                    "outcome": "running",
                    "step": "judge run",
                    "prior_attempt_id": 0,
                    "pid": os.getpid(),
                    "token": "expired",
                },
            )
            inspection_required(lost, "without a recoverable attempt")
            at(lost, "human-gate", "note", "add", "--text", "Unrelated observation", "--cause", "task")
            for view in views(lost):
                assert view["state"] == "blocked" and "without a recoverable attempt" in view["reason"], view
                assert view["next_action"] == f"runweld run {lost.task_id} --clear-blocker", view
            cli("daemon", "stop")
            cli("daemon", "start")
            inspection_required(lost, "without a recoverable attempt")
            cleared = run(lost, "--clear-blocker")
            assert cleared["state"] == "waiting" and cleared["checkpoint"] == "judge-question", cleared
            assert not db.list_attempts(lost.pk)

            # A phase start advances the log but a later manual report supersedes the orphaned driver [build#run-failure].
            phase = task("phase-progress")
            with mutate_state(phase) as st:
                st["stage"] = "build"
                st["alloc"]["setup_done"] = True
                st["plan"]["phases"] = [
                    {"n": 1, "title": "Phase 1", "status": "waiting", "territory": ["a.txt"], "waits": []}
                ]
                st["run"]["checks"]["phases"] = {"1": ["test -f a.txt"]}
            write_run_status(phase, {"outcome": "running", "step": "build", "pid": os.getpid(), "token": "expired"})
            at(phase, "build", "phase", "start", "1")
            for view in views(phase):
                assert view["state"] == "blocked" and "without a recoverable attempt" in view["reason"], view
            (phase.worktree / "a.txt").write_text("Manual implementation\n", encoding="utf-8")
            git_run(["add", "a.txt"], cwd=phase.worktree)
            git_run(["commit", "-m", "Implement Phase 1"], cwd=phase.worktree)
            head = git_run(["rev-parse", "HEAD"], cwd=phase.worktree)
            at(
                phase,
                "build",
                "phase",
                "report",
                "1",
                "--became",
                "Implemented Phase 1",
                "--commit",
                head,
                "--check",
                "test -f a.txt",
                "passed",
            )
            for view in views(phase):
                assert (view["stage"], view["state"]) == ("build", "idle"), view

            # Clearing an inspection cannot pass a live 10.x worker or acknowledge a different attempt.
            legacy = questioned("legacy-worker")
            with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as worker:
                first = db.insert_attempt(
                    legacy.pk,
                    stage="judge",
                    subkey="judge-c1",
                    role="judge",
                    provider="codex",
                    worker_pid=worker.pid,
                )
                try:
                    assert run(legacy, "--clear-blocker", ok=False)["outcome"] == "already_running"
                    assert worker.poll() is None
                finally:
                    worker.terminate()
            inspection_required(legacy, f"Unverified attempt #{first['id']}")
            assert run(legacy, "--clear-blocker")["checkpoint"] == "judge-question"
            cli("daemon", "stop")
            assert run(legacy)["checkpoint"] == "judge-question"
            second = db.insert_attempt(legacy.pk, stage="judge", subkey="judge-c1", role="judge", provider="codex")
            inspection_required(legacy, f"Unverified attempt #{second['id']}")
            assert len(db.list_attempts(legacy.pk)) == 2

            # Replacing a dead legacy lease preserves its uncertainty even when it had no attempt row.
            lease = questioned("legacy-lease")
            acquired, _ = db.acquire_task_lease(
                lease.pk,
                owner_pid=os.getpid(),
                owner_kind="herdr",
                owner_start_token="expired",
                worktree_path=str(lease.worktree),
            )
            assert acquired
            inspection_required(lease, "execution lease without a recorded outcome")
            assert db.get_task_lease(lease.pk) is None
            cli("daemon", "stop")
            inspection_required(lease, "execution lease without a recorded outcome")
            assert run(lease, "--clear-blocker")["checkpoint"] == "judge-question"
            assert not db.list_attempts(lease.pk)

            stopped = questioned("stopped-legacy")
            acquired, _ = db.acquire_task_lease(
                stopped.pk,
                owner_pid=os.getpid(),
                owner_kind="herdr",
                worktree_path=str(stopped.worktree),
            )
            assert acquired
            assert run(stopped, "--clear-blocker", ok=False)["outcome"] == "already_running"
            db.release_task_lease(stopped.pk, owner_pid=os.getpid())
            acquired, _ = db.acquire_task_lease(
                stopped.pk,
                owner_pid=os.getpid(),
                owner_kind="herdr",
                owner_start_token="expired",
                worktree_path=str(stopped.worktree),
            )
            assert acquired
            at(stopped, "stop")
            assert db.get_task_lease(stopped.pk) is None
            inspection_required(stopped, "execution lease without a recorded outcome")
            assert run(stopped, "--clear-blocker")["checkpoint"] == "judge-question"

            # Acknowledging the interruption leaves a separate human blocker in force.
            guarded = task("round-limit")
            checked_review(guarded)
            at(
                guarded,
                *verdict,
                "round",
                "--report",
                "Needs another round",
                "--note",
                "Follow-up",
                "bug",
                "--engine",
                "fixture",
                "--predicted",
                "round",
            )
            TaskOrchestrator()._record_blocker(
                guarded,
                stage="judge",
                subkey="judge-c1",
                parsed={"reason": "max_auto_rounds", "question": "Continue with one more round?"},
            )
            write_run_status(
                guarded,
                {
                    "outcome": "failed",
                    "needs_inspection": True,
                    "error": "Previous inspection",
                    "next_action": f"runweld task status {guarded.task_id} --details",
                },
            )
            inspection_required(guarded, "Previous inspection")
            assert run(guarded, "--clear-blocker")["checkpoint"] == "max-auto-rounds"
            assert not db.list_attempts(guarded.pk)

            blocked = task("build-question")
            with mutate_state(blocked) as st:
                st["stage"] = "build"
            TaskOrchestrator()._record_blocker(
                blocked,
                stage="build",
                subkey="phase-1",
                phase=1,
                parsed={"reason": "question", "question": "Which behavior should we implement?"},
            )
            write_run_status(
                blocked,
                {
                    "outcome": "failed",
                    "needs_inspection": True,
                    "error": "Previous inspection",
                    "next_action": f"runweld task status {blocked.task_id} --details",
                },
            )
            assert run(blocked, "--clear-blocker")["checkpoint"] == "build-blocker"
            assert load_state(blocked)["build_blocker"]["reason"] == "question"
            assert not db.list_attempts(blocked.pk)

            # An eligible step dispatches once after acknowledgment and still waits for approval.
            draft = task("resume-draft")
            complete_clarify(result="Implement resume draft.", cwd=draft.worktree, state_dir=sdir)
            at(draft, "prototype", "skip", "--by", "Operator", "--words", "Skip prototype")
            write_run_contract(draft.task_dir, phase_checks={1: ["test -f src/app.py"]})
            runner = tmp / "fake-codex"
            runner.write_text(
                f"""#!/usr/bin/env python3
import json
from pathlib import Path
import sys
sys.stdin.read()
tdir = Path({str(draft.task_dir)!r})
(tdir / "plan.md").write_text("# Resume Draft\\n\\n## Phases\\n\\n### Phase 1: App\\nTerritory: src/app.py\\nWaits: none\\n\\n## Done\\n\\n1. Works — you check\\n", encoding="utf-8")
(tdir / "summary.md").write_text("Implement resume draft.\\n", encoding="utf-8")
text = json.dumps({{"reply": "Plan prepared", "stage_action": "ready"}})
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "id": "m1", "text": text}}}}))
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}}))
""",
                encoding="utf-8",
            )
            runner.chmod(0o700)
            flags = ["--runner-bin", f"codex={runner}"]
            attempt = db.insert_attempt(draft.pk, stage="plan", subkey="draft-plan", role="planner", provider="codex")
            assert run(draft, *flags, ok=False)["outcome"] == "failed"
            assert [a["id"] for a in db.list_attempts(draft.pk)] == [attempt["id"]]
            resumed = run(draft, "--clear-blocker", *flags)
            assert (resumed["stage"], resumed["checkpoint"]) == ("plan", "plan-approval"), resumed
            attempts_after_resume = db.list_attempts(draft.pk)
            planner_attempts = [a for a in attempts_after_resume if a["role"] == "planner"]
            assert [a["status"] for a in planner_attempts] == ["stopped", "done"]
            cli("daemon", "stop")
            assert run(draft, *flags)["checkpoint"] == "plan-approval"
            assert len(db.list_attempts(draft.pk)) == len(attempts_after_resume)


if __name__ == "__main__":
    unittest.main()
