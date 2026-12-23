from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runweld.core.schema import utc_now
from runweld.engine.inbox import _assemble_session_for_delivery
from runweld.engine.status import write_run_status
from runweld.state import db
from runweld.state.store import load_state, resolve_task_ref
from runweld.ui.snapshot import build_global_snapshot
from cli_helpers import init_state_env, make_repo, onboard_repo, run_cli


class ResourceStatusTest(unittest.TestCase):
    def test_resource_status(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_dir = init_state_env(tmp)
            repo = make_repo(tmp)
            onboard_repo(repo, slug="project", state_dir=state_dir)

            def cli(*args):
                return run_cli(list(args), cwd=repo, state_dir=state_dir, check=True).stdout

            cli("task", "start", "capacity", "--goal", "Show queue progress")
            ref = resolve_task_ref(factory_name="work", project_slug="project", task_id="capacity")
            with db.mutate_task_state(ref.pk) as st:
                st["stage"] = "build"
                st["plan"]["phases"] = [
                    {"n": n, "title": f"Task {n}", "status": "in progress", "waits": []} for n in (1, 2)
                ]
            pid = os.getpid()
            assert db.acquire_task_lease(ref.pk, owner_pid=pid)[0]

            def ticket(stage, role, subkey):
                with db.transaction() as conn:
                    return conn.execute(
                        "INSERT INTO resource_slots"
                        "(task_pk, kind, stage, role, subkey, request_id, owner_pid, owner_start_token, queued_at) "
                        "VALUES (?, 'agents', ?, ?, ?, 'test-request', ?, '', ?)",
                        (ref.pk, stage, role, subkey, pid, "2020-01-01T00:00:00Z"),
                    ).lastrowid

            def session(fields):
                return _assemble_session_for_delivery(
                    ref, load_state(ref), policy={"recipient": "test", "fields": fields},
                    seq=1, secrets=[], now_iso=utc_now(),
                )

            first = ticket("build", "implementer", "phase-1")
            second = ticket("build", "implementer", "phase-2")
            with patch.dict(os.environ, {"RUNWELD_SUPERVISOR_REQUEST": "test-request"}):
                write_run_status(ref, {
                    "outcome": "running", "pid": -1, "token": "retired-owner", "step": "build",
                })
                row, = json.loads(cli("task", "list", "--json"))
                assert row["state"] == "queued", f"ui#bounded-observation: a durable capacity wait is Queued: {row}"
                status = json.loads(cli("task", "status", "capacity", "--details", "--json"))
                route = json.loads(cli("next", "capacity", "--json"))
                assert status["state"] == route["state"] == "queued"
                assert not status["diagnostics"]["needs_inspection"]
                queue = status["display_status"]["queue"]
                assert [q["position"] for q in queue] == [1, 2]
                assert all(q["wait_seconds"] > 0 for q in queue)
                assert "(0/2 agent slots occupied)" in cli("next", "capacity")

                snapshot, etag = build_global_snapshot()
                task, = snapshot["projects"][0]["tasks"]
                assert task["state"] == "queued" and task["uid"] not in snapshot["running_tasks"]
                assert [phase["display_status"] for phase in task["plan"]["phases"]] == ["queued", "queued"]
                assert snapshot["resources"]["agents"] == {"running": 0, "queued": 2, "limit": 2}
                assert build_global_snapshot()[1] == etag

                queued_letter = session(["reason", "summary"])
                assert queued_letter["display_state"] == "idle" and queued_letter["notify_hint"] == "none", "inbox#queued-progress"
                assert "Queued" in queued_letter["reason"] and "position 2" in queued_letter["summary"]
                assert "reason" not in session(["goal"]) and "summary" not in session(["goal"])

                attempt = db.insert_attempt(
                    ref.pk, stage="build", subkey="phase-1", role="implementer", provider="openai",
                    model="fixture", status="running", owner_pid=pid,
                )
                with db.transaction() as conn:
                    conn.execute("UPDATE resource_slots SET attempt_id = ? WHERE id = ?", (attempt["id"], first))
                write_run_status(ref, {
                    "outcome": "running", "pid": pid, "token": db.process_start_token(pid),
                    "step": "build",
                })
                snapshot, mixed_etag = build_global_snapshot()
                task, = snapshot["projects"][0]["tasks"]
                assert mixed_etag != etag and task["state"] == "running"
                assert [phase["display_status"] for phase in task["plan"]["phases"]] == ["in progress", "queued"]
                assert task["display_status"]["queue"][0]["position"] == 1
                mixed_letter = session(["reason"])
                assert mixed_letter["display_state"] == "running" and mixed_letter["notify_hint"] == "none"
                assert "Queued" in mixed_letter["reason"] and "position 1" in mixed_letter["reason"]

                with db.transaction() as conn:
                    conn.execute("DELETE FROM resource_slots WHERE id IN (?, ?)", (first, second))
                db.finish_attempt(attempt["id"], status="done")
                with db.mutate_task_state(ref.pk) as st:
                    st["stage"] = "clarify"
                cli("clarify", "start", "capacity")
                cli("clarify", "save", "capacity", "--result", "Capacity view")
                prep = ticket("clarify", "planner", "prep-clarify-1")
                write_run_status(ref, {"outcome": "paused", "step": "clarify"})
                paused_route = json.loads(cli("next", "capacity", "--json"))
                assert paused_route["display_status"]["outcome"] == "paused"
                assert all(action["kind"] != "ask" for action in paused_route["actions"])
                assert session(["summary"])["notify_hint"] == "none", "inbox#queued-progress"

                with db.transaction() as conn:
                    conn.execute("DELETE FROM resource_slots WHERE id = ?", (prep,))
                with db.mutate_task_state(ref.pk) as st:
                    st["status"] = "completed"
                    st["stage"] = "finish"
                ticket("finish", "reporter", "final-report")
                snapshot, _ = build_global_snapshot()
                task, = snapshot["projects"][0]["tasks"]
                assert task["state"] == "completed" and task["display_status"]["queue"][0]["role"] == "reporter"


if __name__ == "__main__":
    unittest.main()
