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
from runweld.errors import RunweldError
from runweld.factory.config import write_factory_config, write_project_file
from runweld.git_ops.land_finish import check_branch_divergence, delete_merged_branch, local_merge
from runweld.git_ops.verify import head_sha, resolve_commit, status_porcelain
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

    def test_non_overlapping_target_advance_warns_without_blocking_all_modes(self) -> None:
        # Task edits feat.py; main advances with unrelated other.py.
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: task change")

        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: parallel task merged")
        main_head = head_sha(self.repo)
        task_head = head_sha(self.tree)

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
            self.assertEqual(info["target_ahead_count"], 1)
            self.assertEqual(info["task_ahead_count"], 1)
            self.assertEqual(info["target_head"], main_head)
            self.assertEqual(info["task_head"], task_head)
            self.assertEqual(info["merge_base"], self.base_sha)
            self.assertEqual(info["overlapping_files"], [])
            self.assertFalse(info["has_conflicts"])
            self.assertEqual(info["conflict_files"], [])
            self.assertTrue(info["can_integrate"])
            self.assertFalse(info["blocks"])
            self.assertTrue(info["warning"])
            self.assertIn("main", str(info["warning"]))
            self.assertIsNone(info["reason"])
            self.assertIsNone(info["next_step"])

    def test_overlapping_non_conflicting_file_warns_without_blocking_all_modes(self) -> None:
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
            self.assertEqual(info["overlapping_files"], ["base.txt"])
            self.assertFalse(info["has_conflicts"])
            self.assertEqual(info["conflict_files"], [])
            self.assertTrue(info["can_integrate"])
            self.assertFalse(info["blocks"])
            self.assertIn("base.txt", str(info["warning"]))
            self.assertIsNone(info["reason"])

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

    def test_ff_only_non_conflicting_advance_warns_without_blocking_review_verify_and_land(self) -> None:
        marker = self.root / "marker-ff-ok.txt"
        ref_rev, _t1, _h1 = self._create_task(
            "t-rev-ff-ok", stage="review", how="ff-only", check_cmd=self._marker_check_cmd(marker)
        )
        ref_ver, _t2, _h2 = self._create_task(
            "t-ver-ff-ok",
            stage="review",
            how="ff-only",
            with_auto_done_case=True,
            checks_done=True,
            review_done=True,
        )
        ref_land, _t3, _h3 = self._create_task(
            "t-land-ff-ok",
            stage="judge",
            how="ff-only",
            checks_done=True,
            review_done=True,
            judge_passed=True,
        )

        # Advance main with non-conflicting change as if another parallel task merged.
        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: parallel task 1 merged")

        events_rev: list[dict[str, Any]] = []
        events_ver: list[dict[str, Any]] = []
        events_land: list[dict[str, Any]] = []
        roles_seen: list[str] = []

        async def stop_worker(_task: TaskRef, attempt: dict[str, Any], *_args: Any, **_kwargs: Any) -> RunResult:
            roles_seen.append(str(attempt.get("role") or ""))
            return RunResult(ok=False, stopped=True, error="stopped after entry")

        res_rev = self._drive_with_fake_worker(ref_rev, on_worker=stop_worker, events=events_rev)
        res_ver = self._drive_with_fake_worker(ref_ver, on_worker=stop_worker, events=events_ver)
        res_land = self._drive_with_fake_worker(ref_land, on_worker=stop_worker, events=events_land)

        self.assertEqual(res_rev["outcome"], "stopped")
        self.assertEqual(res_ver["outcome"], "stopped")
        self.assertEqual(res_land["outcome"], "stopped")
        self.assertTrue(marker.exists(), "shell check must run on non-conflicting ff-only branch")
        self.assertEqual(roles_seen, ["reviewer", "verifier", "lander"])
        self.assertEqual(len(db.load_task_state(ref_land.pk)["judge"]["land"]["backups"]), 1)
        self.assertIsNone(db.load_task_state(ref_rev.pk).get("build_blocker"))
        self.assertIsNone(db.load_task_state(ref_ver.pk).get("build_blocker"))
        self.assertIsNone(db.load_task_state(ref_land.pk).get("build_blocker"))
        for evs in (events_rev, events_ver, events_land):
            warnings = [e for e in evs if e.get("type") == "branch.divergence_warning"]
            self.assertEqual(len(warnings), 1)
            self.assertIn("main", warnings[0]["divergence"]["warning"])

    def test_review_blocks_before_checks_when_ff_only_target_conflicts(self) -> None:
        marker = self.root / "marker-rev-ff.txt"
        ref, _tree, _tip = self._create_task(
            "t-rev-ff",
            stage="review",
            how="ff-only",
            file_name="base.txt",
            file_content="line1-task-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            check_cmd=self._marker_check_cmd(marker),
        )
        # Advance main with conflicting edit on base.txt.
        (self.repo / "base.txt").write_text(
            "line1-main-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-m", "feat: parallel conflicting task merged")

        worker_called = False

        async def fail_worker(*_args: Any, **_kwargs: Any) -> RunResult:
            nonlocal worker_called
            worker_called = True
            raise AssertionError("reviewer/verifier must not run when branch has conflicts")

        res = self._drive_with_fake_worker(ref, on_worker=fail_worker)

        self.assertEqual(res["outcome"], "waiting_human")
        self.assertFalse(marker.exists(), "shell check must not run when branch has conflicts")
        self.assertFalse(worker_called)
        st = db.load_task_state(ref.pk)
        blocker = st.get("build_blocker")
        self.assertIsInstance(blocker, dict)
        self.assertEqual(blocker["reason"], "branch_diverged")
        self.assertEqual(blocker["divergence"]["target_ahead_count"], 1)
        self.assertTrue(blocker["divergence"]["has_conflicts"])
        self.assertEqual(blocker["divergence"]["conflict_files"], ["base.txt"])
        self.assertEqual(blocker["paths"], ["base.txt"])
        self.assertTrue(blocker["divergence"]["blocks"])

    def test_verify_blocks_before_verifier_when_ff_only_target_conflicts_after_review(self) -> None:
        ref, _tree, _tip = self._create_task(
            "t-ver-ff",
            stage="review",
            how="ff-only",
            with_auto_done_case=True,
            checks_done=True,
            review_done=True,
            file_name="base.txt",
            file_content="line1-task-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
        )
        # Main moves with conflicting change after checks + reviewer finished, right before E2E verify.
        (self.repo / "base.txt").write_text(
            "line1-main-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-m", "feat: conflicting move before verify")

        verifier_called = False

        async def fail_worker(*_args: Any, **_kwargs: Any) -> RunResult:
            nonlocal verifier_called
            verifier_called = True
            raise AssertionError("verifier must not run when branch has conflicts")

        res = self._drive_with_fake_worker(ref, on_worker=fail_worker)

        self.assertEqual(res["outcome"], "waiting_human")
        self.assertFalse(verifier_called)
        blocker = db.load_task_state(ref.pk)["build_blocker"]
        self.assertEqual(blocker["reason"], "branch_diverged")
        self.assertTrue(blocker["divergence"]["has_conflicts"])
        self.assertEqual(blocker["divergence"]["conflict_files"], ["base.txt"])
        self.assertIn("verify", blocker["subkey"])

    def test_land_blocks_before_backup_and_lander_when_ff_only_target_conflicts(self) -> None:
        ref, _tree, _tip = self._create_task(
            "t-land-ff",
            stage="judge",
            how="ff-only",
            checks_done=True,
            review_done=True,
            judge_passed=True,
            file_name="base.txt",
            file_content="line1-task-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
        )
        (self.repo / "base.txt").write_text(
            "line1-main-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-m", "feat: conflicting move before land")

        lander_called = False

        async def fail_worker(*_args: Any, **_kwargs: Any) -> RunResult:
            nonlocal lander_called
            lander_called = True
            raise AssertionError("lander must not run when branch has conflicts")

        res = self._drive_with_fake_worker(ref, on_worker=fail_worker)

        self.assertEqual(res["outcome"], "waiting_human")
        self.assertEqual(db.load_task_state(ref.pk)["judge"]["land"]["backups"], [])
        self.assertFalse(lander_called)
        blocker = db.load_task_state(ref.pk)["build_blocker"]
        self.assertEqual(blocker["reason"], "branch_diverged")
        self.assertTrue(blocker["divergence"]["has_conflicts"])
        self.assertEqual(blocker["divergence"]["conflict_files"], ["base.txt"])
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


