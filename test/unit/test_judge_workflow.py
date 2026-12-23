"""Behavioral unit tests for Judge plan_ref validation, unplanned_ok adjustments, and pass -> round downgrade."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

from runweld.core.io import sha256_text
from runweld.core.models import TaskRef
from runweld.core.schema import initial_task_state
from runweld.core.structured import (
    normalize_judge_changes,
    unplanned_accepted_changes,
    unplanned_blocking_changes,
)
from runweld.engine.results import assignment_scope
from runweld.engine.runner import TaskOrchestrator
from runweld.errors import RunweldError
from runweld.factory.config import write_factory_config, write_project_file
from runweld.git_ops.verify import head_sha
from runweld.runners import RunResult
from runweld.state import db
from runweld.workflow.judge import judge_verdict, validate_judge_plan_refs
from runweld.workflow.spec_plan import compute_live_plan_revision


def _init_repo_with_spec(repo_dir: Path, branch: str = "task/t-1") -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Runweld Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)

    spec_dir = repo_dir / "docs" / "spec"
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "auth.md").write_text(
        "# Auth\n\n"
        "About: Authentication rules.\n\n"
        "## session-expiry\n"
        "Sessions expire after 30 minutes of inactivity.\n\n"
        "Why: Security baseline.\n"
        "Done: Idle session is rejected.\n",
        encoding="utf-8",
    )
    (repo_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo_dir, check=True, capture_output=True)
    base_sha = head_sha(repo_dir)

    subprocess.run(["git", "checkout", "-b", branch], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat: update app"], cwd=repo_dir, check=True, capture_output=True)
    tip_sha = head_sha(repo_dir)
    return base_sha, tip_sha


class TestValidateJudgePlanRefs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-judge-refs-")
        self.root = Path(self._tmp.name).resolve()
        self.tree = self.root / "repo"
        self.base_sha, _ = _init_repo_with_spec(self.tree)
        self.task_dir = self.root / "task"
        self.task_dir.mkdir(parents=True, exist_ok=True)
        # Task spec draft introduces a new rule (`billing#invoice-pdf`) plus a slug containing `p9` (`my-app#p9-rule`).
        (self.task_dir / "spec.md").write_text(
            "# Spec Draft\n\n"
            "## Why\n"
            "Add invoice export and verify spec slug parsing.\n\n"
            "## Spec\n"
            "+ billing#invoice-pdf\n"
            "About: Billing rules.\n"
            "Invoices can be downloaded as PDF.\n"
            "Why: Accounting export.\n"
            "Done: PDF downloads cleanly.\n\n"
            "+ my-app#p9-rule\n"
            "About: App rules.\n"
            "Rule slug containing p9 token.\n"
            "Why: Regression test.\n"
            "Done: Works.\n",
            encoding="utf-8",
        )
        self.state: dict[str, Any] = {
            "base": self.base_sha,
            "plan": {
                "phases": [
                    {"n": 1, "title": "Auth tokens"},
                    {"n": 2, "title": "Rate limiter"},
                ],
                "done_cases": [
                    {"n": 1, "text": "Expired token returns 401", "manual": False},
                    {"n": 2, "text": "Burst requests throttled", "manual": True},
                ],
            },
            "rounds": [{"n": 1, "kind": "human"}],
            "notes": [{"n": 1, "text": "Fix edge case"}, {"n": 2, "text": "Tighten log"}],
            "decisions": [{"id": "DEC-1", "question": "Use sliding window?"}],
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_accepts_all_real_reference_kinds_and_null_refs(self) -> None:
        valid_refs = [
            None,
            "   ",
            "Phase 1",
            "phase #2",
            "P1",
            "auth tokens",  # case-insensitive phase title
            "Done #1",
            "Done case #2",
            "case 1",
            "auth#session-expiry",  # existing repo docs/spec rule
            "billing#invoice-pdf",  # task spec.md draft rule
            "my-app#p9-rule",  # `p9` inside spec slug must NOT be misparsed as nonexistent Phase 9
            "Round 1",
            "round #1",
            "Note #1",
            "Note 2",
            "Decision DEC-1",
            "DEC-1",
            "Phase 1, Done #2, auth#session-expiry, Round 1, Note #1, Decision DEC-1",
        ]
        changes = [{"behavior": f"Change {i}", "plan_ref": ref} for i, ref in enumerate(valid_refs)]
        errors = validate_judge_plan_refs(changes, st=self.state, task_dir=self.task_dir, tree=self.tree)
        self.assertEqual(errors, [])

    def test_rejects_fabricated_or_ungrounded_references(self) -> None:
        fabricated_cases = [
            ("Phase 99", "nonexistent Phase 99"),
            ("P4", "nonexistent Phase 4"),
            ("Done #9", "nonexistent Done case #9"),
            ("case #5", "nonexistent Done case #5"),
            ("auth#made-up-rule", "nonexistent spec rule `auth#made-up-rule`"),
            ("example-area#rule-name", "nonexistent spec rule `example-area#rule-name`"),
            ("Round 7", "nonexistent Round 7"),
            ("Note #42", "nonexistent Note #42"),
            ("Decision DEC-99", "nonexistent Decision `DEC-99`"),
            ("DEC-99", "must cite an existing"),
            ("General cleanup", "must cite an existing"),
            ("Phase 1 and Done #99", "nonexistent Done case #99"),
        ]
        for bad_ref, expected_substr in fabricated_cases:
            with self.subTest(plan_ref=bad_ref):
                errors = validate_judge_plan_refs(
                    [{"behavior": "Something", "plan_ref": bad_ref}],
                    st=self.state,
                    task_dir=self.task_dir,
                    tree=self.tree,
                )
                self.assertTrue(errors, f"expected fabricated ref {bad_ref!r} to fail")
                self.assertIn(expected_substr, errors[0])


class TestUnplannedChangesClassification(unittest.TestCase):
    def test_distinguishes_blocking_unplanned_from_justified_unplanned_ok(self) -> None:
        errors: list[str] = []
        changes = normalize_judge_changes(
            [
                {"behavior": "Added token check", "plan_ref": "Phase 1", "unplanned_ok": True},
                {
                    "behavior": "Updated lint rule for new syntax",
                    "plan_ref": None,
                    "unplanned_ok": True,
                    "why": "Required for CI formatter to pass on new Python 3.11 match statement",
                },
                {"behavior": "Silently changed default retry count from 3 to 1", "plan_ref": None},
            ],
            required_nonempty=True,
            errors=errors,
        )
        self.assertEqual(errors, [])
        # Planned changes always normalize unplanned_ok -> False.
        self.assertFalse(changes[0]["unplanned_ok"])

        blocking = unplanned_blocking_changes(changes)
        accepted = unplanned_accepted_changes(changes)
        self.assertEqual([c["behavior"] for c in blocking], ["Silently changed default retry count from 3 to 1"])
        self.assertEqual([c["behavior"] for c in accepted], ["Updated lint rule for new syntax"])

    def test_unplanned_ok_requires_nonempty_why_and_boolean_flag(self) -> None:
        errors: list[str] = []
        normalize_judge_changes(
            [
                {"behavior": "Tweaked timeout", "plan_ref": None, "unplanned_ok": True, "why": "   "},
                {"behavior": "Bad flag type", "plan_ref": None, "unplanned_ok": "yes"},
            ],
            required_nonempty=True,
            errors=errors,
        )
        self.assertTrue(any("why is required" in e for e in errors), errors)
        self.assertTrue(any("unplanned_ok must be a boolean" in e for e in errors), errors)


class TestJudgeVerdictAndMechanicalDowngrade(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-judge-wf-")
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
        self.factory_root = self.root / "factory"
        self.factory_root.mkdir(parents=True, exist_ok=True)
        self.factory = db.register_factory("f1", self.factory_root)
        write_factory_config(self.factory, {"name": "f1", "profiles": {}, "pipeline": {"max_auto_rounds": 1}})
        self.checkout = self.root / "repo"
        self.checkout.mkdir(parents=True, exist_ok=True)
        self.project = db.register_project("f1", "demo", self.checkout)
        write_project_file(self.project, {"slug": "demo", "checks": {"phase": ["true"], "full": ["true"], "required": ["true"]}})

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _create_ready_judge_task(self, task_id: str) -> tuple[TaskRef, Path, str]:
        tree = self.root / "worktrees" / task_id
        base_sha, tip_sha = _init_repo_with_spec(tree, branch=f"task/{task_id}")
        task_dir = self.factory_root / "projects" / "demo" / "tasks" / task_id
        (task_dir / "artifacts").mkdir(parents=True, exist_ok=True)
        (task_dir / "briefs").mkdir(parents=True, exist_ok=True)

        plan_md = (
            "# Feature\n\n"
            "## Phases\n\n"
            "### Phase 1: Update app\n"
            "Territory: app.py\n"
            "Waits: none\n\n"
            "Update app value.\n\n"
            "## Done\n\n"
            "1. Confirm app value is 2 — you check\n"
        )
        summary_md = "Update app value to 2.\n"
        (task_dir / "plan.md").write_text(plan_md, encoding="utf-8")
        (task_dir / "summary.md").write_text(summary_md, encoding="utf-8")

        run_cfg: dict[str, Any] = {
            "tiers": {
                "primary": {"provider": "claude", "model": "claude-opus"},
                "secondary": {"provider": "codex", "model": "gpt-5"},
            },
            "executors": {},
            "checks": {"full": ["true"], "required": ["true"], "phases": {"1": ["true"]}},
            "runtime": {},
            "requirements": {},
            "verification": {},
            "finish": {"how": "ff-only", "target": "main"},
        }
        plan_digest = sha256_text(plan_md)

        state = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal="Update app value",
            bug=False,
            branch=f"task/{task_id}",
            base=base_sha,
            worktree=str(tree),
            run_config=run_cfg,
        )
        state["stage"] = "judge"
        state["alloc"]["setup_done"] = True
        state["spec"]["status"] = "applied"
        state["spec"]["none"] = True
        state["spec"]["approved"] = {"by": "human", "at": db.utc_now(), "digest": "none"}
        state["plan"]["status"] = "approved"
        state["plan"]["compiled_digest"] = plan_digest
        state["plan"]["phases"] = [
            {"n": 1, "title": "Update app", "territory": ["app.py"], "waits": [], "status": "done", "grants": [], "report": {"commits": [tip_sha]}}
        ]
        state["plan"]["done_cases"] = [{"n": 1, "text": "Confirm app value is 2 — you check", "manual": True}]
        revision = compute_live_plan_revision(task_dir, state, require_ready=False)
        assert revision is not None
        state["plan"]["approved"] = {
            "by": "human",
            "at": db.utc_now(),
            "revision": revision,
            "digest": plan_digest,
        }
        # Complete review cycle evidence at tip_sha so judge verdicts can be evaluated.
        state["review"]["cycles"] = [
            {
                "id": 1,
                "started_at": db.utc_now(),
                "checks": [
                    {"cmd": "true", "exit_code": 0, "head": tip_sha, "at": db.utc_now()},
                ],
                "reviews": [
                    {
                        "assignment": "cycle-1-initial",
                        "range": f"{base_sha}..{tip_sha}",
                        "scope": "full",
                        "head": tip_sha,
                        "at": db.utc_now(),
                    }
                ],
                "findings": [],
                "fixes": [],
                "results": [],
            }
        ]
        ref = db.insert_task(
            self.project,
            task_id=task_id,
            folder=task_id,
            task_dir=task_dir,
            worktree=tree,
            state=state,
        )
        return ref, tree, tip_sha

    def _verdict_args(self, task_id: str, **overrides: Any) -> SimpleNamespace:
        defaults: dict[str, Any] = {
            "factory": "f1",
            "project": "demo",
            "id": task_id,
            "report": "Reviewed all commits and checks.",
            "engine": "claude",
            "predicted": "pass",
            "retro": "no",
            "retro_reason": None,
            "changes_json": None,
            "decide": [],
            "note": [],
            "question": None,
            "evidence_note": None,
            "owed": None,
            "case": [],
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def test_judge_verdict_pass_rejects_blocking_unplanned_and_fabricated_refs(self) -> None:
        ref, _, _ = self._create_ready_judge_task("t-jv-reject")

        # 1) Missing changes_json on pass -> rejected.
        with self.assertRaises(RunweldError) as ctx_empty:
            judge_verdict(self._verdict_args("t-jv-reject", changes_json=None), kind="pass")
        self.assertEqual(ctx_empty.exception.code, "bad-changes")

        # 2) Fabricated plan_ref -> rejected.
        with self.assertRaises(RunweldError) as ctx_fab:
            judge_verdict(
                self._verdict_args(
                    "t-jv-reject",
                    changes_json=json.dumps([{"behavior": "Updated app", "plan_ref": "Phase 99"}]),
                ),
                kind="pass",
            )
        self.assertEqual(ctx_fab.exception.code, "bad-changes")
        self.assertIn("nonexistent Phase 99", ctx_fab.exception.message)

        # 3) Blocking unplanned change (plan_ref=null, unplanned_ok=false) -> rejected on pass.
        with self.assertRaises(RunweldError) as ctx_unplanned:
            judge_verdict(
                self._verdict_args(
                    "t-jv-reject",
                    changes_json=json.dumps(
                        [
                            {"behavior": "Updated app value", "plan_ref": "Phase 1"},
                            {"behavior": "Dropped cache TTL to 0", "plan_ref": None, "unplanned_ok": False},
                        ]
                    ),
                ),
                kind="pass",
            )
        self.assertEqual(ctx_unplanned.exception.code, "unplanned-changes")
        self.assertIn("Dropped cache TTL to 0", ctx_unplanned.exception.message)

        # 4) Valid planned ref + justified unplanned_ok adjustment -> accepted on pass!
        res = judge_verdict(
            self._verdict_args(
                "t-jv-reject",
                changes_json=json.dumps(
                    [
                        {"behavior": "Updated app value", "plan_ref": "Phase 1"},
                        {
                            "behavior": "Normalized trailing newline in app.py",
                            "plan_ref": None,
                            "unplanned_ok": True,
                            "why": "Required by repository formatting rule on modified file",
                        },
                    ]
                ),
            ),
            kind="pass",
        )
        self.assertEqual(res.data["kind"], "pass")
        st = db.load_task_state(ref.pk)
        self.assertEqual(len(st["judge"]["verdicts"]), 1)
        stored_changes = st["judge"]["verdicts"][0]["changes"]
        self.assertEqual(len(stored_changes), 2)
        self.assertTrue(stored_changes[1]["unplanned_ok"])

    def test_orchestrator_mechanically_downgrades_pass_with_blocking_unplanned_change_to_round(self) -> None:
        ref, _, tip_sha = self._create_ready_judge_task("t-downgrade")
        orch = TaskOrchestrator()

        judge_output = {
            "verdict": "pass",
            "predicted": "pass",
            "retro": "no",
            "retro_reason": None,
            "report": "Looks good overall.",
            "decisions": [],
            "changes": [
                {"behavior": "Updated app value to 2", "plan_ref": "Phase 1", "unplanned_ok": False, "why": None},
                {
                    "behavior": "Changed unrelated auth timeout default",
                    "plan_ref": None,
                    "unplanned_ok": False,
                    "why": None,
                },
            ],
            "notes": [],
            "question": None,
        }

        async def fake_run_structured_attempt(
            tref: TaskRef,
            st: dict[str, Any],
            *,
            stage: str,
            subkey: str,
            role: str,
            schema_kind: str,
            **kwargs: Any,
        ) -> tuple[dict[str, Any], RunResult, dict[str, Any]]:
            del kwargs
            scope = assignment_scope(tref, st, schema_kind, subkey)
            att = db.insert_attempt(
                tref.pk,
                stage=stage,
                subkey=subkey,
                role=role,
                provider="claude",
                model="claude-opus",
                status="running",
                owner_pid=os.getpid(),
                assignment={
                    "version": 11,
                    "schema": schema_kind,
                    "scope": scope,
                    "subkey": subkey,
                    "before_head": tip_sha,
                },
            )
            done = db.finish_attempt(
                att["id"],
                status="done",
                result_json=judge_output,
                result_head=tip_sha,
            )
            assert done is not None
            return done, RunResult(ok=True, session_id="j-1"), judge_output

        cli_calls: list[list[str]] = []

        async def fake_run_cli(args: list[str], **kwargs: Any) -> tuple[int, str, str]:
            del kwargs
            cli_calls.append(list(args))
            return 0, "", ""

        with (
            mock.patch.object(orch, "_run_structured_attempt", side_effect=fake_run_structured_attempt),
            mock.patch.object(orch, "_run_cli", side_effect=fake_run_cli),
        ):
            outcome = asyncio.run(orch._drive_judge_step(ref, db.load_task_state(ref.pk), asyncio.Event()))

        self.assertEqual(outcome, "continue")
        st = db.load_task_state(ref.pk)
        verdicts = st["judge"]["verdicts"]
        self.assertEqual(len(verdicts), 1)
        # Mechanical pass -> round downgrade verified!
        self.assertEqual(verdicts[0]["kind"], "round")
        self.assertIn("Mechanically downgraded from pass to round", verdicts[0]["report"])
        # An `off-plan` note was created citing the blocking unplanned behavior.
        self.assertEqual(len(st["notes"]), 1)
        self.assertEqual(st["notes"][0]["cause"], "off-plan")
        self.assertEqual(st["notes"][0]["author"], "judge")
        self.assertIn("Changed unrelated auth timeout default", st["notes"][0]["text"])
        # Orchestrator initiated a feedback round instead of proceeding to land.
        self.assertEqual(cli_calls, [["build", "round", "start", "t-downgrade"]])

    def test_orchestrator_preserves_pass_when_unplanned_changes_are_unplanned_ok(self) -> None:
        ref, _, tip_sha = self._create_ready_judge_task("t-unplanned-ok-pass")
        orch = TaskOrchestrator()

        judge_output = {
            "verdict": "pass",
            "predicted": "pass",
            "retro": "no",
            "retro_reason": None,
            "report": "All planned changes and one benign formatting fix verified.",
            "decisions": [],
            "changes": [
                {"behavior": "Updated app value to 2", "plan_ref": "Phase 1", "unplanned_ok": False, "why": None},
                {
                    "behavior": "Fixed trailing newline in app.py",
                    "plan_ref": None,
                    "unplanned_ok": True,
                    "why": "Incidental linter requirement on edited file",
                },
            ],
            "notes": [],
            "question": None,
        }

        async def fake_run_structured_attempt(
            tref: TaskRef,
            st: dict[str, Any],
            *,
            stage: str,
            subkey: str,
            role: str,
            schema_kind: str,
            **kwargs: Any,
        ) -> tuple[dict[str, Any], RunResult, dict[str, Any]]:
            del kwargs
            if role == "lander":
                # Stop after confirming judge verdict remained `pass` and transitioned to landing.
                return {"id": 999, "subkey": subkey}, RunResult(ok=False, stopped=True), {}
            scope = assignment_scope(tref, st, schema_kind, subkey)
            att = db.insert_attempt(
                tref.pk,
                stage=stage,
                subkey=subkey,
                role=role,
                provider="claude",
                model="claude-opus",
                status="running",
                owner_pid=os.getpid(),
                assignment={
                    "version": 11,
                    "schema": schema_kind,
                    "scope": scope,
                    "subkey": subkey,
                    "before_head": tip_sha,
                },
            )
            done = db.finish_attempt(
                att["id"],
                status="done",
                result_json=judge_output,
                result_head=tip_sha,
            )
            assert done is not None
            return done, RunResult(ok=True, session_id="j-2"), judge_output

        cli_calls: list[list[str]] = []

        async def fake_run_cli(args: list[str], **kwargs: Any) -> tuple[int, str, str]:
            del kwargs
            cli_calls.append(list(args))
            # Create a dummy backup record when `judge land backup` is requested so land flow proceeds.
            if args[:3] == ["judge", "land", "backup"]:
                with db.mutate_task_state(ref.pk) as st:
                    st["judge"]["land"]["backups"].append(
                        {"branch": "backup/t", "head": tip_sha, "verdict_head": tip_sha, "cycle": 1, "tree_id": "t" * 40}
                    )
            return 0, "", ""

        with (
            mock.patch.object(orch, "_run_structured_attempt", side_effect=fake_run_structured_attempt),
            mock.patch.object(orch, "_run_cli", side_effect=fake_run_cli),
        ):
            outcome = asyncio.run(orch._drive_judge_step(ref, db.load_task_state(ref.pk), asyncio.Event()))

        self.assertEqual(outcome, "stopped")
        st = db.load_task_state(ref.pk)
        verdicts = st["judge"]["verdicts"]
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(verdicts[0]["kind"], "pass")
        self.assertEqual(st["notes"], [])
        self.assertIn(["judge", "land", "backup", "t-unplanned-ok-pass"], cli_calls)


if __name__ == "__main__":
    unittest.main()
