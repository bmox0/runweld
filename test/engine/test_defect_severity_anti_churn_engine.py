"""Behavioral engine tests for defect severity routing, recurrence escalation, and same-area churn full re-review."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from runweld.core.io import sha256_text
from runweld.core.models import TaskRef
from runweld.core.schema import initial_task_state
from runweld.engine import worker as engine_worker
from runweld.engine.runner import TaskOrchestrator
from runweld.factory.config import write_factory_config, write_project_file
from runweld.git_ops.verify import head_sha
from runweld.runners import RunResult, RunnerRegistry
from runweld.runners.base import RunnerCapabilities
from runweld.state import db
from runweld.state.store import load_state
from runweld.workflow.spec_plan import compute_live_plan_revision


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _setup_engine_task(tmp: Path, *, task_id: str) -> tuple[TaskRef, Path, str, str]:
    repo_dir = tmp / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Runweld Test")
    _git(repo_dir, "config", "user.email", "test@example.com")
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "auth.py").write_text("VALUE = 0\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "base")
    base_sha = head_sha(repo_dir)

    branch = f"task/{task_id}"
    _git(repo_dir, "checkout", "-b", branch)
    (repo_dir / "src" / "auth.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo_dir, "add", "src/auth.py")
    _git(repo_dir, "commit", "-m", "feat: initial auth")
    tip_sha = head_sha(repo_dir)

    state_dir = tmp / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    os.environ["RUNWELD_STATE_DIR"] = str(state_dir)
    os.environ["RUNWELD_DISABLE_INBOX_WAKE"] = "1"
    os.environ["RUNWELD_DISABLE_FINAL_REPORT_WAKE"] = "1"
    factory_root = tmp / "factory"
    factory_root.mkdir(parents=True, exist_ok=True)
    factory = db.register_factory("f1", factory_root)
    write_factory_config(factory, {"name": "f1", "profiles": {}, "pipeline": {"max_auto_rounds": 1}})
    project = db.register_project("f1", "demo", repo_dir)
    write_project_file(project, {"slug": "demo", "checks": {"phase": [], "full": [], "required": []}})
    tdir = factory_root / "projects" / "demo" / "tasks" / task_id
    (tdir / "briefs").mkdir(parents=True, exist_ok=True)
    (tdir / "artifacts").mkdir(parents=True, exist_ok=True)

    plan_text = (
        "# Plan — Auth\n\n"
        "## Done\n\n"
        "1. Expired tokens are rejected — you check\n\n"
        "## Phase 1: Auth\n\n"
        "- Territory: src/\n"
        "- Waits: none\n"
    )
    (tdir / "plan.md").write_text(plan_text, encoding="utf-8")
    (tdir / "summary.md").write_text("# Summary\n\nAuth.\n", encoding="utf-8")
    (tdir / "spec.md").write_text("# Spec\n\nNone: internal refactor.\n", encoding="utf-8")

    run_cfg = {
        "tiers": {
            "primary": {"provider": "openai", "model": "gpt-primary"},
            "secondary": {"provider": "openai", "model": "gpt-secondary"},
        },
        "executors": {},
        "checks": {"phase": [], "full": ["true"], "required": ["true"]},
        "runtime": {},
        "requirements": {},
        "verification": {},
        "finish": {"how": "ff-only", "target": "main"},
    }
    st = initial_task_state(
        task_id=task_id,
        folder=task_id,
        goal="Harden auth",
        bug=False,
        branch=branch,
        base=base_sha,
        worktree=str(repo_dir),
        run_config=run_cfg,
    )
    st["stage"] = "review"
    st["alloc"]["setup_done"] = True
    st["spec"]["none"] = True
    st["spec"]["status"] = "none"
    st["plan"]["status"] = "approved"
    st["plan"]["compiled_digest"] = sha256_text(plan_text)
    st["plan"]["phases"] = [
        {"n": 1, "title": "Auth", "territory": ["src/"], "waits": [], "grants": [], "status": "done"}
    ]
    st["plan"]["done_cases"] = [{"n": 1, "text": "Expired tokens are rejected", "manual": True}]
    st["plan"]["revision"] = compute_live_plan_revision(tdir, st, require_ready=False)
    st["plan"]["approved"] = {"by": "Owner", "words": "approved", "revision": st["plan"]["revision"]}
    st["review"]["cycles"] = [
        {
            "id": 1,
            "round": None,
            "head": tip_sha,
            "checks": [],
            "reviews": [],
            "findings": [],
            "results": [],
            "fixes": [],
            "at": "2026-01-01T00:00:00Z",
        }
    ]
    tref = db.insert_task(project, task_id=task_id, folder=task_id, task_dir=tdir, worktree=repo_dir, state=st)
    return tref, repo_dir, base_sha, tip_sha


def _run_with_fake_worker(tref: TaskRef, repo: Path, handler) -> dict:
    async def fake_run(task: TaskRef, attempt: dict, request: object, _on_event: object = None, **_kw) -> RunResult:
        res = handler(attempt, request)
        res_path = engine_worker.worker_result_path(task, attempt["id"])
        res_path.parent.mkdir(parents=True, exist_ok=True)
        res_path.write_text(json.dumps({"output_head": head_sha(repo)}), encoding="utf-8")
        return res

    reg = RunnerRegistry()
    reg.register(
        argparse.Namespace(name="openai", binary="true", capabilities=RunnerCapabilities(), run=fake_run),
    )
    orch = TaskOrchestrator(registry=reg)
    with mock.patch.object(engine_worker, "run_worker", fake_run):
        with mock.patch("runweld.engine.supervisor.require_hc", return_value=None):
            return asyncio.run(orch.drive_task(tref))


class TestDefectSeverityAntiChurnEngine(unittest.TestCase):
    def test_improvement_only_finding_never_opens_fix_and_reaches_human_gate(self) -> None:
        old_env = os.environ.get("RUNWELD_STATE_DIR")
        try:
            with tempfile.TemporaryDirectory() as td:
                tref, repo, _base, _tip = _setup_engine_task(Path(td), task_id="t-imp")
                calls: list[tuple[str, str]] = []

                def handler(attempt, request) -> RunResult:
                    role = attempt["role"]
                    calls.append((role, request.model))
                    if role == "reviewer":
                        return RunResult(
                            ok=True,
                            text=json.dumps(
                                {
                                    "summary": "Clean except optional polish.",
                                    "findings": [
                                        {
                                            "kind": "observation",
                                            "severity": "improvement",
                                            "where": "src/auth.py:1",
                                            "text": "Could add a helper docstring.",
                                        }
                                    ],
                                    "coverage": [
                                        {"req": "done:1", "status": "deferred_to_human", "evidence": "Manual check"}
                                    ],
                                }
                            ),
                        )
                    if role == "judge":
                        return RunResult(
                            ok=True,
                            text=json.dumps(
                                {
                                    "verdict": "pass",
                                    "report": "Only improvement note present; passing.",
                                    "predicted": "pass",
                                    "retro": "no",
                                    "decisions": [],
                                    "changes": [{"behavior": "Updated auth module", "plan_ref": "Phase 1"}],
                                }
                            ),
                        )
                    if role == "lander":
                        return RunResult(
                            ok=True,
                            text=json.dumps(
                                {
                                    "guide": (
                                        "# Guide\n\n#### Checks for the human\n- **Done 1** verify auth\n\n"
                                        "#### Open decisions & deferred items\n- —"
                                    ),
                                    "commits_shaped": True,
                                }
                            ),
                        )
                    raise AssertionError(f"Unexpected role dispatched: {role}")

                res = _run_with_fake_worker(tref, repo, handler)
                self.assertEqual(res["outcome"], "waiting_human")
                st = load_state(tref)
                self.assertEqual(st["stage"], "human-gate")
                self.assertEqual(st["review"]["cycles"][0]["fixes"], [])
                self.assertNotIn("implementer", [role for role, _ in calls])
        finally:
            if old_env is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_env

    def test_same_area_churn_stops_fix_and_judge_evidence_owed_forces_primary_full_review(self) -> None:
        old_env = os.environ.get("RUNWELD_STATE_DIR")
        try:
            with tempfile.TemporaryDirectory() as td:
                tref, repo, base_sha, _tip = _setup_engine_task(Path(td), task_id="t-eng-churn")
                reviewer_calls: list[dict[str, str]] = []
                judge_calls: list[str] = []
                implementer_calls: list[str] = []

                def handler(attempt, request) -> RunResult:
                    role = attempt["role"]
                    if role == "reviewer":
                        call_n = len(reviewer_calls) + 1
                        reviewer_calls.append({"model": request.model, "prompt": request.prompt})
                        if call_n == 1:
                            return RunResult(
                                ok=True,
                                text=json.dumps(
                                    {
                                        "summary": "Found case-sensitivity defect.",
                                        "findings": [
                                            {
                                                "kind": "defect",
                                                "severity": "major",
                                                "where": "src/auth.py:1",
                                                "text": "Search query matching is case-sensitive and drops uppercase titles.",
                                            }
                                        ],
                                        "coverage": [
                                            {"req": "done:1", "status": "deferred_to_human", "evidence": "Manual check"}
                                        ],
                                    }
                                ),
                            )
                        if call_n == 2:
                            return RunResult(
                                ok=True,
                                text=json.dumps(
                                    {
                                        "summary": "Fix broke refresh token rotation.",
                                        "findings": [
                                            {
                                                "kind": "defect",
                                                "severity": "major",
                                                "where": "src/auth.py:1",
                                                "text": "Refresh token rotation throws KeyError on empty cache.",
                                            }
                                        ],
                                    }
                                ),
                            )
                        return RunResult(
                            ok=True,
                            text=json.dumps(
                                {
                                    "summary": "Full re-review from task base confirms root-cause architecture issue.",
                                    "findings": [],
                                    "coverage": [
                                        {"req": "done:1", "status": "deferred_to_human", "evidence": "Manual check"}
                                    ],
                                }
                            ),
                        )

                    if role == "implementer":
                        implementer_calls.append(request.prompt)
                        (repo / "src" / "auth.py").write_text("VALUE = 2\n", encoding="utf-8")
                        _git(repo, "add", "src/auth.py")
                        _git(repo, "commit", "-m", "fix: attempt 1")
                        sha = head_sha(repo)
                        return RunResult(
                            ok=True,
                            text=json.dumps({"status": "done", "became": "Updated src/auth.py", "commits": [sha]}),
                        )

                    if role == "judge":
                        judge_calls.append(request.prompt)
                        if len(judge_calls) == 1:
                            return RunResult(
                                ok=True,
                                text=json.dumps(
                                    {
                                        "verdict": "evidence-owed",
                                        "owed": "reviewer",
                                        "reviewer_scope": "full",
                                        "report": "Local fix destabilized src/auth.py; run Full Primary review from base.",
                                    }
                                ),
                            )
                        return RunResult(
                            ok=True,
                            text=json.dumps(
                                {
                                    "verdict": "question",
                                    "predicted": "round",
                                    "report": "Full re-review confirms src/auth.py needs a unified design.",
                                    "decisions": [
                                        {
                                            "id": "D2",
                                            "action": "escalate",
                                            "reason": "Same-area churn in src/auth.py requires owner direction",
                                        }
                                    ],
                                    "question": "Approve refactoring src/auth.py token validation and cache rotation together?",
                                }
                            ),
                        )
                    raise AssertionError(f"Unexpected role: {role}")

                res = _run_with_fake_worker(tref, repo, handler)
                self.assertEqual(res["outcome"], "waiting_human")
                st = load_state(tref)
                cycle = st["review"]["cycles"][0]
                # Only 1 Fix was opened — blind Fix 2 was STOPPED by same-area churn!
                self.assertEqual(len(implementer_calls), 1)
                self.assertEqual(len(cycle["fixes"]), 1)
                # Reviewer sequence: Full (Primary) -> Delta (Secondary) -> Forced Full (Primary from task base)!
                self.assertEqual([c["model"] for c in reviewer_calls], ["gpt-primary", "gpt-secondary", "gpt-primary"])
                self.assertEqual([r["scope"] for r in cycle["reviews"]], ["full", "delta", "full"])
                self.assertTrue(cycle["reviews"][2]["range"].startswith(f"{base_sha}.."))
                # Judge received same-area churn context and did NOT trigger a blind Fix after Full review!
                self.assertIn("SAME-AREA CHURN DETECTED", judge_calls[0])
                self.assertEqual(len(judge_calls), 2)
                self.assertEqual(st["judge"]["verdicts"][0]["kind"], "evidence-owed")
                self.assertEqual(st["judge"]["verdicts"][0]["reviewer_scope"], "full")
                self.assertEqual(st["judge"]["verdicts"][1]["kind"], "question")
        finally:
            if old_env is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_env

    def test_third_occurrence_under_rephrased_wording_stops_fix_and_enforces_human_question_escalation(self) -> None:
        old_env = os.environ.get("RUNWELD_STATE_DIR")
        try:
            with tempfile.TemporaryDirectory() as td:
                tref, repo, _base_sha, _tip = _setup_engine_task(Path(td), task_id="t-eng-rec")
                reviewer_n = 0
                fix_prompts: list[str] = []
                judge_turns = 0

                def handler(attempt, request) -> RunResult:
                    nonlocal reviewer_n, judge_turns
                    role = attempt["role"]
                    if role == "reviewer":
                        reviewer_n += 1
                        if reviewer_n == 1:
                            return RunResult(
                                ok=True,
                                text=json.dumps(
                                    {
                                        "summary": "Initial defect found.",
                                        "findings": [
                                            {
                                                "kind": "defect",
                                                "severity": "major",
                                                "where": "src/auth.py:1",
                                                "text": "Expired tokens are accepted when clock skew is zero.",
                                            }
                                        ],
                                        "coverage": [
                                            {"req": "done:1", "status": "deferred_to_human", "evidence": "Manual check"}
                                        ],
                                    }
                                ),
                            )
                        if reviewer_n == 2:
                            return RunResult(
                                ok=True,
                                text=json.dumps(
                                    {
                                        "summary": "Defect recurred after fix 1 (rephrased, no again).",
                                        "findings": [
                                            {
                                                "kind": "defect",
                                                "severity": "major",
                                                "where": "src/auth.py:1",
                                                "text": "Zero clock skew still allows expired tokens to be accepted.",
                                            }
                                        ],
                                    }
                                ),
                            )
                        return RunResult(
                            ok=True,
                            text=json.dumps(
                                {
                                    "summary": "Defect recurred a third time (rephrased, no again).",
                                    "findings": [
                                        {
                                            "kind": "defect",
                                            "severity": "major",
                                            "where": "src/auth.py:1",
                                            "text": "Expired tokens remain accepted at zero clock skew.",
                                        }
                                    ],
                                }
                            ),
                        )

                    if role == "implementer":
                        fix_prompts.append(request.prompt)
                        n = len(fix_prompts)
                        (repo / "src" / "auth.py").write_text(f"VALUE = {n + 1}\n", encoding="utf-8")
                        _git(repo, "add", "src/auth.py")
                        _git(repo, "commit", "-m", f"fix: attempt {n}")
                        sha = head_sha(repo)
                        return RunResult(
                            ok=True,
                            text=json.dumps({"status": "done", "became": f"Local patch attempt #{n}", "commits": [sha]}),
                        )

                    if role == "judge":
                        judge_turns += 1
                        if judge_turns == 1:
                            # Judge tries to emit another blind `round` -> MUST be rejected by validation & repaired!
                            return RunResult(
                                ok=True,
                                text=json.dumps(
                                    {
                                        "verdict": "round",
                                        "predicted": "round",
                                        "report": "Try one more round",
                                        "decisions": [{"id": "D3", "action": "round", "reason": "Try again"}],
                                        "notes": [{"text": "Fix expiry", "cause": "bug"}],
                                    }
                                ),
                            )
                        return RunResult(
                            ok=True,
                            text=json.dumps(
                                {
                                    "verdict": "question",
                                    "predicted": "round",
                                    "report": "Escalating after two failed fixes of token expiry.",
                                    "decisions": [
                                        {"id": "D3", "action": "escalate", "reason": "3rd occurrence requires revised design"}
                                    ],
                                    "question": "Replace timestamp subtraction with monotonic clock helper?",
                                }
                            ),
                        )
                    raise AssertionError(f"Unexpected role: {role}")

                res = _run_with_fake_worker(tref, repo, handler)
                self.assertEqual(res["outcome"], "waiting_human")
                st = load_state(tref)
                # Fix 1 had no recurrence history; Fix 2 had prior failure history + mandatory root-cause protocol!
                self.assertEqual(len(fix_prompts), 2)
                self.assertNotIn("Root-cause analysis required", fix_prompts[0])
                self.assertIn("Root-cause analysis required", fix_prompts[1])
                self.assertIn("Adjacent-case check required", fix_prompts[1])
                self.assertIn("Local patch attempt #1", fix_prompts[1])
                # Judge's blind `round` was rejected on turn 1 and repaired to `question` on turn 2; round limit untouched!
                self.assertEqual(judge_turns, 2)
                self.assertEqual(st["judge"]["auto_rounds_extra"], 0)
                self.assertEqual(st["judge"]["verdicts"][-1]["kind"], "question")
                self.assertIsNotNone(st["judge"]["pending_question"])
        finally:
            if old_env is None:
                os.environ.pop("RUNWELD_STATE_DIR", None)
            else:
                os.environ["RUNWELD_STATE_DIR"] = old_env


if __name__ == "__main__":
    unittest.main()
