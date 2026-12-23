"""Behavioral tests for full-pass plan/spec reviewer coverage, Delta scoping, and Judge visibility."""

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
from runweld.core.structured import (
    StructuredValidationError,
    format_output_schema,
    validate_reviewer,
)
from runweld.engine.runner import TaskOrchestrator
from runweld.errors import RunweldError
from runweld.factory.config import write_factory_config, write_project_file
from runweld.git_ops.verify import head_sha
from runweld.runners import RunResult, RunnerRegistry
from runweld.runners.base import RunnerCapabilities
from runweld.state import db
from runweld.state.store import load_state
from runweld.workflow.judge import judge_brief
from runweld.workflow.review import review_brief, review_complete, review_finding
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


def _init_repo(repo_dir: Path, branch: str = "task/t-review") -> tuple[str, str]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Runweld Test")
    _git(repo_dir, "config", "user.email", "test@example.com")
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "-m", "base")
    base_sha = head_sha(repo_dir)

    _git(repo_dir, "checkout", "-b", branch)
    (repo_dir / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo_dir, "add", "src/app.py")
    _git(repo_dir, "commit", "-m", "feat: update app")
    tip_sha = head_sha(repo_dir)
    return base_sha, tip_sha


class TestValidateReviewerCoverage(unittest.TestCase):
    def test_full_review_accepts_multiple_findings_missing_defect_and_deferred_statuses(self) -> None:
        payload = {
            "summary": "Found two diff defects and one missing planned Done item; UI check deferred.",
            "findings": [
                {
                    "kind": "defect",
                    "where": "src/app.py:12",
                    "source": "done:1",
                    "text": "Off-by-one timeout calculation drops the last retry.",
                },
                {
                    "kind": "defect",
                    "where": "src/app.py:45",
                    "source": "spec:auth#token-expiry",
                    "text": "Expired tokens are accepted when clock skew is zero.",
                },
                {
                    "kind": "defect",
                    "where": "src/app.py:1",
                    "source": "done:2",
                    "text": "Planned Done #2 CSV export endpoint is absent from the diff.",
                },
            ],
            "coverage": [
                {"req": "done:1", "status": "verified", "evidence": "src/app.py:10-20 inspected; defect filed for edge case"},
                {"req": "done:2", "status": "missing", "evidence": "No CSV export handler or route added in diff"},
                {"req": "done:3", "status": "deferred_to_verifier", "evidence": "Requires live browser E2E run"},
                {"req": "done:4", "status": "deferred_to_human", "evidence": "Visual typography check marked manual"},
                {"req": "spec:auth#token-expiry", "status": "unverified", "evidence": "Clock skew fixture unavailable in unit suite"},
            ],
        }

        parsed = validate_reviewer(
            payload,
            expected_reqs=["done:1", "done:2", "done:3", "done:4", "spec:auth#token-expiry"],
            scope="full",
        )

        self.assertEqual(len(parsed["findings"]), 3)
        self.assertEqual(len(parsed["coverage"]), 5)
        statuses = {c["req"]: c["status"] for c in parsed["coverage"]}
        self.assertEqual(
            statuses,
            {
                "done:1": "verified",
                "done:2": "missing",
                "done:3": "deferred_to_verifier",
                "done:4": "deferred_to_human",
                "spec:auth#token-expiry": "unverified",
            },
        )

    def test_full_review_rejects_omitted_expected_requirement_with_actionable_error(self) -> None:
        payload = {
            "summary": "Reviewed diff.",
            "findings": [],
            "coverage": [
                {"req": "done:1", "status": "verified", "evidence": "src/app.py:1"},
            ],
        }
        with self.assertRaises(StructuredValidationError) as ctx:
            validate_reviewer(
                payload,
                expected_reqs=["done:1", "done:2", "spec:auth#token-expiry"],
                scope="full",
            )
        msg = str(ctx.exception)
        self.assertIn("done:2", msg)
        self.assertIn("spec:auth#token-expiry", msg)

    def test_full_review_rejects_omitted_coverage_when_expected_reqs_present(self) -> None:
        with self.assertRaises(StructuredValidationError) as ctx:
            validate_reviewer(
                {"summary": "Looks clean.", "findings": []},
                expected_reqs=["done:1"],
                scope="full",
            )
        self.assertIn("coverage", str(ctx.exception))
        self.assertIn("done:1", str(ctx.exception))

    def test_missing_coverage_requires_matching_defect_in_findings(self) -> None:
        # 1) Missing with no findings at all -> rejected.
        with self.assertRaises(StructuredValidationError) as ctx_empty:
            validate_reviewer(
                {
                    "summary": "One item missing.",
                    "findings": [],
                    "coverage": [{"req": "done:1", "status": "missing", "evidence": "Not implemented"}],
                },
                expected_reqs=["done:1"],
                scope="full",
            )
        self.assertIn("missing", str(ctx_empty.exception))
        self.assertIn("done:1", str(ctx_empty.exception))

        # 2) Missing with only an observation (not a defect) -> rejected.
        with self.assertRaises(StructuredValidationError) as ctx_obs:
            validate_reviewer(
                {
                    "summary": "One item missing.",
                    "findings": [{"kind": "observation", "source": "done:1", "text": "done:1 is missing"}],
                    "coverage": [{"req": "done:1", "status": "missing", "evidence": "Not implemented"}],
                },
                expected_reqs=["done:1"],
                scope="full",
            )
        self.assertIn("defect", str(ctx_obs.exception))

        # 3) Defect referencing done:10 must NOT satisfy missing done:1!
        with self.assertRaises(StructuredValidationError) as ctx_prefix:
            validate_reviewer(
                {
                    "summary": "Mismatch.",
                    "findings": [{"kind": "defect", "where": "src/app.py:1", "source": "done:10", "text": "Done #10 broken"}],
                    "coverage": [{"req": "done:1", "status": "missing", "evidence": "Not implemented"}],
                },
                expected_reqs=["done:1"],
                scope="full",
            )
        self.assertIn("done:1", str(ctx_prefix.exception))

        # 4) Spec requirement `spec:auth#token-expiry` satisfied by defect citing `auth#token-expiry`.
        parsed = validate_reviewer(
            {
                "summary": "Missing spec rule.",
                "findings": [
                    {
                        "kind": "defect",
                        "where": "src/auth.py:1",
                        "source": "auth#token-expiry",
                        "text": "Token expiry enforcement absent from diff.",
                    }
                ],
                "coverage": [
                    {"req": "spec:auth#token-expiry", "status": "missing", "evidence": "Not implemented in src/auth.py"}
                ],
            },
            expected_reqs=["spec:auth#token-expiry"],
            scope="full",
        )
        self.assertEqual(parsed["coverage"][0]["status"], "missing")

    def test_delta_review_does_not_require_full_plan_coverage_and_allows_scoped_coverage(self) -> None:
        # Omitted coverage on Delta -> valid even if expected_reqs were passed.
        parsed_empty = validate_reviewer(
            {"summary": "Fix verified cleanly.", "findings": []},
            expected_reqs=["done:1", "done:2"],
            scope="delta",
        )
        self.assertEqual(parsed_empty["coverage"], [])

        # Scoped coverage touching only the fixed requirement -> valid on Delta.
        parsed_scoped = validate_reviewer(
            {
                "summary": "Verified fixed requirement.",
                "findings": [],
                "coverage": [{"req": "done:2", "status": "verified", "evidence": "Fixed in src/app.py:20"}],
            },
            expected_reqs=["done:1", "done:2"],
            scope="delta",
        )
        self.assertEqual([c["req"] for c in parsed_scoped["coverage"]], ["done:2"])

        # Missing coverage on Delta still requires a corresponding defect.
        with self.assertRaises(StructuredValidationError):
            validate_reviewer(
                {
                    "summary": "Still missing.",
                    "findings": [],
                    "coverage": [{"req": "done:2", "status": "missing", "evidence": "Still absent"}],
                },
                scope="delta",
            )

    def test_format_output_schema_reflects_full_vs_delta_scope(self) -> None:
        full_schema = format_output_schema(
            "reviewer",
            scope="full",
            expected_reqs=["done:1", "spec:auth#token-expiry"],
        )
        self.assertIn("`done:1`", full_schema)
        self.assertIn("`spec:auth#token-expiry`", full_schema)
        self.assertIn("deferred_to_verifier", full_schema)
        self.assertIn("deferred_to_human", full_schema)
        self.assertNotIn("runweld cli", full_schema.lower())
        self.assertNotIn("orchestrator", full_schema.lower())

        delta_schema = format_output_schema("reviewer", scope="delta", expected_reqs=[])
        self.assertIn("Delta", delta_schema)
        self.assertIn("optional", delta_schema)
        self.assertNotIn("runweld cli", delta_schema.lower())
        self.assertNotIn("orchestrator", delta_schema.lower())


