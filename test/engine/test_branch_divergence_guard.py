"""Behavioral engine and CLI tests for branch divergence guards across Review, Land, and Finish."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from cli_helpers import (
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    stop_test_runtime,
    write_run_contract,
)

from runweld.engine.runner import TaskOrchestrator
from runweld.state import db
from runweld.state.notifications import notifications_dir
from runweld.state.store import load_state, resolve_task_ref


def _seed_file(repo: Path, rel: str, content: str, msg: str) -> str:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    git_run(["add", rel], cwd=repo)
    git_run(["commit", "-m", msg], cwd=repo)
    return git_run(["rev-parse", "HEAD"], cwd=repo)


def _start_and_build_to_review(
    repo: Path,
    state_dir: Path,
    task_id: str,
    *,
    finish_how: str,
    file_rel: str,
    file_content: str,
) -> tuple[Path, Path, str]:
    start = json.loads(
        run_cli(
            [
                "task",
                "start",
                task_id,
                "--goal",
                f"Implement {task_id}",
                "--finish-how",
                finish_how,
                "--json",
            ],
            cwd=repo,
            state_dir=state_dir,
            check=True,
        ).stdout
    )
    tree = Path(start["worktree"])
    tdir = Path(start["task_dir"])

    complete_clarify(task_id, result=f"Scope for {task_id}", cwd=tree, state_dir=state_dir)
    run_cli(["prototype", "skip", "--by", "Tester", "--words", "skip proto"], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["plan", "start"], cwd=tree, state_dir=state_dir, check=True)
    (tdir / "plan.md").write_text(
        f"# {task_id}\n\n## Phases\n\n### Phase 1: Change\nTerritory: {file_rel}\nWaits: none\n\n"
        f"Edit {file_rel}.\n\n## Done\n\n1. Verify {file_rel} — you check\n",
        encoding="utf-8",
    )
    phase_check = f"test -f {file_rel}"
    write_run_contract(tdir, phase_checks={1: [phase_check]})
    run_cli(["plan", "compile"], cwd=tree, state_dir=state_dir, check=True)
    (tdir / "summary.md").write_text(f"Edit {file_rel}.\n", encoding="utf-8")
    rev = json.loads(run_cli(["plan", "review", "--json"], cwd=tree, state_dir=state_dir, check=True).stdout)["revision"]
    satisfy_baseline(cwd=tree, state_dir=state_dir)
    run_cli(["plan", "approve", "--revision", rev, "--by", "Tester", "--words", "approved"], cwd=tree, state_dir=state_dir, check=True)

    run_cli(["build", "phase", "start", "1"], cwd=tree, state_dir=state_dir, check=True)
    sha = _seed_file(tree, file_rel, file_content, f"feat({task_id}): update {file_rel}")
    run_cli(
        ["build", "phase", "report", "1", "--became", f"Updated {file_rel}", "--commit", sha, "--check", phase_check, "passed"],
        cwd=tree,
        state_dir=state_dir,
        check=True,
    )
    run_cli(["build", "phase", "done", "1"], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["review", "start"], cwd=tree, state_dir=state_dir, check=True)
    return tree, tdir, sha


def _advance_review_to_finish(
    tree: Path,
    state_dir: Path,
    *,
    head_sha_val: str,
    finish_how: str,
    change_desc: str,
) -> str:
    run_cli(["review", "checks", "record", "--cmd", "scripts/check", "--exit", "0", "--head", head_sha_val], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["review", "checks", "record", "--cmd", "scripts/test", "--exit", "0", "--head", head_sha_val], cwd=tree, state_dir=state_dir, check=True)
    rb = json.loads(run_cli(["review", "brief", "--json"], cwd=tree, state_dir=state_dir, check=True).stdout)
    run_cli(["review", "complete", "--assignment", rb["assignment"], "--range", rb["range"]], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["judge", "brief"], cwd=tree, state_dir=state_dir, check=True)
    run_cli(
        [
            "judge",
            "verdict",
            "pass",
            "--report",
            "All checks passed.",
            "--predicted",
            "pass",
            "--engine",
            "codex",
            "--retro",
            "no",
            "--changes-json",
            json.dumps([{"behavior": change_desc, "plan_ref": "Phase 1"}]),
        ],
        cwd=tree,
        state_dir=state_dir,
        check=True,
    )
    run_cli(["judge", "land", "backup"], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["judge", "land", "record", "--head", head_sha_val], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["judge", "land", "verify"], cwd=tree, state_dir=state_dir, check=True)
    page_args = ["human-gate", "page", "write", "--guide", "Check the diff."]
    if finish_how != "ff-only":
        page_args.extend(["--message", f"Merge {change_desc}"])
    run_cli(page_args, cwd=tree, state_dir=state_dir, check=True)
    run_cli(["human-gate", "accept", "--by", "Tester", "--words", "looks good"], cwd=tree, state_dir=state_dir, check=True)
    return head_sha_val


class BranchDivergenceGuardEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-div-e2e-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.sdir = init_state_env(self.root)
        self.repo = make_repo(self.root, "app")
        _seed_file(
            self.repo,
            "shared.txt",
            "line1\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            "chore: seed shared file",
        )
        onboard_repo(
            self.repo,
            state_dir=self.sdir,
            finish_how="ff-only",
        )
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "RUNWELD_STATE_DIR": str(self.sdir),
                "RUNWELD_DISABLE_INBOX_WAKE": "1",
                "RUNWELD_DISABLE_FINAL_REPORT_WAKE": "1",
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.addCleanup(stop_test_runtime, self.repo, self.sdir)

    def test_parallel_ff_only_tasks_task2_blocks_before_review_notifies_and_recovers_after_sync(self) -> None:
        # Two parallel ff-only tasks branched from the same main commit.
        tree1, _tdir1, sha1 = _start_and_build_to_review(
            self.repo, self.sdir, "task-1", finish_how="ff-only", file_rel="src/one.py", file_content="ONE = 1\n"
        )
        tree2, _tdir2, _sha2 = _start_and_build_to_review(
            self.repo, self.sdir, "task-2", finish_how="ff-only", file_rel="src/two.py", file_content="TWO = 2\n"
        )

        # Task 1 completes review, judge, land, human-gate, and merges into main (unchanged main -> zero stops).
        _advance_review_to_finish(tree1, self.sdir, head_sha_val=sha1, finish_how="ff-only", change_desc="Added src/one.py")
        fin1 = json.loads(run_cli(["finish", "apply", "task-1", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(fin1["status"], "merged")
        self.assertNotIn("divergence", fin1)

        # Task 2 enters autonomous drive_task in review -> MUST block BEFORE running checks/reviewer/verifier!
        tref2 = resolve_task_ref(task_id="task-2", project_slug="app", factory_name="work")
        orch = TaskOrchestrator()
        tree2_head_before = git_run(["rev-parse", "HEAD"], cwd=tree2)
        main_head_before = git_run(["rev-parse", "main"], cwd=self.repo)

        res = asyncio.run(orch.drive_task(tref2))
        self.assertEqual(res["outcome"], "waiting_human")
        self.assertEqual(res["checkpoint"], "branch-divergence")
        self.assertIn("ff-only", res["reason"])
        self.assertIn("main", res["reason"])

        # Zero checks / reviewer / verifier attempts were launched.
        review_attempts = [a for a in db.list_attempts(tref2.pk) if a["stage"] in ("review", "judge")]
        self.assertEqual(review_attempts, [])

        # Durable operator notification queued cleanly.
        ndir = notifications_dir(tref2)
        notices = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(ndir.glob("*.json"))] if ndir.is_dir() else []
        self.assertTrue(notices, "expected durable operator notification for divergence blocker")
        self.assertTrue(any("ff-only" in n.get("cause", "") for n in notices), notices)

        # Neither main nor task-2 worktree was mutated or auto-rebased.
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=tree2), tree2_head_before)
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_head_before)

        # `runweld next` surfaces the branch-divergence blocker clearly.
        nxt = json.loads(run_cli(["next", "task-2", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertTrue(any(a.get("checkpoint") == "branch-divergence" for a in nxt["actions"]), nxt["actions"])

        # Structured blocker persisted with ahead count and non-overlapping file info.
        st2 = load_state(tref2)
        div = st2["build_blocker"]["divergence"]
        self.assertEqual(div["target_ahead_count"], 1)
        self.assertEqual(div["overlapping_files"], [])
        self.assertFalse(div["has_conflicts"])
        self.assertTrue(div["blocks"])

        # Re-running without syncing stays paused (never bypasses divergence).
        res_again = asyncio.run(orch.drive_task(tref2))
        self.assertEqual(res_again["outcome"], "waiting_human")
        self.assertEqual(res_again["checkpoint"], "branch-divergence")

        # Opening a conflict sync round from review is allowed and clears the branch_diverged blocker.
        rnd = json.loads(
            run_cli(
                ["build", "round", "start", "task-2", "--conflict", "Sync with main", "--json"],
                cwd=self.repo,
                state_dir=self.sdir,
                check=True,
            ).stdout
        )
        self.assertEqual(rnd["kind"], "conflict")
        st2_round = load_state(tref2)
        self.assertEqual(st2_round["stage"], "build")
        self.assertIsNone(st2_round.get("build_blocker"))

    def test_finish_apply_rejects_post_acceptance_main_advance_and_preserves_acceptance_binding(self) -> None:
        tree, _tdir, sha = _start_and_build_to_review(
            self.repo, self.sdir, "ff-stale", finish_how="ff-only", file_rel="src/stale.py", file_content="X = 1\n"
        )
        _advance_review_to_finish(tree, self.sdir, head_sha_val=sha, finish_how="ff-only", change_desc="Added src/stale.py")

        # Main advances AFTER Verify + Judge + Land + Human Gate acceptance!
        main_after = _seed_file(self.repo, "src/concurrent.py", "C = 1\n", "feat: merged after task accepted")

        bad = run_cli(["finish", "apply", "ff-stale"], cwd=self.repo, state_dir=self.sdir)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("branch-diverged", bad.stderr)
        self.assertIn("ff-only", bad.stderr)
        self.assertIn("build round start ff-stale --conflict", bad.stderr)

        # Target branch and worktree stay clean & untouched; task stays active in finish with acceptance bound to sha.
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_after)
        self.assertEqual(git_run(["status", "--porcelain"], cwd=self.repo), "")
        self.assertEqual(git_run(["status", "--porcelain"], cwd=tree), "")

        tref = resolve_task_ref(task_id="ff-stale", project_slug="app", factory_name="work")
        st = load_state(tref)
        self.assertEqual(st["status"], "active")
        self.assertEqual(st["stage"], "finish")
        self.assertEqual(st["human_gate"]["acceptance"]["head"], sha)

        # Even if someone rebases the worktree onto main without re-verifying/re-accepting,
        # acceptance binding still refuses the unverified revision (`acceptance-stale`)!
        git_run(["rebase", "main"], cwd=tree)
        stale_acc = run_cli(["finish", "apply", "ff-stale"], cwd=self.repo, state_dir=self.sdir)
        self.assertNotEqual(stale_acc.returncode, 0)
        self.assertIn("acceptance-stale", stale_acc.stderr)
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_after)

    def test_no_ff_and_merge_request_allow_clean_advance_with_warning_and_block_on_conflict(self) -> None:
        # 1. no-ff with non-conflicting main advance -> merges cleanly and reports warning.
        tree_ok, _tdir_ok, sha_ok = _start_and_build_to_review(
            self.repo, self.sdir, "noff-ok", finish_how="no-ff", file_rel="src/noff_ok.py", file_content="OK = 1\n"
        )
        _advance_review_to_finish(tree_ok, self.sdir, head_sha_val=sha_ok, finish_how="no-ff", change_desc="Added src/noff_ok.py")
        _seed_file(self.repo, "src/unrelated.py", "U = 1\n", "feat: unrelated main commit")

        ok_res = json.loads(run_cli(["finish", "apply", "noff-ok", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(ok_res["status"], "merged")
        self.assertIn("divergence", ok_res)
        self.assertTrue(ok_res["divergence"]["diverged"])
        self.assertFalse(ok_res["divergence"]["blocks"])
        self.assertIn("main", ok_res["divergence"]["warning"])

        # 2. no-ff with same-file conflict -> refuses with branch-diverged and exact conflict file, zero mutations.
        tree_cf, _tdir_cf, sha_cf = _start_and_build_to_review(
            self.repo,
            self.sdir,
            "noff-conflict",
            finish_how="no-ff",
            file_rel="shared.txt",
            file_content="line1-task\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
        )
        _advance_review_to_finish(tree_cf, self.sdir, head_sha_val=sha_cf, finish_how="no-ff", change_desc="Edited shared.txt")
        main_before_cf = _seed_file(
            self.repo,
            "shared.txt",
            "line1-main\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            "feat: conflicting shared.txt on main",
        )
        bad_cf = run_cli(["finish", "apply", "noff-conflict"], cwd=self.repo, state_dir=self.sdir)
        self.assertNotEqual(bad_cf.returncode, 0)
        self.assertIn("branch-diverged", bad_cf.stderr)
        self.assertIn("shared.txt", bad_cf.stderr)
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_before_cf)
        self.assertEqual(git_run(["status", "--porcelain"], cwd=self.repo), "")
        self.assertEqual(git_run(["status", "--porcelain"], cwd=tree_cf), "")

        # 3. merge-request with non-conflicting main advance -> warns, does not block apply/link/confirm.
        tree_mr, _tdir_mr, sha_mr = _start_and_build_to_review(
            self.repo, self.sdir, "mr-ok", finish_how="merge-request", file_rel="src/mr_ok.py", file_content="MR = 1\n"
        )
        _advance_review_to_finish(tree_mr, self.sdir, head_sha_val=sha_mr, finish_how="merge-request", change_desc="Added src/mr_ok.py")
        _seed_file(self.repo, "src/mr_other.py", "O = 1\n", "feat: another main commit")

        mr_apply = json.loads(run_cli(["finish", "apply", "mr-ok", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(mr_apply["how"], "merge-request")
        self.assertIn("divergence", mr_apply)
        self.assertFalse(mr_apply["divergence"]["blocks"])
        self.assertTrue(mr_apply["divergence"]["warning"])
        run_cli(["finish", "link", "https://example.test/pr/1", "mr-ok"], cwd=self.repo, state_dir=self.sdir, check=True)
        mr_confirm = json.loads(run_cli(["finish", "confirm", "mr-ok", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(mr_confirm["status"], "merged")

        # 4. merge-request with conflicting same-file advance -> blocks finish apply with exact conflict file.
        tree_mrcf, _tdir_mrcf, sha_mrcf = _start_and_build_to_review(
            self.repo,
            self.sdir,
            "mr-conflict",
            finish_how="merge-request",
            file_rel="shared.txt",
            file_content="line1-mr-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
        )
        _advance_review_to_finish(
            tree_mrcf, self.sdir, head_sha_val=sha_mrcf, finish_how="merge-request", change_desc="Edited shared.txt"
        )
        _seed_file(
            self.repo,
            "shared.txt",
            "line1-main-mr-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            "feat: conflicting main edit vs mr",
        )
        bad_mr = run_cli(["finish", "apply", "mr-conflict"], cwd=self.repo, state_dir=self.sdir)
        self.assertNotEqual(bad_mr.returncode, 0)
        self.assertIn("branch-diverged", bad_mr.stderr)
        self.assertIn("shared.txt", bad_mr.stderr)


if __name__ == "__main__":
    unittest.main()
