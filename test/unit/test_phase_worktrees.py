"""Behavioral unit tests for isolated per-phase git worktrees during parallel Build."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from runweld.core.models import FactoryRef, ProjectRef, TaskRef
from runweld.core.schema import initial_task_state
from runweld.engine.results import assignment_scope
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.worker import worker_result_path
from runweld.errors import RunweldError
from runweld.git_ops.verify import current_branch, dirty_paths, head_sha, is_ancestor
from runweld.git_ops.worktree import (
    cherry_pick_commits,
    create_phase_worktree,
    create_task_workspace,
    list_phase_worktrees,
    phase_branch_name,
    phase_worktree_path,
    phase_worktrees_dir,
    remove_phase_worktree,
)
from runweld.runners import RunResult
from runweld.state import db
from runweld.state.store import load_state, mutate_state, write_task_run_toml
from runweld.workflow.workspace import cleanup_phase_worktrees_for_task, prepare_phase_worktree


def _git_run(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "author@example.com",
        "GIT_COMMITTER_NAME": "Test Committer",
        "GIT_COMMITTER_EMAIL": "committer@example.com",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


class PhaseWorktreeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-phase-wt-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)

        self._env_patch = patch.dict(
            os.environ,
            {
                "RUNWELD_STATE_DIR": str(self.state_dir),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_AUTHOR_NAME": "Test Author",
                "GIT_AUTHOR_EMAIL": "author@example.com",
                "GIT_COMMITTER_NAME": "Test Committer",
                "GIT_COMMITTER_EMAIL": "committer@example.com",
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        # Create a real factory directory and git repository.
        self.factory_root = self.state_dir / "factories" / "demo"
        (self.factory_root / "projects" / "app").mkdir(parents=True, exist_ok=True)
        (self.factory_root / "factory.toml").write_text(
            'schema_version = 12\n\n'
            '[profiles.fixture.primary]\nprovider = "codex"\nmodel = "gpt-5.4"\neffort = "high"\n\n'
            '[profiles.fixture.secondary]\nprovider = "codex"\nmodel = "gpt-5.4"\neffort = "medium"\n',
            encoding="utf-8",
        )
        (self.factory_root / "projects" / "app" / "project.toml").write_text(
            'schema_version = 12\nprofile = "fixture"\n',
            encoding="utf-8",
        )
        (self.factory_root / "projects" / "app" / "AGENTS.md").write_text("# Factory Agents\n", encoding="utf-8")

        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git_run(self.repo, "init", "-b", "main")
        _git_run(self.repo, "config", "user.name", "Test User")
        _git_run(self.repo, "config", "user.email", "test@example.com")
        (self.repo / ".gitignore").write_text("node_modules/\n.env\n.env.local\n", encoding="utf-8")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "base.py").write_text("BASE = 1\n", encoding="utf-8")
        (self.repo / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        _git_run(self.repo, "add", "-A")
        _git_run(self.repo, "commit", "-m", "initial commit")
        self.base_head = head_sha(self.repo)

        with db.transaction():
            pass
        self.factory = FactoryRef(name="demo", root=self.factory_root)
        db.register_factory("demo", self.factory_root)
        self.project: ProjectRef = db.register_project("demo", "app", self.repo)

    def _create_build_task(
        self,
        task_id: str,
        phases: list[dict[str, object]],
        phase_checks: dict[str, list[str]],
        *,
        workspace: str = "worktree",
        env_files: list[str] | None = None,
    ) -> tuple[TaskRef, Path]:
        branch, tree, managed, orig_branch = create_task_workspace(
            self.project,
            task_id,
            self.base_head,
            workspace=workspace,
            env_files=env_files,
        )
        run_cfg = {
            "schema_version": 12,
            "release": "12.1.0",
            "profile": "fixture",
            "tiers": {
                "primary": {"provider": "codex", "model": "gpt-5.4", "effort": "high"},
                "secondary": {"provider": "codex", "model": "gpt-5.4", "effort": "medium"},
            },
            "executors": {
                "planner": {"provider": "codex", "model": "gpt-5.4", "effort": "high"},
                "scout": {"provider": "codex", "model": "gpt-5.4", "effort": "medium"},
                "prototyper": {"provider": "codex", "model": "gpt-5.4", "effort": "medium"},
                "implementer": {"provider": "codex", "model": "gpt-5.4", "effort": "medium"},
                "reviewer": {"provider": "codex", "model": "gpt-5.4", "effort": "high"},
                "verifier": {"provider": "codex", "model": "gpt-5.4", "effort": "medium"},
                "judge": {"provider": "codex", "model": "gpt-5.4", "effort": "high"},
                "lander": {"provider": "codex", "model": "gpt-5.4", "effort": "medium"},
                "reporter": {"provider": "codex", "model": "gpt-5.4", "effort": "medium"},
            },
            "checks": {
                "phase": [],
                "phases": phase_checks,
                "full": ["true"],
                "required": ["true"],
            },
            "runtime": {
                "workspace": workspace,
                "setup": None,
                "dev": None,
                "url": None,
                "port": False,
                "data_dir": False,
                "e2e": None,
                "env_files": list(env_files or []),
            },
            "finish": {
                "how": "ff-only",
                "target": "main",
                "delete_branch": True,
                "delete_backups": True,
            },
        }
        st = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal="Exercise isolated phase worktrees",
            bug=False,
            branch=branch,
            base=self.base_head,
            worktree=str(tree),
            run_config=run_cfg,
            workspace=workspace,
            original_branch=orig_branch,
        )
        st["alloc"]["managed_files"] = list(managed)
        task_dir = self.project.tasks_root / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "briefs").mkdir(parents=True, exist_ok=True)
        (task_dir / "logs").mkdir(parents=True, exist_ok=True)
        (task_dir / "spec.md").write_text("# Spec\n\n## Why\nTest.\n\n## Spec\nnone\n", encoding="utf-8")
        (task_dir / "plan.md").write_text("# Plan\n\n## Phases\n\n## Done\n\n1. Works — you check\n", encoding="utf-8")
        (task_dir / "summary.md").write_text("Summary.\n", encoding="utf-8")
        write_task_run_toml(task_dir, run_cfg)

        from runweld.workflow.spec_plan import compute_live_plan_revision

        st["stage"] = "build"
        st["alloc"]["setup_done"] = True
        st["plan"]["status"] = "approved"
        st["plan"]["phases"] = [
            {
                "n": p["n"],
                "title": p["title"],
                "status": p.get("status", "in progress"),
                "territory": list(p["territory"]),
                "grants": list(p.get("grants", [])),
                "waits": list(p.get("waits", [])),
                "before_head": self.base_head if p.get("status", "in progress") == "in progress" else None,
                "report": None,
            }
            for p in phases
        ]
        st["plan"]["approved"] = {
            "revision": compute_live_plan_revision(task_dir, st),
            "by": "Tester",
            "words": "go",
            "at": "2026-01-01T00:00:00Z",
        }
        task_ref = db.insert_task(
            self.project,
            task_id=task_id,
            folder=task_id,
            task_dir=task_dir,
            worktree=tree,
            state=st,
        )
        return task_ref, tree

    def _write_worker_result(self, task_ref: TaskRef, attempt: dict, cwd: Path, payload: dict) -> RunResult:
        rpath = worker_result_path(task_ref, attempt["id"])
        rpath.parent.mkdir(parents=True, exist_ok=True)
        rpath.write_text(json.dumps({"output_head": head_sha(cwd)}), encoding="utf-8")
        return RunResult(ok=True, text=json.dumps(payload), session_id=f"sess-{attempt['subkey']}")


class TestPhaseWorktreePrimitives(PhaseWorktreeTestBase):
    def test_create_phase_worktree_copies_env_files_cows_deps_and_links_agents(self) -> None:
        # Put a different .env in the main checkout vs task worktree so we prove task worktree wins.
        (self.repo / ".env").write_text("SOURCE=checkout\n", encoding="utf-8")
        task_ref, tree = self._create_build_task(
            "prep-demo",
            phases=[{"n": 1, "title": "P1", "territory": ["src/a.py"], "waits": []}],
            phase_checks={"1": ["test -f src/a.py"]},
            env_files=[".env", ".env.local"],
        )
        # Task setup customized .env and installed node_modules + .env.local inside the task worktree.
        (tree / ".env").write_text("SOURCE=task_worktree\nPORT=4101\n", encoding="utf-8")
        (tree / ".env.local").write_text("TASK_LOCAL=1\n", encoding="utf-8")
        nm_pkg = tree / "node_modules" / "demo-pkg"
        nm_pkg.mkdir(parents=True)
        (nm_pkg / "index.js").write_text("module.exports = 42;\n", encoding="utf-8")

        st = load_state(task_ref)
        info = prepare_phase_worktree(task_ref, st, 1)
        phase_tree: Path = info["worktree"]
        phase_branch: str = info["branch"]

        self.assertEqual(phase_tree, phase_worktree_path(self.project, "prep-demo", 1).resolve())
        self.assertEqual(phase_branch, phase_branch_name("prep-demo", 1))
        self.assertNotEqual(phase_tree, tree.resolve())
        self.assertNotEqual(phase_tree, self.repo.resolve())
        self.assertFalse(phase_tree.is_relative_to(self.repo))
        self.assertFalse(phase_tree.is_relative_to(tree))
        self.assertEqual(current_branch(phase_tree), phase_branch)
        self.assertEqual(head_sha(phase_tree), head_sha(tree))

        # Factory AGENTS.md is symlinked and locally excluded (tree remains clean).
        agents_link = phase_tree / "AGENTS.md"
        self.assertTrue(agents_link.is_symlink())
        self.assertEqual(agents_link.resolve(), self.project.agents_path.resolve())
        self.assertEqual(dirty_paths(phase_tree), [])

        # env_files were copied from the task worktree (not main checkout).
        self.assertEqual((phase_tree / ".env").read_text(encoding="utf-8"), "SOURCE=task_worktree\nPORT=4101\n")
        self.assertEqual((phase_tree / ".env.local").read_text(encoding="utf-8"), "TASK_LOCAL=1\n")

        # Dependencies were CoW-cloned from the task worktree and are isolated from mutations.
        self.assertEqual(info["cloned_deps"], ["node_modules"])
        cloned_file = phase_tree / "node_modules" / "demo-pkg" / "index.js"
        self.assertEqual(cloned_file.read_text(encoding="utf-8"), "module.exports = 42;\n")
        cloned_file.write_text("module.exports = 99;\n", encoding="utf-8")
        self.assertEqual((nm_pkg / "index.js").read_text(encoding="utf-8"), "module.exports = 42;\n")

        # Duplicate creation without reset_existing is refused.
        with self.assertRaises(RunweldError) as ctx:
            create_phase_worktree(self.project, "prep-demo", 1, source_tree=tree)
        self.assertEqual(ctx.exception.code, "phase-branch-exists")

        # Removal deletes worktree, temporary branch, and empty parent directories.
        removed = remove_phase_worktree(self.project, phase_tree=phase_tree, phase_branch=phase_branch, task_id="prep-demo")
        self.assertTrue(removed)
        self.assertFalse(phase_tree.exists())
        self.assertFalse(phase_worktrees_dir(self.project, "prep-demo").exists())
        self.assertEqual(list_phase_worktrees(self.project, "prep-demo"), [])

    def test_cherry_pick_conflict_aborts_and_rolls_back_multi_commit_sequence(self) -> None:
        task_ref, tree = self._create_build_task(
            "cp-rollback",
            phases=[{"n": 1, "title": "P1", "territory": ["src/base.py"], "waits": []}],
            phase_checks={"1": ["test -f src/base.py"]},
        )
        st = load_state(task_ref)
        pw = prepare_phase_worktree(task_ref, st, 1)
        phase_tree = pw["worktree"]

        # Create a conflicting commit directly on the task branch first.
        (tree / "src" / "base.py").write_text("BASE = 100\n", encoding="utf-8")
        _git_run(tree, "add", "src/base.py")
        _git_run(tree, "commit", "-m", "task branch edit")
        head_before_cp = head_sha(tree)

        # In phase worktree, commit 1 is clean (new file), commit 2 conflicts with src/base.py.
        (phase_tree / "src" / "clean.py").write_text("CLEAN = True\n", encoding="utf-8")
        _git_run(phase_tree, "add", "src/clean.py")
        _git_run(phase_tree, "commit", "-m", "phase clean commit")
        c1 = head_sha(phase_tree)

        (phase_tree / "src" / "base.py").write_text("BASE = 200\n", encoding="utf-8")
        _git_run(phase_tree, "add", "src/base.py")
        _git_run(phase_tree, "commit", "-m", "phase conflicting commit")
        c2 = head_sha(phase_tree)

        # Pass commits in reverse order to also verify topological ordering works before conflict.
        with self.assertRaises(RunweldError) as ctx:
            cherry_pick_commits(tree, st["branch"], [c2, c1])
        self.assertEqual(ctx.exception.code, "phase-integration-conflict")

        # Main task worktree must be completely clean and rolled back to head_before_cp.
        self.assertEqual(head_sha(tree), head_before_cp)
        self.assertEqual(dirty_paths(tree), [])
        self.assertFalse((tree / "src" / "clean.py").exists())
        self.assertEqual((tree / "src" / "base.py").read_text(encoding="utf-8"), "BASE = 100\n")
        # Phase worktree is still intact for inspection.
        self.assertTrue(phase_tree.is_dir())
        self.assertEqual(head_sha(phase_tree), c2)


class TestParallelPhaseWorktreeEngine(PhaseWorktreeTestBase):
    def test_parallel_phases_integrate_in_ascending_order_with_updated_shas_and_cleanup(self) -> None:
        task_ref, tree = self._create_build_task(
            "par-demo",
            phases=[
                {"n": 1, "title": "Module A", "territory": ["src/a.py"], "waits": [], "status": "in progress"},
                {"n": 2, "title": "Module B", "territory": ["src/b.py"], "waits": [], "status": "in progress"},
                {"n": 3, "title": "Module C", "territory": ["src/c.py"], "waits": [1, 2], "status": "waiting"},
            ],
            phase_checks={
                "1": ["test -f src/a.py"],
                "2": ["test -f src/b.py"],
                "3": ["test -f src/c.py"],
            },
        )
        orch = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"}, max_parallel_phases=2)
        seen_cwds: dict[str, Path] = {}
        seen_branches: dict[str, str | None] = {}
        phase_raw_commits: dict[str, list[str]] = {}

        async def fake_run_worker(_task: TaskRef, attempt: dict, req: object, _on_event: object) -> RunResult:
            cwd = Path(req.cwd)  # type: ignore[attr-defined]
            subkey = attempt["subkey"]
            seen_cwds[subkey] = cwd
            seen_branches[subkey] = current_branch(cwd)

            if subkey == "phase-1":
                # Deliberately finish AFTER phase-2 to verify ascending phase_n integration order!
                await asyncio.sleep(0.08)
                (cwd / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
                _git_run(cwd, "add", "src/a.py")
                _git_run(cwd, "commit", "-m", "feat: phase 1")
                sha = head_sha(cwd)
                phase_raw_commits[subkey] = [sha]
                return self._write_worker_result(
                    task_ref,
                    attempt,
                    cwd,
                    {
                        "status": "done",
                        "became": "Added src/a.py",
                        "commits": [sha],
                        "checks": {"test -f src/a.py": "passed"},
                    },
                )

            # phase-2 makes two commits and finishes quickly.
            (cwd / "src" / "b.py").write_text("B = 1\n", encoding="utf-8")
            _git_run(cwd, "add", "src/b.py")
            _git_run(cwd, "commit", "-m", "feat: phase 2 first")
            sha1 = head_sha(cwd)
            (cwd / "src" / "b.py").write_text("B = 2\n", encoding="utf-8")
            _git_run(cwd, "add", "src/b.py")
            _git_run(cwd, "commit", "-m", "feat: phase 2 second")
            sha2 = head_sha(cwd)
            phase_raw_commits[subkey] = [sha1, sha2]
            return self._write_worker_result(
                task_ref,
                attempt,
                cwd,
                {
                    "status": "done",
                    "became": "Added src/b.py in two commits",
                    "commits": [sha2, sha1],  # Reversed order to verify topological cherry-pick ordering!
                    "checks": {"test -f src/b.py": "passed"},
                },
            )

        with patch("runweld.engine.worker.run_worker", side_effect=fake_run_worker):
            step = asyncio.run(orch._drive_build_step(task_ref, load_state(task_ref), asyncio.Event()))

        self.assertEqual(step, "continue", orch._last_errors)
        # Both phases ran in distinct isolated phase worktrees (NOT main task worktree).
        self.assertEqual(set(seen_cwds), {"phase-1", "phase-2"})
        self.assertNotEqual(seen_cwds["phase-1"].resolve(), tree.resolve())
        self.assertNotEqual(seen_cwds["phase-2"].resolve(), tree.resolve())
        self.assertNotEqual(seen_cwds["phase-1"].resolve(), seen_cwds["phase-2"].resolve())
        self.assertEqual(seen_branches["phase-1"], phase_branch_name("par-demo", 1))
        self.assertEqual(seen_branches["phase-2"], phase_branch_name("par-demo", 2))

        # Prompts recorded the isolated worktrees and branches.
        brief1 = (task_ref.task_dir / "briefs" / "phase-1.md").read_text(encoding="utf-8")
        brief2 = (task_ref.task_dir / "briefs" / "phase-2.md").read_text(encoding="utf-8")
        self.assertIn(str(seen_cwds["phase-1"]), brief1)
        self.assertIn(phase_branch_name("par-demo", 1), brief1)
        self.assertIn(str(seen_cwds["phase-2"]), brief2)
        self.assertIn(phase_branch_name("par-demo", 2), brief2)

        # Commits integrated onto task branch in ascending phase_n order: P1, then P2-first, then P2-second!
        log_subjects = _git_run(tree, "log", "--reverse", "--format=%s", f"{self.base_head}..HEAD").splitlines()
        self.assertEqual(log_subjects, ["feat: phase 1", "feat: phase 2 first", "feat: phase 2 second"])
        integrated_shas = _git_run(tree, "rev-list", "--reverse", f"{self.base_head}..HEAD").splitlines()
        self.assertEqual(len(integrated_shas), 3)

        # Recorded phase reports contain the integrated SHAs on st["branch"] (not the discarded phase branch SHAs).
        st = load_state(task_ref)
        p1, p2, p3 = st["plan"]["phases"]
        self.assertEqual(p1["status"], "done")
        self.assertEqual(p2["status"], "done")
        self.assertEqual(p3["status"], "waiting")
        self.assertEqual(p1["report"]["commits"], [integrated_shas[0]])
        self.assertEqual(p2["report"]["commits"], [integrated_shas[1], integrated_shas[2]])
        for sha in [*p1["report"]["commits"], *p2["report"]["commits"]]:
            self.assertTrue(is_ancestor(tree, sha, "HEAD"))

        # Main task worktree has all files cleanly committed.
        self.assertEqual(dirty_paths(tree), [])
        self.assertEqual((tree / "src" / "a.py").read_text(encoding="utf-8"), "A = 1\n")
        self.assertEqual((tree / "src" / "b.py").read_text(encoding="utf-8"), "B = 2\n")

        # Attempts recorded worktree/branch metadata in assignment_json and are marked applied.
        attempts = db.list_attempts(task_ref.pk)
        self.assertEqual(len(attempts), 2)
        for att in attempts:
            self.assertTrue(att["applied_at"])
            meta = json.loads(att["assignment_json"])
            self.assertIn("worktree", meta)
            self.assertIn("branch", meta)

        # Both isolated phase worktrees and temporary branches were cleaned up after applied_at committed.
        self.assertEqual(list_phase_worktrees(self.project, "par-demo"), [])
        self.assertFalse(phase_worktrees_dir(self.project, "par-demo").exists())

    def test_single_phase_uses_task_worktree_directly_without_phase_worktrees(self) -> None:
        task_ref, tree = self._create_build_task(
            "seq-demo",
            phases=[{"n": 1, "title": "Solo Phase", "territory": ["src/solo.py"], "waits": [], "status": "in progress"}],
            phase_checks={"1": ["test -f src/solo.py"]},
        )
        orch = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"}, max_parallel_phases=3)
        worker_cwds: list[Path] = []

        async def fake_run_worker(_task: TaskRef, attempt: dict, req: object, _on_event: object) -> RunResult:
            cwd = Path(req.cwd)  # type: ignore[attr-defined]
            worker_cwds.append(cwd)
            (cwd / "src" / "solo.py").write_text("SOLO = True\n", encoding="utf-8")
            _git_run(cwd, "add", "src/solo.py")
            _git_run(cwd, "commit", "-m", "feat: solo phase")
            sha = head_sha(cwd)
            return self._write_worker_result(
                task_ref,
                attempt,
                cwd,
                {
                    "status": "done",
                    "became": "Added src/solo.py",
                    "commits": [sha],
                    "checks": {"test -f src/solo.py": "passed"},
                },
            )

        with patch("runweld.engine.worker.run_worker", side_effect=fake_run_worker):
            step = asyncio.run(orch._drive_build_step(task_ref, load_state(task_ref), asyncio.Event()))

        self.assertEqual(step, "continue", orch._last_errors)
        self.assertEqual([p.resolve() for p in worker_cwds], [tree.resolve()])
        self.assertEqual(list_phase_worktrees(self.project, "seq-demo"), [])
        self.assertFalse(phase_worktrees_dir(self.project, "seq-demo").exists())
        att = db.list_attempts(task_ref.pk)[0]
        meta = json.loads(att["assignment_json"])
        self.assertNotIn("worktree", meta)
        self.assertNotIn("branch", meta)
        self.assertEqual(load_state(task_ref)["plan"]["phases"][0]["status"], "done")

    def test_branch_workspace_mode_skips_phase_worktrees(self) -> None:
        task_ref, tree = self._create_build_task(
            "branch-demo",
            phases=[
                {"n": 1, "title": "P1", "territory": ["src/a.py"], "waits": [], "status": "in progress"},
                {"n": 2, "title": "P2", "territory": ["src/b.py"], "waits": [], "status": "in progress"},
            ],
            phase_checks={"1": ["test -f src/a.py"], "2": ["test -f src/b.py"]},
            workspace="branch",
        )
        orch = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"}, max_parallel_phases=2)
        seen_cwds: dict[str, Path] = {}
        commit_lock = asyncio.Lock()

        async def fake_run_worker(_task: TaskRef, attempt: dict, req: object, _on_event: object) -> RunResult:
            cwd = Path(req.cwd)  # type: ignore[attr-defined]
            subkey = attempt["subkey"]
            seen_cwds[subkey] = cwd
            rel = "src/a.py" if subkey == "phase-1" else "src/b.py"
            async with commit_lock:
                (cwd / rel).write_text(f"# {subkey}\n", encoding="utf-8")
                _git_run(cwd, "add", rel)
                _git_run(cwd, "commit", "-m", f"feat: {subkey}")
                sha = head_sha(cwd)
            return self._write_worker_result(
                task_ref,
                attempt,
                cwd,
                {
                    "status": "done",
                    "became": f"Wrote {rel}",
                    "commits": [sha],
                    "checks": {f"test -f {rel}": "passed"},
                },
            )

        with patch("runweld.engine.worker.run_worker", side_effect=fake_run_worker):
            step = asyncio.run(orch._drive_build_step(task_ref, load_state(task_ref), asyncio.Event()))

        self.assertEqual(step, "continue", orch._last_errors)
        self.assertEqual(seen_cwds["phase-1"].resolve(), tree.resolve())
        self.assertEqual(seen_cwds["phase-2"].resolve(), tree.resolve())
        self.assertEqual(list_phase_worktrees(self.project, "branch-demo"), [])

    def test_parallel_cherry_pick_conflict_aborts_cleanly_and_preserves_phase_worktree(self) -> None:
        # Both phases hold src/base.py in territory (e.g. via synthetic/grant overlap) and make conflicting edits
        # in their isolated worktrees so Phase 1 integrates cleanly and Phase 2 hits a cherry-pick conflict.
        task_ref, tree = self._create_build_task(
            "conflict-demo",
            phases=[
                {"n": 1, "title": "P1", "territory": ["src/base.py"], "waits": [], "status": "in progress"},
                {"n": 2, "title": "P2", "territory": ["src/base.py"], "waits": [], "status": "in progress"},
            ],
            phase_checks={"1": ["test -f src/base.py"], "2": ["test -f src/base.py"]},
        )
        orch = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"}, max_parallel_phases=2)

        async def fake_run_worker(_task: TaskRef, attempt: dict, req: object, _on_event: object) -> RunResult:
            cwd = Path(req.cwd)  # type: ignore[attr-defined]
            val = "111" if attempt["subkey"] == "phase-1" else "222"
            (cwd / "src" / "base.py").write_text(f"BASE = {val}\n", encoding="utf-8")
            _git_run(cwd, "add", "src/base.py")
            _git_run(cwd, "commit", "-m", f"set BASE={val}")
            sha = head_sha(cwd)
            return self._write_worker_result(
                task_ref,
                attempt,
                cwd,
                {
                    "status": "done",
                    "became": f"Set BASE={val}",
                    "commits": [sha],
                    "checks": {"test -f src/base.py": "passed"},
                },
            )

        with patch("runweld.engine.worker.run_worker", side_effect=fake_run_worker):
            step = asyncio.run(orch._drive_build_step(task_ref, load_state(task_ref), asyncio.Event()))

        self.assertEqual(step, "failed")
        st = load_state(task_ref)
        p1, p2 = st["plan"]["phases"]
        # Phase 1 integrated cleanly and its worktree was removed; Phase 2 stayed in progress.
        self.assertEqual(p1["status"], "done")
        self.assertEqual(p2["status"], "in progress")
        self.assertIsNone(p2["report"])

        # Main task worktree is clean (cherry-pick was aborted cleanly) and holds Phase 1's content.
        self.assertEqual(dirty_paths(tree), [])
        self.assertEqual((tree / "src" / "base.py").read_text(encoding="utf-8"), "BASE = 111\n")

        # Clear integration error and blocker surfaced.
        self.assertIn("cherry-pick conflict", orch._last_errors[task_ref.full_id])
        self.assertIsNotNone(st["build_blocker"])
        self.assertEqual(st["build_blocker"]["reason"], "integration_conflict")
        self.assertEqual(st["build_blocker"]["phase"], 2)

        # Phase 2's worktree and branch are preserved for inspection (and Phase 1's were cleaned up).
        remaining = list_phase_worktrees(self.project, "conflict-demo")
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["phase_n"], 2)
        self.assertTrue(remaining[0]["worktree"].is_dir())
        self.assertEqual(remaining[0]["branch"], phase_branch_name("conflict-demo", 2))

        # Active-task cleanup must NOT delete the preserved conflicting phase worktree while unapplied.
        removed_active = cleanup_phase_worktrees_for_task(task_ref)
        self.assertEqual(removed_active, [])
        self.assertTrue(remaining[0]["worktree"].is_dir())

    def test_recovery_reuses_isolated_phase_worktree_when_single_phase_remains(self) -> None:
        task_ref, tree = self._create_build_task(
            "recover-demo",
            phases=[
                {"n": 1, "title": "P1", "territory": ["src/a.py"], "waits": [], "status": "done"},
                {"n": 2, "title": "P2", "territory": ["src/b.py"], "waits": [], "status": "in progress"},
            ],
            phase_checks={"1": ["test -f src/a.py"], "2": ["test -f src/b.py"]},
        )
        st = load_state(task_ref)
        pw = prepare_phase_worktree(task_ref, st, 2)
        phase_tree = pw["worktree"]
        phase_branch = pw["branch"]
        before_head = pw["base_head"]

        # Simulate Phase 2 having finished in its isolated worktree before a crash, prior to integration.
        (phase_tree / "src" / "b.py").write_text("RECOVERED = True\n", encoding="utf-8")
        _git_run(phase_tree, "add", "src/b.py")
        _git_run(phase_tree, "commit", "-m", "feat: recovered phase 2")
        p2_sha = head_sha(phase_tree)

        att = db.insert_attempt(
            task_ref.pk,
            stage="build",
            subkey="phase-2",
            role="implementer",
            provider="codex",
            model="gpt-5.4",
            effort="medium",
            status="running",
            assignment={
                "version": 11,
                "schema": "implementer_phase",
                "scope": assignment_scope(task_ref, st, "implementer_phase", "phase-2"),
                "subkey": "phase-2",
                "before_head": before_head,
                "worktree": str(phase_tree),
                "branch": phase_branch,
            },
        )
        db.finish_attempt(
            att["id"],
            status="done",
            result_head=p2_sha,
            result_json={
                "status": "done",
                "became": "Recovered Phase 2",
                "commits": [p2_sha],
                "checks": {"test -f src/b.py": "passed"},
            },
        )

        # Now only Phase 2 is ready (len(batch) == 1!), yet recovery must locate phase_tree,
        # cherry-pick its commit onto st["branch"], apply, and clean up without re-running the worker!
        orch = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"}, max_parallel_phases=3)

        async def fail_if_called(*_args: object, **_kwargs: object) -> RunResult:
            raise AssertionError("run_worker must not be re-invoked for a saved done phase attempt")

        with patch("runweld.engine.worker.run_worker", side_effect=fail_if_called):
            step = asyncio.run(orch._drive_build_step(task_ref, load_state(task_ref), asyncio.Event()))

        self.assertEqual(step, "continue", orch._last_errors)
        st_after = load_state(task_ref)
        self.assertEqual(st_after["plan"]["phases"][1]["status"], "done")
        self.assertEqual((tree / "src" / "b.py").read_text(encoding="utf-8"), "RECOVERED = True\n")
        self.assertEqual(list_phase_worktrees(self.project, "recover-demo"), [])
        self.assertTrue(db.list_attempts(task_ref.pk)[0]["applied_at"])

    def test_cleanup_phase_worktrees_for_task_respects_active_vs_closed_tasks(self) -> None:
        task_ref, _tree = self._create_build_task(
            "cleanup-demo",
            phases=[
                {"n": 1, "title": "P1", "territory": ["src/a.py"], "waits": [], "status": "in progress"},
                {"n": 2, "title": "P2", "territory": ["src/b.py"], "waits": [], "status": "in progress"},
            ],
            phase_checks={"1": ["test -f src/a.py"], "2": ["test -f src/b.py"]},
        )
        st = load_state(task_ref)
        pw1 = prepare_phase_worktree(task_ref, st, 1)
        pw2 = prepare_phase_worktree(task_ref, st, 2)

        # Phase 1 has a running attempt; Phase 2 has an applied done attempt.
        att1 = db.insert_attempt(
            task_ref.pk,
            stage="build",
            subkey="phase-1",
            role="implementer",
            status="running",
            assignment={
                "version": 11,
                "schema": "implementer_phase",
                "scope": "s1",
                "subkey": "phase-1",
                "before_head": pw1["base_head"],
                "worktree": str(pw1["worktree"]),
                "branch": pw1["branch"],
            },
        )
        att2 = db.insert_attempt(
            task_ref.pk,
            stage="build",
            subkey="phase-2",
            role="implementer",
            status="running",
            assignment={
                "version": 11,
                "schema": "implementer_phase",
                "scope": "s2",
                "subkey": "phase-2",
                "before_head": pw2["base_head"],
                "worktree": str(pw2["worktree"]),
                "branch": pw2["branch"],
            },
        )
        db.finish_attempt(att2["id"], status="done", result_head=pw2["base_head"], result_json={"status": "done"})
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET applied_at = '2026-01-01T00:00:00Z' WHERE id = ?", (att2["id"],))

        # Active task cleanup removes Phase 2 (applied) and keeps Phase 1 (running).
        removed = cleanup_phase_worktrees_for_task(task_ref)
        self.assertEqual(removed, [pw2["branch"]])
        self.assertTrue(pw1["worktree"].is_dir())
        self.assertFalse(pw2["worktree"].exists())

        # Mark Phase 1 failed and cancel the task -> closed-task cleanup removes Phase 1 too.
        db.finish_attempt(att1["id"], status="failed", error="cancelled")
        with mutate_state(task_ref) as mst:
            mst["status"] = "cancelled"
        removed_closed = cleanup_phase_worktrees_for_task(task_ref)
        self.assertEqual(removed_closed, [pw1["branch"]])
        self.assertEqual(list_phase_worktrees(self.project, "cleanup-demo"), [])
        self.assertFalse(phase_worktrees_dir(self.project, "cleanup-demo").exists())

    def test_isolated_phase_rejects_out_of_territory_sibling_edit_and_dirty_tree(self) -> None:
        task_ref, _tree = self._create_build_task(
            "guard-demo",
            phases=[
                {"n": 1, "title": "P1", "territory": ["src/a.py"], "waits": [], "status": "in progress"},
                {"n": 2, "title": "P2", "territory": ["src/b.py"], "waits": [], "status": "in progress"},
            ],
            phase_checks={"1": ["test -f src/a.py"], "2": ["test -f src/b.py"]},
        )
        orch = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"}, max_parallel_phases=2)
        calls: list[str] = []

        async def fake_run_worker(_task: TaskRef, attempt: dict, req: object, _on_event: object) -> RunResult:
            cwd = Path(req.cwd)  # type: ignore[attr-defined]
            subkey = attempt["subkey"]
            calls.append(subkey)
            if subkey == "phase-1":
                # Commit in-territory file AND secretly commit sibling's file without reporting it,
                # plus leave an untracked stray file.
                (cwd / "src" / "a.py").write_text("A = 1\n", encoding="utf-8")
                _git_run(cwd, "add", "src/a.py")
                _git_run(cwd, "commit", "-m", "feat: a")
                sha_a = head_sha(cwd)
                (cwd / "src" / "b.py").write_text("SNEAKY = True\n", encoding="utf-8")
                _git_run(cwd, "add", "src/b.py")
                _git_run(cwd, "commit", "-m", "sneaky edit to sibling territory")
                (cwd / "stray.tmp").write_text("dirty\n", encoding="utf-8")
                return self._write_worker_result(
                    task_ref,
                    attempt,
                    cwd,
                    {
                        "status": "done",
                        "became": "Wrote src/a.py",
                        "commits": [sha_a],
                        "checks": {"test -f src/a.py": "passed"},
                    },
                )
            if subkey == "phase-1-repair-1":
                # Keep the same invalid state so repair exhausts cleanly and surfaces errors.
                return self._write_worker_result(
                    task_ref,
                    attempt,
                    cwd,
                    {
                        "status": "done",
                        "became": "Still dirty",
                        "commits": [],
                        "checks": {"test -f src/a.py": "passed"},
                    },
                )
            # Phase 2 succeeds cleanly in its own isolated worktree.
            (cwd / "src" / "b.py").write_text("B = 2\n", encoding="utf-8")
            _git_run(cwd, "add", "src/b.py")
            _git_run(cwd, "commit", "-m", "feat: b")
            sha_b = head_sha(cwd)
            return self._write_worker_result(
                task_ref,
                attempt,
                cwd,
                {
                    "status": "done",
                    "became": "Wrote src/b.py",
                    "commits": [sha_b],
                    "checks": {"test -f src/b.py": "passed"},
                },
            )

        with patch("runweld.engine.worker.run_worker", side_effect=fake_run_worker):
            step = asyncio.run(orch._drive_build_step(task_ref, load_state(task_ref), asyncio.Event()))

        self.assertEqual(step, "failed")
        st = load_state(task_ref)
        # Phase 1 failed validation (did NOT slip sibling edit through); Phase 2 succeeded cleanly.
        self.assertEqual(st["plan"]["phases"][0]["status"], "in progress")
        self.assertEqual(st["plan"]["phases"][1]["status"], "done")
        p1_attempts = [a for a in db.list_attempts(task_ref.pk) if a["subkey"].startswith("phase-1")]
        self.assertTrue(any("outside Phase 1 territory" in (a.get("error") or "") for a in p1_attempts), p1_attempts)
        self.assertTrue(any("uncommitted files remain" in (a.get("error") or "") for a in p1_attempts), p1_attempts)

    def test_recovery_idempotent_after_cherry_pick_before_apply_result(self) -> None:
        task_ref, tree = self._create_build_task(
            "idemp-demo",
            phases=[
                {"n": 1, "title": "P1", "territory": ["src/a.py"], "waits": [], "status": "done"},
                {"n": 2, "title": "P2", "territory": ["src/b.py"], "waits": [], "status": "in progress"},
            ],
            phase_checks={"1": ["test -f src/a.py"], "2": ["test -f src/b.py"]},
        )
        st = load_state(task_ref)
        pw = prepare_phase_worktree(task_ref, st, 2)
        phase_tree = pw["worktree"]
        phase_branch = pw["branch"]
        before_head = pw["base_head"]

        (phase_tree / "src" / "b.py").write_text("IDEMP = True\n", encoding="utf-8")
        _git_run(phase_tree, "add", "src/b.py")
        _git_run(phase_tree, "commit", "-m", "feat: phase 2 once")
        p2_sha = head_sha(phase_tree)

        # Simulate cherry-pick already succeeded onto st["branch"] and DB recorded _integrated_head,
        # then process crashed BEFORE apply_result committed applied_at.
        integrated = cherry_pick_commits(tree, st["branch"], [p2_sha])
        integrated_head = head_sha(tree)

        att = db.insert_attempt(
            task_ref.pk,
            stage="build",
            subkey="phase-2",
            role="implementer",
            provider="codex",
            model="gpt-5.4",
            effort="medium",
            status="running",
            assignment={
                "version": 11,
                "schema": "implementer_phase",
                "scope": assignment_scope(task_ref, st, "implementer_phase", "phase-2"),
                "subkey": "phase-2",
                "before_head": before_head,
                "worktree": str(phase_tree),
                "branch": phase_branch,
            },
        )
        db.finish_attempt(
            att["id"],
            status="done",
            result_head=integrated_head,
            result_json={
                "status": "done",
                "became": "Phase 2 integrated",
                "commits": integrated,
                "_integrated_head": integrated_head,
                "checks": {"test -f src/b.py": "passed"},
            },
        )

        orch = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"}, max_parallel_phases=3)
        with patch("runweld.engine.worker.run_worker", side_effect=AssertionError("must not re-run")):
            step = asyncio.run(orch._drive_build_step(task_ref, load_state(task_ref), asyncio.Event()))

        self.assertEqual(step, "continue", orch._last_errors)
        # Exactly one commit on st["branch"] (no duplicate cherry-pick!).
        commits_on_branch = _git_run(tree, "rev-list", "--reverse", f"{self.base_head}..HEAD").splitlines()
        self.assertEqual(commits_on_branch, integrated)
        self.assertEqual(load_state(task_ref)["plan"]["phases"][1]["status"], "done")
        self.assertEqual(list_phase_worktrees(self.project, "idemp-demo"), [])


if __name__ == "__main__":
    unittest.main()
