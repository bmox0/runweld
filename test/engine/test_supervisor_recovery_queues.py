import asyncio
from contextlib import ExitStack
import json
import os
import shlex
import signal
import socket
import sys
import unittest
from unittest.mock import patch

from runweld.engine import supervisor
from runweld.engine.runner import TaskOrchestrator
from runweld.state import db
from runweld.state.repos.resource_slots import slot_snapshot
from runweld.state.store import load_state, mutate_state
from recovery_helpers import RecoveryTestCase


class RecoveryQueueTests(RecoveryTestCase):
    def test_queued_and_live_phases_survive_restart_until_task_stop(self):
        """build#fifo-admission"""
        self.prepare_build(parallel=True)
        self.start_run()
        self.waits_for(lambda: self.calls(1) and self.calls(2), "two agents did not start")

        def queued():
            return slot_snapshot()["tasks"].get(self.task.pk, [])

        first = self.waits_for(queued, "third phase never queued")[0]
        self.assertEqual(first["subkey"], "phase-3")
        self.assertEqual(slot_snapshot()["agents"], {"limit": 2, "running": 2, "queued": 1})
        self.assertEqual(len(db.list_attempts(self.task.pk)), 2)
        old_driver = self.interrupt()
        self.cli("daemon", "stop")
        self.cli("daemon", "start")
        self.waits_for(
            lambda: (lease := db.get_task_lease(self.task.pk)) and lease["owner_pid"] != old_driver,
            "daemon did not adopt the run",
        )
        self.assertEqual(queued()[0]["queued_at"], first["queued_at"])
        self.assertEqual([len(self.calls(n)) for n in (1, 2, 3)], [1, 1, 0])

        self.cli("stop", "recover")
        self.waits_for(lambda: not slot_snapshot()["agents"]["running"], "confirmed exits retained their grants")
        self.assertFalse(queued())
        self.cli("daemon", "stop")
        self.cli("daemon", "start")
        self.assertEqual([len(self.calls(n)) for n in (1, 2, 3)], [1, 1, 0])
        self.start_run()
        self.waits_for(lambda: len(self.calls(1)) == len(self.calls(2)) == 2,
                       "explicit resume did not dispatch stopped phases")
        resumed = self.waits_for(queued, "resumed third phase did not requeue")[0]
        self.assertGreater(resumed["queued_at"], first["queued_at"])

    def test_detach_receives_queued_receipt_without_live_worker(self):
        """build#fifo-admission"""
        self.prepare_build()
        config = self.state / "local" / "resources.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_text("[slots]\nagents = 0\n")
        receipt = supervisor.run_supervised(
            self.task, detach=True, runner_bins={"codex": str(self.runner)}, wait_seconds=4,
        )
        self.assertEqual((receipt["ok"], receipt["outcome"], receipt["state"]), (True, "queued", "queued"))
        self.assertEqual(receipt["request_id"], supervisor._read(supervisor._intent_path(self.task))["id"])
        self.assertFalse(db.list_attempts(self.task.pk))
        first = slot_snapshot()["tasks"][self.task.pk][0]["queued_at"]
        old_driver = self.interrupt()
        self.cli("daemon", "stop")
        self.cli("daemon", "start")
        self.waits_for(
            lambda: (lease := db.get_task_lease(self.task.pk)) and lease["owner_pid"] != old_driver,
            "daemon did not adopt the queued run",
        )
        self.assertEqual(slot_snapshot()["tasks"][self.task.pk][0]["queued_at"], first)
        config.write_text("[slots]\nagents = 2\n")
        self.waits_for(lambda: self.calls(1), "repairing the live config did not resume dispatch")

    def test_detached_clarify_queue_does_not_prompt_the_operator(self):
        """inbox#queued-progress"""
        from runweld.core.schema import utc_now
        from runweld.engine.inbox import _assemble_session_for_delivery

        config = self.state / "local" / "resources.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_text("[slots]\nagents = 0\n")
        receipt = json.loads(self.cli(
            "run", "recover", "--message", "Inspect the task", "--detach", "--json", "--runner-bin", "codex=false",
        ).stdout)
        self.assertEqual((receipt["outcome"], receipt["state"]), ("queued", "queued"))
        self.assertFalse(db.list_attempts(self.task.pk))
        route = json.loads(self.cli("next", "recover", "--json").stdout)
        self.assertEqual(route["state"], "queued")
        self.assertTrue(all(a["kind"] != "ask" for a in route["actions"]))
        letter = _assemble_session_for_delivery(
            self.task, load_state(self.task), policy={"recipient": "test", "fields": ["reason"]},
            seq=1, secrets=[], now_iso=utc_now(),
        )
        self.assertEqual((letter["display_state"], letter["notify_hint"]), ("idle", "none"))
        self.assertIn("Queued clarify", letter["reason"])

    def test_queued_prep_assignments_survive_driver_restart(self):
        """build#fifo-admission"""
        config = self.state / "local" / "resources.toml"
        config.parent.mkdir(exist_ok=True)
        runner = self.root / "queued-prep"
        runner.write_text(f"#!{sys.executable}\n" + r'''import json, os, pathlib, sys
prompt = sys.stdin.read()
task = pathlib.Path(os.environ["RUNWELD_TASK_PATH"])
mode = task.joinpath("mode").read_text()
followup = mode == "prototype-followup"
role = "prototyper" if followup else mode.removesuffix("-repair")
repair = mode.endswith("-repair")
config = pathlib.Path(os.environ["RUNWELD_STATE_DIR"]) / "local" / "resources.toml"
calls = task / "prep-calls"
count = len(calls.read_text().splitlines()) if calls.exists() else 0
with calls.open("a") as f:
    f.write(("repair" if "failed validation" in prompt else prompt.splitlines()[0]) + "\n")
result = {"reply": "Investigated", "action": "ask_human", "questions": [{"question": "Proceed?"}]}
if count == 0:
    if mode == "planner":
        result = {}
    elif role == "scout":
        result = {"reply": "Investigate", "action": "spawn_scouts",
                  "scouts": [{"label": "repo-repair-1", "focus": "layout", "prompt": "Inspect files"}]}
    else:
        result = {"reply": "Preview", "action": "spawn_prototyper",
                  "prototyper": {"brief": "Build a preview", "kind": "ui", "artifact_name": "index.html"}}
    if not repair and not followup:
        config.write_text("[slots]\nagents = 0\n")
elif count == 1 and repair:
    config.write_text("[slots]\nagents = 0\n")
    result = {}
elif count == 1 + repair and role == "scout":
    assert "failed validation" in prompt if repair else "Inspect files" in prompt
    result = {"summary": "Checked layout", "findings": ["Source under src"]}
elif count == 1 + repair and role == "prototyper":
    assert "failed validation" in prompt if repair else "Build a preview" in prompt
    if followup:
        (task / "prototyper-started").touch()
        import time
        while not (task / "prototyper-release").exists():
            time.sleep(0.05)
        config.write_text("[slots]\nagents = 0\n")
    (task / "artifacts" / "index.html").write_text("<h1>Preview</h1>")
    result = {"summary": "Preview built", "artifact": "index.html", "notes": ["Use the fixture preview notes."]}
elif followup:
    missing = [part for part in ("Prototyper created", "Preview built", "Use the fixture preview notes.",
                                 "Keep the preview green.") if part not in prompt]
    (task / "missing-followup").write_text(json.dumps(missing))
out = next((sys.argv[i + 1] for i, arg in enumerate(sys.argv) if arg in ("-o", "--output-last-message")), None)
if out:
    pathlib.Path(out).write_text(json.dumps(result))
print(json.dumps({"type": "thread.started", "thread_id": "queued-prep"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(result)}}))
''')
        runner.chmod(0o755)
        for task_id in ("scout", "prototyper", "planner", "scout-repair", "prototyper-repair", "prototype-followup"):
            with self.subTest(task=task_id), ExitStack() as cleanup:
                followup = task_id == "prototype-followup"
                role = "planner" if followup else task_id.removesuffix("-repair")
                repairs = int(task_id.endswith("-repair"))
                self.cli("task", "start", task_id, "--goal", "Test queued preparation")
                ref, _ = db.get_task(self.task.project.id, task_id)
                cleanup.callback(self.cli, "stop", task_id, check=False)
                (ref.task_dir / "mode").write_text(task_id)
                config.write_text("[slots]\nagents = 1\n")
                receipt = json.loads(self.cli("run", task_id, "--message", "Explore the task", "--detach", "--json",
                                              "--runner-bin", f"codex={runner}").stdout)
                if followup:
                    self.waits_for((ref.task_dir / "prototyper-started").is_file, "prototyper did not run")
                    with mutate_state(ref) as state:
                        state["planner_session"]["queued_messages"].append({
                            "text": "Keep the preview green.", "request_id": "queued-operator-message",
                        })
                    (ref.task_dir / "prototyper-release").touch()

                def queued(task_pk=ref.pk):
                    return slot_snapshot()["tasks"].get(task_pk, [])

                first, = self.waits_for(queued, f"{role} never queued")
                self.assertEqual(first["role"], role)
                preceding = 2 if followup else 1 + repairs
                self.assertEqual(len(db.list_attempts(ref.pk)), preceding)
                status = json.loads(self.cli("next", task_id, "--json").stdout)
                self.assertEqual(status["state"], "queued", "inbox#queued-progress")
                self.assertTrue(all(a["kind"] != "ask" for a in status["actions"]))
                old_pid = db.get_task_lease(ref.pk)["owner_pid"]
                os.kill(old_pid, signal.SIGKILL)
                self.cli("daemon", "stop")
                self.cli("daemon", "start")
                self.waits_for(
                    lambda task_pk=ref.pk, prev_pid=old_pid: (
                        (lease := db.get_task_lease(task_pk)) and lease["owner_pid"] != prev_pid
                    ),
                    "replacement driver did not adopt preparation",
                )
                config.write_text("[slots]\nagents = 1\n")
                self.waits_for(lambda check_q=queued: not check_q(), f"{role} did not resume its FIFO ticket", timeout=5)
                final = json.loads(self.cli("task", "status", task_id, "--wait", receipt["request_id"], "--json").stdout)
                self.assertTrue(final["ok"], final)
                attempts = db.list_attempts(ref.pk)
                expected = ["planner", role] + [role] * repairs + (["planner"] if role != "planner" else [])
                if followup:
                    expected = ["planner", "prototyper", "planner"]
                    self.assertEqual(json.loads((ref.task_dir / "missing-followup").read_text()), [],
                                     "queued Planner lost instructions after restart")
                self.assertEqual([a["role"] for a in attempts], expected)
                resumed = attempts[preceding]
                key = json.loads(resumed["assignment_json"])["subkey"] if role == "scout" else resumed["subkey"]
                self.assertEqual(key, first["subkey"])

    def test_prelaunch_failure_releases_slot_for_sibling_phase(self):
        """build#fifo-admission"""
        self.prepare_build(parallel=True)
        self.cli("resources", "set", "--agents", "1")
        orch = TaskOrchestrator(owner_kind="cli", binary_overrides={"codex": str(self.runner)})

        async def dispatch():
            state = load_state(self.task)
            return await asyncio.wait_for(asyncio.gather(*(
                orch._run_agent_attempt(self.task, state, stage="build", subkey=f"phase-{n}",
                                        role="implementer", prompt="Fixture", read_only=False, result_assignment={})
                for n in (1, 2)
            ), return_exceptions=True), timeout=3)

        with patch("runweld.engine.worker.hc_status", return_value={
            "server_running": False, "error": "fixture host unavailable",
        }):
            try:
                failures = asyncio.run(dispatch())
            except TimeoutError:
                self.fail("a confirmed pre-launch failure stranded the sibling phase")
        self.assertEqual([exc.code for exc in failures], ["hc-unavailable", "hc-unavailable"])
        self.assertFalse(slot_snapshot()["agents"]["running"])

    def test_queued_requests_keep_fifo_while_host_is_unavailable(self):
        """build#fifo-admission"""
        self.prepare_build(parallel=True)
        self.cli("resources", "set", "--agents", "1")
        offline = self.root / "offline"
        probing = self.root / "probing"
        hc = self.root / "hc-offline"
        hc.write_text(f'#!/bin/sh\nif [ -f {shlex.quote(str(offline))} ]; then\n'
                      f'  touch {shlex.quote(str(probing))}\n  exec sleep 10\nfi\n'
                      f'exec {shlex.quote(os.environ["RUNWELD_HC_BIN"])} "$@"\n')
        hc.chmod(0o755)
        with patch.dict(os.environ, {"RUNWELD_HC_BIN": str(hc)}):
            self.start_run()
            self.waits_for(lambda: self.calls(1), "first worker did not start")

            def waiters():
                queue = slot_snapshot()["tasks"].get(self.task.pk, [])
                return queue if len(queue) == 2 else None

            first = self.waits_for(waiters, "missing waiters")
            self.assertEqual([q["subkey"] for q in first], ["phase-2", "phase-3"])
            self.cli("daemon", "stop")
            self.interrupt()
            offline.touch()
            try:
                self.cli("daemon", "start")
                self.waits_for(probing.is_file, "host recovery probe did not start")
                control = supervisor._read(supervisor._daemon_record())
                with socket.create_connection(("127.0.0.1", control["port"]), timeout=1) as client:
                    supervisor._send(client, {"token": control["auth"], "inbox_wake": True})
                    try:
                        self.assertEqual(supervisor._receive(client), {"ok": True})
                    except TimeoutError:
                        self.fail("a slow host probe blocked the daemon acknowledgement")
                retained = slot_snapshot()["tasks"].get(self.task.pk, [])

                def stamp(queue):
                    return [(q["subkey"], q["position"], q["queued_at"]) for q in queue]

                self.assertEqual(stamp(retained), stamp(first), "host outage changed positions or ticket identities")
                self.assertEqual(slot_snapshot()["agents"]["running"], 1)
            finally:
                offline.unlink()
            self.release(1)
            self.waits_for(lambda: self.calls(2), "recovered host did not advance waiting queue")
            self.assertFalse(self.calls(3))


if __name__ == "__main__":
    unittest.main()
