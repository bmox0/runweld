"""Behavioral tests for shell check timeout and SIGTERM process-tree cleanup."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from cli_helpers import (
    DISABLED_HERDR_PATH,
    FAKE_HC_PATH,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
)

from runweld.engine.supervisor import _PYTHON_ENTRY, run_shell_check, shell_check_result
from runweld.state import db
from runweld.state.repos import resource_slots


@contextmanager
def check_fixture():
    with tempfile.TemporaryDirectory(prefix="rw-check-cleanup-") as path:
        tmp = Path(path).resolve()
        with patch.dict(
            os.environ,
            {
                "RUNWELD_HC_BIN": str(FAKE_HC_PATH),
                "RUNWELD_HERDR_BIN": str(DISABLED_HERDR_PATH),
            },
        ):
            state_dir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, state_dir=state_dir)
            run_cli(["task", "start", "chk", "--goal", "Verify check cleanup"], cwd=repo, state_dir=state_dir, check=True)
            project = db.get_project_by_key("work", "project")
            ref, _ = db.get_task(project.id, "chk")
            with db.mutate_task_state(ref.pk) as state:
                state["stage"] = "review"
                state["review"]["cycles"] = [{"id": 1, "fixes": [], "checks": []}]
            yield tmp, state_dir, ref


def _spawn_tree_command(
    marker_path: Path,
    *,
    ignore_sigterm: bool = False,
    detached_grandchild: bool = False,
) -> str:
    """Build a shell command that spawns child + grandchild processes and records all PIDs."""
    grandchild_code = "\n".join(
        [
            "import signal, time",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)" if ignore_sigterm else "pass",
            "time.sleep(60)",
        ]
    )
    child_code = "\n".join(
        [
            "import json, os, pathlib, signal, subprocess, sys, time",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)" if ignore_sigterm else "pass",
            f"gc = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}], start_new_session={detached_grandchild!r})",
            "payload = {",
            "    'shell_pid': int(os.environ['RW_TEST_SHELL_PID']),",
            "    'child_pid': os.getpid(),",
            "    'grandchild_pid': gc.pid,",
            "}",
            f"marker = pathlib.Path({str(marker_path)!r})",
            "tmp_marker = marker.with_suffix('.tmp')",
            "tmp_marker.write_text(json.dumps(payload), encoding='utf-8')",
            "tmp_marker.replace(marker)",
            "time.sleep(60)",
        ]
    )
    shell_trap = "trap '' TERM; " if ignore_sigterm else ""
    return (
        f"{shell_trap}RW_TEST_SHELL_PID=$$ "
        f"{shlex.quote(sys.executable)} -c {shlex.quote(child_code)}"
    )


def _kill_pids(pids: list[int]) -> None:
    for pid in pids:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, signal.SIGKILL)


def _wait_for_marker(marker_path: Path, timeout: float = 5.0) -> dict[str, int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if marker_path.is_file():
            return json.loads(marker_path.read_text(encoding="utf-8"))
        time.sleep(0.02)
    raise AssertionError(f"Check marker {marker_path} was never written")


def _wait_all_dead(pids: list[int], timeout: float = 3.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = [pid for pid in pids if db.pid_matches(pid)]
        if not alive:
            return []
        time.sleep(0.03)
    return [pid for pid in pids if db.pid_matches(pid)]


class CheckTimeoutCleanupTests(unittest.TestCase):
    def _run_review_check(self, ref, cmd: str, *, timeout_s: str = "0.6", grace_s: str = "0.25") -> tuple[dict, Path]:
        head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
        with db.mutate_task_state(ref.pk) as state:
            state["run"]["checks"]["required"] = [cmd]
        ok, _ = db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))
        self.assertTrue(ok)
        _, attempt = resource_slots.admit(
            ref.pk,
            kind="checks",
            stage="review",
            role="checks",
            subkey="check",
            request_id="",
            owner_pid=os.getpid(),
            owner_start_token=db.process_start_token(os.getpid()),
            reserve=lambda: db.insert_attempt(
                ref.pk,
                stage="review",
                subkey="check",
                role="checks",
                provider="shell",
                status="running",
                owner_pid=os.getpid(),
            ),
        )
        logs_dir = ref.task_dir / "logs"
        logs_dir.mkdir(exist_ok=True)
        log_path = logs_dir / f"attempt-{attempt['id']}.log"
        env = {
            **os.environ,
            "RUNWELD_CHECK_TIMEOUT_SECONDS": timeout_s,
            "RUNWELD_CHECK_KILL_GRACE_SECONDS": grace_s,
        }
        try:
            finished = asyncio.run(
                run_shell_check(
                    ref,
                    attempt,
                    cwd=ref.worktree,
                    env=env,
                    log_path=log_path,
                    cmd=cmd,
                    head=head,
                    launch=True,
                    cancel=asyncio.Event(),
                    supervised=False,
                )
            )
            return finished, log_path
        finally:
            db.release_task_lease(ref.pk, owner_pid=os.getpid())

    def test_timeout_terminates_shell_child_and_grandchild_and_records_124(self) -> None:
        with check_fixture() as (tmp, _, ref):
            head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
            marker = tmp / "pids.json"
            cmd = _spawn_tree_command(marker, ignore_sigterm=False, detached_grandchild=False)
            pids: list[int] = []
            try:
                finished, log_path = self._run_review_check(ref, cmd, timeout_s="0.7", grace_s="0.3")
                self.assertTrue(marker.is_file(), "check did not spawn child and grandchild before timing out")
                recorded = json.loads(marker.read_text(encoding="utf-8"))
                pids = [recorded["shell_pid"], recorded["child_pid"], recorded["grandchild_pid"]]

                result = shell_check_result(finished, cmd=cmd, head=head)
                self.assertEqual(finished["status"], "failed")
                self.assertEqual(result["exit_code"], 124)
                self.assertIn("Check timed out", log_path.read_text(encoding="utf-8"))
                self.assertEqual(_wait_all_dead(pids, timeout=2.0), [], f"processes survived timeout: {recorded}")
                self.assertEqual(resource_slots.slot_snapshot()["checks"]["running"], 0)
            finally:
                _kill_pids(pids)

    def test_timeout_escalates_sigkill_for_sigterm_resistant_and_detached_descendants(self) -> None:
        with check_fixture() as (tmp, _, ref):
            head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
            marker = tmp / "pids-resistant.json"
            cmd = _spawn_tree_command(marker, ignore_sigterm=True, detached_grandchild=True)
            pids: list[int] = []
            try:
                finished, log_path = self._run_review_check(ref, cmd, timeout_s="0.7", grace_s="0.25")
                self.assertTrue(marker.is_file(), "check did not spawn resistant descendants before timing out")
                recorded = json.loads(marker.read_text(encoding="utf-8"))
                pids = [recorded["shell_pid"], recorded["child_pid"], recorded["grandchild_pid"]]

                result = shell_check_result(finished, cmd=cmd, head=head)
                self.assertEqual(finished["status"], "failed")
                self.assertEqual(result["exit_code"], 124)
                self.assertIn("Check timed out", log_path.read_text(encoding="utf-8"))
                self.assertEqual(
                    _wait_all_dead(pids, timeout=2.0),
                    [],
                    f"resistant/detached descendants survived timeout: {recorded}",
                )
                self.assertEqual(resource_slots.slot_snapshot()["checks"]["running"], 0)
            finally:
                _kill_pids(pids)

    def test_sigterm_to_check_helper_terminates_child_and_grandchild_tree(self) -> None:
        with check_fixture() as (tmp, _, ref):
            head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
            marker = tmp / "pids-sigterm.json"
            cmd = _spawn_tree_command(marker, ignore_sigterm=True, detached_grandchild=True)
            ok, _ = db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))
            self.assertTrue(ok)
            _, attempt = resource_slots.admit(
                ref.pk,
                kind="checks",
                stage="review",
                role="checks",
                subkey="check",
                request_id="",
                owner_pid=os.getpid(),
                owner_start_token=db.process_start_token(os.getpid()),
                reserve=lambda: db.insert_attempt(
                    ref.pk,
                    stage="review",
                    subkey="check",
                    role="checks",
                    provider="shell",
                    status="running",
                    owner_pid=os.getpid(),
                ),
            )
            env = {**os.environ, "RUNWELD_CHECK_KILL_GRACE_SECONDS": "0.25"}
            helper = subprocess.Popen(
                [*_PYTHON_ENTRY, "check", str(attempt["id"]), cmd, head],
                cwd=ref.worktree,
                env=env,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            pids: list[int] = []
            try:
                recorded = _wait_for_marker(marker, timeout=5.0)
                pids = [recorded["shell_pid"], recorded["child_pid"], recorded["grandchild_pid"]]
                for pid in pids:
                    self.assertTrue(db.pid_matches(pid), f"expected pid {pid} to be alive before SIGTERM")

                # Send SIGTERM directly to the check helper PID (not killpg) to verify the helper
                # cleans up its own child and detached-session grandchild before exiting.
                os.kill(helper.pid, signal.SIGTERM)
                rc = helper.wait(timeout=5.0)
                self.assertNotEqual(rc, 0)
                self.assertEqual(
                    _wait_all_dead([helper.pid, *pids], timeout=2.0),
                    [],
                    f"descendants survived check helper SIGTERM: {recorded}",
                )
                self.assertEqual(db.list_attempts(ref.pk)[0]["status"], "running")
            finally:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(helper.pid, signal.SIGKILL)
                _kill_pids(pids)
                with suppress(subprocess.TimeoutExpired, OSError):
                    helper.wait(timeout=3.0)
                resource_slots.release(attempt["id"])
                db.release_task_lease(ref.pk, owner_pid=os.getpid())

    def test_stop_task_processes_mid_check_terminates_helper_and_detached_descendants(self) -> None:
        with check_fixture() as (tmp, _, ref):
            head = git_run(["rev-parse", "HEAD"], cwd=ref.worktree)
            marker = tmp / "pids-stop.json"
            cmd = _spawn_tree_command(marker, ignore_sigterm=True, detached_grandchild=True)
            ok, _ = db.acquire_task_lease(ref.pk, owner_pid=os.getpid(), worktree_path=str(ref.worktree))
            self.assertTrue(ok)
            _, attempt = resource_slots.admit(
                ref.pk,
                kind="checks",
                stage="review",
                role="checks",
                subkey="check",
                request_id="",
                owner_pid=os.getpid(),
                owner_start_token=db.process_start_token(os.getpid()),
                reserve=lambda: db.insert_attempt(
                    ref.pk,
                    stage="review",
                    subkey="check",
                    role="checks",
                    provider="shell",
                    status="running",
                    owner_pid=os.getpid(),
                ),
            )
            env = {**os.environ, "RUNWELD_CHECK_KILL_GRACE_SECONDS": "0.25"}
            helper = subprocess.Popen(
                [*_PYTHON_ENTRY, "check", str(attempt["id"]), cmd, head],
                cwd=ref.worktree,
                env=env,
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            pids: list[int] = []
            try:
                recorded = _wait_for_marker(marker, timeout=5.0)
                pids = [recorded["shell_pid"], recorded["child_pid"], recorded["grandchild_pid"]]
                for pid in pids:
                    self.assertTrue(db.pid_matches(pid), f"expected pid {pid} to be alive before stop")

                stop = db.stop_task_processes(ref.pk, kill_grace_seconds=1.0)
                helper.wait(timeout=5.0)
                self.assertEqual(stop["still_alive"], [])
                self.assertEqual(
                    _wait_all_dead([helper.pid, *pids], timeout=2.0),
                    [],
                    f"descendants survived stop_task_processes: {recorded}",
                )
                self.assertEqual(resource_slots.slot_snapshot()["checks"]["running"], 0)
                self.assertEqual(db.list_attempts(ref.pk)[0]["status"], "stopped")
            finally:
                with suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(helper.pid, signal.SIGKILL)
                _kill_pids(pids)
                with suppress(subprocess.TimeoutExpired, OSError):
                    helper.wait(timeout=3.0)
                resource_slots.release(attempt["id"])
                db.release_task_lease(ref.pk, owner_pid=os.getpid())


if __name__ == "__main__":
    unittest.main()
