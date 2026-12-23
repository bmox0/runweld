"""Behavioral engine & CLI tests for check reuse receipts, in-flight coalescing, invalidation, reports, and compact briefs."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import stat
import tempfile
import unittest
from unittest.mock import patch

from runweld.engine.runner import TaskOrchestrator
from runweld.factory.config import write_local_secrets
from runweld.state import db
from runweld.state.store import load_state, mutate_state, resolve_task_ref
from runweld.workflow.report import render_task_report
from cli_helpers import (
    DISABLED_HERDR_PATH,
    FAKE_HC_PATH,
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)


def _write_exec(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_fake_node(directory: Path, version: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    return _write_exec(
        directory / "node",
        f'import sys\nprint("{version}")\nsys.exit(0)\n',
    )


FAKE_CODEX_BRIEF_CAPTURE = r'''
import json, os, re, sys
from pathlib import Path

if "--version" in sys.argv:
    print("codex 0.175.0")
    sys.exit(0)

args = sys.argv[1:]
out_file = Path(args[args.index("-o") + 1]) if "-o" in args else None
prompt = sys.stdin.read()
tdir = Path(os.environ["RUNWELD_TASK_PATH"])

def emit(obj, sid):
    text = "```json\n" + json.dumps(obj) + "\n```"
    if out_file:
        out_file.write_text(text, encoding="utf-8")
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": text}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 10}}), flush=True)

if "# Reviewer Brief" in prompt:
    role = "reviewer"
elif "# Verify Brief" in prompt:
    role = "verifier"
elif "# Judge Brief" in prompt:
    role = "judge"
elif "# Land Brief" in prompt:
    role = "lander"
else:
    role = "other"

with (tdir / ".captured-prompts.jsonl").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"role": role, "prompt": prompt}) + "\n")

if role == "reviewer":
    reqs = list(dict.fromkeys(re.findall(r"`((?:done:\d+|spec:[^`]+))`", prompt)))
    cov = [{"req": r, "status": "deferred_to_verifier" if r.startswith("done:") else "verified", "evidence": "Checked"} for r in reqs]
    emit({"summary": "Clean review.", "findings": [], "coverage": cov}, "01rev0000-0000-7000-8000-000000000001")
elif role == "verifier":
    artifacts = tdir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    steps = []
    for step in ("setup", "action", "interaction-1", "expected", "cleanup"):
        cap = f"c1-{step}.log"
        (artifacts / cap).write_text(f"verified {step}\n", encoding="utf-8")
        steps.append({"step": step, "outcome": "passed", "capture": cap, "detail": "ok", "mock": None})
    emit({"summary": "Verified.", "results": [{"case": 1, "steps": steps, "width": None}]}, "01ver0000-0000-7000-8000-000000000001")
elif role == "judge":
    emit(
        {
            "verdict": "pass",
            "report": "All verified.",
            "predicted": "pass",
            "retro": "no",
            "engine": "codex",
            "decisions": [],
            "changes": [{"behavior": "Updated app module", "plan_ref": "Phase 1"}],
        },
        "01jdg0000-0000-7000-8000-000000000001",
    )
elif role == "lander":
    emit(
        {
            "guide": "# Review Guide\n\n- Check app module.\n",
            "commits_shaped": True,
            "history_note": None,
            "merge_message": None,
        },
        "01lnd0000-0000-7000-8000-000000000001",
    )
else:
    emit({"summary": "Done."}, "01oth0000-0000-7000-8000-000000000001")
'''


@contextmanager
def review_task_fixture(
    *,
    full_checks: list[str] | None = None,
    required_checks: list[str] | None = None,
    automated_done: bool = False,
):
    with tempfile.TemporaryDirectory(prefix="rw-check-reuse-") as raw_tmp:
        tmp = Path(raw_tmp).resolve()
        old_hc = os.environ.get("RUNWELD_HC_BIN")
        old_herdr = os.environ.get("RUNWELD_HERDR_BIN")
        old_state = os.environ.get("RUNWELD_STATE_DIR")
        os.environ["RUNWELD_HC_BIN"] = str(FAKE_HC_PATH)
        os.environ["RUNWELD_HERDR_BIN"] = str(DISABLED_HERDR_PATH)
        try:
            state_dir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=state_dir)
            started = json.loads(
                run_cli(
                    ["task", "start", "reuse-demo", "--goal", "Verify check reuse receipts", "--json"],
                    cwd=repo,
                    state_dir=state_dir,
                    check=True,
                ).stdout
            )
            tdir = Path(started["task_dir"])
            tree = Path(started["worktree"])
            complete_clarify(result="Reuse check receipts safely", cwd=tree, state_dir=state_dir)
            run_cli(
                ["prototype", "skip", "--by", "Oleg", "--words", "skip prototype"],
                cwd=tree,
                state_dir=state_dir,
                check=True,
            )
            done_line = (
                "1. App prints updated greeting after check runs."
                if automated_done
                else "1. Works — you check"
            )
            (tdir / "plan.md").write_text(
                "# Plan — reuse-demo\n\n"
                "## Phases\n\n"
                "### Phase 1: Update greeting\n"
                "Territory: src/app.py\n"
                "Waits: none\n\n"
                f"## Done\n\n{done_line}\n",
                encoding="utf-8",
            )
            (tdir / "summary.md").write_text("One phase updating src/app.py.\n", encoding="utf-8")
            verification = (
                {
                    1: {
                        "needs": [],
                        "mocks": [],
                        "setup": "Prepare app",
                        "action": "Run app",
                        "interactions": ["Check greeting"],
                        "expected": "Greeting matches",
                        "cleanup": "Clean up",
                    }
                }
                if automated_done
                else None
            )
            write_run_contract(
                tdir,
                phase_checks={1: ["test -f src/app.py"]},
                verification=verification,
            )
            run_cli(["plan", "compile"], cwd=tree, state_dir=state_dir, check=True)
            satisfy_baseline(cwd=tree, state_dir=state_dir)
            rev = json.loads(
                run_cli(["plan", "review", "--json"], cwd=tree, state_dir=state_dir, check=True).stdout
            )["revision"]
            run_cli(
                ["plan", "approve", "--revision", rev, "--by", "Oleg", "--words", "approved"],
                cwd=tree,
                state_dir=state_dir,
                check=True,
            )
            run_cli(["build", "start"], cwd=tree, state_dir=state_dir, check=True)
            run_cli(["build", "phase", "start", "1"], cwd=tree, state_dir=state_dir, check=True)
            (tree / "src" / "app.py").write_text("def greet():\n    return 'v2'\n", encoding="utf-8")
            git_run(["add", "src/app.py"], cwd=tree)
            git_run(["commit", "-m", "feat: update app"], cwd=tree)
            commit_sha = git_run(["rev-parse", "HEAD"], cwd=tree)
            run_cli(
                [
                    "build", "phase", "report", "1",
                    "--became", "Updated src/app.py",
                    "--commit", commit_sha,
                    "--check", "test -f src/app.py", "passed",
                ],
                cwd=tree,
                state_dir=state_dir,
                check=True,
            )
            run_cli(["build", "phase", "done", "1"], cwd=tree, state_dir=state_dir, check=True)
            run_cli(["review", "start"], cwd=tree, state_dir=state_dir, check=True)
            task_ref = resolve_task_ref(task_id="reuse-demo", cwd=tree)
            with mutate_state(task_ref) as st:
                st["run"]["checks"]["full"] = list(full_checks if full_checks is not None else [])
                st["run"]["checks"]["required"] = list(required_checks if required_checks is not None else [])
            yield tmp, state_dir, repo, task_ref
        finally:
            for key, old in (
                ("RUNWELD_HC_BIN", old_hc),
                ("RUNWELD_HERDR_BIN", old_herdr),
                ("RUNWELD_STATE_DIR", old_state),
            ):
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old


class TestCheckReuseBehavior(unittest.TestCase):
    def test_engine_verifier_judge_execute_once_reuse_cleanly_and_report_distinguishes(self) -> None:
        """build#check-reuse-receipts"""
        with tempfile.TemporaryDirectory(prefix="rw-counter-") as cdir:
            counter = Path(cdir).resolve() / "runs.log"
            cmd = f"echo run >> {shlex.quote(str(counter))}"
            with review_task_fixture(full_checks=[cmd], required_checks=[cmd]) as (_tmp, state_dir, _repo, task_ref):
                orch = TaskOrchestrator(owner_kind="cli")
                ok, _ = db.acquire_task_lease(task_ref.pk, owner_pid=os.getpid(), worktree_path=str(task_ref.worktree))
                self.assertTrue(ok)
                try:
                    eng_res = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="engine"))
                    ver_res = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="verifier"))
                    jdg_cli = json.loads(
                        run_cli(
                            ["review", "checks", "reuse", "reuse-demo", "--cmd", cmd, "--role", "judge", "--json"],
                            cwd=task_ref.worktree,
                            state_dir=state_dir,
                            check=True,
                        ).stdout
                    )
                finally:
                    db.release_task_lease(task_ref.pk, owner_pid=os.getpid())

                # Exact observable execution count: ONCE.
                self.assertEqual(counter.read_text(encoding="utf-8").splitlines(), ["run"])
                self.assertFalse(eng_res["reused"])
                self.assertEqual(eng_res["exit"], 0)
                self.assertTrue(eng_res["clean"])
                self.assertIsNotNone(eng_res["attempt_id"])

                self.assertTrue(ver_res["reused"])
                self.assertEqual(ver_res["exit"], 0)
                self.assertEqual(ver_res["reused_from_attempt"], eng_res["attempt_id"])
                self.assertIn("verifier", ver_res["reused_by"])

                self.assertTrue(jdg_cli["reused"])
                self.assertEqual(jdg_cli["reused_from_attempt"], eng_res["attempt_id"])
                self.assertEqual(jdg_cli["reused_by"], ["judge"])

                st = load_state(task_ref)
                checks = st["review"]["cycles"][-1]["checks"]
                self.assertEqual(len(checks), 3)
                self.assertFalse(checks[0]["reused"])
                self.assertEqual(checks[0]["reused_by"], ["verifier", "judge"])
                self.assertTrue(checks[1]["reused"])
                self.assertEqual(checks[1]["reused_by"], ["verifier"])
                self.assertTrue(checks[2]["reused"])
                self.assertEqual(checks[2]["reused_by"], ["judge"])

                # Report clearly distinguishes executed vs reused.
                report_md = render_task_report(task_ref, st)
                self.assertIn(f"[executed, attempt #{eng_res['attempt_id']}]", report_md)
                self.assertIn(f"[reused by `verifier`, from attempt #{eng_res['attempt_id']}]", report_md)
                self.assertIn(f"[reused by `judge`, from attempt #{eng_res['attempt_id']}]", report_md)

    def test_runtime_version_head_dirty_fixture_params_and_force_trigger_fresh_execution(self) -> None:
        """build#check-reuse-receipts"""
        with tempfile.TemporaryDirectory(prefix="rw-inval-") as cdir:
            base_tmp = Path(cdir).resolve()
            counter = base_tmp / "runs.log"
            cmd = f"echo run >> {shlex.quote(str(counter))}"
            node20_dir = base_tmp / "node20"
            node22_dir = base_tmp / "node22"
            _make_fake_node(node20_dir, "v20.11.0")
            _make_fake_node(node22_dir, "v22.4.0")
            orig_path = os.environ.get("PATH", "")

            with review_task_fixture(full_checks=[cmd], required_checks=[]) as (_tmp, state_dir, _repo, task_ref):
                orch = TaskOrchestrator(owner_kind="cli")
                ok, _ = db.acquire_task_lease(task_ref.pk, owner_pid=os.getpid(), worktree_path=str(task_ref.worktree))
                self.assertTrue(ok)
                try:
                    # 1. Initial run with Node v20 -> executes (#1)
                    with patch.dict(os.environ, {"PATH": f"{node20_dir}{os.pathsep}{orig_path}"}):
                        r1 = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="engine"))
                        self.assertFalse(r1["reused"])
                        self.assertEqual(len(counter.read_text().splitlines()), 1)

                        # Same state -> reused (still 1)
                        r1_reuse = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="verifier"))
                        self.assertTrue(r1_reuse["reused"])
                        self.assertEqual(len(counter.read_text().splitlines()), 1)

                        # 2. Explicit --force / reason -> fresh run (#2)
                        r_force = asyncio.run(
                            orch.run_review_check(task_ref, cmd=cmd, role="judge", force=True, reason="reproduce flake")
                        )
                        self.assertFalse(r_force["reused"])
                        self.assertEqual(len(counter.read_text().splitlines()), 2)

                        # CLI reuse with --force reports reused=False and forced_rerun
                        cli_force = json.loads(
                            run_cli(
                                [
                                    "review", "checks", "reuse", "reuse-demo",
                                    "--cmd", cmd, "--role", "reviewer", "--force", "--json",
                                ],
                                cwd=task_ref.worktree,
                                state_dir=state_dir,
                                check=True,
                            ).stdout
                        )
                        self.assertFalse(cli_force["reused"])
                        self.assertEqual(cli_force["reason"], "forced_rerun")

                        # 3. Changing fixture / params -> fresh run (#3), identical fixture/params -> reused, different params -> fresh (#4)
                        r_fix1 = asyncio.run(
                            orch.run_review_check(task_ref, cmd=cmd, role="verifier", fixture="sqlite", params={"seed": 1})
                        )
                        self.assertFalse(r_fix1["reused"])
                        self.assertEqual(len(counter.read_text().splitlines()), 3)

                        r_fix1_again = asyncio.run(
                            orch.run_review_check(task_ref, cmd=cmd, role="judge", fixture="sqlite", params={"seed": 1})
                        )
                        self.assertTrue(r_fix1_again["reused"])
                        self.assertEqual(len(counter.read_text().splitlines()), 3)

                        r_fix2 = asyncio.run(
                            orch.run_review_check(task_ref, cmd=cmd, role="judge", fixture="postgres", params={"seed": 2})
                        )
                        self.assertFalse(r_fix2["reused"])
                        self.assertEqual(len(counter.read_text().splitlines()), 4)

                    # 4. Changing Node runtime version (v20 -> v22) -> fresh run (#5)
                    with patch.dict(os.environ, {"PATH": f"{node22_dir}{os.pathsep}{orig_path}"}):
                        r_node22 = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="verifier"))
                        self.assertFalse(r_node22["reused"])
                        self.assertNotEqual(r_node22["env_digest"], r1["env_digest"])
                        self.assertEqual(len(counter.read_text().splitlines()), 5)

                        # 5. Local uncommitted edit -> dirty tree NEVER reuses clean receipt (#6), and dirty run is NEVER reused (#7)
                        (task_ref.worktree / "src" / "app.py").write_text("uncommitted edit\n", encoding="utf-8")
                        r_dirty1 = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="reviewer"))
                        self.assertFalse(r_dirty1["reused"])
                        self.assertFalse(r_dirty1["clean"])
                        self.assertEqual(len(counter.read_text().splitlines()), 6)

                        r_dirty2 = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="verifier"))
                        self.assertFalse(r_dirty2["reused"])
                        self.assertFalse(r_dirty2["clean"])
                        self.assertEqual(len(counter.read_text().splitlines()), 7)

                        # 6. Changing HEAD (commit edit) -> fresh run (#8)
                        git_run(["add", "src/app.py"], cwd=task_ref.worktree)
                        git_run(["commit", "-m", "feat: next revision"], cwd=task_ref.worktree)
                        r_new_head = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="engine"))
                        self.assertFalse(r_new_head["reused"])
                        self.assertTrue(r_new_head["clean"])
                        self.assertEqual(len(counter.read_text().splitlines()), 8)
                finally:
                    db.release_task_lease(task_ref.pk, owner_pid=os.getpid())

    def test_concurrent_identical_check_requests_coalesce_to_single_execution(self) -> None:
        """build#check-reuse-receipts"""
        with tempfile.TemporaryDirectory(prefix="rw-coalesce-") as cdir:
            base_tmp = Path(cdir).resolve()
            counter = base_tmp / "runs.log"
            started = base_tmp / "started"
            release = base_tmp / "release"
            cmd = (
                f"echo run >> {shlex.quote(str(counter))}; "
                f"touch {shlex.quote(str(started))}; "
                f"while test ! -f {shlex.quote(str(release))}; do sleep 0.02; done"
            )
            with review_task_fixture(full_checks=[cmd], required_checks=[cmd]) as (_tmp, _sdir, _repo, task_ref):
                orch = TaskOrchestrator(owner_kind="cli")
                ok, _ = db.acquire_task_lease(task_ref.pk, owner_pid=os.getpid(), worktree_path=str(task_ref.worktree))
                self.assertTrue(ok)

                async def run_concurrent() -> tuple[dict, dict, dict]:
                    t1 = asyncio.create_task(orch.run_review_check(task_ref, cmd=cmd, role="engine"))
                    t2 = asyncio.create_task(orch.run_review_check(task_ref, cmd=cmd, role="verifier"))
                    t3 = asyncio.create_task(orch.run_review_check(task_ref, cmd=cmd, role="judge"))
                    async with asyncio.timeout(5):
                        while not started.exists():
                            await asyncio.sleep(0.02)
                    # Give waiters a beat to attach before releasing the single in-flight check.
                    await asyncio.sleep(0.05)
                    release.touch()
                    r1, r2, r3 = await asyncio.wait_for(asyncio.gather(t1, t2, t3), timeout=10)
                    return r1, r2, r3

                try:
                    r1, r2, r3 = asyncio.run(run_concurrent())
                finally:
                    db.release_task_lease(task_ref.pk, owner_pid=os.getpid())

                # Exactly ONE subprocess execution occurred across all three concurrent requests.
                self.assertEqual(counter.read_text(encoding="utf-8").splitlines(), ["run"])
                shell_attempts = [a for a in db.list_attempts(task_ref.pk) if a["provider"] == "shell"]
                self.assertEqual(len(shell_attempts), 1)
                self.assertFalse(r1["reused"])
                self.assertTrue(r2["reused"] and r2["coalesced"])
                self.assertTrue(r3["reused"] and r3["coalesced"])
                self.assertEqual(r2["reused_from_attempt"], r1["attempt_id"])
                self.assertEqual(r3["reused_from_attempt"], r1["attempt_id"])

    def test_baseline_failed_interrupted_never_reuse_and_zero_secrets_persisted(self) -> None:
        """build#check-reuse-receipts"""
        secret_local = "super-secret-local-token-xyz-999"
        secret_env = "super-secret-env-token-abc-777"
        with tempfile.TemporaryDirectory(prefix="rw-neg-") as cdir:
            base_tmp = Path(cdir).resolve()
            counter = base_tmp / "runs.log"
            fail_flag = base_tmp / "should_fail"
            fail_flag.touch()
            cmd = (
                f"echo run >> {shlex.quote(str(counter))}; "
                f"if test -f {shlex.quote(str(fail_flag))}; then echo 'boom'; exit 1; fi; echo 'ok'"
            )
            with review_task_fixture(full_checks=[cmd], required_checks=[cmd]) as (_tmp, state_dir, _repo, task_ref):
                write_local_secrets(task_ref.project, env={"MY_LOCAL_SECRET": secret_local}, accounts={})
                orch = TaskOrchestrator(owner_kind="cli")
                ok, _ = db.acquire_task_lease(task_ref.pk, owner_pid=os.getpid(), worktree_path=str(task_ref.worktree))
                self.assertTrue(ok)
                try:
                    with patch.dict(os.environ, {"GLOBAL_API_SECRET": secret_env}):
                        # 1. Baseline passing preflight recorded by fixture on `base` NEVER satisfies post-build Review check!
                        cli_before = json.loads(
                            run_cli(
                                ["review", "checks", "reuse", "reuse-demo", "--cmd", cmd, "--role", "verifier", "--json"],
                                cwd=task_ref.worktree,
                                state_dir=state_dir,
                                check=True,
                            ).stdout
                        )
                        self.assertFalse(cli_before["reused"])

                        # 2. Failed (non-zero) check NEVER reuses.
                        r_fail = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="engine"))
                        self.assertEqual(r_fail["exit"], 1)
                        self.assertFalse(r_fail["reused"])
                        self.assertEqual(len(counter.read_text().splitlines()), 1)

                        # Remove fail flag and request again -> must execute fresh (failed check NOT reused!)
                        fail_flag.unlink()
                        r_pass = asyncio.run(orch.run_review_check(task_ref, cmd=cmd, role="verifier"))
                        self.assertEqual(r_pass["exit"], 0)
                        self.assertFalse(r_pass["reused"])
                        self.assertEqual(len(counter.read_text().splitlines()), 2)

                        # 3. Interrupted / stopped check record NEVER reuses.
                        with mutate_state(task_ref) as st:
                            st["review"]["cycles"][-1]["checks"].append(
                                {
                                    "cmd": "true",
                                    "exit_code": 0,
                                    "status": "stopped",
                                    "head": git_run(["rev-parse", "HEAD"], cwd=task_ref.worktree),
                                    "clean": True,
                                    "equivalence_key": r_pass["equivalence_key"],
                                    "env_digest": r_pass["env_digest"],
                                    "reused": False,
                                }
                            )
                        cli_int = json.loads(
                            run_cli(
                                ["review", "checks", "reuse", "reuse-demo", "--cmd", "true", "--role", "judge", "--json"],
                                cwd=task_ref.worktree,
                                state_dir=state_dir,
                                check=True,
                            ).stdout
                        )
                        self.assertFalse(cli_int["reused"])
                finally:
                    db.release_task_lease(task_ref.pk, owner_pid=os.getpid())

                # 4. Zero secret values persisted anywhere in state, attempts, or report.
                st_text = json.dumps(load_state(task_ref))
                att_text = json.dumps(db.list_attempts(task_ref.pk))
                rep_text = render_task_report(task_ref, load_state(task_ref))
                for secret in (secret_local, secret_env):
                    self.assertNotIn(secret, st_text)
                    self.assertNotIn(secret, att_text)
                    self.assertNotIn(secret, rep_text)

    def test_reviewer_verifier_and_judge_briefs_include_only_compact_receipts_without_log_dumps(self) -> None:
        """build#check-reuse-receipts"""
        noisy_marker = "VERBOSE_LOG_DUMP_SHOULD_NEVER_ENTER_BRIEF_987654321"
        with tempfile.TemporaryDirectory(prefix="rw-noisy-") as ndir:
            noisy_script = _write_exec(
                Path(ndir).resolve() / "run_noisy_check.py",
                f'for i in range(40):\n    print("{noisy_marker}", i)\n',
            )
            cmd = f"python3 {shlex.quote(str(noisy_script))}"
            with review_task_fixture(
                full_checks=[cmd],
                required_checks=[cmd],
                automated_done=True,
            ) as (tmp, _state_dir, _repo, task_ref):
                fake_codex = _write_exec(tmp / "fake-codex", FAKE_CODEX_BRIEF_CAPTURE)
                orch = TaskOrchestrator(owner_kind="cli", binary_overrides={"codex": str(fake_codex)})
                outcome = asyncio.run(orch.drive_task(task_ref))
                self.assertEqual(outcome["outcome"], "waiting_human")

                captured_path = task_ref.task_dir / ".captured-prompts.jsonl"
                records = [
                    json.loads(line)
                    for line in captured_path.read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                prompts_by_role = {rec["role"]: rec["prompt"] for rec in records}
                head_short = git_run(["rev-parse", "HEAD"], cwd=task_ref.worktree)[:8]

                for role in ("reviewer", "verifier", "judge"):
                    self.assertIn(role, prompts_by_role, f"missing captured brief for {role}")
                    brief = prompts_by_role[role]
                    # Ultra-compact 1-line summary + concise no-rerun instruction present.
                    self.assertIn(f"- `{cmd}` — PASSED at `{head_short}`", brief)
                    self.assertIn("log: `logs/attempt-", brief)
                    self.assertIn("Do not re-run these commands on unchanged code, environment, or fixtures", brief)
                    # Zero log dumps, zero equivalence_key/env_digest verbose metadata in brief.
                    self.assertNotIn(noisy_marker, brief)
                    self.assertNotIn("equivalence_key", brief)
                    self.assertNotIn("env_digest", brief)


if __name__ == "__main__":
    unittest.main()
