#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PYTHONPATH="$ROOT/src:$ROOT/test/cli" python3 -B - "$@" <<'PY'
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from v9_helpers import BIN_RUNWELD, clean_env, git_run, init_state_env, make_repo, onboard_repo, run_cli
from runweld.engine.runner import TaskOrchestrator
from runweld.errors import RunweldError
from runweld.state import db
from runweld.state.store import sha256_text
from runweld.workflow.workspace import run_supervised_task_setup


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory(prefix="rw-shell-work-") as path:
        tmp = Path(path).resolve()
        os.environ["RUNWELD_HC_BIN"] = str(Path("test/cli/fake_hc.py").resolve())
        os.environ["RUNWELD_HERDR_BIN"] = str(Path("test/cli/disabled-herdr").resolve())
        state_dir = init_state_env(tmp)
        repo = make_repo(tmp)
        onboard_repo(repo, state_dir=state_dir)
        run_cli(["task", "start", "shell", "--goal", "Cover shell work"], cwd=repo, state_dir=state_dir, check=True)
        project = db.get_project_by_key("work", "project")
        ref, _ = db.get_task(project.id, "shell")
        yield tmp, state_dir, ref


class ShellWork(unittest.TestCase):
    def check_runner(self, ref, cmd, *, owner_kind="cli"):
        head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
        with db.mutate_task_state(ref.pk) as state:
            state["stage"] = "review"
            state["review"]["cycles"] = [{"id": 1, "fixes": [], "checks": []}]
            state["run"]["checks"]["required"] = [cmd]

        def run():
            orch = TaskOrchestrator(owner_kind=owner_kind)
            ok, _ = db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))
            self.assertTrue(ok)
            try:
                return asyncio.run(orch._run_shell_check(
                    ref, db.load_task_state(ref.pk), cycle_id=1, cmd_str=cmd, cur_head=head, cancel_event=asyncio.Event(),
                ))
            finally:
                db.release_task_lease(ref.pk, owner_pid=os.getpid())

        return run

    def test_paused_daemon_does_not_dispatch_a_new_check(self):
        """build#live-process-recovery"""
        with fixture() as (tmp, _, ref):
            marker = tmp / "check-ran"
            run = self.check_runner(ref, f"touch {shlex.quote(str(marker))}", owner_kind="supervisor")
            try:
                run()
            except asyncio.CancelledError:
                pass
            self.assertFalse(marker.exists(), "a new check ran without daemon dispatch permission")
            self.assertEqual(db.list_attempts(ref.pk), [], "a paused check left a new reservation")

    def test_dirty_run_cannot_supply_a_clean_pass(self):
        """run#mandatory-checks and build#recovery-evidence"""
        with fixture() as (tmp, _, ref):
            run = self.check_runner(ref, "test -f flag")
            flag = ref.worktree / "flag"
            flag.touch()
            with self.assertRaises(RunweldError):
                run()
            flag.unlink()
            self.assertNotEqual(run()["exit"], 0, "a pass on the dirty tree was reused")

    def test_legacy_pass_with_no_clean_input_evidence_is_rechecked(self):
        """build#recovery-evidence"""
        with fixture() as (_, _, ref):
            cmd = "test -f missing"
            run = self.check_runner(ref, cmd)
            head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
            key = sha256_text(f"{head}\0{cmd}")
            legacy = db.insert_attempt(ref.pk, stage="review", subkey=f"check-v11-1-{key}", role="checks", provider="shell")
            db.finish_attempt(legacy["id"], status="done", result_json={"head": head, "cmd": cmd, "exit_code": 0})
            self.assertNotEqual(run()["exit"], 0)

    def test_transient_change_during_check_cannot_record_a_pass(self):
        """run#mandatory-checks"""
        with fixture() as (tmp, _, ref):
            evidence = shlex.quote(str(tmp / "executed"))
            run = self.check_runner(ref, f"touch {evidence}; touch flag; test -f flag; rm flag")
            try:
                run()
            except RunweldError:
                pass
            self.assertTrue((tmp / "executed").is_file(), "the actual command must run")
            self.assertEqual(db.load_task_state(ref.pk)["review"]["cycles"][0]["checks"], [],
                             "a check recorded green on inputs that changed and returned to clean")

    def test_cached_result_is_applied_once_after_recovery(self):
        """build#attempt-result"""
        with fixture() as (tmp, _, ref):
            log = tmp / "executed"
            run = self.check_runner(ref, f"echo ran >> {shlex.quote(str(log))}")
            with db.transaction() as conn:
                conn.execute("""
                    CREATE TRIGGER simulate_failed_application BEFORE UPDATE OF applied_at ON task_attempts
                    BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END
                """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated interruption"):
                run()
            self.assertEqual(db.load_task_state(ref.pk)["review"]["cycles"][0]["checks"], [])
            self.assertFalse(db.list_attempts(ref.pk)[0]["applied_at"])
            with db.transaction() as conn:
                conn.execute("DROP TRIGGER simulate_failed_application")
            flag = ref.worktree / "dirty-on-replay"
            flag.touch()
            with self.assertRaisesRegex(RunweldError, "uncommitted changes"):
                run()
            flag.unlink()
            self.assertEqual(run()["exit"], 0)
            self.assertEqual(run()["exit"], 0)
            state = db.load_task_state(ref.pk)
            self.assertEqual(log.read_text().splitlines(), ["ran"])
            self.assertEqual(len(state["review"]["cycles"][0]["checks"]), 1, "recovery appended duplicate check evidence")
            self.assertEqual(sum(item["action"] == "review.checks.record" for item in state["history"]), 1)
            self.assertTrue(db.list_attempts(ref.pk)[0]["applied_at"])

    def test_supervised_setup_keeps_command_failure(self):
        """build#run-failure"""
        with fixture() as (_, _, ref):
            state = db.load_task_state(ref.pk)
            state["run"]["runtime"]["setup"] = "printf 'setup failed here\\n'; exit 7"
            ok, _ = db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))
            self.assertTrue(ok)
            try:
                with self.assertRaisesRegex(RunweldError, r"setup command exited 7:\nsetup failed here"):
                    asyncio.run(run_supervised_task_setup(ref, state, asyncio.Event()))
                self.assertFalse(state["alloc"]["setup_done"])
                self.assertIsNone(db.get_task_lease(ref.pk)["worker_pgid"])
            finally:
                db.release_task_lease(ref.pk, owner_pid=os.getpid())

    def test_dependency_copy_is_cancellable(self):
        """build#live-process-recovery"""
        with fixture() as (tmp, _, ref):
            (ref.project.checkout / "node_modules").mkdir()
            ready, release, late = (tmp / name for name in ("clone-started", "release", "late"))
            ready_arg, release_arg, late_arg = map(lambda path: shlex.quote(str(path)), (ready, release, late))
            cp = tmp / "cp"
            cp.write_text(
                "#!/bin/sh\nfor destination do :; done\n"
                f'mkdir -p "$destination"; trap "" TERM; touch {ready_arg}\n'
                f"while test ! -f {release_arg}; do sleep 0.05; done; touch {late_arg}\n",
            )
            cp.chmod(0o755)
            ok, _ = db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))
            self.assertTrue(ok)

            async def cancel_copy():
                cancel = asyncio.Event()
                setup = asyncio.create_task(run_supervised_task_setup(ref, db.load_task_state(ref.pk), cancel))
                try:
                    deadline = time.monotonic() + 5
                    while not ready.exists() and time.monotonic() < deadline:
                        await asyncio.sleep(0.05)
                    self.assertTrue(ready.exists(), "clone fixture was not executed")
                    self.assertTrue(db.get_task_lease(ref.pk)["worker_pgid"], "clone did not register its process group")
                    cancel.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(setup), timeout=2)
                    self.assertFalse((ref.worktree / "node_modules").exists())
                    self.assertFalse(late.exists())
                finally:
                    cancel.set()
                    release.touch()
                    await asyncio.gather(setup, return_exceptions=True)

            try:
                with patch.dict(os.environ, {"PATH": f"{tmp}:{os.environ['PATH']}"}):
                    asyncio.run(cancel_copy())
            finally:
                db.release_task_lease(ref.pk, owner_pid=os.getpid())

    def test_targeted_stop_cancels_setup_descendant(self):
        """build#live-process-recovery"""
        with fixture() as (tmp, state_dir, ref):
            ready, release, late = (tmp / name for name in ("started", "release", "late"))
            ready_arg, release_arg, late_arg = map(lambda path: shlex.quote(str(path)), (ready, release, late))
            with db.mutate_task_state(ref.pk) as state:
                state["stage"] = "build"
                state["run"]["runtime"]["setup"] = (
                    f"(trap '' TERM; touch {ready_arg}; "
                    f"while test ! -f {release_arg}; do sleep 0.05; done; touch {late_arg}) & wait"
                )
            run = subprocess.Popen(
                [BIN_RUNWELD, "run", "shell"], cwd=ref.worktree, env=clean_env(state_dir=state_dir),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 8
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready.exists(), "setup shell did not start")
                lease = db.get_task_lease(ref.pk)
                stopped = run_cli(["stop", "shell", "--json"], cwd=ref.worktree, state_dir=state_dir, check=True)
                self.assertFalse(json.loads(stopped.stdout).get("still_alive"))
                release.touch()
                deadline = time.monotonic() + 0.5
                while not late.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(late.exists(), "the descendant wrote after stop reported completion")
                self.assertTrue(lease["worker_pgid"] and lease["worker_start_token"])
                self.assertFalse(db.load_task_state(ref.pk)["alloc"]["setup_done"])
                self.assertEqual(db.list_attempts(ref.pk), [], "setup is not an agent attempt")
            finally:
                release.touch()
                run_cli(["stop", "shell"], cwd=ref.worktree, state_dir=state_dir)
                run_cli(["daemon", "stop"], cwd=ref.worktree, state_dir=state_dir)
                run.wait(timeout=8)


unittest.main()
PY