def _worktree_paths(repo: Path) -> list[str]:
    out = _git(repo, "worktree", "list", "--porcelain")
    return [line.removeprefix("worktree ").strip() for line in out.splitlines() if line.startswith("worktree ")]


class LocalMergeReplayTests(unittest.TestCase):
    """Test direct ff-only, no-ff, and atomic cherry-pick replay in `local_merge`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.repo = _init_repo(self.root)
        self.base_sha = head_sha(self.repo)
        self.tree = self.root / "wt-task"
        _add_worktree(self.repo, self.tree, "runweld/task-a", "main")

    def test_direct_ff_only_on_unchanged_target_returns_replayed_false(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: direct ff")
        tip = head_sha(self.tree)

        res = local_merge(
            self.repo,
            branch="runweld/task-a",
            target="main",
            how="ff-only",
            expected_head=tip,
        )
        self.assertEqual(res["target"], "main")
        self.assertEqual(res["how"], "ff-only")
        self.assertEqual(res["accepted_head"], tip)
        self.assertEqual(res["merged_head"], tip)
        self.assertFalse(res["replayed"])
        self.assertEqual(head_sha(self.repo), tip)
        self.assertEqual(len(_worktree_paths(self.repo)), 2)

    def test_no_ff_on_cleanly_advanced_target_returns_replayed_false(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: task commit")
        tip = head_sha(self.tree)

        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: main advance")

        res = local_merge(
            self.repo,
            branch="runweld/task-a",
            target="main",
            how="no-ff",
            message="Merge task-a",
            expected_head=tip,
        )
        self.assertEqual(res["accepted_head"], tip)
        self.assertEqual(res["merged_head"], head_sha(self.repo))
        self.assertNotEqual(res["merged_head"], tip)
        self.assertFalse(res["replayed"])
        parents = _git(self.repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
        self.assertEqual(len(parents), 3)  # commit + 2 parents

    def test_expected_head_mismatch_refuses_without_mutating_target(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: task commit")
        main_before = head_sha(self.repo)

        with self.assertRaises(RunweldError) as ctx:
            local_merge(
                self.repo,
                branch="runweld/task-a",
                target="main",
                how="ff-only",
                expected_head="0" * 40,
            )
        self.assertEqual(ctx.exception.code, "acceptance-stale")
        self.assertEqual(head_sha(self.repo), main_before)

    def test_ff_only_single_commit_cherry_pick_replay_on_cleanly_advanced_target(self) -> None:
        (self.tree / "base.txt").write_text(
            "line1-task\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.tree, "add", "base.txt")
        _git(self.tree, "commit", "-m", "feat: edit top of base")
        tip = head_sha(self.tree)

        (self.repo / "base.txt").write_text(
            "line1\nline2\nline3\nline4\nline5\nline6\nline7\nline8-main\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-m", "feat: edit bottom of base")
        main_before = head_sha(self.repo)

        res = local_merge(
            self.repo,
            branch="runweld/task-a",
            target="main",
            how="ff-only",
            expected_head=tip,
        )
        self.assertTrue(res["replayed"])
        self.assertEqual(res["accepted_head"], tip)
        self.assertEqual(res["merged_head"], head_sha(self.repo))
        self.assertNotEqual(res["merged_head"], tip)
        self.assertEqual(resolve_commit(self.repo, "refs/heads/runweld/task-a"), tip)

        parents = _git(self.repo, "rev-list", "--parents", "-n", "1", "HEAD").split()
        self.assertEqual(len(parents), 2)
        self.assertEqual(parents[1], main_before)
        content = (self.repo / "base.txt").read_text(encoding="utf-8")
        self.assertIn("line1-task", content)
        self.assertIn("line8-main", content)
        self.assertEqual(len(_worktree_paths(self.repo)), 2)

    def test_ff_only_multi_commit_cherry_pick_replay_preserves_linear_order(self) -> None:
        for idx in (1, 2, 3):
            (self.tree / f"f{idx}.py").write_text(f"v = {idx}\n", encoding="utf-8")
            _git(self.tree, "add", f"f{idx}.py")
            _git(self.tree, "commit", "-m", f"feat: step {idx}")
        tip = head_sha(self.tree)

        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: parallel main commit")
        main_before = head_sha(self.repo)

        res = local_merge(
            self.repo,
            branch="runweld/task-a",
            target="main",
            how="ff-only",
            expected_head=tip,
        )
        self.assertTrue(res["replayed"])
        self.assertEqual(res["accepted_head"], tip)
        self.assertEqual(res["merged_head"], head_sha(self.repo))
        self.assertEqual(_git(self.repo, "rev-list", "--count", f"{main_before}..HEAD"), "3")
        self.assertEqual(_git(self.repo, "rev-list", "--merges", f"{main_before}..HEAD"), "")
        subjects = _git(self.repo, "log", "--reverse", "--format=%s", f"{main_before}..HEAD").splitlines()
        self.assertEqual(subjects, ["feat: step 1", "feat: step 2", "feat: step 3"])
        self.assertTrue((self.repo / "other.py").is_file())
        self.assertTrue((self.repo / "f3.py").is_file())
        self.assertEqual(len(_worktree_paths(self.repo)), 2)

    def test_ff_only_replay_works_when_project_checkout_is_on_another_branch(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: task commit")
        tip = head_sha(self.tree)

        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: main advance")
        main_before = head_sha(self.repo)
        _git(self.repo, "checkout", "-b", "side-checkout")

        res = local_merge(
            self.repo,
            branch="runweld/task-a",
            target="main",
            how="ff-only",
            expected_head=tip,
        )
        self.assertTrue(res["replayed"])
        self.assertEqual(res["accepted_head"], tip)
        self.assertEqual(resolve_commit(self.repo, "refs/heads/main"), res["merged_head"])
        parents = _git(self.repo, "rev-list", "--parents", "-n", "1", "refs/heads/main").split()
        self.assertEqual(parents[1], main_before)
        self.assertEqual(len(_worktree_paths(self.repo)), 2)

    def test_ff_only_replay_aborts_on_conflict_without_mutating_target_or_leaking_worktree(self) -> None:
        (self.tree / "base.txt").write_text(
            "line1-task-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.tree, "add", "base.txt")
        _git(self.tree, "commit", "-m", "feat: conflicting task edit")
        tip = head_sha(self.tree)

        (self.repo / "base.txt").write_text(
            "line1-main-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "base.txt")
        _git(self.repo, "commit", "-m", "feat: conflicting main edit")
        main_before = head_sha(self.repo)

        with self.assertRaises(RunweldError) as ctx:
            local_merge(
                self.repo,
                branch="runweld/task-a",
                target="main",
                how="ff-only",
                expected_head=tip,
            )
        self.assertEqual(ctx.exception.code, "merge-conflict")
        self.assertEqual(head_sha(self.repo), main_before)
        self.assertEqual(status_porcelain(self.repo), [])
        self.assertEqual(len(_worktree_paths(self.repo)), 2)

    def test_ff_only_replay_aborts_on_merge_commit_in_range(self) -> None:
        # Create a side commit and merge it into the task branch so merge_base..HEAD has a merge commit.
        _git(self.tree, "checkout", "-b", "side-helper")
        (self.tree / "side.py").write_text("s = 1\n", encoding="utf-8")
        _git(self.tree, "add", "side.py")
        _git(self.tree, "commit", "-m", "feat: side commit")
        _git(self.tree, "checkout", "runweld/task-a")
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: main task commit")
        _git(self.tree, "merge", "--no-ff", "-m", "merge side", "side-helper")
        tip = head_sha(self.tree)

        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: main advance")
        main_before = head_sha(self.repo)

        with self.assertRaises(RunweldError) as ctx:
            local_merge(
                self.repo,
                branch="runweld/task-a",
                target="main",
                how="ff-only",
                expected_head=tip,
            )
        self.assertEqual(ctx.exception.code, "merge-conflict")
        self.assertIn("merge commit", str(ctx.exception).lower())
        self.assertEqual(head_sha(self.repo), main_before)
        self.assertEqual(len(_worktree_paths(self.repo)), 2)

    def test_ff_only_replay_aborts_on_empty_range(self) -> None:
        # Task branch stays at base while main moves ahead -> merge_base..accepted_head is empty.
        tip = head_sha(self.tree)
        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: main advance")
        main_before = head_sha(self.repo)

        with self.assertRaises(RunweldError) as ctx:
            local_merge(
                self.repo,
                branch="runweld/task-a",
                target="main",
                how="ff-only",
                expected_head=tip,
            )
        self.assertEqual(ctx.exception.code, "merge-conflict")
        self.assertIn("no commits to replay", str(ctx.exception).lower())
        self.assertEqual(head_sha(self.repo), main_before)
        self.assertEqual(len(_worktree_paths(self.repo)), 2)

    def test_ff_only_replay_aborts_when_commit_becomes_empty_on_target(self) -> None:
        # Task adds dup.txt then feat.py; main already added identical dup.txt.
        (self.tree / "dup.txt").write_text("same content\n", encoding="utf-8")
        _git(self.tree, "add", "dup.txt")
        _git(self.tree, "commit", "-m", "feat: add dup")
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: add feat")
        tip = head_sha(self.tree)

        (self.repo / "dup.txt").write_text("same content\n", encoding="utf-8")
        _git(self.repo, "add", "dup.txt")
        _git(self.repo, "commit", "-m", "feat: identical dup on main")
        main_before = head_sha(self.repo)

        with self.assertRaises(RunweldError) as ctx:
            local_merge(
                self.repo,
                branch="runweld/task-a",
                target="main",
                how="ff-only",
                expected_head=tip,
            )
        self.assertEqual(ctx.exception.code, "merge-conflict")
        self.assertIn("empty", str(ctx.exception).lower())
        self.assertEqual(head_sha(self.repo), main_before)
        self.assertEqual(status_porcelain(self.repo), [])
        self.assertEqual(len(_worktree_paths(self.repo)), 2)

    def test_ff_only_replay_conflict_with_empty_in_subject_and_filename_surfaces_conflict_not_empty(self) -> None:
        (self.tree / "empty_handler.py").write_text("state = 'task'\n", encoding="utf-8")
        _git(self.tree, "add", "empty_handler.py")
        _git(self.tree, "commit", "-m", "feat: handle empty state")
        tip = head_sha(self.tree)

        (self.repo / "empty_handler.py").write_text("state = 'main'\n", encoding="utf-8")
        _git(self.repo, "add", "empty_handler.py")
        _git(self.repo, "commit", "-m", "feat: main empty handler")
        main_before = head_sha(self.repo)

        with self.assertRaises(RunweldError) as ctx:
            local_merge(
                self.repo,
                branch="runweld/task-a",
                target="main",
                how="ff-only",
                expected_head=tip,
            )
        self.assertEqual(ctx.exception.code, "merge-conflict")
        err_lower = str(ctx.exception).lower()
        self.assertNotIn("became empty", err_lower)
        self.assertIn("could not replay commit", err_lower)
        self.assertIn("could not apply", err_lower)
        self.assertEqual(head_sha(self.repo), main_before)
        self.assertEqual(status_porcelain(self.repo), [])
        self.assertEqual(len(_worktree_paths(self.repo)), 2)


class DeleteMergedBranchTests(unittest.TestCase):
    """Test safe branch deletion for direct merges vs verified replayed branches."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.repo = _init_repo(self.root)
        self.tree = self.root / "wt-task"
        _add_worktree(self.repo, self.tree, "runweld/task-a", "main")

    def _branch_exists(self, branch: str) -> bool:
        proc = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=self.repo,
            check=False,
        )
        return proc.returncode == 0

    def test_direct_merged_branch_deletes_with_default_branch_d(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: direct")
        tip = head_sha(self.tree)

        res = local_merge(self.repo, branch="runweld/task-a", target="main", how="ff-only", expected_head=tip)
        self.assertFalse(res["replayed"])
        _git(self.repo, "worktree", "remove", "--force", str(self.tree))

        self.assertTrue(delete_merged_branch(self.repo, "runweld/task-a"))
        self.assertFalse(self._branch_exists("runweld/task-a"))

    def test_replayed_branch_requires_matching_expected_head_to_delete(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: replayable")
        tip = head_sha(self.tree)

        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: main advance")

        res = local_merge(self.repo, branch="runweld/task-a", target="main", how="ff-only", expected_head=tip)
        self.assertTrue(res["replayed"])
        _git(self.repo, "worktree", "remove", "--force", str(self.tree))

        # Without expected_replayed_head, git branch -d refuses the unmerged original SHA.
        self.assertFalse(delete_merged_branch(self.repo, "runweld/task-a"))
        self.assertTrue(self._branch_exists("runweld/task-a"))

        # Mismatched expected_replayed_head also refuses to force-delete.
        self.assertFalse(delete_merged_branch(self.repo, "runweld/task-a", expected_replayed_head="0" * 40))
        self.assertTrue(self._branch_exists("runweld/task-a"))

        # Exact accepted_head match deletes cleanly.
        self.assertTrue(delete_merged_branch(self.repo, "runweld/task-a", expected_replayed_head=tip))
        self.assertFalse(self._branch_exists("runweld/task-a"))

    def test_replayed_branch_that_moved_after_acceptance_is_preserved(self) -> None:
        (self.tree / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.tree, "add", "feat.py")
        _git(self.tree, "commit", "-m", "feat: accepted")
        accepted = head_sha(self.tree)

        (self.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
        _git(self.repo, "add", "other.py")
        _git(self.repo, "commit", "-m", "feat: main advance")

        res = local_merge(self.repo, branch="runweld/task-a", target="main", how="ff-only", expected_head=accepted)
        self.assertTrue(res["replayed"])

        # Simulate a new unmerged commit added to the task branch before delayed cleanup.
        (self.tree / "extra.py").write_text("z = 3\n", encoding="utf-8")
        _git(self.tree, "add", "extra.py")
        _git(self.tree, "commit", "-m", "feat: extra post-acceptance commit")
        _git(self.repo, "worktree", "remove", "--force", str(self.tree))

        self.assertFalse(delete_merged_branch(self.repo, "runweld/task-a", expected_replayed_head=accepted))
        self.assertTrue(self._branch_exists("runweld/task-a"))


if __name__ == "__main__":
    unittest.main()
