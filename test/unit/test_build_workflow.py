"""Behavioral unit tests for plan DAG compilation, territory overlap enforcement, and auto-grant logic."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

from runweld.core.models import TaskRef
from runweld.core.phase_checks import assigned_phase_checks, phase_binding_problems, phase_report_problems
from runweld.core.schema import initial_task_state
from runweld.engine.results import assignment_scope
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.stages.build import (
    MAX_AUTO_GRANT_PATHS_PER_PHASE,
    MAX_AUTO_GRANTS_PER_PHASE,
)
from runweld.errors import RunweldError
from runweld.factory.config import write_factory_config, write_project_file
from runweld.git_ops.verify import head_sha
from runweld.runners import RunResult
from runweld.state import db
from runweld.workflow.build import (
    build_grant,
    build_owner,
    build_phase_brief,
    build_phase_done,
    build_phase_report,
    build_phase_start,
)
from runweld.workflow.spec_plan import PLAN_TEMPLATE, compute_live_plan_revision, parse_plan_markdown


def _init_git_repo(repo_dir: Path, branch: str = "task/t-1") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Runweld Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    if branch != "main":
        subprocess.run(["git", "checkout", "-b", branch], cwd=repo_dir, check=True, capture_output=True)
    return head_sha(repo_dir)


def _commit_file(repo_dir: Path, rel_path: str, content: str, message: str) -> str:
    target = repo_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", rel_path], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo_dir, check=True, capture_output=True)
    return head_sha(repo_dir)


def _approved_build_run_cfg(
    phases: list[dict[str, Any]],
    *,
    phase_checks: dict[str, list[str]] | None = None,
    phase_candidates: list[str] | None = None,
) -> dict[str, Any]:
    resolved_phase_checks = (
        phase_checks
        if phase_checks is not None
        else {str(p["n"]): [f"test -d {p['territory'][0]}"] for p in phases}
    )
    checks_cfg: dict[str, Any] = {
        "full": ["test -f README.md"],
        "required": ["test -f README.md"],
        "phases": resolved_phase_checks,
    }
    if phase_candidates is not None:
        checks_cfg["phase"] = phase_candidates
    return {
        "tiers": {
            "primary": {"provider": "claude", "model": "claude-opus"},
            "secondary": {"provider": "codex", "model": "gpt-5"},
        },
        "executors": {},
        "checks": checks_cfg,
        "runtime": {},
        "requirements": {},
        "finish": {"how": "ff-only", "target": "main"},
    }


class TestPlanDagAndTerritoryCompilation(unittest.TestCase):
    def test_rejects_untouched_plan_template(self) -> None:
        text = PLAN_TEMPLATE.format(title="My feature")
        with self.assertRaises(RunweldError) as ctx:
            parse_plan_markdown(text)
        self.assertEqual(ctx.exception.code, "placeholder-plan")

    def test_valid_diamond_dag_and_non_overlapping_siblings(self) -> None:
        plan_md = """# Payment pipeline

## Phases

### Phase 1: Core types
Territory: src/core/
Waits: none

Define core models.

### Phase 2: Billing API
Territory: src/api/
Waits: P1

Build billing API.

### Phase 3: API v2 adapter
Territory: src/api_v2/
Waits: 1

Build API v2 adapter (prefix `src/api_v2/` does NOT overlap `src/api/`).

### Phase 4: End-to-end wiring
Territory: src/core/, src/api/, src/api_v2/
Waits: P2, P3

Wire everything together. Overlapping ancestors is allowed because P4 waits on both P2 and P3 (and transitively P1).

## Done

1. API creates an invoice and stores it.
2. Dashboard renders invoice PDF — you check
"""
        parsed = parse_plan_markdown(plan_md)
        self.assertEqual(parsed["title"], "Payment pipeline")
        self.assertEqual([p["n"] for p in parsed["phases"]], [1, 2, 3, 4])
        self.assertEqual(parsed["phases"][0]["waits"], [])
        self.assertEqual(parsed["phases"][1]["waits"], [1])
        self.assertEqual(parsed["phases"][2]["waits"], [1])
        self.assertEqual(parsed["phases"][3]["waits"], [2, 3])
        self.assertEqual(len(parsed["done_cases"]), 2)
        self.assertFalse(parsed["done_cases"][0]["manual"])
        self.assertTrue(parsed["done_cases"][1]["manual"])

    def test_rejects_self_dependency_and_unknown_dependency(self) -> None:
        plan_md = """# Broken deps

