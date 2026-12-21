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
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from v9_helpers import BIN_RUNWELD, clean_env, git_run, init_state_env, make_repo, onboard_repo, run_cli, complete_clarify, write_run_contract
from runweld.engine import supervisor
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import queue_run_notice, read_run_status_record, record_run_waiting, write_run_status
from runweld.engine.worker import worker_result_path
from runweld.errors import RunweldError
from runweld.factory.config import write_local_secrets
from runweld.state import db
from runweld.state.store import load_state, mutate_state

class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = init_state_env(self.root)
        fixture = Path(os.environ["PYTHONPATH"].split(os.pathsep)[-1])
        env = patch.dict(os.environ, {
            "RUNWELD_HC_BIN": str(fixture / "fake_hc.py"),
            "RUNWELD_HERDR_BIN": str(fixture / "disabled-herdr"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.repo = make_repo(self.root, "project-b")
        onboard_repo(self.repo, state_dir=self.state)
        self.cli("task", "start", "recover", "--goal", "Test recovery")
        project = db.get_project_by_checkout(self.repo)
        self.task, _ = db.get_task(project.id, "recover")
        self.addCleanup(self.cli, "daemon", "stop", check=False)
        self.addCleanup(self.cli, "stop", "recover", check=False)

    def cli(self, *args, env=None, check=True):
        return run_cli(list(args), cwd=self.repo, state_dir=self.state, env=env, check=check)

    def waits_for(self, predicate, message, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(0.05)
        log = self.task.task_dir / "logs" / "run.log"
        self.fail(f"{message}\n{log.read_text() if log.is_file() else ''}")

    def start_draft(self, stage="plan", *, skip_discovery=True):
        if skip_discovery:
            complete_clarify("recover", result="Write the fixture file.", cwd=self.repo, state_dir=self.state)
            self.cli("prototype", "skip", "recover", "--by", "Tester", "--words", "Proceed")
        runner = self.root / "planner"
        runner.write_text(f"#!{sys.executable}\n" + r'''import json, os, pathlib, sys, time
prompt = sys.stdin.read()
stage = "plan"
task = pathlib.Path(os.environ["RUNWELD_TASK_PATH"])
(task / (stage + "-started")).touch()
while not (task / (stage + "-release")).exists():
    time.sleep(0.05)
result = {"reply": "Completed " + stage, "settled": "Drafted " + stage, "stage_action": "ready"}
text = "```json\n" + json.dumps(result) + "\n```"
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}))
''')
        runner.chmod(0o755)
        result = json.loads(self.cli("run", "recover", "--detach", "--json", "--runner-bin", f"codex={runner}").stdout)
        self.assertEqual(result["outcome"], "started", result)
        self.waits_for((self.task.task_dir / (stage + "-started")).exists, "missing planner")
        (self.task.task_dir / "spec.md").write_text("# Test\n\n## Why\nTesting.\n\n## Spec\nnone\n")
        (self.task.task_dir / "plan.md").write_text(
            "# Test\n\n## Phases\n\n### Phase 1: Write\nTerritory: src/1.txt\nWaits: none\n"
            "\n## Done\n\n1. Check files — you check\n")
        (self.task.task_dir / "summary.md").write_text("Write the file.\n")
        write_run_contract(self.task.task_dir, phase_checks={1: ["test -f src/1.txt"]})
        self.cli("plan", "compile", "recover")
        return result["request_id"]

    def finish_draft(self, stage, request, *, rejected=False):
        (self.task.task_dir / (stage + "-release")).touch()
        receipt = json.loads(self.cli("task", "status", "recover", "--wait", request, "--json", check=False).stdout)
        self.assertEqual(receipt["ok"], not rejected, receipt)
        self.assertEqual(receipt["request_id"], request)
        result, = [w for w in receipt["worker_results"] if w["stage"] == stage]
        self.assertEqual(result["worker_status"], "done")
        self.assertEqual(result["applied"], not rejected)
        self.assertEqual(result["reply"], "Completed " + stage)
        self.assertEqual(result["settled"], "Drafted " + stage)
        if rejected:
            self.assertIn("inputs changed", result["application_error"])
        for command in (["next"], ["task", "status"]):
            view = json.loads(self.cli(*command, "recover", "--details", "--json").stdout)
            self.assertEqual(view["last_worker_result"], result)
        attempt = db.list_attempts(self.task.pk)[-1]
        self.assertEqual(attempt["status"], "failed" if rejected else "done")
        self.assertTrue(attempt["ended_at"])
        return receipt

    def test_planner_self_checks_survive_recovery(self):
        request = self.start_draft("plan")
        self.interrupt()
        plan = self.finish_draft("plan", request)
        self.cli("plan", "approve", "recover", "--revision", plan["revision"], "--by", "Tester", "--words", "Proceed")
        self.assertEqual(len(db.list_attempts(self.task.pk)), 1)
        saved = json.loads(self.cli("task", "status", "recover", "--wait", request, "--json").stdout)
        self.assertEqual(saved["worker_results"][0]["stage"], "plan")

    def test_changed_planner_inputs_save_rejected_result(self):
        from runweld.state.store import mutate_state

        request = self.start_draft("plan")
        with mutate_state(self.task) as state:
            state["discovery"]["clarify"]["result"] = "Different instructions"
        self.finish_draft("plan", request, rejected=True)

    def test_approved_draft_with_unfinalized_worker_does_not_block_build(self):
        plan = self.finish_draft("plan", self.start_draft("plan"))
        self.cli("plan", "approve", "recover", "--revision", plan["revision"], "--by", "Tester", "--words", "Proceed")
        with db.transaction() as conn:
            conn.execute("UPDATE task_attempts SET status='running', ended_at=NULL, applied_at=NULL, "
                         "result_head='', result_json='', summary='', owner_pid=NULL WHERE task_pk=?", (self.task.pk,))
        runner = self.root / "phase-blocker"
        runner.write_text(f"#!{sys.executable}\n" + r'''import json, sys
sys.stdin.read()
payload = {"status": "blocked", "reason": "question", "question": "Proceed with phase 1?"}
text = "```json\n" + json.dumps(payload) + "\n```"
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}))
''')
        runner.chmod(0o755)
        res = json.loads(self.cli("run", "recover", "--json", "--runner-bin", f"codex={runner}").stdout)
        self.assertEqual(res["checkpoint"], "build-blocker", res)
        plan_att, phase_att = db.list_attempts(self.task.pk)
        self.assertEqual(plan_att["status"], "failed")
        self.assertIsNone(plan_att["applied_at"])
        self.assertEqual(json.loads(plan_att["result_json"])["reply"], "Completed plan")
        self.assertTrue(phase_att["applied_at"])

    def test_coordinator_delivery_is_bound_to_the_original_agent(self):
        from runweld.engine import herdr

        session = {"address": "t9", "token": "original"}
        for applied in (True, False):
            receipt = {"request_id": "a" * 32, "task_uid": self.task.full_id,
                       "outcome": "waiting_human" if applied else "failed",
                       "error": "" if applied else "inputs changed",
                       "worker_results": [{"attempt_id": 1, "summary": "Drafted spec", "applied": applied}]}
            with patch.object(herdr, "coordinator_session", side_effect=[None, {**session, "token": "new"}, session]), \
                    patch.object(herdr, "_run_bin", return_value=subprocess.CompletedProcess([], 0)) as send:
                self.assertFalse(herdr.notify_coordinator(session, receipt))
                self.assertFalse(herdr.notify_coordinator(session, receipt))
                send.assert_not_called()
                self.assertTrue(herdr.notify_coordinator(session, receipt))
                args = send.call_args.args[1]
                self.assertEqual(args[:2], ["send", "t9"])
                self.assertIn("Drafted spec", args[2])
                self.assertEqual("inputs changed" in args[2], not applied)

    def prepare_build(self):
        complete_clarify("recover", result="Write three files in order.", cwd=self.repo, state_dir=self.state)
        self.cli("prototype", "skip", "recover", "--by", "Tester", "--words", "Proceed")
        self.cli("plan", "start", "recover")
        plan = "# Three phases\n\n## Phases\n"
        for n in (1, 2, 3):
            plan += f"\n### Phase {n}: Write file {n}\nTerritory: src/{n}.txt\nWaits: {n - 1 if n > 1 else 'none'}\n"
        (self.task.task_dir / "plan.md").write_text(plan + "\n## Done\n\n1. Check files — you check\n")
        (self.task.task_dir / "summary.md").write_text("Write the files in order.\n")
        self.cli("plan", "compile", "recover")
        write_run_contract(self.task.task_dir, phase_checks={1: ["test -f src/1.txt"], 2: ["test -f src/2.txt"], 3: ["test -f src/3.txt"]})
        rev = json.loads(self.cli("plan", "review", "recover", "--json").stdout)["revision"]
        self.cli("plan", "approve", "recover", "--revision", rev, "--by", "Tester", "--words", "Proceed")
        self.runner = self.root / "fake-codex"
        self.runner.write_text(f"#!{sys.executable}\n" + r'''import json, os, pathlib, re, subprocess, sys, time
prompt = sys.stdin.read()
match = re.search(r"· Phase (\d+):", prompt)
if match is None:
    sys.exit(0)
n = match[1]
task = pathlib.Path(os.environ["RUNWELD_TASK_PATH"])
with (task / f"calls-{n}").open("a") as calls:
    calls.write(json.dumps({"a_visible": bool(os.environ.get("PROJECT_A_TOKEN")),
                            "b_visible": os.environ.get("PROJECT_B_SETTING") == "approved-b"}) + "\n")
while not (task / f"release-{n}").is_file():
    time.sleep(0.025)
path = pathlib.Path("src") / f"{n}.txt"
path.write_text(n)
def git(*args):
    return subprocess.check_output(["git", "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
                                    "-c", "core.hooksPath=/dev/null", *args], text=True).strip()
git("add", str(path))
git("commit", "-m", f"Write file {n}")
subprocess.run(["test", "-f", str(path)], check=True)
result = {"status": "done", "became": f"Wrote {path}", "commits": [git("rev-parse", "HEAD")], "checks": {f"test -f {path}": "passed"}}
out = next((sys.argv[i + 1] for i, arg in enumerate(sys.argv) if arg in ("-o", "--output-last-message")), None)
if out:
    pathlib.Path(out).write_text(json.dumps(result))
print(json.dumps({"type": "thread.started", "thread_id": f"phase-{n}"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(result)}}))
print(json.dumps({"type": "turn.completed", "usage": {}}))
''')
        self.runner.chmod(0o755)

    def start_run(self, *, env=None):
        result = json.loads(self.cli("run", "recover", "--detach", "--runner-bin", f"codex={self.runner}", "--json", env=env).stdout)
        self.assertEqual(result["outcome"], "started")
        return result["pid"]

    def calls(self, n):
        path = self.task.task_dir / f"calls-{n}"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []

    def interrupt(self):
        lease = db.get_task_lease(self.task.pk)
        self.assertIsNotNone(lease)
        os.kill(lease["owner_pid"], signal.SIGKILL)
        return lease["owner_pid"]

    def release(self, n):
        (self.task.task_dir / f"release-{n}").touch()

    @contextmanager
    def supervised_driver(self):
        self.cli("daemon", "start")
        request = "1" * 32
        intent = self.task.task_dir / ".supervisor-intent.json"
        driver = self.task.task_dir / ".supervisor.json"
        driver.write_text(json.dumps({"pid": os.getpid(), "token": db.process_start_token(os.getpid())}))
        intent.write_text(json.dumps({"id": request, "project": self.task.project.key,
                                      "task_id": self.task.task_id, "phase": "running"}))
        try:
            with patch.dict(os.environ, {"RUNWELD_SUPERVISOR_REQUEST": request}):
                yield
        finally:
            intent.unlink()
            driver.unlink()

    def test_recovery_environment_stays_with_the_project_run_local_secrets(self):
        self.prepare_build()
        write_local_secrets(self.task.project, env={"PROJECT_B_SETTING": "approved-b"})
        self.cli("daemon", "start", env={"PROJECT_A_TOKEN": "private-boot-setting"})
        self.start_run()
        self.assertEqual(self.waits_for(lambda: self.calls(1), "phase 1 did not start"),
                         [{"a_visible": False, "b_visible": True}])
        old_pid = self.interrupt()
        self.waits_for(lambda: (lease := db.get_task_lease(self.task.pk)) and lease["owner_pid"] != old_pid,
                       "the replacement driver did not acquire the lease")
        self.release(1)
        self.waits_for(lambda: db.list_attempts(self.task.pk)[0]["applied_at"],
                       "the replacement driver did not apply phase 1")
        self.assertEqual(self.waits_for(lambda: self.calls(2), "phase 2 did not recover"),
                         [{"a_visible": False, "b_visible": True}])
        self.assertEqual(len(self.calls(1)), 1)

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

    def prepare_commented_grant(self, cut):
        self.prepare_build()
        tree = self.task.worktree
        head = git_run(["rev-parse", "HEAD"], cwd=tree)
        with mutate_state(self.task) as st:
            st["stage"] = "review"
            st["alloc"]["setup_done"] = True
            st["run"]["checks"] = {"phase": [], "full": [], "required": []}
            st["rounds"] = [{"n": 1, "kind": "judge", "status": "done", "notes": [], "before_head": head}]
            st["review"]["cycles"] = [{"id": 1, "round": 1, "head": head, "checks": [],
                                       "reviews": [], "findings": [], "fixes": [], "results": []}]
        brief = json.loads(self.cli("review", "brief", "recover", "--json").stdout)
        self.cli("review", "complete", "recover", "--assignment", brief["assignment"], "--range", brief["range"])
        self.cli("judge", "verdict", "round", "recover", "--engine", "fixture", "--predicted", "round",
                 "--report", "Need fixes", "--note", "Fix empty input", "bug", "--note", "Keep the API", "off-plan")
        engine = TaskOrchestrator()
        self.assertEqual(asyncio.run(engine._drive_judge_step(self.task, load_state(self.task), asyncio.Event())),
                         "waiting_human")
        record_run_waiting(self.task, "judge")

        self.runner.write_text(f"#!{sys.executable}\n" + r'''import json, os, pathlib, sys, time
prompt = sys.stdin.buffer.read()
task = pathlib.Path(os.environ["RUNWELD_TASK_PATH"])
if prompt.startswith(b"# Round 2"):
    with (task / "round-calls").open("ab") as calls:
        calls.write(prompt)
    while not (task / "release-round").exists():
        time.sleep(0.025)
    result = {"status": "done", "became": "Round applied", "commits": []}
elif prompt.startswith(b"# Reviewer Brief"):
    result = {"summary": "Clean", "findings": []}
elif prompt.startswith(b"# Judge Brief"):
    result = {"verdict": "question", "report": "Owner decision", "question": "Continue?"}
else:
    raise RuntimeError(prompt[:120])
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(result)}}))
''')

        # The daemon and its real child processes use a one-shot fault at the named boundary.
        wrapper = self.root / "daemon-fixture.py"
        wrapper.write_text(r'''import os, signal, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
from runweld.engine import supervisor, worker
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.stages import build
from runweld import engine
supervisor._PYTHON_ENTRY = [sys.executable, "-B", __file__, sys.path[0]]

def interrupt(task, point):
    path = task.task_dir / point
    if path.exists():
        path.unlink()
        if point in ("queued", "after-reservation"):
            (task.task_dir / f"{point}-paused").touch()
            while not (task.task_dir / f"release-{point}").exists():
                time.sleep(0.025)
        elif point == "hold-after-grant":
            (task.task_dir / "grant-committed").touch()
            signal.pause()
        else:
            os.kill(os.getpid(), signal.SIGKILL)

start = engine.runner.start_feedback_round
def grant(task, *args, **kwargs):
    interrupt(task, "before-grant")
    rnd = start(task, *args, **kwargs)
    interrupt(task, "hold-after-grant")
    interrupt(task, "after-grant")
    return rnd
engine.runner.start_feedback_round = grant

drive = TaskOrchestrator._drive_build_step
async def before_dispatch(self, task, *args):
    interrupt(task, "before-dispatch")
    return await drive(self, task, *args)
TaskOrchestrator._drive_build_step = before_dispatch

run_worker = worker.run_worker
async def after_reservation(task, *args):
    interrupt(task, "after-reservation")
    return await run_worker(task, *args)
worker.run_worker = after_reservation

apply = build.apply_result
def after_save(task, attempt, commands, **kwargs):
    if attempt["subkey"] == "round-2":
        interrupt(task, "after-save")
    return apply(task, attempt, commands, **kwargs)
build.apply_result = after_save

drive_request = supervisor._drive
async def queued(task, request):
    interrupt(task, "queued")
    return await drive_request(task, request)
supervisor._drive = queued
supervisor._main()
''')
        (self.task.task_dir / cut).touch()
        with (self.state / "run-daemon.log").open("ab") as log:
            daemon = subprocess.Popen([sys.executable, "-B", str(wrapper), str(BIN_RUNWELD.parent.parent / "src"), "daemon"],
                                      env=clean_env(state_dir=self.state), stdout=log, stderr=log, start_new_session=True)
        self.addCleanup(daemon.wait, timeout=10)
        self.addCleanup(self.cli, "daemon", "stop", check=False)
        self.waits_for(lambda: supervisor.daemon_status()["running"], "fixture daemon did not start")

    def check_commented_grant_recovery(self, cut):
        self.prepare_commented_grant(cut)
        comment = "  Reply — café  \n\n\n    Preserve alignment\n"
        result = json.loads(self.cli("run", "recover", "--detach", "--grant-round", "--owner-comment", comment,
                                     "--runner-bin", f"codex={self.runner}", "--json", check=False).stdout)
        self.assertIn(result["outcome"], ("started", "start_unconfirmed"), result)
        intent = supervisor._read(supervisor._intent_path(self.task))
        self.assertIs(intent["grant_round"], False)
        self.assertEqual(intent["owner_comment"], comment)
        request = intent["id"]
        if result["outcome"] == "started":
            self.assertEqual(result["request_id"], request)
        task_dir = self.task.task_dir
        self.waits_for((task_dir / "round-calls").exists, "the round worker did not start")
        guided = json.loads(self.cli("build", "round", "brief", "recover", "--json").stdout)
        expected = ("- Note #1 [bug]: Fix empty input\n- Note #2 [off-plan]: Keep the API\n\n"
                    f"## Owner comment\n\n{comment}\n\n").encode()
        self.assertIn(expected, Path(guided["brief"]).read_bytes())
        self.interrupt()
        (task_dir / "release-round").touch()
        self.waits_for(lambda: supervisor._result_path(self.task, request).is_file(), "missing final receipt")
        self.cli("daemon", "stop")
        self.cli("daemon", "start")
        receipt = json.loads(self.cli("task", "status", "recover", "--wait", request, "--json").stdout)
        self.assertTrue(receipt["ok"], receipt)
        intent = supervisor._read(supervisor._intent_path(self.task))
        self.assertEqual(intent["starts"], 3)
        prompt = (task_dir / "round-calls").read_bytes()
        self.assertEqual(prompt.count(expected), 1)
        self.assertEqual(prompt.count(b"## Owner comment"), 1)
        st = json.loads(self.cli("task", "status", "recover", "--json").stdout)
        self.assertEqual(st["judge"]["auto_rounds_extra"], 1)
        self.assertEqual([rnd["n"] for rnd in st["rounds"]], [1, 2])
        self.assertEqual(st["rounds"][1]["owner_comment"], comment)
        self.assertEqual(st["rounds"][1]["report"]["became"], "Round applied")
        self.assertEqual([cycle["id"] for cycle in st["review"]["cycles"]], [1, 2])
        self.assertEqual(sum(ev["action"] == "build.round.start" for ev in st["history"]), 1)
        self.assertEqual(sum(ev["action"] == "build.round.report" for ev in st["history"]), 1)
        attempt, = [item for item in db.list_attempts(self.task.pk) if item["subkey"] == "round-2"]
        self.assertTrue(attempt["applied_at"])

    def test_commented_grant_recovers_before_round_transaction(self):
        self.check_commented_grant_recovery("before-grant")

    def test_commented_grant_recovers_before_build_status(self):
        self.check_commented_grant_recovery("after-grant")

    def test_commented_grant_recovers_after_transaction_before_dispatch(self):
        self.check_commented_grant_recovery("before-dispatch")

    def test_commented_grant_recovers_with_saved_worker_result(self):
        self.check_commented_grant_recovery("after-save")

    def check_commented_grant_blocks_changed_inputs(self, change, *, after_reservation=False):
        self.prepare_commented_grant("after-reservation" if after_reservation else "hold-after-grant")
        comment = "Owner guidance"
        supervisor.run_supervised(self.task, detach=True, grant_round=True, owner_comment=comment,
                                  runner_bins={"codex": str(self.runner)}, wait_seconds=0)
        task_dir = self.task.task_dir
        if after_reservation:
            release = task_dir / "release-after-reservation"
            self.addCleanup(release.touch)
            self.waits_for((task_dir / "after-reservation-paused").exists, "the driver did not reserve the worker")
            self.cli("daemon", "stop")
            release.touch()
            self.waits_for(lambda: db.get_task_lease(self.task.pk) is None, "the driver did not pause")
            attempts = db.list_attempts(self.task.pk)
            attempt, = attempts
            self.assertTrue(supervisor.is_unstarted_dispatch(attempt), attempt)
            self.assertEqual(read_run_status_record(self.task)["outcome"], "paused")
        else:
            self.waits_for((task_dir / "grant-committed").exists, "the round transaction did not commit")
            self.assertEqual(read_run_status_record(self.task)["stage"], "judge")
            attempts = []
        st = load_state(self.task)
        self.assertEqual(st["stage"], "build")
        rnd = st["rounds"][-1]
        tree = self.task.worktree
        if change == "head":
            git_run(["commit", "--allow-empty", "-m", "Advance HEAD"], cwd=tree)
        else:
            (tree / "src" / "app.py").write_text("# External edit\n")
        if after_reservation:
            self.cli("daemon", "start")
        else:
            self.interrupt()

        receipt = supervisor._result_path(self.task, rnd["grant_request_id"])
        calls = task_dir / "round-calls"
        self.waits_for(lambda: calls.is_file() or
                       supervisor._read(receipt).get("response", {}).get("outcome") not in (None, "paused"),
                       "the daemon did not recover the run")
        self.assertFalse(calls.exists(), "the implementer ran with changed inputs")
        response = supervisor._read(receipt)["response"]
        self.assertEqual((response["outcome"], response["state"]), ("failed", "blocked"), response)
        self.assertIn("--clear-blocker", response["next_action"])
        self.assertEqual(db.list_attempts(self.task.pk), attempts)
        self.assertEqual(load_state(self.task), st)

    def test_commented_grant_blocks_changed_head_before_build_status(self):
        self.check_commented_grant_blocks_changed_inputs("head")

    def test_commented_grant_blocks_tracked_edits_before_build_status(self):
        self.check_commented_grant_blocks_changed_inputs("tracked")

    def test_commented_grant_blocks_changed_head_after_paused_dispatch(self):
        self.check_commented_grant_blocks_changed_inputs("head", after_reservation=True)

    def test_commented_grant_blocks_tracked_edits_after_paused_dispatch(self):
        self.check_commented_grant_blocks_changed_inputs("tracked", after_reservation=True)

    def test_queued_comment_rejects_a_replacement_decision(self):
        self.prepare_commented_grant("queued")
        initial = load_state(self.task)
        tree = self.task.worktree
        task_dir = self.task.task_dir
        ready, release = (task_dir / name for name in ("queued-paused", "release-queued"))
        self.addCleanup(release.touch)
        for change in ("head", "cycle", "verdict"):
            with self.subTest(change=change):
                (task_dir / "queued").touch()
                proc = subprocess.Popen([str(BIN_RUNWELD), "run", "recover", "--grant-round", "--owner-comment",
                                         "Owner guidance", "--json"], cwd=self.repo, text=True,
                                        env=clean_env(state_dir=self.state), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    self.waits_for(ready.exists, "the daemon did not accept the grant")
                    if change == "head":
                        git_run(["commit", "--allow-empty", "-m", "Advance HEAD"], cwd=tree)
                    else:
                        with mutate_state(self.task) as st:
                            verdicts = st["judge"]["verdicts"]
                            if change == "cycle":
                                st["review"]["cycles"].append({**st["review"]["cycles"][-1], "id": 2})
                                verdicts[-1]["cycle"] = 2
                                st["build_blocker"]["subkey"] = "judge-c2"
                            else:
                                verdicts.append({**verdicts[-1], "report": "Replacement verdict"})
                                st["build_blocker"]["verdict_index"] = len(verdicts) - 1
                    changed = load_state(self.task)
                    release.touch()
                    stdout, stderr = proc.communicate(timeout=30)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn("round-limit" if change != "head" else "different judged revision",
                                  json.loads(stdout)["error"], stderr)
                    self.assertEqual(load_state(self.task), changed)
                    self.assertEqual(db.list_attempts(self.task.pk), [])
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                    if change == "head":
                        git_run(["reset", "--hard", initial["judge"]["verdicts"][-1]["head"]], cwd=tree)
                    with mutate_state(self.task) as st:
                        st.update(initial)
                    ready.unlink(missing_ok=True)
                    release.unlink(missing_ok=True)

    def test_repeated_driver_faults_without_progress_block_build_live_process_recovery(self):
        self.prepare_build()
        self.start_run()
        self.waits_for(lambda: self.calls(1), "phase 1 did not start")

        def replacement(old):
            lease = db.get_task_lease(self.task.pk)
            return lease and lease["owner_pid"] != old

        for _ in range(2):
            old = self.interrupt()
            self.waits_for(lambda: replacement(old), "the daemon did not try to reattach")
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

unittest.main()
PY
