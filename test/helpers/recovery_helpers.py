"""Shared test fixture base for supervisor recovery integration tests."""

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from runweld.engine import supervisor
from runweld.engine.runner import TaskOrchestrator
from runweld.engine.status import read_run_status_record, record_run_waiting
from runweld.state import db
from runweld.state.store import load_state, mutate_state
from cli_helpers import (
    BIN_RUNWELD,
    DISABLED_HERDR_PATH,
    FAKE_HC_PATH,
    clean_env,
    complete_clarify,
    git_run,
    init_state_env,
    make_repo,
    onboard_repo,
    run_cli,
    satisfy_baseline,
    write_run_contract,
)


class RecoveryTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = init_state_env(self.root)
        env = patch.dict(os.environ, {
            "RUNWELD_HC_BIN": str(FAKE_HC_PATH),
            "RUNWELD_HERDR_BIN": str(DISABLED_HERDR_PATH),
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
        satisfy_baseline("recover", cwd=self.repo, state_dir=self.state)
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

    def prepare_build(self, *, parallel=False):
        complete_clarify("recover", result="Write three files in order.", cwd=self.repo, state_dir=self.state)
        self.cli("prototype", "skip", "recover", "--by", "Tester", "--words", "Proceed")
        self.cli("plan", "start", "recover")
        plan = "# Three phases\n\n## Phases\n"
        for n in (1, 2, 3):
            waits = n - 1 if n > 1 and not parallel else "none"
            plan += f"\n### Phase {n}: Write file {n}\nTerritory: src/{n}.txt\nWaits: {waits}\n"
        (self.task.task_dir / "plan.md").write_text(plan + "\n## Done\n\n1. Check files — you check\n")
        (self.task.task_dir / "summary.md").write_text("Write the files in order.\n")
        self.cli("plan", "compile", "recover")
        write_run_contract(self.task.task_dir, phase_checks={1: ["test -f src/1.txt"], 2: ["test -f src/2.txt"], 3: ["test -f src/3.txt"]})
        satisfy_baseline("recover", cwd=self.repo, state_dir=self.state)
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
    import re as _re
    reqs = _re.findall(r"^- `((?:done|spec):[^`]+)`", prompt.decode("utf-8", "replace"), _re.M)
    result = {
        "summary": "Clean",
        "findings": [],
        "coverage": [{"req": r, "status": "verified", "evidence": "Checked in fixture"} for r in reqs],
    }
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