## Phases

### Phase 1: Self loop
Territory: src/a/
Waits: P1

### Phase 2: Missing dep
Territory: src/b/
Waits: P99

## Done

1. Verify behavior.
"""
        with self.assertRaises(RunweldError) as ctx:
            parse_plan_markdown(plan_md)
        self.assertEqual(ctx.exception.code, "bad-plan")
        self.assertIn("Phase 1 has invalid dependency `Waits: 1`", ctx.exception.message)
        self.assertIn("Phase 2 has invalid dependency `Waits: 99`", ctx.exception.message)

    def test_detects_direct_and_transitive_waits_cycles(self) -> None:
        two_cycle = """# Two-node cycle

## Phases

### Phase 1: First
Territory: src/a/
Waits: P2

### Phase 2: Second
Territory: src/b/
Waits: P1

## Done

1. Verify behavior.
"""
        with self.assertRaises(RunweldError) as ctx2:
            parse_plan_markdown(two_cycle)
        self.assertEqual(ctx2.exception.code, "bad-plan")
        self.assertIn("dependency cycle detected", ctx2.exception.message)

        three_cycle = """# Three-node cycle

## Phases

### Phase 1: First
Territory: src/a/
Waits: P3

### Phase 2: Second
Territory: src/b/
Waits: P1

### Phase 3: Third
Territory: src/c/
Waits: P2

## Done

1. Verify behavior.
"""
        with self.assertRaises(RunweldError) as ctx3:
            parse_plan_markdown(three_cycle)
        self.assertEqual(ctx3.exception.code, "bad-plan")
        self.assertIn("dependency cycle detected", ctx3.exception.message)

    def test_rejects_overlapping_territory_between_independent_parallel_phases(self) -> None:
        nested_overlap = """# Parallel overlap

## Phases

### Phase 1: Broad module
Territory: src/auth/
Waits: none

### Phase 2: Specific file inside same module
Territory: src/auth/tokens.py
Waits: none

## Done

1. Auth works.
"""
        with self.assertRaises(RunweldError) as ctx:
            parse_plan_markdown(nested_overlap)
        self.assertEqual(ctx.exception.code, "bad-plan")
        self.assertIn("parallel phases P1", ctx.exception.message)
        self.assertIn("P2", ctx.exception.message)

    def test_rejects_overlapping_territory_between_diamond_siblings(self) -> None:
        diamond_sibling_overlap = """# Sibling overlap

## Phases

### Phase 1: Base
Territory: src/base.py
Waits: none

### Phase 2: Branch A
Territory: src/shared.py
Waits: P1

### Phase 3: Branch B
Territory: src/shared.py
Waits: P1

## Done

1. Both branches work.
"""
        with self.assertRaises(RunweldError) as ctx:
            parse_plan_markdown(diamond_sibling_overlap)
        self.assertEqual(ctx.exception.code, "bad-plan")
        self.assertIn("parallel phases P2", ctx.exception.message)
        self.assertIn("P3", ctx.exception.message)

    def test_allows_overlapping_territory_across_direct_and_transitive_dependencies(self) -> None:
        transitive = """# Sequential chain

## Phases

### Phase 1: Schema
Territory: src/shared/schema.py
Waits: none

### Phase 2: Service
Territory: src/service/
Waits: P1

### Phase 3: Schema migration cleanup
Territory: src/shared/
Waits: P2

## Done

