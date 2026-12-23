from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from runweld.engine.runner import TaskOrchestrator
from runweld.engine.supervisor import _PYTHON_ENTRY, _check_input_stamp, _check_inputs_unchanged
from runweld.errors import RunweldError
from runweld.runners import RunResult
from runweld.state import db
from runweld.state.repos import resource_slots
from runweld.state.store import sha256_text
from runweld.workflow.workspace import run_supervised_task_setup
from v9_helpers import (
    BIN_RUNWELD,
    clean_env,
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    write_run_contract,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


@contextmanager
def fixture(*, allocate=True):
    with tempfile.TemporaryDirectory(prefix="rw-shell-work-") as path:
        tmp = Path(path).resolve()
        os.environ["RUNWELD_HC_BIN"] = str((REPO_ROOT / "test" / "cli" / "fake_hc.py").resolve())
        os.environ["RUNWELD_HERDR_BIN"] = str((REPO_ROOT / "test" / "cli" / "disabled-herdr").resolve())
        state_dir = init_state_env(tmp)
        repo = make_repo(tmp)
        fdir = onboard_repo(repo, state_dir=state_dir)
        if not allocate:
            project_config = fdir / "projects" / repo.name / "project.toml"
            project_config.write_text(project_config.read_text().replace("port = true", "port = false")
                                      .replace("data_dir = true", "data_dir = false"))
        run_cli(["task", "start", "shell", "--goal", "Cover shell work"], cwd=repo, state_dir=state_dir, check=True)
        project = db.get_project_by_key("work", "project")
        ref, _ = db.get_task(project.id, "shell")
        yield tmp, state_dir, ref


class ShellWork(unittest.TestCase):
    def test_ready_checks_wait_in_order_before_attempts_start(self):
        """build#fifo-admission"""
        with fixture() as (tmp, _, ref):
            head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
            starts = tmp / "starts"
            release = tmp / "release"
            commands = [
                f"echo {number} >> {shlex.quote(str(starts))}; "
                f"while test ! -f {shlex.quote(str(release))}; do sleep 0.02; done"
                for number in (1, 2, 3)
            ]
            with db.mutate_task_state(ref.pk) as state:
                state["stage"] = "review"
                state["review"]["cycles"] = [{"id": 1, "fixes": [], "checks": []}]
                state["run"]["checks"]["required"] = commands
            orch = TaskOrchestrator(owner_kind="cli")
            self.assertTrue(db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))[0])

            async def exercise():
                state = db.load_task_state(ref.pk)
                cancel = asyncio.Event()
                work = [asyncio.create_task(orch._run_shell_check(
                    ref, state, cycle_id=1, cmd_str=cmd, cur_head=head, cancel_event=cancel,
                )) for cmd in commands]
                try:
                    async with asyncio.timeout(5):
                        while not starts.exists():
                            await asyncio.sleep(0.02)
                    self.assertEqual(len(db.list_attempts(ref.pk)), 1, "waiting checks already created attempts")
                    self.assertEqual(starts.read_text().splitlines(), ["1"])
                finally:
                    release.touch()
                    await asyncio.wait_for(asyncio.gather(*work), timeout=10)
                self.assertEqual(starts.read_text().splitlines(), ["1", "2", "3"])

            try:
                asyncio.run(exercise())
            finally:
                db.release_task_lease(ref.pk, owner_pid=os.getpid())

    def test_background_child_keeps_check_slot_until_exit(self):
        """build#fifo-admission"""
        with fixture() as (tmp, _, ref):
            from runweld.state.repos.resource_slots import slot_snapshot

            head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
            release, finished, next_started = (tmp / name for name in ("release", "finished", "next"))
            first = f"(while test ! -f {shlex.quote(str(release))}; do sleep 0.05; done; touch {shlex.quote(str(finished))}) &"
            second = f"test -f {shlex.quote(str(finished))} && touch {shlex.quote(str(next_started))}"
            with db.mutate_task_state(ref.pk) as state:
                state["stage"] = "review"
                state["review"]["cycles"] = [{"id": 1, "fixes": [], "checks": []}]
                state["run"]["checks"]["required"] = [first, second]
            orch = TaskOrchestrator(owner_kind="cli")
            self.assertTrue(db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))[0])

            async def exercise():
                state = db.load_task_state(ref.pk)
                cancel = asyncio.Event()
                work = [asyncio.create_task(orch._run_shell_check(
                    ref, state, cycle_id=1, cmd_str=cmd, cur_head=head, cancel_event=cancel,
                )) for cmd in (first, second)]
                try:
                    async with asyncio.timeout(5):
                        while not any(a["status"] == "done" for a in db.list_attempts(ref.pk)):
                            await asyncio.sleep(0.02)
                    self.assertEqual(slot_snapshot()["checks"], {"running": 1, "queued": 1, "limit": 1})
                finally:
                    release.touch()
                    await asyncio.wait_for(asyncio.gather(*work), timeout=10)
                self.assertTrue(next_started.exists(), "the CLI check queue did not advance after confirmed exit")

            try:
                asyncio.run(exercise())
            finally:
                db.release_task_lease(ref.pk, owner_pid=os.getpid())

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

    def test_stop_reaps_held_check_with_exited_leader_and_resistant_child(self):
        """build#fifo-admission"""
        with fixture() as (tmp, _, ref):
            with db.mutate_task_state(ref.pk) as state:
                state["stage"] = "review"
                state["review"]["cycles"] = [{"id": 1, "fixes": [], "checks": []}]
            head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
            path = tmp / "child-pid"
            child_code = (
                "import os, pathlib, signal, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"marker = pathlib.Path({str(path)!r})\n"
                "marker.with_suffix('.tmp').write_text(str(os.getpid()))\n"
                "marker.with_suffix('.tmp').replace(marker)\n"
                "time.sleep(30)\n"
            )
            cmd = f"{shlex.quote(sys.executable)} -c {shlex.quote(child_code)} &"
            self.assertTrue(db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))[0])
            _, attempt = resource_slots.admit(
                ref.pk, kind="checks", stage="review", role="checks", subkey="check", request_id="",
                owner_pid=os.getpid(), owner_start_token=db.process_start_token(os.getpid()),
                reserve=lambda: db.insert_attempt(ref.pk, stage="review", subkey="check", role="checks",
                                                  provider="shell", status="running", owner_pid=os.getpid()),
            )
            helper = subprocess.Popen([*_PYTHON_ENTRY, "check", str(attempt["id"]), cmd, head],
                                      cwd=ref.worktree, start_new_session=True)
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and (not path.is_file() or db.pid_matches(helper.pid)):
                    time.sleep(0.02)
                self.assertTrue(path.is_file(), "the check descendant never started")
                child_pid = int(path.read_text())
                self.assertTrue(db.pid_matches(child_pid))
                self.assertFalse(db.pid_matches(helper.pid), "the check helper has not exited")
                self.assertEqual(db.list_attempts(ref.pk)[0]["status"], "done")
                self.assertEqual(resource_slots.slot_snapshot()["checks"]["running"], 1)
                stop = db.stop_task_processes(ref.pk, kill_grace_seconds=0.2)
                self.assertFalse(db.pid_matches(child_pid), f"the descendant survived stop: {stop}")
                self.assertEqual(stop["still_alive"], [])
                self.assertEqual(resource_slots.slot_snapshot()["checks"]["running"], 0)
            finally:
                try:
                    os.killpg(helper.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                helper.wait(timeout=5)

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

    def test_confirmed_lost_check_retries_once(self):
        """build#fifo-admission"""
        with fixture() as (tmp, _, ref):
            gate = shlex.quote(str(tmp / "first-check-started"))
            run = self.check_runner(ref, f"if test ! -f {gate}; then touch {gate}; kill -KILL 0; fi")
            try:
                result = run()
            except RunweldError as exc:
                self.fail(f"a confirmed lost check was never recovered: {exc}")
            self.assertEqual(result["exit"], 0)
            self.assertEqual([row["status"] for row in db.list_attempts(ref.pk)], ["stopped", "done"])
            always_lost = self.check_runner(ref, "kill -KILL 0")
            with self.assertRaises(RunweldError):
                always_lost()
            self.assertEqual(
                [row["status"] for row in db.list_attempts(ref.pk)[2:]], ["stopped", "stopped"],
                "a second confirmed loss must end automatic retry",
            )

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

    def test_ignored_pycache_created_during_required_check_passes(self):
        """run#mandatory-checks"""
        for ignore_rule in ("__pycache__/\n", "*.pyc\n"):
            with self.subTest(ignore_rule=ignore_rule.strip()), fixture() as (_, _, ref):
                (ref.worktree / ".gitignore").write_text(ignore_rule, encoding="utf-8")
                (ref.worktree / "test" / "cli").mkdir(parents=True)
                (ref.worktree / "test" / "cli" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
                git_run(["add", ".gitignore", "test/cli/mod.py"], cwd=ref.worktree)
                git_run(["commit", "-m", "add gitignore and test/cli/mod.py"], cwd=ref.worktree)
                with patch.dict(os.environ, {"GIT_DIR": "/nonexistent/git-dir"}):
                    stamp = _check_input_stamp(ref.worktree)
                    self.assertIn(ref.worktree / "test" / "cli" / "mod.py", stamp.files)
                run = self.check_runner(
                    ref,
                    "mkdir -p test/cli/__pycache__ && printf 'bc' > test/cli/__pycache__/mod.cpython-314.pyc",
                )
                self.assertEqual(run()["exit"], 0)
                self.assertTrue((ref.worktree / "test" / "cli" / "__pycache__" / "mod.cpython-314.pyc").is_file())
                checks = db.load_task_state(ref.pk)["review"]["cycles"][0]["checks"]
                self.assertEqual(len(checks), 1)
                self.assertEqual(checks[0]["exit_code"], 0)

    def test_root_ignored_file_and_concurrent_checks_with_pycache_pass(self):
        """run#mandatory-checks"""
        with fixture() as (tmp, state_dir, ref):
            (ref.worktree / ".gitignore").write_text(".coverage\n__pycache__/\n", encoding="utf-8")
            (ref.worktree / "sub").mkdir()
            (ref.worktree / "sub" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            git_run(["add", ".gitignore", "sub/mod.py"], cwd=ref.worktree)
            git_run(["commit", "-m", "add gitignore and sub/mod.py"], cwd=ref.worktree)

            # Creating a root ignored file passes.
            self.assertEqual(self.check_runner(ref, "printf 'v1' > .coverage")()["exit"], 0)
            self.assertTrue((ref.worktree / ".coverage").is_file())

            # Replacing an existing root ignored file (unlink + recreate) passes,
            # even when Linux ext4 reuses the freed inode and omits st_birthtime.
            self.assertEqual(self.check_runner(ref, "rm .coverage && printf 'v2' > .coverage")()["exit"], 0)
            self.assertEqual((ref.worktree / ".coverage").read_text(encoding="utf-8"), "v2")

            cov_path = ref.worktree / ".coverage"
            orig_lstat = Path.lstat

            class _Ext4Stat:
                def __init__(self, st, *, ino, ctime_ns, mtime_ns):
                    self.st_ino = ino
                    self.st_mode = st.st_mode
                    self.st_ctime_ns = ctime_ns
                    self.st_mtime_ns = mtime_ns

            real_dir = orig_lstat(ref.worktree)
            real_cov = orig_lstat(cov_path)
            fake_cov_ino = 999999

            def _lstat_before(p):
                if p == ref.worktree:
                    return _Ext4Stat(real_dir, ino=real_dir.st_ino, ctime_ns=100, mtime_ns=100)
                if p == cov_path:
                    return _Ext4Stat(real_cov, ino=fake_cov_ino, ctime_ns=100, mtime_ns=100)
                return orig_lstat(p)

            def _lstat_after_recreate(p):
                if p == ref.worktree:
                    return _Ext4Stat(real_dir, ino=real_dir.st_ino, ctime_ns=200, mtime_ns=200)
                if p == cov_path:
                    return _Ext4Stat(real_cov, ino=fake_cov_ino, ctime_ns=200, mtime_ns=200)
                return orig_lstat(p)

            def _lstat_after_untouched_cov(p):
                if p == ref.worktree:
                    return _Ext4Stat(real_dir, ino=real_dir.st_ino, ctime_ns=200, mtime_ns=200)
                if p == cov_path:
                    return _Ext4Stat(real_cov, ino=fake_cov_ino, ctime_ns=100, mtime_ns=100)
                return orig_lstat(p)

            with patch.object(Path, "lstat", _lstat_before):
                stamp_before = _check_input_stamp(ref.worktree)
            with patch.object(Path, "lstat", _lstat_after_recreate):
                stamp_after_recreate = _check_input_stamp(ref.worktree)
            with patch.object(Path, "lstat", _lstat_after_untouched_cov):
                stamp_after_untouched = _check_input_stamp(ref.worktree)
            self.assertTrue(_check_inputs_unchanged(stamp_before, stamp_after_recreate))
            self.assertFalse(_check_inputs_unchanged(stamp_before, stamp_after_untouched))

            # Two concurrent required checks where one creates sub/__pycache__/ both pass.
            (state_dir / "local").mkdir(exist_ok=True)
            (state_dir / "local" / "resources.toml").write_text("[slots]\nchecks = 2\n")
            head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
            reader_started = shlex.quote(str(tmp / "reader-started"))
            writer_done = shlex.quote(str(tmp / "writer-done"))
            cmd_writer = (
                f"while test ! -f {reader_started}; do sleep 0.02; done; "
                f"mkdir -p sub/__pycache__ && printf 'bc' > sub/__pycache__/mod.cpython-314.pyc && touch {writer_done}"
            )
            cmd_reader = f"touch {reader_started}; while test ! -f {writer_done}; do sleep 0.02; done"
            with db.mutate_task_state(ref.pk) as state:
                state["stage"] = "review"
                state["review"]["cycles"] = [{"id": 1, "fixes": [], "checks": []}]
                state["run"]["checks"]["full"] = [cmd_writer, cmd_reader]
                state["run"]["checks"]["required"] = [cmd_writer, cmd_reader]

            orch = TaskOrchestrator(owner_kind="cli")
            ok, _ = db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))
            self.assertTrue(ok)

            async def run_both():
                st = db.load_task_state(ref.pk)
                cancel = asyncio.Event()
                return await asyncio.gather(
                    orch._run_shell_check(ref, st, cycle_id=1, cmd_str=cmd_writer, cur_head=head, cancel_event=cancel),
                    orch._run_shell_check(ref, st, cycle_id=1, cmd_str=cmd_reader, cur_head=head, cancel_event=cancel),
                )

            try:
                results = asyncio.run(run_both())
            finally:
                db.release_task_lease(ref.pk, owner_pid=os.getpid())

            self.assertEqual([r["exit"] for r in results], [0, 0])
            self.assertTrue((ref.worktree / "sub" / "__pycache__" / "mod.cpython-314.pyc").is_file())
            checks = db.load_task_state(ref.pk)["review"]["cycles"][0]["checks"]
            self.assertEqual({c["cmd"] for c in checks}, {cmd_writer, cmd_reader})
            self.assertTrue(all(c["exit_code"] == 0 for c in checks))

    def test_tamper_detection_rejects_transient_non_ignored_file_with_existing_pycache(self):
        """run#mandatory-checks"""
        with fixture() as (tmp, _, ref):
            (ref.worktree / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
            (ref.worktree / "sub").mkdir()
            (ref.worktree / "sub" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            git_run(["add", ".gitignore", "sub/mod.py"], cwd=ref.worktree)
            git_run(["commit", "-m", "add gitignore and sub/mod.py"], cwd=ref.worktree)
            (ref.worktree / "sub" / "__pycache__").mkdir()
            (ref.worktree / "sub" / "__pycache__" / "existing.pyc").write_bytes(b"bc")

            evidence = shlex.quote(str(tmp / "executed"))
            run = self.check_runner(ref, f"touch {evidence}; touch sub/flag; test -f sub/flag; rm sub/flag")
            with self.assertRaisesRegex(RunweldError, "Worktree inputs changed"):
                run()
            self.assertTrue((tmp / "executed").is_file())
            self.assertEqual(db.load_task_state(ref.pk)["review"]["cycles"][0]["checks"], [])

    def test_tamper_detection_rejects_transient_tracked_edit_even_with_new_pycache(self):
        """run#mandatory-checks"""
        with fixture() as (tmp, _, ref):
            (ref.worktree / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
            (ref.worktree / "sub").mkdir()
            (ref.worktree / "sub" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
            git_run(["add", ".gitignore", "sub/mod.py"], cwd=ref.worktree)
            git_run(["commit", "-m", "add gitignore and sub/mod.py"], cwd=ref.worktree)

            backup = shlex.quote(str(tmp / "mod.py.orig"))
            cmd = (
                f"mkdir -p sub/__pycache__ && printf 'bc' > sub/__pycache__/mod.cpython-314.pyc && "
                f"cp sub/mod.py {backup} && printf 'VALUE = 2\\n' > sub/mod.py && cp {backup} sub/mod.py"
            )
            run = self.check_runner(ref, cmd)
            with self.assertRaisesRegex(RunweldError, "Worktree inputs changed"):
                run()
            self.assertEqual((ref.worktree / "sub" / "mod.py").read_text(encoding="utf-8"), "VALUE = 1\n")
            self.assertEqual(db.load_task_state(ref.pk)["review"]["cycles"][0]["checks"], [])

    def test_tamper_detection_rejects_non_ignored_empty_directory(self):
        """run#mandatory-checks"""
        with fixture() as (_, _, ref):
            (ref.worktree / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
            git_run(["add", ".gitignore"], cwd=ref.worktree)
            git_run(["commit", "-m", "add gitignore"], cwd=ref.worktree)

            run = self.check_runner(ref, "mkdir stray_dir")
            with self.assertRaisesRegex(RunweldError, "Worktree inputs changed"):
                run()
            self.assertTrue((ref.worktree / "stray_dir").is_dir())
            self.assertEqual(db.load_task_state(ref.pk)["review"]["cycles"][0]["checks"], [])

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

    def test_worker_environment_uses_enabled_draft_allocations(self):
        """run#port-and-data-dir"""
        with fixture(allocate=False) as (tmp, sdir, ref):
            draft = ref.task_dir / "run.toml"
            original = draft.read_text()
            initial = db.load_task_state(ref.pk)
            draft.write_text(original.replace("port = false", "port = true").replace("data_dir = false", "data_dir = true"))
            setup = json.loads(run_cli(["task", "setup", "--json"], cwd=ref.worktree, state_dir=sdir, check=True).stdout)
            provider = tmp / "fake-codex"
            observed = tmp / "observed"
            provider.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "sys.stdin.read()\n"
                "keys = ('RUNWELD_PORT', 'RUNWELD_DATA_DIR')\n"
                f"with open({str(observed)!r}, 'a') as out:\n"
                "    print(json.dumps({k: os.environ[k] for k in keys if k in os.environ}), file=out)\n"
                "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'finished'}}))\n"
            )
            provider.chmod(0o700)
            orch = TaskOrchestrator(binary_overrides={"codex": str(provider)})

            def dispatch(state, role):
                _, result = asyncio.run(orch._run_agent_attempt(
                    ref, state, stage="clarify", subkey=role, role=role, prompt="Inspect the draft", result_assignment={},
                ))
                self.assertTrue(result.ok, result.error)

            with patch.dict(os.environ, {"RUNWELD_PORT": "9999", "RUNWELD_DATA_DIR": "/stale-data"}):
                dispatch(initial, "planner")
                draft.write_text(original)
                dispatch(db.load_task_state(ref.pk), "scout")
            enabled, disabled = map(json.loads, observed.read_text().splitlines())
            self.assertIsNotNone(setup["port"])
            self.assertIsNotNone(setup["data_dir"])
            self.assertEqual(enabled, {"RUNWELD_PORT": str(setup["port"]), "RUNWELD_DATA_DIR": setup["data_dir"]})
            self.assertEqual(disabled, {})

    def compiled_plan(self, ref, sdir):
        def cli(*args):
            return run_cli(list(args), cwd=ref.worktree, state_dir=sdir, check=True).stdout

        complete_clarify(result="Exercise task setup.", cwd=ref.worktree, state_dir=sdir)
        cli("prototype", "skip", "--by", "Fixture", "--words", "skip")
        (ref.task_dir / "plan.md").write_text("# Setup\n\n## Phases\n\n### Phase 1: Work\n"
                                             "Territory: src/\nWaits: none\n\n## Done\n\n1. Works — you check\n")
        (ref.task_dir / "summary.md").write_text("Exercise setup changes before approval.\n")
        write_run_contract(ref.task_dir, phase_checks={1: ["test -f src/app.py"]})
        cli("plan", "compile")
        return cli

    def approval(self, cli):
        bl = json.loads(cli("plan", "baseline", "status", "--json"))["baseline"]
        env_json = json.dumps(bl["env"])
        base_sha = bl.get("base_sha") or ""
        for step in bl.get("steps") or []:
            if not step.get("needs_run"):
                continue
            st_val = "not_applicable" if not step.get("applicable", True) else "passed"
            cmd = ["plan", "baseline", "record", "--step", step["id"], "--status", st_val, "--env-json", env_json, "--json"]
            if base_sha:
                cmd.extend(["--base", base_sha])
            cli(*cmd)
        review = json.loads(cli("plan", "review", "--json"))
        return ["plan", "approve", "--revision", review["revision"], "--by", "Fixture", "--words", "approve"]

    def test_draft_and_approved_setup_share_exclusive_workspace(self):
        """planning#progressive-run-settings"""
        with fixture() as (tmp, sdir, ref):
            cli = self.compiled_plan(ref, sdir)
            exclude = Path(git_run(["rev-parse", "--path-format=absolute", "--git-path", "info/exclude"], cwd=ref.worktree))
            with exclude.open("a") as f:
                f.write("\n.env\n")
            draft = ref.task_dir / "run.toml"
            inherited = draft.read_text()
            started, release = (tmp / name for name in ("started", "release"))
            setup_script = tmp / "setup.sh"
            setup_script.write_text(
                'echo "$RUNWELD_PORT" > "$1.tmp"; mv "$1.tmp" "$1"\n'
                'while test ! -f "$2"; do sleep 0.05; done; echo "$3" > .env\n',
            )
            script = f"sh {shlex.quote(str(setup_script))} {shlex.quote(str(started))} {shlex.quote(str(release))}"
            draft.write_text(inherited.replace('setup = ""', f'setup = "{script} draft"')
                             .replace("port = true", "port = false"))

            def start_setup(*args):
                started.unlink(missing_ok=True)
                release.unlink(missing_ok=True)
                return subprocess.Popen([str(BIN_RUNWELD), *args], cwd=ref.worktree, env=clean_env(state_dir=sdir),
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

            def wait_started():
                deadline = time.monotonic() + 5
                while not started.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(started.exists(), "setup fixture was not executed")

            def finish(proc):
                release.touch()
                out, err = proc.communicate(timeout=8)
                self.assertEqual(proc.returncode, 0, out + err)

            manual = start_setup("task", "setup")
            try:
                wait_started()
                draft.write_text(inherited.replace('setup = ""', f'setup = "{script} approved"'))
                approval = self.approval(cli)
                blocked = run_cli(approval, cwd=ref.worktree, state_dir=sdir)
                self.assertNotEqual(blocked.returncode, 0, "approval overlapped draft setup")
                self.assertIn("locked", blocked.stderr)
            finally:
                finish(manual)

            cli(*approval)
            build = start_setup("build", "phase", "start", "1")
            try:
                wait_started()
                port = int(started.read_text())
                draft.write_text(draft.read_text().replace("port = true", "port = false"))
                blocked = run_cli(self.approval(cli), cwd=ref.worktree, state_dir=sdir)
                self.assertNotEqual(blocked.returncode, 0, "reapproval overlapped approved setup")
                self.assertIn("locked", blocked.stderr)
                blocked = subprocess.run(
                    [str(BIN_RUNWELD), "task", "setup"], cwd=ref.worktree, env=clean_env(state_dir=sdir),
                    capture_output=True, text=True, timeout=5,
                )
                self.assertNotEqual(blocked.returncode, 0, "manual setup overlapped approved setup")
                self.assertIn("locked", blocked.stderr)
                with db.mutate_task_state(ref.pk):
                    pass
                self.assertNotEqual(db.allocate_port_db(preferred=port, is_bindable=lambda _: True), port)
            finally:
                finish(build)

            started.unlink()
            cli("task", "setup")
            self.assertFalse(started.exists(), "successful Build setup ran again")
            alloc = db.load_task_state(ref.pk)["alloc"]
            self.assertTrue(alloc["setup_done"])
            self.assertEqual(alloc["port"], port)
            self.assertEqual(alloc["setup_files"], [".env"])
            self.assertEqual((ref.worktree / ".env").read_text(), "approved\n")
            self.assertNotEqual(db.allocate_port_db(preferred=port, is_bindable=lambda _: True), port)

    def test_reapproval_during_worker_registration_requires_fresh_dispatch(self):
        """planning#progressive-run-settings"""
        with fixture() as (_, sdir, ref):
            cli = self.compiled_plan(ref, sdir)
            cli(*self.approval(cli))
            cli("task", "setup")
            state = db.load_task_state(ref.pk)
            self.assertTrue(state["alloc"]["port"] and state["alloc"]["data_dir"])
            draft = ref.task_dir / "run.toml"
            draft.write_text(draft.read_text().replace("port = true", "port = false")
                             .replace("data_dir = true", "data_dir = false"))
            approval = self.approval(cli)
            orch = TaskOrchestrator(binary_overrides={"codex": "/usr/bin/true"})
            permit = orch._dispatch_permit
            observed = []

            def reapprove(task):
                cli(*approval)
                return permit(task)

            async def worker(_task, _attempt, req, _event):
                observed.append(req.env)
                return RunResult(ok=True)

            def dispatch(state):
                return asyncio.run(orch._run_agent_attempt(
                    ref, state, stage="build", subkey="1", role="implementer",
                    prompt="Implement the approved revision", result_assignment={},
                ))

            with patch("runweld.engine.worker.run_worker", worker):
                with patch.object(orch, "_dispatch_permit", reapprove):
                    with self.assertRaisesRegex(RunweldError, "changed while preparing the worker"):
                        dispatch(state)
                self.assertEqual(db.list_attempts(ref.pk), [])
                dispatch(db.load_task_state(ref.pk))
            self.assertEqual(len(observed), 1)
            self.assertNotIn("RUNWELD_PORT", observed[0])
            self.assertNotIn("RUNWELD_DATA_DIR", observed[0])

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


if __name__ == "__main__":
    unittest.main()
