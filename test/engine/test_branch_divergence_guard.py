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

from runweld.engine.attempts import guard_branch_divergence
from runweld.engine.runner import TaskOrchestrator
from runweld.state import db
from runweld.state.notifications import notifications_dir
from runweld.state.store import load_state, resolve_task_ref
from runweld.ui.evidence import read_commit_patch
from runweld.workflow.finish import _check_doc_against_task_state


def _seed_file(repo: Path, rel: str, content: str, msg: str) -> str:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    git_run(["add", rel], cwd=repo)
    git_run(["commit", "-m", msg], cwd=repo)
    return git_run(["rev-parse", "HEAD"], cwd=repo)


def _worktree_paths(repo: Path) -> list[Path]:
    out = git_run(["worktree", "list", "--porcelain"], cwd=repo)
    paths: list[Path] = []
    for line in out.splitlines():
        if line.startswith("worktree "):
            paths.append(Path(line[len("worktree ") :].strip()).resolve())
    return paths


def _start_and_build_to_review(
    repo: Path,
    state_dir: Path,
    task_id: str,
    *,
    finish_how: str,
    file_rel: str,
    file_content: str,
    extra_commits: list[tuple[str, str, str]] | None = None,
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
    all_files = [file_rel, *(rel for rel, _, _ in (extra_commits or []))]
    territory_line = ", ".join(all_files)
    (tdir / "plan.md").write_text(
        f"# {task_id}\n\n## Phases\n\n### Phase 1: Change\nTerritory: {territory_line}\nWaits: none\n\n"
        f"Edit {territory_line}.\n\n## Done\n\n1. Verify {file_rel} — you check\n",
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
    commits = [_seed_file(tree, file_rel, file_content, f"feat({task_id}): update {file_rel}")]
    for rel, content, msg in extra_commits or []:
        commits.append(_seed_file(tree, rel, content, msg))
    report_args = ["build", "phase", "report", "1", "--became", f"Updated {file_rel}"]
    for sha in commits:
        report_args.extend(["--commit", sha])
    report_args.extend(["--check", phase_check, "passed"])
    run_cli(report_args, cwd=tree, state_dir=state_dir, check=True)
    run_cli(["build", "phase", "done", "1"], cwd=tree, state_dir=state_dir, check=True)
    run_cli(["review", "start"], cwd=tree, state_dir=state_dir, check=True)
    return tree, tdir, commits[-1]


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
    run_cli(
        ["judge", "land", "record", "--head", head_sha_val, "--summary", f"Retained commits for {change_desc}"],
        cwd=tree,
        state_dir=state_dir,
        check=True,
    )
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
        _seed_file(
            self.repo,
            ".gitignore",
            "*.localtmp\n",
            "chore: ignore localtmp files",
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

    def test_parallel_ff_only_conflict_free_warns_through_guards_and_replays_on_finish(self) -> None:
        base_main = git_run(["rev-parse", "main"], cwd=self.repo)

        # Two parallel ff-only tasks branched from the same main commit.
        tree1, tdir1, sha1 = _start_and_build_to_review(
            self.repo, self.sdir, "task-1", finish_how="ff-only", file_rel="src/one.py", file_content="ONE = 1\n"
        )
        tree2, tdir2, sha2 = _start_and_build_to_review(
            self.repo, self.sdir, "task-2", finish_how="ff-only", file_rel="src/two.py", file_content="TWO = 2\n"
        )

        # Task 1 completes review, judge, land, human-gate, and merges directly into unchanged main.
        _advance_review_to_finish(tree1, self.sdir, head_sha_val=sha1, finish_how="ff-only", change_desc="Added src/one.py")
        fin1 = json.loads(run_cli(["finish", "apply", "task-1", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(fin1["status"], "merged")
        self.assertEqual(fin1["accepted_head"], sha1)
        self.assertEqual(fin1["merged_head"], sha1)
        self.assertFalse(fin1["replayed"])
        self.assertTrue(fin1["deleted_branch"])
        self.assertNotIn("divergence", fin1)

        tref1 = resolve_task_ref(task_id="task-1", project_slug="app", factory_name="work")
        st1 = load_state(tref1)
        self.assertEqual(st1["finish"]["accepted_head"], sha1)
        self.assertEqual(st1["finish"]["merged_commit"], sha1)
        self.assertIs(st1["finish"]["replayed"], False)
        rep1_md = (tdir1 / "report.md").read_text(encoding="utf-8")
        self.assertIn(f"- **Accepted HEAD:** `{sha1}`", rep1_md)
        self.assertIn(f"- **Merged HEAD:** `{sha1}`", rep1_md)
        self.assertIn("- **Replayed:** `false`", rep1_md)
        chk1 = json.loads(run_cli(["finish", "report", "check", "task-1", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertTrue(chk1["valid"], chk1)

        # Task 2 is now behind main by 1 non-conflicting commit. Pre-stage guards in Review, Verify,
        # and Land must emit non-blocking warnings without blocking or mutating branches/worktrees.
        tref2 = resolve_task_ref(task_id="task-2", project_slug="app", factory_name="work")
        st2_before = load_state(tref2)
        tree2_head_before = git_run(["rev-parse", "HEAD"], cwd=tree2)
        main_head_before = git_run(["rev-parse", "main"], cwd=self.repo)

        emitted: list[tuple[str, dict]] = []
        orch = TaskOrchestrator()
        orch._emit = lambda kind, payload: emitted.append((kind, payload))
        for stage, subkey in (
            ("review", "review-c1-divergence"),
            ("review", "verify-c1-divergence"),
            ("judge", "land-c1-divergence"),
        ):
            blocked = guard_branch_divergence(
                orch,
                tref2,
                st2_before,
                stage=stage,
                subkey=subkey,
                tree=tree2,
            )
            self.assertFalse(blocked, f"{subkey} must not block on conflict-free ff-only divergence")

        warn_events = [payload for kind, payload in emitted if kind == "branch.divergence_warning"]
        self.assertGreaterEqual(len(warn_events), 2)
        self.assertEqual(warn_events[0]["divergence"]["target_ahead_count"], 1)
        self.assertFalse(warn_events[0]["divergence"]["has_conflicts"])
        self.assertFalse(warn_events[0]["divergence"]["blocks"])
        self.assertIn("ff-only", warn_events[0]["divergence"]["warning"])
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=tree2), tree2_head_before)
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_head_before)

        # Advance Task 2 through Review, Judge, Land, Human Gate acceptance, and Finish apply.
        _advance_review_to_finish(tree2, self.sdir, head_sha_val=sha2, finish_how="ff-only", change_desc="Added src/two.py")
        fin2 = json.loads(run_cli(["finish", "apply", "task-2", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(fin2["status"], "merged")
        self.assertEqual(fin2["how"], "ff-only")
        self.assertEqual(fin2["accepted_head"], sha2)
        self.assertNotEqual(fin2["merged_head"], sha2)
        self.assertTrue(fin2["replayed"])
        self.assertTrue(fin2["deleted_branch"])
        self.assertEqual(fin2["cleanup_pending"], [])
        self.assertIn("divergence", fin2)
        self.assertTrue(fin2["divergence"]["diverged"])
        self.assertFalse(fin2["divergence"]["blocks"])

        merged_sha2 = fin2["merged_head"]
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), merged_sha2)
        self.assertEqual(git_run(["rev-list", "--merges", f"{base_main}..main"], cwd=self.repo), "")
        self.assertEqual(git_run(["rev-list", "--count", f"{base_main}..main"], cwd=self.repo), "2")
        self.assertTrue((self.repo / "src/one.py").is_file())
        self.assertTrue((self.repo / "src/two.py").is_file())

        # Temporary replay worktree and task worktree/branch are all gone.
        self.assertEqual(_worktree_paths(self.repo), [self.repo.resolve()])
        self.assertFalse(tree2.exists())
        self.assertNotIn("runweld/task-2", git_run(["branch", "--list"], cwd=self.repo))

        # Task state, report.md, and final-report.json record dual-SHA + replay metadata.
        st2 = load_state(tref2)
        self.assertEqual(st2["status"], "merged")
        self.assertEqual(st2["finish"]["accepted_head"], sha2)
        self.assertEqual(st2["finish"]["merged_commit"], merged_sha2)
        self.assertIs(st2["finish"]["replayed"], True)

        rep2_md = (tdir2 / "report.md").read_text(encoding="utf-8")
        self.assertIn(f"- **Accepted HEAD:** `{sha2}`", rep2_md)
        self.assertIn(f"- **Merged HEAD:** `{merged_sha2}`", rep2_md)
        self.assertIn("- **Replayed:** `true`", rep2_md)

        fr2 = json.loads((tdir2 / "final-report.json").read_text(encoding="utf-8"))
        integ2 = fr2["recorded_facts"]["integration"]
        self.assertEqual(integ2["accepted_head"], sha2)
        self.assertEqual(integ2["merge_sha"], merged_sha2)
        self.assertIs(integ2["replayed"], True)
        chk2 = json.loads(run_cli(["finish", "report", "check", "task-2", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertTrue(chk2["valid"], chk2)

        # Tampering accepted_head or replayed is caught by _check_doc_against_task_state.
        tampered_acc = json.loads(json.dumps(fr2))
        tampered_acc["recorded_facts"]["integration"]["accepted_head"] = merged_sha2
        errs_acc = _check_doc_against_task_state(tampered_acc, st2, forbidden_roots=[])
        self.assertTrue(any("integration.accepted_head" in e for e in errs_acc), errs_acc)

        tampered_rep = json.loads(json.dumps(fr2))
        tampered_rep["recorded_facts"]["integration"]["replayed"] = False
        errs_rep = _check_doc_against_task_state(tampered_rep, st2, forbidden_roots=[])
        self.assertTrue(any("integration.replayed" in e for e in errs_rep), errs_rep)

        # Patch evidence lookup accepts both accepted_head and merged_commit (via finish state or final-report.json).
        patch_accepted = read_commit_patch(self.repo, st2, sha2, task_ref=tref2).decode("utf-8")
        patch_merged = read_commit_patch(self.repo, st2, merged_sha2, task_ref=tref2).decode("utf-8")
        self.assertIn("src/two.py", patch_accepted)
        self.assertIn("src/two.py", patch_merged)
        # Also works when state only has finish.accepted_head (no phase/land records).
        minimal_state_fin = {"finish": {"accepted_head": sha2}}
        self.assertIn("src/two.py", read_commit_patch(self.repo, minimal_state_fin, sha2).decode("utf-8"))
        # And when allowed only via final-report.json integration.accepted_head.
        self.assertIn("src/two.py", read_commit_patch(self.repo, {}, sha2, task_ref=tref2).decode("utf-8"))

    def test_ff_only_multi_commit_replay_and_delayed_finish_cleanup(self) -> None:
        base_main = git_run(["rev-parse", "main"], cwd=self.repo)
        tree, tdir, head_sha_val = _start_and_build_to_review(
            self.repo,
            self.sdir,
            "ff-multi",
            finish_how="ff-only",
            file_rel="src/part1.py",
            file_content="P1 = 1\n",
            extra_commits=[("src/part2.py", "P2 = 2\n", "feat(ff-multi): add src/part2.py")],
        )
        _advance_review_to_finish(tree, self.sdir, head_sha_val=head_sha_val, finish_how="ff-only", change_desc="Added part1 and part2")

        # Leave an unknown ignored file so immediate cleanup defers worktree & branch deletion.
        leftover = tree / "scratch.localtmp"
        leftover.write_text("keep me\n", encoding="utf-8")

        # Main advances cleanly with an unrelated commit.
        main_mid = _seed_file(self.repo, "src/main_mid.py", "MID = 1\n", "feat: advance main cleanly")

        # Plain text `finish apply` surfaces replay details and deferred cleanup.
        res = run_cli(["finish", "apply", "ff-multi"], cwd=self.repo, state_dir=self.sdir, check=True)
        self.assertIn("replayed", res.stdout)
        self.assertIn(head_sha_val[:12], res.stdout)
        self.assertIn("scratch.localtmp", res.stdout)

        # Main has linear history: base_main -> main_mid -> replayed part1 -> replayed part2.
        main_final = git_run(["rev-parse", "main"], cwd=self.repo)
        self.assertNotEqual(main_final, head_sha_val)
        self.assertEqual(git_run(["rev-list", "--merges", f"{base_main}..main"], cwd=self.repo), "")
        self.assertEqual(git_run(["rev-list", "--count", f"{main_mid}..main"], cwd=self.repo), "2")
        self.assertTrue((self.repo / "src/main_mid.py").is_file())
        self.assertTrue((self.repo / "src/part1.py").is_file())
        self.assertTrue((self.repo / "src/part2.py").is_file())

        # Temporary replay worktree is already gone; only main checkout and deferred task worktree remain.
        self.assertEqual(sorted(_worktree_paths(self.repo)), sorted([self.repo.resolve(), tree.resolve()]))
        self.assertIn("runweld/ff-multi", git_run(["branch", "--list"], cwd=self.repo))

        tref = resolve_task_ref(task_id="ff-multi", project_slug="app", factory_name="work")
        st_pending = load_state(tref)
        self.assertEqual(st_pending["finish"]["accepted_head"], head_sha_val)
        self.assertEqual(st_pending["finish"]["merged_commit"], main_final)
        self.assertIs(st_pending["finish"]["replayed"], True)
        self.assertEqual(st_pending["finish"]["cleanup_pending"], ["scratch.localtmp"])

        # Remove leftover and run delayed `finish cleanup` -> deletes replayed branch cleanly!
        leftover.unlink()
        clean = json.loads(run_cli(["finish", "cleanup", "ff-multi", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(clean["cleanup_pending"], [])
        self.assertTrue(clean["deleted_branch"])
        self.assertEqual(_worktree_paths(self.repo), [self.repo.resolve()])
        self.assertFalse(tree.exists())
        self.assertNotIn("runweld/ff-multi", git_run(["branch", "--list"], cwd=self.repo))

        chk = json.loads(run_cli(["finish", "report", "check", "ff-multi", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertTrue(chk["valid"], chk)
        rep_md = (tdir / "report.md").read_text(encoding="utf-8")
        self.assertIn(f"- **Accepted HEAD:** `{head_sha_val}`", rep_md)
        self.assertIn(f"- **Merged HEAD:** `{main_final}`", rep_md)
        self.assertIn("- **Replayed:** `true`", rep_md)

    def test_ff_only_conflict_blocks_before_review_notifies_and_recovers_after_sync(self) -> None:
        tree2, _tdir2, _sha2 = _start_and_build_to_review(
            self.repo,
            self.sdir,
            "task-conflict",
            finish_how="ff-only",
            file_rel="shared.txt",
            file_content="line1-task\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
        )
        # Main advances with a conflicting edit to shared.txt.
        _seed_file(
            self.repo,
            "shared.txt",
            "line1-main\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            "feat: conflicting main edit",
        )

        # Task enters autonomous drive_task in review -> MUST block BEFORE running checks/reviewer/verifier!
        tref2 = resolve_task_ref(task_id="task-conflict", project_slug="app", factory_name="work")
        orch = TaskOrchestrator()
        tree2_head_before = git_run(["rev-parse", "HEAD"], cwd=tree2)
        main_head_before = git_run(["rev-parse", "main"], cwd=self.repo)

        res = asyncio.run(orch.drive_task(tref2))
        self.assertEqual(res["outcome"], "waiting_human")
        self.assertEqual(res["checkpoint"], "branch-divergence")
        self.assertIn("ff-only", res["reason"])
        self.assertIn("shared.txt", res["reason"])

        # Zero checks / reviewer / verifier attempts were launched.
        review_attempts = [a for a in db.list_attempts(tref2.pk) if a["stage"] in ("review", "judge")]
        self.assertEqual(review_attempts, [])

        # Durable operator notification queued cleanly.
        ndir = notifications_dir(tref2)
        notices = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(ndir.glob("*.json"))] if ndir.is_dir() else []
        self.assertTrue(notices, "expected durable operator notification for divergence blocker")
        self.assertTrue(any("shared.txt" in n.get("cause", "") for n in notices), notices)

        # Neither main nor task worktree was mutated or auto-rebased.
        self.assertEqual(git_run(["rev-parse", "HEAD"], cwd=tree2), tree2_head_before)
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_head_before)

        # `runweld next` surfaces the branch-divergence blocker clearly.
        nxt = json.loads(run_cli(["next", "task-conflict", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertTrue(any(a.get("checkpoint") == "branch-divergence" for a in nxt["actions"]), nxt["actions"])

        # Structured blocker persisted with conflict file list.
        st2 = load_state(tref2)
        div = st2["build_blocker"]["divergence"]
        self.assertEqual(div["target_ahead_count"], 1)
        self.assertEqual(div["conflict_files"], ["shared.txt"])
        self.assertTrue(div["has_conflicts"])
        self.assertTrue(div["blocks"])

        # Re-running without syncing stays paused.
        res_again = asyncio.run(orch.drive_task(tref2))
        self.assertEqual(res_again["outcome"], "waiting_human")
        self.assertEqual(res_again["checkpoint"], "branch-divergence")

        # Opening a conflict sync round from review is allowed and clears the branch_diverged blocker.
        rnd = json.loads(
            run_cli(
                ["build", "round", "start", "task-conflict", "--conflict", "Sync with main", "--json"],
                cwd=self.repo,
                state_dir=self.sdir,
                check=True,
            ).stdout
        )
        self.assertEqual(rnd["kind"], "conflict")
        st2_round = load_state(tref2)
        self.assertEqual(st2_round["stage"], "build")
        self.assertIsNone(st2_round.get("build_blocker"))

    def test_ff_only_finish_apply_aborts_on_conflict_merge_commit_and_empty_replay(self) -> None:
        # 1. Conflicting post-acceptance main advance refuses cleanly and preserves acceptance binding.
        tree_cf, _tdir_cf, sha_cf = _start_and_build_to_review(
            self.repo,
            self.sdir,
            "ff-conflict",
            finish_how="ff-only",
            file_rel="shared.txt",
            file_content="line1-ff-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
        )
        _advance_review_to_finish(tree_cf, self.sdir, head_sha_val=sha_cf, finish_how="ff-only", change_desc="Edited shared.txt")
        main_after_cf = _seed_file(
            self.repo,
            "shared.txt",
            "line1-main-ff-conflict\nline2\nline3\nline4\nline5\nline6\nline7\nline8\n",
            "feat: conflicting main edit after acceptance",
        )

        bad_cf = run_cli(["finish", "apply", "ff-conflict"], cwd=self.repo, state_dir=self.sdir)
        self.assertNotEqual(bad_cf.returncode, 0)
        self.assertIn("branch-diverged", bad_cf.stderr)
        self.assertIn("shared.txt", bad_cf.stderr)
        self.assertIn("build round start ff-conflict --conflict", bad_cf.stderr)

        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_after_cf)
        self.assertEqual(git_run(["status", "--porcelain"], cwd=self.repo), "")
        self.assertEqual(git_run(["status", "--porcelain"], cwd=tree_cf), "")
        self.assertEqual(sorted(_worktree_paths(self.repo)), sorted([self.repo.resolve(), tree_cf.resolve()]))

        tref_cf = resolve_task_ref(task_id="ff-conflict", project_slug="app", factory_name="work")
        st_cf = load_state(tref_cf)
        self.assertEqual(st_cf["status"], "active")
        self.assertEqual(st_cf["stage"], "finish")
        self.assertEqual(st_cf["human_gate"]["acceptance"]["head"], sha_cf)

        # Modifying worktree without re-accepting is still rejected by acceptance binding.
        _seed_file(tree_cf, "src/unaccepted.py", "U = 1\n", "chore: unaccepted commit")
        stale_acc = run_cli(["finish", "apply", "ff-conflict"], cwd=self.repo, state_dir=self.sdir)
        self.assertNotEqual(stale_acc.returncode, 0)
        self.assertIn("acceptance-stale", stale_acc.stderr)
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_after_cf)

        # 2. Task branch containing a merge commit aborts replay without mutating main or leaking worktrees.
        tree_mc, _tdir_mc, _sha_mc = _start_and_build_to_review(
            self.repo,
            self.sdir,
            "ff-merge-commit",
            finish_how="ff-only",
            file_rel="src/mc_base.py",
            file_content="MC = 1\n",
        )
        # Create a side branch from task's base and merge it with --no-ff into the task branch before review completion.
        task_branch_mc = git_run(["rev-parse", "--abbrev-ref", "HEAD"], cwd=tree_mc)
        git_run(["checkout", "-b", "side-mc", "HEAD~1"], cwd=tree_mc)
        _seed_file(tree_mc, "src/mc_side.py", "SIDE = 1\n", "feat: side branch commit")
        git_run(["checkout", task_branch_mc], cwd=tree_mc)
        git_run(["merge", "--no-ff", "side-mc", "-m", "Merge side-mc"], cwd=tree_mc)
        git_run(["branch", "-d", "side-mc"], cwd=tree_mc)
        mc_head = git_run(["rev-parse", "HEAD"], cwd=tree_mc)

        _advance_review_to_finish(tree_mc, self.sdir, head_sha_val=mc_head, finish_how="ff-only", change_desc="Merged side branch")
        main_after_mc = _seed_file(self.repo, "src/unrelated_mc.py", "UMC = 1\n", "feat: unrelated advance for mc")

        bad_mc = run_cli(["finish", "apply", "ff-merge-commit"], cwd=self.repo, state_dir=self.sdir)
        self.assertNotEqual(bad_mc.returncode, 0)
        self.assertIn("merge-conflict", bad_mc.stderr)
        self.assertIn("merge commit", bad_mc.stderr)
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_after_mc)
        self.assertEqual(git_run(["status", "--porcelain"], cwd=self.repo), "")
        self.assertFalse(any("runweld-replay-" in str(p) for p in _worktree_paths(self.repo)))

        tref_mc = resolve_task_ref(task_id="ff-merge-commit", project_slug="app", factory_name="work")
        st_mc = load_state(tref_mc)
        self.assertEqual(st_mc["status"], "active")
        self.assertEqual(st_mc["stage"], "finish")
        self.assertEqual(st_mc["human_gate"]["acceptance"]["head"], mc_head)

        # 3. Commit that becomes empty on fresh main aborts replay cleanly without mutating main.
        tree_emp, _tdir_emp, sha_emp = _start_and_build_to_review(
            self.repo,
            self.sdir,
            "ff-empty",
            finish_how="ff-only",
            file_rel="src/identical.py",
            file_content="IDENTICAL = 1\n",
        )
        _advance_review_to_finish(tree_emp, self.sdir, head_sha_val=sha_emp, finish_how="ff-only", change_desc="Added identical.py")
        main_after_emp = _seed_file(self.repo, "src/identical.py", "IDENTICAL = 1\n", "feat: same change landed on main")

        bad_emp = run_cli(["finish", "apply", "ff-empty"], cwd=self.repo, state_dir=self.sdir)
        self.assertNotEqual(bad_emp.returncode, 0)
        self.assertIn("merge-conflict", bad_emp.stderr)
        self.assertIn("empty", bad_emp.stderr)
        self.assertEqual(git_run(["rev-parse", "main"], cwd=self.repo), main_after_emp)
        self.assertEqual(git_run(["status", "--porcelain"], cwd=self.repo), "")
        self.assertFalse(any("runweld-replay-" in str(p) for p in _worktree_paths(self.repo)))

        tref_emp = resolve_task_ref(task_id="ff-empty", project_slug="app", factory_name="work")
        st_emp = load_state(tref_emp)
        self.assertEqual(st_emp["status"], "active")
        self.assertEqual(st_emp["stage"], "finish")
        self.assertEqual(st_emp["human_gate"]["acceptance"]["head"], sha_emp)

    def test_no_ff_and_merge_request_allow_clean_advance_with_warning_and_block_on_conflict(self) -> None:
        # 1. no-ff with non-conflicting main advance -> merges cleanly and reports warning.
        tree_ok, _tdir_ok, sha_ok = _start_and_build_to_review(
            self.repo, self.sdir, "noff-ok", finish_how="no-ff", file_rel="src/noff_ok.py", file_content="OK = 1\n"
        )
        _advance_review_to_finish(tree_ok, self.sdir, head_sha_val=sha_ok, finish_how="no-ff", change_desc="Added src/noff_ok.py")
        _seed_file(self.repo, "src/unrelated.py", "U = 1\n", "feat: unrelated main commit")

        ok_res = json.loads(run_cli(["finish", "apply", "noff-ok", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertEqual(ok_res["status"], "merged")
        self.assertEqual(ok_res["accepted_head"], sha_ok)
        self.assertFalse(ok_res["replayed"])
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
        tree_mr, tdir_mr, sha_mr = _start_and_build_to_review(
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
        tref_mr = resolve_task_ref(task_id="mr-ok", project_slug="app", factory_name="work")
        st_mr = load_state(tref_mr)
        self.assertEqual(st_mr["finish"]["accepted_head"], sha_mr)
        self.assertIs(st_mr["finish"]["replayed"], False)
        fr_mr = json.loads((tdir_mr / "final-report.json").read_text(encoding="utf-8"))
        self.assertEqual(fr_mr["recorded_facts"]["integration"]["accepted_head"], sha_mr)
        self.assertIs(fr_mr["recorded_facts"]["integration"]["replayed"], False)
        chk_mr = json.loads(run_cli(["finish", "report", "check", "mr-ok", "--json"], cwd=self.repo, state_dir=self.sdir, check=True).stdout)
        self.assertTrue(chk_mr["valid"], chk_mr)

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
