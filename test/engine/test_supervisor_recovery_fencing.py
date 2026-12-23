import asyncio
import json
import os
import shlex
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from runweld.engine import supervisor
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import queue_run_notice, record_run_waiting, write_run_status
from runweld.engine.worker import worker_result_path
from runweld.errors import RunweldError
from runweld.state import db
from cli_helpers import BIN_RUNWELD, clean_env, complete_clarify, git_run
from recovery_helpers import RecoveryTestCase


class RecoveryFencingTests(RecoveryTestCase):
    def test_daemon_stop_fences_dispatch_build_live_process_recovery(self):
        self.prepare_build()
        self.start_run()
        self.waits_for(lambda: self.calls(1), "phase 1 did not start")
        attempt = db.list_attempts(self.task.pk)[0]
        stopped = json.loads(self.cli("daemon", "stop", "--json").stdout)
        self.assertFalse(stopped["running"])
        self.assertTrue(db.attempt_process_alive(attempt))
        self.release(1)
        self.waits_for(lambda: worker_result_path(self.task, attempt["id"]).is_file(), "live worker could not finish")
        self.waits_for(lambda: self.calls(2) or db.get_task_lease(self.task.pk) is None,
                       "driver stayed active after its worker finished and the daemon stopped")
        self.assertFalse(self.calls(2), "phase 2 dispatched while the daemon was stopped")
        self.cli("daemon", "start")
        self.waits_for(lambda: self.calls(2), "phase 2 did not resume")
        self.assertEqual(len(self.calls(1)), 1)

    def test_daemon_stop_fences_reserved_agent_launch_build_live_process_recovery(self):
        self.prepare_build()
        reserved = self.root / "agent-reserved"
        proceed = self.root / "agent-proceed"
        entry = supervisor._PYTHON_ENTRY.copy()
        bootstrap = """
import sys
sys.path.insert(0, sys.argv.pop(1))
from runweld.engine import supervisor
"""
        driver = bootstrap + f"""
import time
from pathlib import Path
from runweld.engine.runner import TaskOrchestrator
emit = TaskOrchestrator._emit
def pause_after_reservation(self, kind, payload):
    emit(self, kind, payload)
    if kind == "attempt.started" and payload["attempt"]["subkey"] == "phase-1":
        Path({str(reserved)!r}).touch()
        deadline = time.monotonic() + 45
        while not Path({str(proceed)!r}).is_file() and time.monotonic() < deadline:
            time.sleep(0.025)
        assert Path({str(proceed)!r}).is_file()
TaskOrchestrator._emit = pause_after_reservation
supervisor._main()
"""
        entry[3] = bootstrap + f"supervisor._PYTHON_ENTRY[3] = {driver!r}\nsupervisor._main()"
        subprocess.run([sys.executable, "-B", "-c",
                        f"from runweld.engine import supervisor; supervisor._PYTHON_ENTRY = {entry!r}; supervisor.start_daemon()"],
                       check=True)

        async def stop_after_reservation():
            client = await asyncio.create_subprocess_exec(
                str(BIN_RUNWELD), "run", "recover", "--detach", "--runner-bin", f"codex={self.runner}", "--json",
                cwd=self.repo, env=clean_env(state_dir=self.state), stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                await asyncio.to_thread(self.waits_for, reserved.is_file, "agent did not reserve an attempt")
                stopped = await asyncio.to_thread(self.cli, "daemon", "stop", "--json")
                self.assertFalse(json.loads(stopped.stdout)["running"])
            finally:
                proceed.touch()
                await asyncio.wait_for(client.communicate(), timeout=15)

        asyncio.run(stop_after_reservation())
        self.waits_for(lambda: self.calls(1) or db.get_task_lease(self.task.pk) is None,
                       "the driver did not settle its reservation")
        self.assertFalse(self.calls(1), "the reserved agent launched after daemon stop")
        self.assertFalse(list((self.state / "fake-hc").glob("t*.json")), "hc received a launch while paused")
        self.assertFalse(list(self.task.task_dir.glob("logs/attempt-*.worker/.request.json")))
        status = json.loads(self.cli("task", "status", "recover", "--json").stdout)["display_status"]
        self.assertEqual((status["state"], status["outcome"], status["next_action"]),
                         ("idle", "paused", "runweld daemon start"))
        self.cli("daemon", "start")
        self.waits_for(lambda: self.calls(1), "the daemon did not retry the unstarted agent")
        self.release(1)
        self.waits_for(lambda: self.calls(2), "the restarted driver did not proceed to phase 2")
        self.assertEqual(len(self.calls(1)), 1)
        self.cli("stop", "recover")
        status = json.loads(self.cli("task", "status", "recover", "--json").stdout)["display_status"]
        self.assertEqual((status["state"], status["outcome"], status["next_action"]),
                         ("idle", "stopped", "runweld run recover --detach"))

    def test_daemon_stop_is_bounded_while_dispatch_lock_is_held(self):
        self.cli("daemon", "start")
        locked, release = threading.Event(), threading.Event()

        def hold_dispatch():
            with supervisor._dispatch_control(shared=True):
                locked.set()
                release.wait(3)

        lock_holder = threading.Thread(target=hold_dispatch)
        lock_holder.start()
        try:
            self.assertTrue(locked.wait(5))
            with patch.object(supervisor, "_DISPATCH_DRAIN_SECONDS", 0.1):
                with self.assertRaisesRegex(RunweldError, "did not release"):
                    supervisor.stop_daemon()
            self.assertTrue(supervisor.daemon_status()["running"])
        finally:
            release.set()
            lock_holder.join(5)
        self.assertFalse(json.loads(self.cli("daemon", "stop", "--json").stdout)["running"])

    def test_daemon_stop_fences_command_in_reserved_check_helper_build_live_process_recovery(self):
        ran = self.root / "check-ran"
        validated = self.root / "check-validated"
        proceed = self.root / "check-proceed"
        cmd = f"echo ran >> {shlex.quote(str(ran))}"
        head = git_run(["rev-parse", "HEAD"], cwd=self.task.worktree)
        with db.mutate_task_state(self.task.pk) as state:
            state["stage"] = "review"
            state["review"]["cycles"] = [{"id": 1, "fixes": [], "checks": []}]
            state["run"]["checks"]["required"] = [cmd]
        entry = [*supervisor._PYTHON_ENTRY]
        entry[3] = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
from runweld.engine import supervisor
validate = supervisor.require_shell_check_head
def wait_after_validation(*args, **kwargs):
    validate(*args, **kwargs)
    Path({str(validated)!r}).touch()
    deadline = time.monotonic() + 45
    while not Path({str(proceed)!r}).is_file() and time.monotonic() < deadline:
        time.sleep(0.025)
    assert Path({str(proceed)!r}).is_file()
supervisor.require_shell_check_head = wait_after_validation
supervisor._main()
"""
        with self.supervised_driver():
            ok, _ = db.acquire_task_lease(self.task.pk, owner_pid=os.getpid(), worktree_path=str(self.task.worktree))
            self.assertTrue(ok)
            self.addCleanup(db.release_task_lease, self.task.pk, owner_pid=os.getpid())

            async def run_check():
                orch = TaskOrchestrator(owner_kind="supervisor")
                return await orch._run_shell_check(
                    self.task, db.load_task_state(self.task.pk), cycle_id=1, cmd_str=cmd, cur_head=head,
                    cancel_event=asyncio.Event(),
                )

            async def pause_before_command():
                check = asyncio.create_task(run_check())
                await asyncio.to_thread(self.waits_for, validated.is_file, "checker did not reach launch")
                try:
                    stopped = await asyncio.to_thread(self.cli, "daemon", "stop", "--json")
                    self.assertFalse(json.loads(stopped.stdout)["running"])
                finally:
                    proceed.touch()
                return (await asyncio.wait_for(asyncio.gather(check, return_exceptions=True), timeout=30))[0]

            with patch.object(supervisor, "_PYTHON_ENTRY", entry):
                outcome = asyncio.run(pause_before_command())
            self.assertFalse(ran.exists(), "the reserved shell command ran after daemon stop")
            self.assertIsInstance(outcome, asyncio.CancelledError)
            self.cli("daemon", "start")
            self.assertEqual(asyncio.run(run_check())["exit"], 0)
            self.assertEqual(ran.read_text().splitlines(), ["ran"])

    def test_daemon_maintenance_uses_submitter_path_build_live_process_recovery(self):
        self.prepare_build()
        tools = self.root / "path-tools"
        tools.mkdir()
        hc = tools / "hc"
        fixture_hc = shlex.quote(os.environ["RUNWELD_HC_BIN"])
        hc.write_text('#!/bin/sh\n'
                      'if [ "$1 $2" = "server status" ]; then\n'
                      '    printf \'%s\\n\' \'{"core":{"id":"fixture","name":"test-local"}}\'\n'
                      '    exit 0\n'
                      'fi\n'
                      'if [ "$1" = rm ] && [ -n "$SUBMITTER_SETTING" ]; then exit 1; fi\n'
                      f'exec {shlex.quote(sys.executable)} {fixture_hc} "$@"\n')
        hc.chmod(0o755)
        notified = self.root / "notified"
        herdr = tools / "herdr"
        herdr.write_text(f"#!{sys.executable}\nimport os, sys\nfrom pathlib import Path\n"
                         f"assert sys.argv[1:3] == ['notification', 'show']\n"
                         f"assert 'SUBMITTER_SETTING' not in os.environ\n"
                         f"Path({str(notified)!r}).touch()\n")
        herdr.chmod(0o755)
        env = {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "RUNWELD_HC_BIN": "", "RUNWELD_HERDR_BIN": "",
               "SUBMITTER_SETTING": "private"}
        unavailable = self.root / "unavailable-tools"
        unavailable.mkdir()
        for name in ("hc", "herdr"):
            (unavailable / name).symlink_to("/usr/bin/false")
        daemon_env = {**env, "PATH": f"{unavailable}{os.pathsep}{os.environ['PATH']}"}
        self.cli("daemon", "start", env=daemon_env)
        self.start_run(env=env)
        attempt = db.list_attempts(self.task.pk)[0]
        result = worker_result_path(self.task, attempt["id"])
        self.waits_for(lambda: self.calls(1), "the PATH-installed hc did not launch phase 1")
        self.cli("daemon", "stop")
        self.release(1)
        self.waits_for(lambda: any((self.state / "fake-hc").glob("t*.exit")), "the worker did not exit")
        self.assertFalse(result.with_name("cleaned").exists(), "the driver cleaned up before daemon maintenance")
        self.waits_for(lambda: db.get_task_lease(self.task.pk) is None, "the paused driver did not release its lease")
        queue_run_notice(self.task, "blocked", "Fixture notice", "Inspect fixture")
        self.cli("daemon", "start", env=daemon_env)
        self.waits_for(notified.is_file, "the daemon could not resolve the PATH-installed notifier")
        self.waits_for(result.with_name("cleaned").is_file, "the daemon could not clean up through PATH-installed hc")

    def test_another_driver_loss_after_progress_build_live_process_recovery(self):
        self.prepare_build()
        self.start_run()
        self.waits_for(lambda: self.calls(1), "phase 1 did not start")
        self.interrupt()
        self.release(1)
        self.waits_for(lambda: self.calls(2), "phase 2 did not start")
        self.interrupt()
        self.release(2)
        self.waits_for(lambda: self.calls(3), "recovery stopped after the second loss despite phase progress")
        self.assertEqual([len(self.calls(n)) for n in (1, 2, 3)], [1, 1, 1])

    def test_repeated_driver_faults_without_progress_block_build_live_process_recovery(self):
        self.prepare_build()
        self.start_run()
        self.waits_for(lambda: self.calls(1), "phase 1 did not start")

        def replacement(old):
            lease = db.get_task_lease(self.task.pk)
            return lease and lease["owner_pid"] != old

        for _ in range(2):
            old = self.interrupt()
            self.waits_for(lambda prev=old: replacement(prev), "the daemon did not try to reattach")
        self.interrupt()
        self.waits_for(lambda: "without recovery progress" in self.cli("task", "status", "recover").stdout,
                       "repeated driver losses with the same reservation did not block")
        self.assertEqual(len(self.calls(1)), 1)
        self.assertFalse(self.calls(2))

    def test_waiting_notice_rebuilt_after_crash_before_enqueue_build_run_failure(self):
        complete_clarify("recover", result="Exercise recovery notices.", cwd=self.repo, state_dir=self.state)
        with patch.dict(os.environ, {"RUNWELD_SUPERVISOR_REQUEST": "1234567890abcdef1234567890abcdef"}):
            write_run_status(self.task, {"outcome": "waiting_human", "stage": "prototype"})
        for _ in range(2):
            self.cli("daemon", "start")

            def pending():
                return json.loads(self.cli("daemon", "status", "--json").stdout)["pending_notifications"]

            notes = self.waits_for(pending, "waiting status did not reconstruct the notification")
            self.assertEqual([(n["task_uid"], n["outcome"]) for n in notes], [(self.task.full_id, "waiting")])
            self.cli("daemon", "stop")

    def test_waiting_notice_is_superseded_by_a_later_checkpoint_change_build_run_failure(self):
        complete_clarify("recover", result="Exercise recovery notices.", cwd=self.repo, state_dir=self.state)
        with patch("runweld.engine.status.recover_waiting_notice", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                record_run_waiting(self.task, "prototype")
        self.cli("prototype", "skip", "recover", "--by", "Tester", "--words", "Proceed")
        supervisor._deliver_notices(self.task)
        self.cli("daemon", "start")
        status = json.loads(self.cli("daemon", "status", "--json").stdout)
        self.assertEqual(status["pending_notifications"], [])
        self.assertFalse(list((self.task.task_dir / ".run-notifications").glob("*.json")))


if __name__ == "__main__":
    unittest.main()