1. Full migration passes.
"""
        parsed = parse_plan_markdown(transitive)
        self.assertEqual([p["n"] for p in parsed["phases"]], [1, 2, 3])


class TestBuildGrantAndAutoGrantInvariants(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-build-test-")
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
        self.base_sha = _init_git_repo(self.checkout, branch="main")
        self.project = db.register_project("f1", "demo", self.checkout)
        write_project_file(
            self.project,
            {"slug": "demo", "checks": {"phase": ["pytest"], "full": ["test -f README.md"], "required": ["test -f README.md"]}},
        )

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _create_build_task(
        self,
        task_id: str,
        phases: list[dict[str, Any]],
        *,
        plan_md: str | None = None,
        phase_checks: dict[str, list[str]] | None = None,
        phase_candidates: list[str] | None = None,
    ) -> tuple[TaskRef, Path, str]:
        tree = self.root / "worktrees" / task_id
        tree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "worktree", "add", "-b", f"task/{task_id}", str(tree), "main"],
            cwd=self.checkout,
            check=True,
            capture_output=True,
        )
        base = self.base_sha
        task_dir = self.factory_root / "projects" / "demo" / "tasks" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)

        if plan_md is None:
            phase_blocks = []
            for p in phases:
                waits_txt = ", ".join(f"P{w}" for w in p["waits"]) or "none"
                terr_txt = ", ".join(p["territory"])
                phase_blocks.append(
                    f"### Phase {p['n']}: {p['title']}\nTerritory: {terr_txt}\nWaits: {waits_txt}\n\nBuild {p['title']}.\n"
                )
            plan_md = "# Feature plan\n\n## Phases\n\n" + "\n".join(phase_blocks) + "\n## Done\n\n1. Works — you check\n"
        summary_md = "Concise summary of the approved plan.\n"
        (task_dir / "plan.md").write_text(plan_md, encoding="utf-8")
        (task_dir / "summary.md").write_text(summary_md, encoding="utf-8")

        run_cfg = _approved_build_run_cfg(
            phases,
            phase_checks=phase_checks,
            phase_candidates=phase_candidates,
        )
        from runweld.core.io import sha256_text

        plan_digest = sha256_text(plan_md)

        state = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal="Test build invariants",
            bug=False,
            branch=f"task/{task_id}",
            base=base,
            worktree=str(tree),
            run_config=run_cfg,
        )
        state["stage"] = "build"
        state["alloc"]["setup_done"] = True
        state["spec"]["status"] = "approved"
        state["spec"]["none"] = True
        state["spec"]["approved"] = {"by": "human", "at": db.utc_now(), "digest": "none"}
        state["plan"]["status"] = "approved"
        state["plan"]["compiled_digest"] = plan_digest
        state["plan"]["phases"] = phases
        state["plan"]["done_cases"] = [{"n": 1, "text": "Works — you check", "manual": True}]
        revision = compute_live_plan_revision(task_dir, state, require_ready=False)
        assert revision is not None
        state["plan"]["approved"] = {
            "by": "human",
            "at": db.utc_now(),
            "revision": revision,
            "digest": plan_digest,
        }
        ref = db.insert_task(
            self.project,
            task_id=task_id,
            folder=task_id,
            task_dir=task_dir,
            worktree=tree,
            state=state,
        )
        return ref, tree, base

    def _ns(self, task_id: str, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(factory="f1", project="demo", id=task_id, **kwargs)

    def test_manual_build_grant_rejects_conflicts_and_unblocks_phase_done(self) -> None:
        phases = [
            {"n": 1, "title": "Alpha", "territory": ["src/a/"], "waits": [], "status": "waiting", "grants": [], "report": None},
            {"n": 2, "title": "Beta", "territory": ["src/b/"], "waits": [], "status": "waiting", "grants": [], "report": None},
        ]
        ref, tree, _ = self._create_build_task("t-grant", phases)

        # Granting to a waiting phase is rejected.
        with self.assertRaises(RunweldError) as ctx_wait:
            build_grant(self._ns("t-grant", n=1, path="src/shared.py"))
        self.assertEqual(ctx_wait.exception.code, "phase-not-active")

        # Start both parallel phases.
        build_phase_start(self._ns("t-grant", n=1, note=None))
        build_phase_start(self._ns("t-grant", n=2, note=None))

        # Unsafe paths are rejected.
        with self.assertRaises(RunweldError) as ctx_escape:
            build_grant(self._ns("t-grant", n=1, path="../outside.py"))
        self.assertEqual(ctx_escape.exception.code, "outside-tree")

        # Overlapping an active sibling's territory is rejected.
        with self.assertRaises(RunweldError) as ctx_conflict:
            build_grant(self._ns("t-grant", n=1, path="src/b/file.py"))
        self.assertEqual(ctx_conflict.exception.code, "territory-conflict")

        # Set a needs_grant blocker requesting two files; granting only one keeps the blocker active.
        with db.mutate_task_state(ref.pk) as st:
            st["build_blocker"] = {
                "stage": "build",
                "phase": 1,
                "reason": "needs_grant",
                "paths": ["src/shared/one.py", "src/shared/two.py"],
            }
        build_grant(self._ns("t-grant", n=1, path="src/shared/one.py"))
        self.assertIsNotNone(db.load_task_state(ref.pk)["build_blocker"])

        # Granting a parent directory covering the remaining path clears the blocker.
        build_grant(self._ns("t-grant", n=1, path="src/shared/"))
        self.assertIsNone(db.load_task_state(ref.pk)["build_blocker"])

        # Active sibling Phase 2 also cannot grant inside Phase 1's newly granted territory!
        with self.assertRaises(RunweldError) as ctx_grant_overlap:
            build_grant(self._ns("t-grant", n=2, path="src/shared/two.py"))
        self.assertEqual(ctx_grant_overlap.exception.code, "territory-conflict")

        # Phase 1 commits a file outside its territory + grants -> build_phase_done rejects it.
        sha_out = _commit_file(tree, "src/extra.py", "x = 1\n", "touch extra")
        build_phase_report(
            self._ns("t-grant", n=1, became="Added extra", commit=[sha_out], check=[("test -f src/extra.py", "passed")], interfaces=None)
        )
        with self.assertRaises(RunweldError) as ctx_outside:
            build_phase_done(self._ns("t-grant", n=1))
        self.assertEqual(ctx_outside.exception.code, "outside-territory")

        # Granting src/extra.py makes build_phase_done succeed and releases Phase 1's territory.
        build_grant(self._ns("t-grant", n=1, path="src/extra.py"))
        owner_res = build_owner(self._ns("t-grant", path="src/extra.py"))
        self.assertEqual([o["phase"] for o in owner_res.data["owners"]], [1])
        done_res = build_phase_done(self._ns("t-grant", n=1))
        self.assertFalse(done_res.data["all_phases_done"])

        # Now that Phase 1 is done, Phase 2 CAN be granted a path previously owned by Phase 1!
        build_grant(self._ns("t-grant", n=2, path="src/shared/two.py"))
        st_after = db.load_task_state(ref.pk)
        p2 = next(p for p in st_after["plan"]["phases"] if p["n"] == 2)
        self.assertIn("src/shared/two.py", p2["grants"])

    def test_auto_grant_normalizes_and_deduplicates_safe_paths_and_rejects_unsafe_paths(self) -> None:
        # Safe relative paths with ./ prefixes and duplicates are normalized and deduplicated.
        phases_norm = [
            {"n": 1, "title": "Core", "territory": ["src/a/"], "waits": [], "status": "in progress", "grants": [], "report": None},
        ]
        ref_norm, _, _ = self._create_build_task("t-auto-norm", phases_norm)
        outcome_norm = self._run_build_step_with_blocked_results(
            ref_norm,
            {
                "phase-1": {
                    "status": "blocked",
                    "reason": "needs_grant",
                    "question": "Need shared helpers",
                    "paths": ["src/c.py", "./src/c.py", "src/sub/b.py"],
                }
            },
        )
        self.assertEqual(outcome_norm, "continue")
        self.assertEqual(
            db.load_task_state(ref_norm.pk)["plan"]["phases"][0]["grants"],
            ["src/c.py", "src/sub/b.py"],
        )

        # Unsafe paths escalate to human without granting anything.
        unsafe_cases = [
            ("empty", []),
            ("blank", ["   "]),
            ("abs", ["/etc/passwd"]),
            ("dotdot", ["../secret.py"]),
            ("nested-dotdot", ["src/../../escape.py"]),
            ("dot", ["."]),
            ("git-root", [".git/config"]),
            ("git-nested", ["src/.git/hooks/pre-commit"]),
            ("newline", ["src/bad\nname.py"]),
            ("nul", ["src/bad\x00name.py"]),
        ]
        for slug, bad_paths in unsafe_cases:
            with self.subTest(case=slug, paths=bad_paths):
                phases_bad = [
                    {"n": 1, "title": "Core", "territory": ["src/a/"], "waits": [], "status": "in progress", "grants": [], "report": None},
                ]
                ref_bad, _, _ = self._create_build_task(f"t-unsafe-{slug}", phases_bad)
                outcome = self._run_build_step_with_blocked_results(
                    ref_bad,
                    {
                        "phase-1": {
                            "status": "blocked",
                            "reason": "needs_grant",
                            "question": f"Unsafe case {slug}",
                            "paths": bad_paths,
                        }
                    },
                )
                self.assertEqual(outcome, "waiting_human", f"expected unsafe path {bad_paths!r} to escalate")
                self.assertEqual(db.load_task_state(ref_bad.pk)["plan"]["phases"][0]["grants"], [])

    def _run_build_step_with_blocked_results(
        self,
        task_ref: TaskRef,
        phase_outputs: dict[str, dict[str, Any]],
    ) -> str:
        """Drive one `_drive_build_step` with stubbed structured attempts persisted as real DB rows."""
        orch = TaskOrchestrator(max_parallel_phases=3)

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
            tree = Path(st["worktree"])
            cur_head = head_sha(tree)
            scope = assignment_scope(tref, st, schema_kind, subkey)
            parsed = phase_outputs[subkey]
            att = db.insert_attempt(
                tref.pk,
                stage=stage,
                subkey=subkey,
                role=role,
                provider="codex",
                model="gpt-5",
                status="running",
                owner_pid=os.getpid(),
                assignment={
                    "version": 11,
                    "schema": schema_kind,
                    "scope": scope,
                    "subkey": subkey,
                    "before_head": cur_head,
                },
            )
            done = db.finish_attempt(
                att["id"],
                status="done",
                result_json=parsed,
                result_head=cur_head,
            )
            assert done is not None
            return done, RunResult(ok=True, session_id="s-1"), parsed

        with mock.patch.object(orch, "_run_structured_attempt", side_effect=fake_run_structured_attempt):
            return asyncio.run(orch._drive_build_step(task_ref, db.load_task_state(task_ref.pk), asyncio.Event()))

    def test_auto_grant_expands_non_conflicting_territory_and_records_decision(self) -> None:
        phases = [
            {"n": 1, "title": "Core", "territory": ["src/a/"], "waits": [], "status": "in progress", "grants": [], "report": None},
        ]
        ref, _, _ = self._create_build_task("t-auto-ok", phases)
        outcome = self._run_build_step_with_blocked_results(
            ref,
            {
                "phase-1": {
                    "status": "blocked",
                    "reason": "needs_grant",
                    "question": "Need shared config helper",
                    "paths": ["src/config.py", "src/utils/"],
                    "partial_became": "Implemented core parser",
                }
            },
        )
        self.assertEqual(outcome, "continue")
        st = db.load_task_state(ref.pk)
        self.assertIsNone(st["build_blocker"])
        self.assertEqual(st["plan"]["phases"][0]["grants"], ["src/config.py", "src/utils"])
        self.assertEqual(len(st["decisions"]), 1)
        self.assertEqual(st["decisions"][0]["by"], "engine")
        self.assertIn("Auto-granted", st["decisions"][0]["answer"])
        # The blocked attempt must be marked applied so it won't re-apply on next step.
        attempts = db.list_attempts(ref.pk)
        self.assertEqual(len(attempts), 1)
        self.assertIsNotNone(attempts[0]["applied_at"])

    def test_auto_grant_rejects_conflict_with_active_parallel_phase(self) -> None:
        phases = [
            {"n": 1, "title": "Alpha", "territory": ["src/a/"], "waits": [], "status": "in progress", "grants": [], "report": None},
            {"n": 2, "title": "Beta", "territory": ["src/b/"], "waits": [], "status": "in progress", "grants": [], "report": None},
        ]
        ref, _, _ = self._create_build_task("t-auto-conflict", phases)
        outcome = self._run_build_step_with_blocked_results(
            ref,
            {
                "phase-1": {
                    "status": "blocked",
                    "reason": "needs_grant",
                    "question": "Need file owned by Phase 2",
                    "paths": ["src/b/secret.py"],
                },
                "phase-2": {
                    "status": "blocked",
                    "reason": "question",
                    "question": "Waiting on API schema",
                    "paths": [],
                },
            },
        )
        self.assertEqual(outcome, "waiting_human")
        st = db.load_task_state(ref.pk)
        self.assertEqual(st["plan"]["phases"][0]["grants"], [])
        self.assertIsNotNone(st["build_blocker"])
        self.assertEqual(st["build_blocker"]["phase"], 1)
        self.assertEqual(st["build_blocker"]["reason"], "needs_grant")
        self.assertEqual(st["build_blocker"]["paths"], ["src/b/secret.py"])

    def test_auto_grant_enforces_turn_and_path_budgets_and_unsafe_paths(self) -> None:
        # 1) Turn budget exhausted -> escalates to human instead of auto-granting.
        phases_turns = [
            {"n": 1, "title": "Core", "territory": ["src/a/"], "waits": [], "status": "in progress", "grants": [], "report": None},
        ]
        ref_turns, _, _ = self._create_build_task("t-auto-budget-turns", phases_turns)
        with db.mutate_task_state(ref_turns.pk) as st:
            for i in range(MAX_AUTO_GRANTS_PER_PHASE):
                st["decisions"].append(
                    {
                        "id": f"DEC-{i + 1}",
                        "phase": 1,
                        "by": "engine",
                        "answer": f"Auto-granted src/prev{i}.py to Phase 1",
                        "question": "q",
                        "source": "s",
                        "why": "w",
                        "cost": "low",
                        "at": db.utc_now(),
                    }
                )
        outcome_turns = self._run_build_step_with_blocked_results(
            ref_turns,
            {
                "phase-1": {
                    "status": "blocked",
                    "reason": "needs_grant",
                    "question": "Third grant request",
                    "paths": ["src/another.py"],
                }
            },
        )
        self.assertEqual(outcome_turns, "waiting_human")
        self.assertEqual(db.load_task_state(ref_turns.pk)["plan"]["phases"][0]["grants"], [])

        # 2) Path count budget exceeded -> escalates to human.
        phases_paths = [
            {"n": 1, "title": "Core", "territory": ["src/a/"], "waits": [], "status": "in progress", "grants": [], "report": None},
        ]
        ref_paths, _, _ = self._create_build_task("t-auto-budget-paths", phases_paths)
        too_many = [f"src/extra_{i}.py" for i in range(MAX_AUTO_GRANT_PATHS_PER_PHASE + 1)]
        outcome_paths = self._run_build_step_with_blocked_results(
            ref_paths,
            {
                "phase-1": {
                    "status": "blocked",
                    "reason": "needs_grant",
                    "question": "Too many paths at once",
                    "paths": too_many,
                }
            },
        )
        self.assertEqual(outcome_paths, "waiting_human")
        self.assertEqual(db.load_task_state(ref_paths.pk)["plan"]["phases"][0]["grants"], [])

        # 3) Unsafe path (.git/config) -> escalates to human.
        phases_unsafe = [
            {"n": 1, "title": "Core", "territory": ["src/a/"], "waits": [], "status": "in progress", "grants": [], "report": None},
        ]
        ref_unsafe, _, _ = self._create_build_task("t-auto-unsafe", phases_unsafe)
        outcome_unsafe = self._run_build_step_with_blocked_results(
            ref_unsafe,
            {
                "phase-1": {
                    "status": "blocked",
                    "reason": "needs_grant",
                    "question": "Need git config",
                    "paths": [".git/config"],
                }
            },
        )
        self.assertEqual(outcome_unsafe, "waiting_human")
        self.assertEqual(db.load_task_state(ref_unsafe.pk)["plan"]["phases"][0]["grants"], [])

    def test_empty_phase_checks_allowed_across_phase_lifecycle(self) -> None:
        phases = [
            {"n": 1, "title": "Alpha", "territory": ["src/a/"], "waits": [], "status": "waiting", "grants": [], "report": None},
            {"n": 2, "title": "Beta", "territory": ["src/b/"], "waits": [1], "status": "waiting", "grants": [], "report": None},
        ]
        ref, tree, _ = self._create_build_task(
            "t-free-checks",
            phases,
            phase_checks={},
            phase_candidates=["pytest tests/"],
        )
        self.assertEqual(assigned_phase_checks(db.load_task_state(ref.pk)["run"], 1), [])
        self.assertEqual(phase_binding_problems(tree, db.load_task_state(ref.pk)["run"], phases, {}), [])

        # Starting and briefing Phase 1 succeeds without [checks.phases]."1".
        build_phase_start(self._ns("t-free-checks", n=1, note=None))
        brief_res = build_phase_brief(self._ns("t-free-checks", n=1, note=None))
        brief_text = Path(brief_res.data["brief"]).read_text(encoding="utf-8")
        self.assertIn("**Phase checks:** choose local check(s) covering territory (candidates: pytest tests/)", brief_text)
        self.assertIn('--check "<local-check-command>" passed', brief_text)

        # Missing --check is still rejected.
        sha = _commit_file(tree, "src/a/core.py", "OK = True\n", "implement alpha")
        with self.assertRaises(RunweldError) as ctx_missing:
            build_phase_report(
                self._ns("t-free-checks", n=1, became="Built alpha", commit=[sha], check=[], interfaces=None)
            )
        self.assertEqual(ctx_missing.exception.code, "missing-phase-checks")

        # Implementer chooses and reports a real local check covering its territory.
        build_phase_report(
            self._ns(
                "t-free-checks",
                n=1,
                became="Built alpha",
                commit=[sha],
                check=[("test -f src/a/core.py", "passed")],
                interfaces=None,
            )
        )
        done_res = build_phase_done(self._ns("t-free-checks", n=1))
        self.assertFalse(done_res.data["all_phases_done"])

    def test_phase_checks_accept_adapted_extra_checks_and_reject_noop_or_unwaited_sibling(self) -> None:
        phases = [
            {"n": 1, "title": "Alpha", "territory": ["src/a/"], "waits": [], "status": "waiting", "grants": [], "report": None},
            {"n": 2, "title": "Beta", "territory": ["src/b/"], "waits": [], "status": "waiting", "grants": [], "report": None},
            {"n": 3, "title": "Integrate", "territory": ["src/c/"], "waits": [1], "status": "waiting", "grants": [], "report": None},
        ]
        ref, tree, _ = self._create_build_task(
            "t-adapted-checks",
            phases,
            phase_checks={"1": ["test -f src/a/suggested.py"]},
        )
        build_phase_start(self._ns("t-adapted-checks", n=1, note=None))
        sha_a = _commit_file(tree, "src/a/impl.py", "VALUE = 1\n", "implement alpha")

        # No-op commands are rejected.
        for noop_cmd in ("true", "echo ok"):
            with self.subTest(noop=noop_cmd):
                with self.assertRaises(RunweldError) as ctx_noop:
                    build_phase_report(
                        self._ns(
                            "t-adapted-checks",
                            n=1,
                            became="Built alpha",
                            commit=[sha_a],
                            check=[(noop_cmd, "passed")],
                            interfaces=None,
                        )
                    )
                self.assertEqual(ctx_noop.exception.code, "bad-phase-check")

        # Targeting an unwaited sibling phase's territory is rejected.
        with self.assertRaises(RunweldError) as ctx_sib:
            build_phase_report(
                self._ns(
                    "t-adapted-checks",
                    n=1,
                    became="Built alpha",
                    commit=[sha_a],
                    check=[("test -f src/b/other.py", "passed")],
                    interfaces=None,
                )
            )
        self.assertEqual(ctx_sib.exception.code, "bad-phase-check")
        self.assertIn("another phase's territory without waiting", ctx_sib.exception.message)

        # A real failing check can be recorded in report, then rejected by build_phase_done.
        build_phase_report(
            self._ns(
                "t-adapted-checks",
                n=1,
                became="Built alpha",
                commit=[sha_a],
                check=[("test -f src/a/impl.py", "failed: assertion failed")],
                interfaces=None,
            )
        )
        with self.assertRaises(RunweldError) as ctx_fail:
            build_phase_done(self._ns("t-adapted-checks", n=1))
        self.assertEqual(ctx_fail.exception.code, "invalid-phase-checks")

        # Implementer can report an adapted/extra real check not listed in [checks.phases]."1".
        build_phase_report(
            self._ns(
                "t-adapted-checks",
                n=1,
                became="Built alpha",
                commit=[sha_a],
                check=[("test -f src/a/impl.py", "passed"), ("pytest src/a/test_impl.py", "passed")],
                interfaces=None,
            )
        )
        build_phase_done(self._ns("t-adapted-checks", n=1))

        # Phase 3 waits on Phase 1, so targeting src/a/ is allowed in Phase 3's checks.
        build_phase_start(self._ns("t-adapted-checks", n=3, note=None))
        sha_c = _commit_file(tree, "src/c/wire.py", "WIRE = 1\n", "wire alpha")
        build_phase_report(
            self._ns(
                "t-adapted-checks",
                n=3,
                became="Wired alpha",
                commit=[sha_c],
                check=[("test -f src/a/impl.py", "passed")],
                interfaces=None,
            )
        )
        build_phase_done(self._ns("t-adapted-checks", n=3))

        # Direct unit check of phase_report_problems on empty recorded dict.
        self.assertEqual(
            phase_report_problems(1, ["test -f src/a/suggested.py"], {}, root=tree, phases=phases),
            ["Phase 1 report requires at least one passing local check"],
        )


if __name__ == "__main__":
    unittest.main()
