"""Behavioral unit tests for read-only branch divergence inspection and pre-stage engine guards."""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from typing import Any

from runweld.core.io import sha256_text
from runweld.core.models import TaskRef
from runweld.core.schema import initial_task_state
from runweld.engine import worker as engine_worker
from runweld.engine.runner import TaskOrchestrator
from runweld.factory.config import write_factory_config, write_project_file
from runweld.git_ops.land_finish import check_branch_divergence
from runweld.git_ops.verify import head_sha, status_porcelain
from runweld.runners import RunResult, RunnerRegistry
from runweld.runners.base import RunnerCapabilities
from runweld.state import db
from runweld.workflow.spec_plan import compute_live_plan_revision


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path, name: str = "repo") -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "base.txt").write_text("line1\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git(repo, "commit", "-m", "init")
    return repo


def _add_worktree(repo: Path, tree: Path, branch: str, base_ref: str = "main") -> str:
    _git(repo, "worktree", "add", "-b", branch, str(tree), base_ref)
    return head_sha(tree)


class BranchDivergenceInspectorTests(unittest.TestCase):
    """Test pure read-only `check_branch_divergence` across finish modes and git topologies."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.repo = _init_repo(self.root)
        self.base_sha = head_sha(self.repo)
        self.tree = self.root / "wt-task"
        _add_worktree(self.repo, self.tree, "runweld/task-a", "main")

    def test_unchanged_target_reports_no_divergence_and_no_block(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: add feat")

        for how in ("ff-only", "no-ff", "merge-request"):
            info = check_branch_divergence(
                self.repo,
                self.tree,
                base=self.base_sha,
                branch="runweld/task-a",
                target="main",
                how=how,
            )
            self.assertTrue(info["target_exists"])
            self.assertFalse(info["diverged"])
            self.assertTrue(info["can_integrate"])
            self.assertFalse(info["blocks"])
            self.assertEqual(info["target_ahead_count"], 0)
            self.assertEqual(info["task_ahead_count"], 1)
            self.assertEqual(info["overlapping_files"], [])
            self.assertFalse(info["has_conflicts"])
            self.assertEqual(info["conflict_files"], [])
            self.assertIsNone(info["warning"])
            self.assertIsNone(info["reason"])

    def test_missing_local_target_branch_degrades_gracefully(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: add feat")

        info = check_branch_divergence(
            self.repo,
            self.tree,
            base=self.base_sha,
            branch="runweld/task-a",
            target="remote-only-release",
            how="merge-request",
        )
        self.assertFalse(info["target_exists"])
        self.assertFalse(info["diverged"])
        self.assertTrue(info["can_integrate"])
        self.assertFalse(info["blocks"])
        self.assertTrue(info["warning"])

    def test_non_overlapping_target_advance_blocks_ff_only_but_warns_no_ff_and_mr(self) -> None:
        # Task edits feat.py; main advances with unrelated other.py.
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: task change")

        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: parallel task merged")
        main_head = head_sha(self.repo)
        task_head = head_sha(self.tree)

        ff = check_branch_divergence(
            self.repo,
            self.tree,
            base=self.base_sha,
            branch="runweld/task-a",
            target="main",
            how="ff-only",
        )
        self.assertTrue(ff["diverged"])
        self.assertEqual(ff["target_ahead_count"], 1)
        self.assertEqual(ff["task_ahead_count"], 1)
        self.assertEqual(ff["target_head"], main_head)
        self.assertEqual(ff["task_head"], task_head)
        self.assertEqual(ff["merge_base"], self.base_sha)
        self.assertEqual(ff["overlapping_files"], [])
        self.assertFalse(ff["has_conflicts"])
        self.assertEqual(ff["conflict_files"], [])
        self.assertFalse(ff["can_integrate"])
        self.assertTrue(ff["blocks"])
        self.assertIn("ff-only", str(ff["reason"]))
        self.assertTrue(ff["next_step"])

        for how in ("no-ff", "merge-request"):
            info = check_branch_divergence(
                self.repo,
                self.tree,
                base=self.base_sha,
                branch="runweld/task-a",
                target="main",
                how=how,
            )
            self.assertTrue(info["diverged"])
            self.assertEqual(info["target_ahead_count"], 1)
            self.assertEqual(info["overlapping_files"], [])
            self.assertFalse(info["has_conflicts"])
            self.assertTrue(info["can_integrate"])
            self.assertFalse(info["blocks"])
            self.assertTrue(info["warning"])
            self.assertIn("main", str(info["warning"]))

    def test_overlapping_non_conflicting_file_is_reported_without_blocking_no_ff_or_mr(self) -> None:
        # Both branches edit different ends of base.txt (clean 3-way merge, overlapping path).
        (self.tree / "base.txt").write_text(
            "line1-task\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.tree, "add", "base.txt")
        _git(self.tree, "commit", "-m", "feat: edit top of base.txt")

        (self.repo / "base.txt").write_text(
            "line1\nline2\nline3\nline4\nline5\nline6\nline7\nline8-main\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-m", "feat: edit bottom of base.txt")

        ff = check_branch_divergence(
            self.repo,
            self.tree,
            base=self.base_sha,
            branch="runweld/task-a",
            target="main",
            how="ff-only",
        )
        self.assertTrue(ff["blocks"])
        self.assertFalse(ff["has_conflicts"])
        self.assertEqual(ff["overlapping_files"], ["base.txt"])
        self.assertIn("base.txt", str(ff["reason"]))

        for how in ("no-ff", "merge-request"):
            info = check_branch_divergence(
                self.repo,
                self.tree,
                base=self.base_sha,
                branch="runweld/task-a",
                target="main",
                how=how,
            )
            self.assertTrue(info["diverged"])
            self.assertEqual(info["overlapping_files"], ["base.txt"])
            self.assertFalse(info["has_conflicts"])
            self.assertEqual(info["conflict_files"], [])
            self.assertTrue(info["can_integrate"])
            self.assertFalse(info["blocks"])
            self.assertIn("base.txt", str(info["warning"]))

    def test_conflicting_same_file_blocks_all_modes_and_never_mutates_trees(self) -> None:
        (self.tree / "base.txt").write_text(
            "line1-task-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.tree, "add", "base.txt")
        _git(self.tree, "commit", "-m", "feat: conflicting task edit")

        (self.repo / "base.txt").write_text(
            "line1-main-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-m", "feat: conflicting main edit")

        repo_head_before = head_sha(self.repo)
        tree_head_before = head_sha(self.tree)
        # Put an untracked/dirty marker in tree to prove index & working tree stay untouched.
        (self.tree / "untracked.tmp").write_text("keep me\n", encoding="utf-8")
        tree_status_before = status_porcelain(self.tree)
        repo_status_before = status_porcelain(self.repo)

        for how in ("ff-only", "no-ff", "merge-request"):
            info = check_branch_divergence(
                self.repo,
                self.tree,
                base=self.base_sha,
                branch="runweld/task-a",
                target="main",
                how=how,
            )
            self.assertTrue(info["diverged"])
            self.assertTrue(info["has_conflicts"])
            self.assertEqual(info["conflict_files"], ["base.txt"])
            self.assertEqual(info["overlapping_files"], ["base.txt"])
            self.assertFalse(info["can_integrate"])
            self.assertTrue(info["blocks"])
            self.assertIn("base.txt", str(info["reason"]))

        self.assertEqual(head_sha(self.repo), repo_head_before)
        self.assertEqual(head_sha(self.tree), tree_head_before)
        self.assertEqual(status_porcelain(self.tree), tree_status_before)
        self.assertEqual(status_porcelain(self.repo), repo_status_before)

    def test_rebased_branch_clears_divergence(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: task change")

        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: main advance")

        _git(self.tree, "rebase", "main")
        info = check_branch_divergence(
            self.repo,
            self.tree,
            base=self.base_sha,
            branch="runweld/task-a",
            target="main",
            how="ff-only",
        )
        self.assertFalse(info["diverged"])
        self.assertTrue(info["can_integrate"])
        self.assertFalse(info["blocks"])


class EnginePreStageDivergenceGuardTests(unittest.TestCase):
    """Test pre-review, pre-verify, and pre-land divergence guards in TaskOrchestrator."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.factory_dir = self.root / "factory"
        self.factory_dir.mkdir(parents=True, exist_ok=True)
        self.repo = _init_repo(self.root, "app")
        self.base_sha = head_sha(self.repo)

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
        self.addCleanup(self._env_patch.stop)
        factory = db.register_factory("local", self.factory_dir)
        write_factory_config(factory, {"name": "local", "profiles": {}, "pipeline": {"max_auto_rounds": 1}})
        self.project = db.register_project("local", "app", self.repo)
        write_project_file(self.project, {"slug": "app", "checks": {"phase": ["true"], "full": ["true"], "required": ["true"]}})

    def _create_task(
        self,
        task_id: str,
        *,
        stage: str,
        how: str = "ff-only",
        with_auto_done_case: bool = False,
        checks_done: bool = False,
        review_done: bool = False,
        judge_passed: bool = False,
        file_name: str = "feat.py",
        file_content: str = "x = 1\n",
        check_cmd: str = "true",
    ) -> tuple[TaskRef, Path, str]:
        tree = self.root / f"wt-{task_id}"
        _add_worktree(self.repo, tree, f"runweld/{task_id}", self.base_sha)
        (tree / file_name).write_text(file_content, encoding="utf-8")
        _git(tree, "add", file_name)
        _git(tree, "commit", "-m", f"feat: {task_id}")
        tip_sha = head_sha(tree)

        task_dir = self.state_dir / "tasks" / "local" / "app" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "briefs").mkdir(exist_ok=True)
        (task_dir / "artifacts").mkdir(exist_ok=True)
        done_line = "1. Confirm feature works" if with_auto_done_case else "1. Confirm feature works — you check"
        plan_md = (
            f"# {task_id}\n\n## Phases\n\n### Phase 1: Work\nTerritory: {file_name}\nWaits: none\n\n"
            f"Do work.\n\n## Done\n\n{done_line}\n"
        )
        (task_dir / "plan.md").write_text(plan_md, encoding="utf-8")
        (task_dir / "summary.md").write_text("Summary.\n", encoding="utf-8")
        run_cfg: dict[str, Any] = {
            "tiers": {
                "primary": {"provider": "claude", "model": "claude-opus"},
                "secondary": {"provider": "codex", "model": "gpt-5"},
            },
            "executors": {},
            "checks": {"full": [check_cmd], "required": [check_cmd], "phases": {"1": [check_cmd]}},
            "runtime": {},
            "requirements": {},
            "verification": (
                {
                    "1": {
                        "setup": "Clean worktree",
                        "action": "Run feature check",
                        "interactions": ["Check exit status"],
                        "expected": "Exits 0",
                        "cleanup": "Remove temporary files created during check",
                        "needs": [],
                        "mocks": [],
                    }
                }
                if with_auto_done_case
                else {}
            ),
            "finish": {"how": how, "target": "main"},
        }
        state = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal=f"Goal {task_id}",
            bug=False,
            branch=f"runweld/{task_id}",
            base=self.base_sha,
            worktree=str(tree),
            run_config=run_cfg,
        )
        state["stage"] = stage
        state["alloc"]["setup_done"] = True
        state["spec"]["status"] = "applied"
        state["spec"]["none"] = True
        state["spec"]["approved"] = {"by": "human", "at": db.utc_now(), "digest": "none"}
        state["plan"]["status"] = "approved"
        state["plan"]["compiled_digest"] = sha256_text(plan_md)
        state["plan"]["phases"] = [
            {
                "n": 1,
                "title": "Work",
                "territory": [file_name],
                "waits": [],
                "status": "done",
                "grants": [],
                "report": {"commits": [tip_sha]},
            }
        ]
        state["plan"]["done_cases"] = [
            {"n": 1, "text": "Confirm feature works", "manual": not with_auto_done_case}
        ]
        rev = compute_live_plan_revision(task_dir, state, require_ready=False)
        assert rev is not None
        state["plan"]["approved"] = {
            "by": "human",
            "at": db.utc_now(),
            "revision": rev,
            "digest": state["plan"]["compiled_digest"],
        }
        cycle: dict[str, Any] = {
            "id": 1,
            "started_at": db.utc_now(),
            "checks": [{"cmd": check_cmd, "exit_code": 0, "head": tip_sha, "at": db.utc_now()}] if checks_done else [],
            "reviews": (
                [
                    {
                        "assignment": "cycle-1-initial",
                        "range": f"{self.base_sha}..{tip_sha}",
                        "scope": "full",
                        "head": tip_sha,
                        "at": db.utc_now(),
                    }
                ]
                if review_done
                else []
            ),
            "findings": [],
            "fixes": [],
            "results": [],
        }
        state["review"]["cycles"] = [cycle]
        if judge_passed:
            state["judge"]["verdicts"] = [
                {
                    "cycle": 1,
                    "head": tip_sha,
                    "kind": "pass",
                    "report": "Passed.",
                    "predicted": "pass",
                    "engine": "claude",
                    "decisions": [],
                    "changes": [{"behavior": "Updated file", "plan_ref": "Phase 1"}],
                    "notes": [],
                    "question": None,
                    "stopped": False,
                    "stop_reason": None,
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
        return ref, tree, tip_sha

    def _drive_with_fake_worker(
        self,
        ref: TaskRef,
        *,
        on_worker: Any,
        events: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        reg = RunnerRegistry()
        for name in ("claude", "codex"):
            reg.register(
                argparse.Namespace(name=name, binary="true", capabilities=RunnerCapabilities(), run=on_worker),
            )
        orch = TaskOrchestrator(registry=reg)
        if events is not None:
            orch.subscribe(events.append)
        with (
            mock.patch.object(engine_worker, "run_worker", on_worker),
            mock.patch("runweld.engine.supervisor.require_hc", return_value=None),
        ):
            return asyncio.run(orch.drive_task(ref))

    def _marker_check_cmd(self, marker: Path) -> str:
        code = f"from pathlib import Path; Path({str(marker)!r}).write_text('ran', encoding='utf-8')"
        return f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"

    def test_review_blocks_before_checks_when_ff_only_target_moved(self) -> None:
        marker = self.root / "marker-rev-ff.txt"
        ref, _tree, _tip = self._create_task(
            "t-rev-ff", stage="review", how="ff-only", check_cmd=self._marker_check_cmd(marker)
        )
        # Advance main as if another parallel task merged.
        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: parallel task 1 merged")

        worker_called = False

        async def fail_worker(*_args: Any, **_kwargs: Any) -> RunResult:
            nonlocal worker_called
            worker_called = True
            raise AssertionError("reviewer/verifier must not run when branch is diverged")

        res = self._drive_with_fake_worker(ref, on_worker=fail_worker)

        self.assertEqual(res["outcome"], "waiting_human")
        self.assertFalse(marker.exists(), "shell check must not run when branch is diverged")
        self.assertFalse(worker_called)
        st = db.load_task_state(ref.pk)
        blocker = st.get("build_blocker")
        self.assertIsInstance(blocker, dict)
        self.assertEqual(blocker["reason"], "branch_diverged")
        self.assertEqual(blocker["divergence"]["target_ahead_count"], 1)
        self.assertEqual(blocker["divergence"]["overlapping_files"], [])
        self.assertTrue(blocker["divergence"]["blocks"])

    def test_verify_blocks_before_verifier_when_target_moves_after_review(self) -> None:
        ref, _tree, _tip = self._create_task(
            "t-ver-ff",
            stage="review",
            how="ff-only",
            with_auto_done_case=True,
            checks_done=True,
            review_done=True,
        )
        # Main moves after checks + reviewer finished, right before E2E verify.
        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: moved before verify")

        verifier_called = False

        async def fail_worker(*_args: Any, **_kwargs: Any) -> RunResult:
            nonlocal verifier_called
            verifier_called = True
            raise AssertionError("verifier must not run when branch is diverged")

        res = self._drive_with_fake_worker(ref, on_worker=fail_worker)

        self.assertEqual(res["outcome"], "waiting_human")
        self.assertFalse(verifier_called)
        blocker = db.load_task_state(ref.pk)["build_blocker"]
        self.assertEqual(blocker["reason"], "branch_diverged")
        self.assertIn("verify", blocker["subkey"])

    def test_land_blocks_before_backup_and_lander_when_target_moved(self) -> None:
        ref, _tree, _tip = self._create_task(
            "t-land-ff",
            stage="judge",
            how="ff-only",
            checks_done=True,
            review_done=True,
            judge_passed=True,
        )
        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: moved before land")

        lander_called = False

        async def fail_worker(*_args: Any, **_kwargs: Any) -> RunResult:
            nonlocal lander_called
            lander_called = True
            raise AssertionError("lander must not run when branch is diverged")

        res = self._drive_with_fake_worker(ref, on_worker=fail_worker)

        self.assertEqual(res["outcome"], "waiting_human")
        self.assertEqual(db.load_task_state(ref.pk)["judge"]["land"]["backups"], [])
        self.assertFalse(lander_called)
        blocker = db.load_task_state(ref.pk)["build_blocker"]
        self.assertEqual(blocker["reason"], "branch_diverged")
        self.assertIn("land", blocker["subkey"])

    def test_no_ff_independent_advance_does_not_block_review_and_emits_warning(self) -> None:
        marker = self.root / "marker-noff-ok.txt"
        ref, _tree, _tip = self._create_task(
            "t-rev-noff-ok", stage="review", how="no-ff", check_cmd=self._marker_check_cmd(marker)
        )
        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: independent main commit")

        events: list[dict[str, Any]] = []
        roles_seen: list[str] = []

        async def stop_at_reviewer(_task: TaskRef, attempt: dict[str, Any], *_args: Any, **_kwargs: Any) -> RunResult:
            roles_seen.append(str(attempt.get("role") or ""))
            return RunResult(ok=False, stopped=True, error="stopped after check")

        res = self._drive_with_fake_worker(ref, on_worker=stop_at_reviewer, events=events)

        self.assertEqual(res["outcome"], "stopped")
        self.assertTrue(marker.exists(), "shell check must run on non-conflicting no-ff branch")
        self.assertEqual(roles_seen, ["reviewer"])
        self.assertIsNone(db.load_task_state(ref.pk).get("build_blocker"))
        warnings = [e for e in events if e.get("type") == "branch.divergence_warning"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("main", warnings[0]["divergence"]["warning"])

    def test_no_ff_conflicting_advance_blocks_review_with_conflict_files(self) -> None:
        marker = self.root / "marker-noff-conflict.txt"
        ref, tree, _tip = self._create_task(
            "t-rev-noff-conflict",
            stage="review",
            how="no-ff",
            file_name="base.txt",
            file_content="line1-task-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            check_cmd=self._marker_check_cmd(marker),
        )
        (self.repo / "base.txt").write_text(
            "line1-main-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-m", "feat: conflicting main edit")

        status_before = status_porcelain(tree)

        async def fail_worker(*_args: Any, **_kwargs: Any) -> RunResult:
            raise AssertionError("worker must not run on conflicting no-ff branch")

        res = self._drive_with_fake_worker(ref, on_worker=fail_worker)

        self.assertEqual(res["outcome"], "waiting_human")
        self.assertFalse(marker.exists(), "shell check must not run on conflicting no-ff branch")
        self.assertEqual(status_porcelain(tree), status_before)
        blocker = db.load_task_state(ref.pk)["build_blocker"]
        self.assertEqual(blocker["reason"], "branch_diverged")
        self.assertTrue(blocker["divergence"]["has_conflicts"])
        self.assertEqual(blocker["divergence"]["conflict_files"], ["base.txt"])
        self.assertEqual(blocker["paths"], ["base.txt"])

    def test_unchanged_main_causes_zero_extra_stops_across_review_verify_and_land(self) -> None:
        marker = self.root / "marker-clean-rev.txt"
        ref_rev, _t1, _h1 = self._create_task(
            "t-clean-rev", stage="review", how="ff-only", check_cmd=self._marker_check_cmd(marker)
        )
        ref_ver, _t2, _h2 = self._create_task(
            "t-clean-ver",
            stage="review",
            how="ff-only",
            with_auto_done_case=True,
            checks_done=True,
            review_done=True,
        )
        ref_land, _t3, _tip3 = self._create_task(
            "t-clean-land",
            stage="judge",
            how="ff-only",
            checks_done=True,
            review_done=True,
            judge_passed=True,
        )

        roles_seen: list[str] = []

        async def stop_worker(_task: TaskRef, attempt: dict[str, Any], *_args: Any, **_kwargs: Any) -> RunResult:
            roles_seen.append(str(attempt.get("role") or ""))
            return RunResult(ok=False, stopped=True, error="stopped after entry")

        res_rev = self._drive_with_fake_worker(ref_rev, on_worker=stop_worker)
        res_ver = self._drive_with_fake_worker(ref_ver, on_worker=stop_worker)
        res_land = self._drive_with_fake_worker(ref_land, on_worker=stop_worker)

        self.assertEqual(res_rev["outcome"], "stopped")
        self.assertEqual(res_ver["outcome"], "stopped")
        self.assertEqual(res_land["outcome"], "stopped")
        self.assertTrue(marker.exists())
        self.assertEqual(roles_seen, ["reviewer", "verifier", "lander"])
        self.assertEqual(len(db.load_task_state(ref_land.pk)["judge"]["land"]["backups"]), 1)
        self.assertIsNone(db.load_task_state(ref_rev.pk).get("build_blocker"))
        self.assertIsNone(db.load_task_state(ref_ver.pk).get("build_blocker"))
        self.assertIsNone(db.load_task_state(ref_land.pk).get("build_blocker"))


if __name__ == "__main__":
    unittest.main()