class TestReviewWorkflowEngineAndJudgeCoverage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-rev-cov-")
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
        write_project_file(self.project, {"slug": "demo", "checks": {"phase": [], "full": [], "required": []}})

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _create_review_task(self, task_id: str) -> tuple[TaskRef, Path, str, str]:
        tree = self.root / "worktrees" / task_id
        base_sha, tip_sha = _init_repo(tree, branch=f"task/{task_id}")
        task_dir = self.factory_root / "projects" / "demo" / "tasks" / task_id
        (task_dir / "artifacts").mkdir(parents=True, exist_ok=True)
        (task_dir / "briefs").mkdir(parents=True, exist_ok=True)

        spec_md = (
            "# Spec Delta\n\n"
            "## Why\n"
            "Enforce token expiry on API calls.\n\n"
            "## Spec\n"
            "+ auth#token-expiry\n"
            "About: Auth rules.\n"
            "Reject expired bearer tokens with HTTP 401.\n"
            "Why: Prevent replay of stale credentials.\n"
            "Done: Expired bearer token gets 401.\n"
        )
        plan_md = (
            "# Feature\n\n"
            "## Phases\n\n"
            "### Phase 1: App updates\n"
            "Territory: src/app.py\n"
            "Waits: none\n\n"
            "Implement updates.\n\n"
            "## Done\n\n"
            "1. Core calculation returns updated value — you check\n"
            "2. CSV export endpoint returns rows — you check\n"
            "3. Visual layout renders cleanly — you check\n"
        )
        summary_md = "Implement app updates and auth expiry.\n"
        (task_dir / "spec.md").write_text(spec_md, encoding="utf-8")
        (task_dir / "plan.md").write_text(plan_md, encoding="utf-8")
        (task_dir / "summary.md").write_text(summary_md, encoding="utf-8")

        run_cfg = {
            "tiers": {
                "primary": {"provider": "openai", "model": "gpt-5", "effort": "high"},
                "secondary": {"provider": "openai", "model": "gpt-5-mini", "effort": "medium"},
            },
            "executors": {},
            "checks": {"full": ["true"], "required": ["true"], "phases": {"1": ["true"]}},
            "runtime": {},
            "requirements": {},
            "verification": {},
            "finish": {"how": "ff-only", "target": "main"},
        }
        plan_digest = sha256_text(plan_md)
        spec_digest = sha256_text(spec_md)

        state = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal="Implement app updates and auth expiry",
            bug=False,
            branch=f"task/{task_id}",
            base=base_sha,
            worktree=str(tree),
            run_config=run_cfg,
        )
        state["stage"] = "review"
        state["alloc"]["setup_done"] = True
        state["spec"]["status"] = "applied"
        state["spec"]["none"] = False
        state["spec"]["approved"] = {"by": "human", "at": db.utc_now(), "digest": spec_digest}
        state["plan"]["status"] = "approved"
        state["plan"]["compiled_digest"] = plan_digest
        state["plan"]["phases"] = [
            {
                "n": 1,
                "title": "App updates",
                "territory": ["src/app.py"],
                "waits": [],
                "status": "done",
                "grants": [],
                "report": {"commits": [tip_sha]},
            }
        ]
        state["plan"]["done_cases"] = [
            {"n": 1, "text": "Core calculation returns updated value — you check", "manual": True},
            {"n": 2, "text": "CSV export endpoint returns rows — you check", "manual": True},
            {"n": 3, "text": "Visual layout renders cleanly — you check", "manual": True},
        ]
        revision = compute_live_plan_revision(task_dir, state, require_ready=False)
        assert revision is not None
        state["plan"]["approved"] = {
            "by": "human",
            "at": db.utc_now(),
            "revision": revision,
            "digest": plan_digest,
        }
        state["review"]["cycles"] = [
            {
                "id": 1,
                "round": None,
                "head": tip_sha,
                "checks": [{"cmd": "true", "exit_code": 0, "head": tip_sha, "at": db.utc_now()}],
                "reviews": [],
                "findings": [],
                "results": [],
                "fixes": [],
                "at": db.utc_now(),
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
        return ref, tree, base_sha, tip_sha

    def test_engine_full_review_records_all_three_findings_and_coverage_then_delta_skips_full_coverage_and_judge_sees_status(
        self,
    ) -> None:
        ref, tree, base_sha, tip_sha = self._create_review_task("t-full-delta")
        captured_prompts: list[str] = []

        # Full review payload: 2 diff defects + 1 missing Done #2 defect + deferred/unverified coverage.
        full_payload = {
            "summary": "Found two diff defects and missing Done #2.",
            "findings": [
                {
                    "kind": "defect",
                    "where": "src/app.py:1",
                    "source": "done:1",
                    "text": "VALUE should be 3 for positive inputs.",
                },
                {
                    "kind": "defect",
                    "where": "src/app.py:1",
                    "source": "spec:auth#token-expiry",
                    "text": "Missing 401 guard for expired tokens.",
                },
                {
                    "kind": "defect",
                    "where": "src/app.py:1",
                    "source": "done:2",
                    "text": "Planned Done #2 CSV export is absent from the diff.",
                },
            ],
            "coverage": [
                {"req": "done:1", "status": "verified", "evidence": "Inspected src/app.py:1 (defect filed for edge value)"},
                {"req": "done:2", "status": "missing", "evidence": "No CSV export code in diff"},
                {"req": "done:3", "status": "deferred_to_human", "evidence": "Manual visual layout check"},
                {"req": "spec:auth#token-expiry", "status": "deferred_to_verifier", "evidence": "Needs HTTP 401 integration check"},
            ],
        }
        delta_payload = {
            "summary": "Fix verified: all three defects addressed cleanly.",
            "findings": [],
            "coverage": [
                {"req": "done:2", "status": "verified", "evidence": "Added export_csv() in src/app.py:5"},
            ],
        }

        responses = [full_payload, delta_payload]
        raw_path = ref.task_dir / "raw.json"

        async def fake_run(_task: TaskRef, _attempt: dict, request: object, _on_event: object) -> RunResult:
            captured_prompts.append(str(getattr(request, "prompt", "")))
            raw_path.write_text(json.dumps({"output_head": head_sha(tree)}), encoding="utf-8")
            payload = responses.pop(0)
            return RunResult(ok=True, text=json.dumps(payload))

        registry = RunnerRegistry()
        registry.register(
            argparse.Namespace(name="codex", binary="true", capabilities=RunnerCapabilities(), run=fake_run),
            aliases=("openai",),
        )
        orch = TaskOrchestrator(registry=registry)
        fake_worker = argparse.Namespace(run_worker=fake_run, worker_result_path=lambda *_: raw_path)

        # 1) Full review brief & autonomous Full review step.
        guided_full = review_brief(argparse.Namespace(id="t-full-delta", factory="f1", project="demo"))
        self.assertEqual(guided_full.data["scope"], "full")
        self.assertEqual(
            guided_full.data["expected_reqs"],
            ["done:1", "done:2", "done:3", "spec:auth#token-expiry"],
        )
        full_brief_text = Path(guided_full.data["brief"]).read_text(encoding="utf-8")
        self.assertIn("`done:1`", full_brief_text)
        self.assertIn("`done:2`", full_brief_text)
        self.assertIn("`spec:auth#token-expiry`", full_brief_text)

        with mock.patch.dict("sys.modules", {"runweld.engine.worker": fake_worker}):
            outcome = asyncio.run(orch._drive_review_step(ref, load_state(ref), asyncio.Event()))
        self.assertEqual(outcome, "continue")

        # Verify Full prompt carried expected requirement IDs.
        self.assertIn("`done:2`", captured_prompts[0])
        self.assertIn("`spec:auth#token-expiry`", captured_prompts[0])

        st1 = load_state(ref)
        cycle = st1["review"]["cycles"][0]
        # All 3 independent findings recorded in one pass!
        self.assertEqual(len(cycle["findings"]), 3)
        self.assertEqual([f["source"] for f in cycle["findings"]], ["done:1", "spec:auth#token-expiry", "done:2"])
        self.assertEqual(len(cycle["reviews"]), 1)
        self.assertEqual(len(cycle["reviews"][0]["coverage"]), 4)
        self.assertEqual(cycle["reviews"][0]["coverage"][1]["status"], "missing")
        self.assertEqual(cycle["reviews"][0]["coverage"][2]["status"], "deferred_to_human")
        self.assertEqual(cycle["reviews"][0]["coverage"][3]["status"], "deferred_to_verifier")

        # 2) Simulate a fix commit and closed fix -> next review is Delta!
        (tree / "src" / "app.py").write_text("VALUE = 3\ndef export_csv():\n    return 'a,b'\n", encoding="utf-8")
        _git(tree, "add", "src/app.py")
        _git(tree, "commit", "-m", "fix: address all three defects")
        fix_head = head_sha(tree)
        with db.mutate_task_state(ref.pk) as st:
            c = st["review"]["cycles"][0]
            for f in c["findings"]:
                f["status"] = "fixed"
            c["fixes"].append(
                {
                    "n": 1,
                    "status": "done",
                    "before_head": tip_sha,
                    "items": [{"id": "D3", "kind": "defect", "summary": "src/app.py:1 Planned Done #2 CSV export is absent"}],
                    "report": {"became": "Fixed all three defects", "commits": [fix_head]},
                }
            )
            c["checks"].append({"cmd": "true", "exit_code": 0, "head": fix_head, "at": db.utc_now()})
            c["head"] = fix_head

        guided_delta = review_brief(argparse.Namespace(id="t-full-delta", factory="f1", project="demo"))
        self.assertEqual(guided_delta.data["scope"], "delta")
        self.assertEqual(guided_delta.data["expected_reqs"], [])
        delta_brief_text = Path(guided_delta.data["brief"]).read_text(encoding="utf-8")
        self.assertIn("Delta Review Scope", delta_brief_text)
        self.assertNotIn("Expected Requirements (`coverage[]`)", delta_brief_text)
        self.assertIn("`done:2`", delta_brief_text)  # surfaced as open gap from prior Full review

        with mock.patch.dict("sys.modules", {"runweld.engine.worker": fake_worker}):
            outcome2 = asyncio.run(orch._drive_review_step(ref, load_state(ref), asyncio.Event()))
        self.assertEqual(outcome2, "continue")

        # Delta review succeeded with scoped coverage (only done:2), without needing all 4 reqs!
        st2 = load_state(ref)
        reviews = st2["review"]["cycles"][0]["reviews"]
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[1]["scope"], "delta")
        self.assertEqual(reviews[1]["coverage"], [{"req": "done:2", "status": "verified", "evidence": "Added export_csv() in src/app.py:5"}])

        # 3) Judge brief merges Full + Delta coverage: done:2 updated to verified, deferred items stay clearly non-verified!
        jb = judge_brief(argparse.Namespace(id="t-full-delta", factory="f1", project="demo", note=None))
        jb_text = Path(jb.data["brief"]).read_text(encoding="utf-8")
        self.assertIn("## Reviewer coverage", jb_text)
        self.assertIn("2/4 verified by reviewer", jb_text)
        self.assertIn("`done:2` — `verified`", jb_text)
        self.assertIn("`done:3` — `deferred_to_human`", jb_text)
        self.assertIn("`spec:auth#token-expiry` — `deferred_to_verifier`", jb_text)
        self.assertIn("NOT verified by reviewer", jb_text)

        # Autonomous judge brief also surfaces Reviewer coverage.
        captured_judge: dict[str, object] = {}

        async def fake_judge_attempt(_tref: TaskRef, _st: dict, **kwargs: object):
            captured_judge.update(kwargs)
            return ({"id": 99, "provider": "openai"}, RunResult(ok=False, stopped=True), None)

        with mock.patch.object(orch, "_run_structured_attempt", side_effect=fake_judge_attempt):
            j_outcome = asyncio.run(orch._drive_judge_step(ref, load_state(ref), asyncio.Event()))
        self.assertEqual(j_outcome, "stopped")
        j_prompt = str(captured_judge["prompt"])
        self.assertIn("## Reviewer coverage", j_prompt)
        self.assertIn("`spec:auth#token-expiry` — `deferred_to_verifier`", j_prompt)

    def test_cli_review_complete_validates_coverage_json_and_persists_it(self) -> None:
        ref, _tree, base_sha, tip_sha = self._create_review_task("t-cli-cov")
        commit_range = f"{base_sha}..{tip_sha}"

        # Missing expected req in --coverage-json on Full review -> rejected.
        with self.assertRaises(RunweldError) as ctx_miss:
            review_complete(
                argparse.Namespace(
                    id="t-cli-cov",
                    factory="f1",
                    project="demo",
                    assignment="cycle-1-initial",
                    range=commit_range,
                    coverage_json=json.dumps([{"req": "done:1", "status": "verified", "evidence": "ok"}]),
                )
            )
        self.assertEqual(ctx_miss.exception.code, "bad-coverage")
        self.assertIn("done:2", ctx_miss.exception.message)

        # Missing status without corresponding defect -> rejected.
        all_cov = [
            {"req": "done:1", "status": "verified", "evidence": "src/app.py:1"},
            {"req": "done:2", "status": "missing", "evidence": "Not in diff"},
            {"req": "done:3", "status": "deferred_to_human", "evidence": "Manual"},
            {"req": "spec:auth#token-expiry", "status": "unverified", "evidence": "Needs test"},
        ]
        with self.assertRaises(RunweldError) as ctx_def:
            review_complete(
                argparse.Namespace(
                    id="t-cli-cov",
                    factory="f1",
                    project="demo",
                    assignment="cycle-1-initial",
                    range=commit_range,
                    coverage_json=json.dumps(all_cov),
                )
            )
        self.assertEqual(ctx_def.exception.code, "bad-coverage")
        self.assertIn("defect", ctx_def.exception.message)

        # Record the defect for done:2, then complete succeeds and persists coverage.
        review_finding(
            argparse.Namespace(
                id="t-cli-cov",
                factory="f1",
                project="demo",
                assignment="cycle-1-initial",
                range=commit_range,
                kind="defect",
                where="src/app.py:1",
                source="done:2",
                text="CSV export missing from diff",
                again=None,
            )
        )
        res = review_complete(
            argparse.Namespace(
                id="t-cli-cov",
                factory="f1",
                project="demo",
                assignment="cycle-1-initial",
                range=commit_range,
                coverage_json=json.dumps(all_cov),
            )
        )
        self.assertEqual(len(res.data["coverage"]), 4)
        st = load_state(ref)
        self.assertEqual(st["review"]["cycles"][0]["reviews"][0]["coverage"], all_cov)


if __name__ == "__main__":
    unittest.main()
