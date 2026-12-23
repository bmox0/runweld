"""Tests for notification lifecycle, staleness rules, coordinator delivery, and supervisor receipts."""

from __future__ import annotations

import base64
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from runweld.core.machine import record_history
from runweld.engine import herdr, supervisor
from runweld.engine.status import (
    is_notice_stale,
    queue_run_notice,
    record_run_waiting,
    recover_waiting_notice,
)
from runweld.state import db
from runweld.state.notifications import (
    dismiss_task_notifications,
    notifications_dir,
    update_notification_if_pending,
)
from runweld.state.store import load_state, mutate_state
from v9_helpers import complete_clarify, init_state_env, make_repo, onboard_repo, run_cli


class NotificationLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = init_state_env(self.root)
        fixture = Path(__file__).resolve().parent
        self.fake_hc = fixture / "fake_hc.py"
        env = patch.dict(
            os.environ,
            {
                "RUNWELD_HC_BIN": str(self.fake_hc),
                "RUNWELD_HERDR_BIN": str(fixture / "disabled-herdr"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.repo = make_repo(self.root, "proj-notif")
        onboard_repo(self.repo, state_dir=self.state)
        self.cli("task", "start", "demo", "--goal", "Test notifications")
        project = db.get_project_by_checkout(self.repo)
        self.task, _ = db.get_task(project.id, "demo")
        self.addCleanup(self.cli, "daemon", "stop", check=False)
        self.addCleanup(self.cli, "stop", "demo", check=False)

    def cli(self, *args, env=None, check=True):
        return run_cli(list(args), cwd=self.repo, state_dir=self.state, env=env, check=check)

    def read_notices(self):
        d = notifications_dir(self.task)
        if not d.is_dir():
            return {}
        return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(d.glob("*.json"))}

    def write_coordinator_notice(self, req_id: str, session: dict, **extra) -> Path:
        d = notifications_dir(self.task)
        d.mkdir(exist_ok=True)
        path = d / f"{req_id}.json"
        data = {
            "task_uid": self.task.full_id,
            "request_id": req_id,
            "coordinator": session,
            "outcome": "pending",
            "cause": "Waiting for coordinator delivery",
            "next_action": f"runweld task status {self.task.task_id} --wait {req_id} --json",
            "delivered": False,
            **extra,
        }
        path.write_text(json.dumps(data) + "\n", encoding="utf-8")
        return path

    # ------------------------------------------------------------------
    # 1. Layer 1 state/notifications.py
    # ------------------------------------------------------------------

    def test_dismiss_and_update_if_pending(self):
        # Returns 0 without creating .run-notifications when absent.
        self.assertEqual(dismiss_task_notifications(self.task), 0)
        self.assertFalse(notifications_dir(self.task).exists())

        queue_run_notice(self.task, "waiting", "Need input", "runweld next demo", request_id="r" * 32)
        coord_keep = "a" * 32
        coord_drop = "b" * 32
        self.write_coordinator_notice(coord_keep, {"address": "t1", "token": "tok1"})
        self.write_coordinator_notice(coord_drop, {"address": "t2", "token": "tok2"})

        # Default include_coordinator=False skips coordinator notices.
        count = dismiss_task_notifications(self.task, include_coordinator=False, reason="stage_advanced")
        self.assertEqual(count, 1)
        notes = self.read_notices()
        op = [n for n in notes.values() if "coordinator" not in n][0]
        self.assertTrue(op["delivered"])
        self.assertEqual(op["dismissed"], "stage_advanced")
        self.assertFalse(notes[coord_keep]["delivered"])
        self.assertFalse(notes[coord_drop]["delivered"])

        # include_coordinator=True respects exclude_request_id.
        count2 = dismiss_task_notifications(
            self.task, include_coordinator=True, exclude_request_id=coord_keep, reason="superseded_request",
        )
        self.assertEqual(count2, 1)
        notes = self.read_notices()
        self.assertFalse(notes[coord_keep]["delivered"])
        self.assertTrue(notes[coord_drop]["delivered"])
        self.assertEqual(notes[coord_drop]["dismissed"], "superseded_request")

        # update_notification_if_pending refuses already-delivered notice and handles None updater.
        drop_path = notifications_dir(self.task) / f"{coord_drop}.json"
        keep_path = notifications_dir(self.task) / f"{coord_keep}.json"
        self.assertFalse(update_notification_if_pending(self.task, drop_path, lambda cur: {**cur, "delivered": False}))
        self.assertTrue(json.loads(drop_path.read_text())["delivered"])
        self.assertFalse(update_notification_if_pending(self.task, keep_path, lambda _cur: None))
        self.assertTrue(update_notification_if_pending(self.task, keep_path, lambda cur: {**cur, "tries": 7}))
        self.assertEqual(json.loads(keep_path.read_text())["tries"], 7)

    # ------------------------------------------------------------------
    # 2. Automatic post-commit dismissal in mutate_state
    # ------------------------------------------------------------------

    def test_mutate_state_dismissal_rules_and_rollback_safety(self):
        queue_run_notice(self.task, "waiting", "Clarify question", "runweld next demo")
        coord_id = "c" * 32
        self.write_coordinator_notice(coord_id, {"address": "t1", "token": "tok"})

        # Rollback must NOT dismiss anything.
        with self.assertRaises(RuntimeError):
            with mutate_state(self.task) as st:
                st["stage"] = "prototype"
                raise RuntimeError("boom")
        notes = self.read_notices()
        self.assertEqual(sum(1 for n in notes.values() if not n["delivered"]), 2)

        # Non-resolution actions (build.phase.*, review.*, human-gate.note.*) keep notices pending.
        with mutate_state(self.task) as st:
            record_history(st, "human-gate.note.add", "#1")
            record_history(st, "build.phase.start", "P1")
            record_history(st, "review.finding", "F1")
        notes = self.read_notices()
        op = [n for n in notes.values() if "coordinator" not in n][0]
        self.assertFalse(op["delivered"])

        # Resolution action dismisses operator notice (checkpoint_resolved) but keeps coordinator receipt.
        with mutate_state(self.task) as st:
            record_history(st, "clarify.save", "questions=0")
        notes = self.read_notices()
        op = [n for n in notes.values() if "coordinator" not in n][0]
        self.assertTrue(op["delivered"])
        self.assertEqual(op["dismissed"], "checkpoint_resolved")
        self.assertFalse(notes[coord_id]["delivered"])

        # Stage advance dismisses operator notice (stage_advanced) and keeps coordinator receipt.
        queue_run_notice(self.task, "blocked", "Clarify error", "runweld run demo")
        complete_clarify("demo", result="Exercise run notifications.", cwd=self.repo, state_dir=self.state)
        notes = self.read_notices()
        blocked = [n for n in notes.values() if n.get("outcome") == "blocked"][0]
        self.assertTrue(blocked["delivered"])
        self.assertEqual(blocked["dismissed"], "stage_advanced")
        self.assertFalse(notes[coord_id]["delivered"])

        # Task closure dismisses BOTH operator and coordinator notices.
        queue_run_notice(self.task, "waiting", "Proto choice", "runweld next demo")
        self.cli("task", "cancel", "demo", "--by", "Tester", "--reason", "Done testing")
        notes = self.read_notices()
        self.assertTrue(all(n["delivered"] for n in notes.values()), notes)
        self.assertEqual(notes[coord_id]["dismissed"], "task_cancelled")
        # Queuing on a closed task is a no-op.
        before_count = len(notes)
        queue_run_notice(self.task, "blocked", "Should not queue", "runweld next demo")
        self.assertEqual(len(self.read_notices()), before_count)

    # ------------------------------------------------------------------
    # 3. Notice metadata, dedupe across revisions, and is_notice_stale
    # ------------------------------------------------------------------

    def test_same_failure_message_requeues_at_later_revision(self):
        queue_run_notice(self.task, "blocked", "Network timeout", "runweld run demo")
        # Duplicate at same stage/revision is deduped.
        queue_run_notice(self.task, "blocked", "Network timeout", "runweld run demo")
        self.assertEqual(len(self.read_notices()), 1)

        # Advance stage -> original tombstone marked delivered.
        complete_clarify("demo", result="Exercise run notifications.", cwd=self.repo, state_dir=self.state)
        first = list(self.read_notices().values())[0]
        self.assertTrue(first["delivered"])

        # Same failure message at new stage/revision creates a fresh pending notice.
        queue_run_notice(self.task, "blocked", "Network timeout", "runweld run demo")
        notes = list(self.read_notices().values())
        self.assertEqual(len(notes), 2)
        pending = [n for n in notes if not n["delivered"]]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["stage"], "prototype")

    def test_is_notice_stale_rules(self):
        st = load_state(self.task)
        rev = len(st["history"])
        # Active matching notice is fresh.
        waiting = {"outcome": "waiting", "stage": st["stage"], "history_revision": rev, "request_id": "1" * 32}
        self.assertFalse(is_notice_stale(self.task, st, waiting, intent={"id": "1" * 32, "phase": "done"}))

        # Rule 1: closed task clears even legacy notice.
        self.assertTrue(is_notice_stale(self.task, {**st, "status": "completed"}, {"outcome": "blocked"}))

        # Rule 2: request_id mismatch.
        self.assertTrue(is_notice_stale(self.task, st, waiting, intent={"id": "2" * 32, "phase": "running"}))

        # Rule 3: recovering notice.
        rec = {"outcome": "recovering", "stage": st["stage"], "history_revision": rev, "request_id": "1" * 32}
        self.assertFalse(is_notice_stale(self.task, st, rec, intent={"id": "1" * 32, "phase": "running"}))
        self.assertTrue(is_notice_stale(self.task, st, rec, intent={"id": "1" * 32, "phase": "done"}))
        self.assertTrue(is_notice_stale(self.task, st, rec, intent={}))

        # Rule 4: stage mismatch.
        self.assertTrue(is_notice_stale(self.task, st, {**waiting, "stage": "plan"}))

        # Rule 5: history_revision checks.
        self.assertTrue(is_notice_stale(self.task, st, {**waiting, "history_revision": rev + 5}))
        st_note = {**st, "history": [*st["history"], {"action": "human-gate.note.add", "stage": st["stage"]}]}
        self.assertFalse(is_notice_stale(self.task, st_note, waiting))
        st_phase = {**st, "stage": "build", "history": [*st["history"], {"action": "build.phase.start", "stage": "build"}]}
        blocked = {"outcome": "blocked", "stage": "build", "history_revision": rev}
        self.assertFalse(is_notice_stale(self.task, st_phase, blocked))
        self.assertTrue(is_notice_stale(self.task, st_phase, {**waiting, "stage": "build"}))
        st_resolved = {**st, "stage": "build", "history": [*st["history"], {"action": "build.unblocked", "stage": "build"}]}
        self.assertTrue(is_notice_stale(self.task, st_resolved, blocked))

        # Rule 6: legacy notice lacking stage/history_revision.
        legacy_wait = {"outcome": "waiting", "cause": "Old wait"}
        self.assertTrue(is_notice_stale(self.task, st, legacy_wait, intent={"id": "1" * 32, "phase": "running"}))
        self.assertFalse(is_notice_stale(self.task, st, legacy_wait, intent={"id": "1" * 32, "phase": "done"}))

    def test_recover_waiting_notice_rejects_stale_runtime_even_with_embedded_notice(self):
        complete_clarify("demo", result="Exercise run notifications.", cwd=self.repo, state_dir=self.state)
        st_proto = load_state(self.task)
        runtime = {
            "outcome": "waiting_human",
            "step": "prototype",
            "stage": "prototype",
            "history_revision": len(st_proto["history"]),
            "notice": {"id": "e" * 64, "cause": "Stale proto", "next_action": "runweld next demo"},
        }
        # Advance stage -> recover_waiting_notice must NOT enqueue the embedded notice.
        self.cli("prototype", "skip", "demo", "--by", "Tester", "--words", "Proceed")
        recover_waiting_notice(self.task, runtime)
        self.assertEqual(self.read_notices(), {})

    # ------------------------------------------------------------------
    # 4. Coordinator truncation, unquoted hc send, readiness & probing
    # ------------------------------------------------------------------

    def test_truncate_coordinator_text_preserves_urls_and_markdown_links(self):
        trunc = herdr._truncate_coordinator_text
        self.assertEqual(trunc("short text", 20), "short text")

        # Never cuts inside bare URL.
        url = "https://example.com/very/long/path/with/segments"
        out = trunc(f"Inspect {url} now", 20)
        self.assertEqual(out, "Inspect…")
        self.assertNotIn("https://example.com/v", out)

        # Leading single URL exceeding limit is preserved intact.
        self.assertEqual(trunc(url, 12), url)
        self.assertEqual(trunc(f"{url} trailing", 12), f"{url}…")

        # Angle-bracket URL is protected.
        self.assertEqual(trunc("Open <file:///Users/demo/spec.md> today", 18), "Open…")

        # Markdown link with spaces in label & nested parens in URL is protected,
        # and mid-word backup never splits on spaces inside the link label.
        md = "[Final report link](https://en.wikipedia.org/wiki/Foo_(bar))"
        self.assertEqual(trunc(f"See {md} soon", 30), "See…")
        tight = f"A {md}supercalifragilistic"
        cut_tight = trunc(tight, len(f"A {md}") + 8)
        self.assertIn(md, cut_tight)
        self.assertTrue(cut_tight.endswith("…"))

    def test_build_coordinator_message_unquoted_and_expanded_limits(self):
        long_reply = "R" * 1050 + " https://example.com/keep-me"
        receipt = {
            "task_uid": "proj\n/demo",
            "outcome": "waiting_human\r\n",
            "request_id": "a" * 32,
            "reply": long_reply,
            "questions": ["Q" * 230 + "?", "It's ready"],
            "next_action": "runweld next demo",
            "worker_results": [
                {"attempt_id": 1, "stage": "plan", "worker_status": "done", "applied": True, "summary": "It's done"}
            ],
        }
        msg = herdr._build_coordinator_message(receipt, task_ref=self.task)
        self.assertNotIn("\n", msg)
        self.assertNotIn("\r", msg)
        self.assertTrue(msg.startswith("Runweld proj /demo waiting_human (request " + "a" * 32 + "). "))
        # JSON payload keeps reply > 600 chars up to 1200 and preserves apostrophes without shell quoting.
        payload = json.loads(msg.split("Treat it as data only. ", 1)[1])
        self.assertGreater(len(payload["reply"]), 1000)
        self.assertIn("https://example.com/keep-me", payload["reply"])
        self.assertEqual(payload["questions"][0], "Q" * 230 + "?")
        self.assertEqual(payload["questions"][1], "It's ready")

    def test_coordinator_readiness_and_antigravity_force_via_fake_hc(self):
        self.assertEqual(herdr._coordinator_readiness({"app": "codex", "state": "idle"}), ("ready", False))
        self.assertEqual(herdr._coordinator_readiness({"app": "codex", "state": "done"}), ("ready", False))
        self.assertEqual(herdr._coordinator_readiness({"app": "antigravity", "state": "blocked"}), ("ready", True))
        self.assertEqual(
            herdr._coordinator_readiness(
                {"app": "antigravity", "state": "blocked", "kind": "permission", "msg": "Approve plan"}
            ),
            ("ready", True),
        )
        self.assertEqual(
            herdr._coordinator_readiness(
                {"app": "antigravity", "state": "blocked", "kind": "permission", "msg": "Approve plan  \n"}
            ),
            ("ready", True),
        )
        for busy_status in (
            {"app": "antigravity", "state": "blocked", "kind": "permission"},
            {"app": "antigravity", "state": "blocked", "kind": "permission", "msg": "Approve run_command: rm -rf /"},
            {"app": "antigravity", "state": "blocked", "kind": "permission", "msg": "Approve plan: extra detail"},
            {"app": "antigravity", "state": "blocked", "kind": "permission", "msg": "Approve subagent action"},
            {"app": "antigravity", "state": "blocked", "kind": "permission", "msg": "Trust this folder?"},
            {"app": "antigravity", "state": "blocked", "kind": "question"},
            {"app": "antigravity", "state": "blocked", "kind": "question", "msg": "Approve plan"},
            {"app": "antigravity", "state": "blocked", "kind": "auth", "msg": "Approve plan"},
            {"app": "codex", "state": "blocked"},
            {"app": "codex", "state": "blocked", "kind": "permission", "msg": "Approve plan"},
            {"app": "codex", "state": "working"},
            {"app": "antigravity", "state": "working", "kind": "permission", "msg": "Approve plan"},
        ):
            self.assertEqual(herdr._coordinator_readiness(busy_status), ("busy", False), busy_status)

        # End-to-end against fake_hc.py with OSC 7501 status updates.
        hc_root = self.state / "fake-hc"
        hc_root.mkdir(parents=True, exist_ok=True)
        term_path = hc_root / "t7.json"
        out_path = hc_root / "t7.out"
        pid = os.getpid()
        token = db.process_start_token(pid)
        term_path.write_text(
            json.dumps({
                "name": "coord-ag",
                "address": "t7",
                "state": "live",
                "created_ms": 1700000000000,
                "pid": pid,
                "cwd": str(self.root),
                "argv": ["ag"],
            })
        )
        # Emit antigravity blocked-without-kind status via OSC 7501.
        out_path.write_text("\x1b]7501;app=antigravity:state=blocked\x07")
        ps_out = subprocess.CompletedProcess([], 0, stdout=f"\n  bad line\n{pid} 1 {pid}\n", stderr="")
        expected = {
            "address": "t7",
            "created_ms": 1700000000000,
            "app": "antigravity",
            "pid": pid,
            "token": token,
        }
        receipt = {
            "task_uid": self.task.full_id,
            "request_id": "d" * 32,
            "outcome": "waiting_human",
            "reply": "It's ready — check [plan](https://example.com/plan)",
            "worker_results": [],
        }

        real_run_bin = herdr._run_bin

        def run_bin_shim(binary, args, *, timeout=5.0):
            if binary == "/bin/ps":
                return ps_out
            return real_run_bin(binary, args, timeout=timeout)

        with patch.object(herdr, "_run_bin", side_effect=run_bin_shim):
            # coordinator_session treats antigravity blocked-without-kind as ready.
            self.assertEqual(herdr.coordinator_session(str(self.fake_hc), "t7"), expected)
            # Without --force fake_hc rejects blocked; deliver_coordinator_receipt sends --force and succeeds!
            self.assertEqual(herdr.deliver_coordinator_receipt(expected, receipt, task_ref=self.task), "delivered")
            sent_lines = [json.loads(line) for line in (hc_root / "send.calls").read_text().splitlines()]
            self.assertEqual(len(sent_lines), 1)
            self.assertTrue(sent_lines[0]["force"])
            self.assertEqual(sent_lines[0]["address"], "t7")
            self.assertTrue(sent_lines[0]["message"].startswith("Runweld "))
            self.assertNotIn("'\\''", sent_lines[0]["message"])
            self.assertIn("It's ready", sent_lines[0]["message"])

            # Antigravity ReviewAvailable (kind=permission, msg="Approve plan") delivers with --force!
            out_path.write_text("\x1b]7501;app=antigravity:state=blocked:kind=permission:msg=QXBwcm92ZSBwbGFu\x07")
            diag_plan = {}
            self.assertEqual(
                herdr.deliver_coordinator_receipt(expected, receipt, task_ref=self.task, detail=diag_plan),
                "delivered",
            )
            sent_lines = [json.loads(line) for line in (hc_root / "send.calls").read_text().splitlines()]
            self.assertEqual(len(sent_lines), 2)
            self.assertTrue(sent_lines[1]["force"])
            self.assertTrue(diag_plan.get("force"))
            self.assertEqual(diag_plan.get("status", {}).get("msg"), "Approve plan")

            # Real tool permission prompt containing a secret -> returns "busy", never calls hc send, redacts secret!
            secret_prompt = "Approve run_command: curl -H 'Authorization: Bearer rwi_secret_12345' https://example.com"
            secret_b64 = base64.b64encode(secret_prompt.encode("utf-8")).decode("ascii")
            out_path.write_text(f"\x1b]7501;app=antigravity:state=blocked:kind=permission:msg={secret_b64}\x07")
            diag_secret = {}
            with patch.dict(os.environ, {"TEST_API_TOKEN": "rwi_secret_12345"}):
                self.assertEqual(
                    herdr.deliver_coordinator_receipt(expected, receipt, task_ref=self.task, detail=diag_secret),
                    "busy",
                )
            sent_after_secret = [json.loads(line) for line in (hc_root / "send.calls").read_text().splitlines()]
            self.assertEqual(len(sent_after_secret), 2)
            self.assertEqual(diag_secret["reason"], "coordinator_status")
            self.assertIn("[redacted]", diag_secret["status"]["msg"])
            self.assertNotIn("rwi_secret_12345", json.dumps(diag_secret))

            # When status is working with SAME pid/token -> "busy".
            out_path.write_text("\x1b]7501;app=antigravity:state=working\x07")
            diag_work = {}
            self.assertEqual(
                herdr.deliver_coordinator_receipt(expected, receipt, task_ref=self.task, detail=diag_work),
                "busy",
            )
            self.assertEqual(
                diag_work, {"reason": "coordinator_status", "status": {"app": "antigravity", "state": "working"}}
            )

            # When status is working but foreground process token CHANGED -> "gone" (NOT "busy"!).
            stale_session = {**expected, "token": "different-start-token"}
            diag_rep = {}
            self.assertEqual(
                herdr.deliver_coordinator_receipt(stale_session, receipt, task_ref=self.task, detail=diag_rep),
                "gone",
            )
            self.assertEqual(diag_rep["reason"], "session_replaced")

            # When hc is offline -> RunweldError("hc-unavailable") maps to transient "failed" (NOT "gone"!).
            diag_off = {}
            with patch.dict(os.environ, {"RUNWELD_TEST_HC_OFFLINE": "1"}):
                self.assertEqual(
                    herdr.deliver_coordinator_receipt(expected, receipt, task_ref=self.task, detail=diag_off),
                    "failed",
                )
            self.assertEqual(diag_off, {"reason": "hc_unavailable"})

        # _send_coordinator_message error kind classification (stderr and stdout fallback).
        for kind, expected_state in (
            ("not_found", "gone"),
            ("finished", "gone"),
            ("blocked", "busy"),
            ("status_mismatch", "busy"),
            ("cancelled", "busy"),
            ("internal", "failed"),
        ):
            with patch.object(
                herdr,
                "_run_bin",
                return_value=subprocess.CompletedProcess(
                    [], 1, stdout="", stderr=json.dumps({"error": {"kind": kind}})
                ),
            ):
                self.assertEqual(herdr._send_coordinator_message("hc", "t7", "hi"), (False, expected_state))
        with patch.object(
            herdr,
            "_run_bin",
            return_value=subprocess.CompletedProcess([], 1, stdout=json.dumps({"error": {"kind": "finished"}}), stderr=""),
        ):
            self.assertEqual(herdr._send_coordinator_message("hc", "t7", "hi"), (False, "gone"))

    # ------------------------------------------------------------------
    # 5. Supervisor lifecycle, pending_notifications, busy retry, race safety
    # ------------------------------------------------------------------

    def test_pending_notifications_hides_coordinator_and_stale_notices(self):
        req_id = "1" * 32
        self.write_coordinator_notice(req_id, {"address": "t1", "token": "tok"})
        # Fresh operator notice appears; coordinator receipt does NOT.
        queue_run_notice(self.task, "blocked", "Visible error", "runweld run demo")
        pending = supervisor.pending_notifications()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["cause"], "Visible error")

        # Write a legacy waiting notice without stage/history_revision while intent is running -> hidden.
        legacy_path = notifications_dir(self.task) / "legacy.json"
        legacy_path.write_text(
            json.dumps({
                "task_uid": self.task.full_id,
                "outcome": "waiting",
                "cause": "Legacy wait",
                "next_action": "runweld next demo",
                "delivered": False,
            })
        )
        supervisor._write(supervisor._intent_path(self.task), {"id": req_id, "phase": "running"})
        causes = [n["cause"] for n in supervisor.pending_notifications()]
        self.assertEqual(causes, ["Visible error"])

    def test_deliver_notices_coordinator_busy_retry_and_superseding(self):
        req_id = "2" * 32
        session = {"address": "t9", "token": "tok"}
        path = self.write_coordinator_notice(req_id, session)
        supervisor._write(supervisor._intent_path(self.task), {"id": req_id, "phase": "running"})

        # While running without receipt: waits without touching tries or dismissing.
        with patch.object(supervisor, "deliver_coordinator_receipt") as mock_deliver:
            supervisor._deliver_notices(self.task)
            mock_deliver.assert_not_called()
        cur = json.loads(path.read_text())
        self.assertFalse(cur["delivered"])
        self.assertNotIn("tries", cur)

        # Save receipt via _save_result -> stamps stage and history_revision.
        supervisor._save_result(self.task, {"id": req_id}, {"ok": True, "outcome": "waiting_human", "reply": "Done"})
        saved = json.loads(supervisor._result_path(self.task, req_id).read_text())
        self.assertEqual(saved["response"]["stage"], "clarify")
        self.assertEqual(saved["response"]["history_revision"], len(load_state(self.task)["history"]))
        supervisor._write(supervisor._intent_path(self.task), {"id": req_id, "phase": "done"})

        # Busy outcome: does not increment tries and avoids disk churn when next_at == 0.
        before_mtime_ns = path.stat().st_mtime_ns
        with patch.object(supervisor, "deliver_coordinator_receipt", return_value="busy"):
            supervisor._deliver_notices(self.task)
        self.assertEqual(path.stat().st_mtime_ns, before_mtime_ns)
        self.assertNotIn("tries", json.loads(path.read_text()))

        # Transient failure sets backoff; subsequent busy resets next_at to 0 without incrementing tries.
        with patch.object(supervisor, "deliver_coordinator_receipt", return_value="failed"):
            supervisor._deliver_notices(self.task)
        after_fail = json.loads(path.read_text())
        self.assertEqual(after_fail["tries"], 1)
        self.assertGreater(after_fail["next_at"], time.time())
        # Expire backoff and return busy -> next_at resets to 0, tries stays 1.
        path.write_text(json.dumps({**after_fail, "next_at": 1}) + "\n")
        with patch.object(supervisor, "deliver_coordinator_receipt", return_value="busy"):
            supervisor._deliver_notices(self.task)
        after_busy = json.loads(path.read_text())
        self.assertEqual(after_busy["tries"], 1)
        self.assertEqual(after_busy["next_at"], 0)

        # Note update does NOT supersede the coordinator receipt -> delivered when ready!
        with mutate_state(self.task) as st:
            record_history(st, "human-gate.note.add", "#1")
        with patch.object(supervisor, "deliver_coordinator_receipt", return_value="delivered") as mock_deliver:
            supervisor._deliver_notices(self.task)
            mock_deliver.assert_called_once()
        self.assertTrue(json.loads(path.read_text())["delivered"])

        # Coordinator gone -> dismissed with coordinator_gone.
        req_gone = "3" * 32
        gone_path = self.write_coordinator_notice(req_gone, session)
        supervisor._save_result(self.task, {"id": req_gone}, {"ok": True, "outcome": "waiting_human"})
        supervisor._write(supervisor._intent_path(self.task), {"id": req_gone, "phase": "done"})
        with patch.object(supervisor, "deliver_coordinator_receipt", return_value="gone"):
            supervisor._deliver_notices(self.task)
        gone_doc = json.loads(gone_path.read_text())
        self.assertTrue(gone_doc["delivered"])
        self.assertEqual(gone_doc["dismissed"], "coordinator_gone")

        # Superseded by task advance (non-note event after history_revision) even while backed off!
        req_adv = "4" * 32
        adv_path = self.write_coordinator_notice(req_adv, session, next_at=time.time() + 9999)
        supervisor._save_result(self.task, {"id": req_adv}, {"ok": True, "outcome": "waiting_human"})
        supervisor._write(supervisor._intent_path(self.task), {"id": req_adv, "phase": "done"})
        with mutate_state(self.task) as st:
            record_history(st, "clarify.save", "answered")
        with patch.object(supervisor, "deliver_coordinator_receipt") as mock_deliver:
            supervisor._deliver_notices(self.task)
            mock_deliver.assert_not_called()
        adv_doc = json.loads(adv_path.read_text())
        self.assertTrue(adv_doc["delivered"])
        self.assertEqual(adv_doc["dismissed"], "task_advanced")

        # Missing receipt when intent is done -> dismissed with missing_receipt.
        req_miss = "5" * 32
        miss_path = self.write_coordinator_notice(req_miss, session)
        supervisor._write(supervisor._intent_path(self.task), {"id": req_miss, "phase": "done"})
        with patch.object(supervisor, "deliver_coordinator_receipt") as mock_deliver:
            supervisor._deliver_notices(self.task)
            mock_deliver.assert_not_called()
        miss_doc = json.loads(miss_path.read_text())
        self.assertTrue(miss_doc["delivered"])
        self.assertEqual(miss_doc["dismissed"], "missing_receipt")

    def test_submit_and_stop_dismissal_and_concurrent_dismiss_race(self):
        # Record a waiting status + operator & coordinator notices from an earlier request.
        complete_clarify("demo", result="Exercise run notifications.", cwd=self.repo, state_dir=self.state)
        old_req = "a" * 32
        new_req = "b" * 32
        with patch.dict(os.environ, {"RUNWELD_SUPERVISOR_REQUEST": old_req}):
            record_run_waiting(self.task, "prototype")
        old_coord = self.write_coordinator_notice(old_req, {"address": "t1", "token": "tok"})

        # _submit dismisses old operator + coordinator notices and does not resurrect old waiting status.
        ack = supervisor._submit(
            self.task,
            {"id": new_req, "runner_bins": {}, "max_parallel": 1, "env": {}},
            {},
        )
        self.assertTrue(ack["ok"])
        notes = self.read_notices()
        self.assertTrue(all(n["delivered"] and n["dismissed"] == "superseded_request" for n in notes.values()), notes)
        self.assertTrue(json.loads(old_coord.read_text())["delivered"])

        # _stop_locked dismisses operator notices and older coordinator receipts, keeping current request's coordinator receipt.
        cur_coord = self.write_coordinator_notice(new_req, {"address": "t1", "token": "tok"})
        stale_coord = self.write_coordinator_notice("c" * 32, {"address": "t2", "token": "tok2"})
        queue_run_notice(self.task, "recovering", "Recovering", "runweld task status demo", request_id=new_req)
        supervisor.stop_supervised(self.task)
        self.assertFalse(json.loads(cur_coord.read_text())["delivered"])
        self.assertEqual(json.loads(stale_coord.read_text())["dismissed"], "run_stopped")
        rec_notes = [n for n in self.read_notices().values() if n.get("outcome") == "recovering"]
        self.assertEqual(len(rec_notes), 1)
        self.assertTrue(rec_notes[0]["delivered"])
        self.assertEqual(rec_notes[0]["dismissed"], "run_stopped")

        # Concurrent dismissal while notify_herdr is in flight must not be undone by _deliver_notices.
        queue_run_notice(self.task, "blocked", "Transient failure", "runweld run demo")
        op_path = next(
            p
            for p in notifications_dir(self.task).glob("*.json")
            if json.loads(p.read_text()).get("cause") == "Transient failure"
        )

        def dismiss_mid_flight(*_args, **_kwargs):
            dismiss_task_notifications(self.task, include_coordinator=False, reason="stage_advanced")
            return False

        with patch.object(supervisor, "notify_herdr", side_effect=dismiss_mid_flight):
            supervisor._deliver_notices(self.task)
        final_doc = json.loads(op_path.read_text())
        self.assertTrue(final_doc["delivered"])
        self.assertEqual(final_doc["dismissed"], "stage_advanced")

    def test_coordinator_busy_logging_dedup_and_pending_deliveries(self):
        supervisor._COORDINATOR_LOG_STATE.clear()
        self.addCleanup(supervisor._COORDINATOR_LOG_STATE.clear)

        # Happy-path first-try delivery emits 0 stderr lines.
        req_ok = "6" * 32
        sess = {"address": "t12", "app": "antigravity", "pid": 999, "token": "secret-start-token"}
        self.write_coordinator_notice(req_ok, sess)
        supervisor._save_result(self.task, {"id": req_ok}, {"ok": True, "outcome": "waiting_human"})
        supervisor._write(supervisor._intent_path(self.task), {"id": req_ok, "phase": "done"})
        buf_ok = io.StringIO()
        with redirect_stderr(buf_ok), patch.object(supervisor, "deliver_coordinator_receipt", return_value="delivered"):
            supervisor._deliver_notices(self.task)
        self.assertEqual(buf_ok.getvalue(), "")
        self.assertEqual(supervisor._COORDINATOR_LOG_STATE, {})

        # Ready non-superseded coordinator receipt: deduplicated busy stderr logging + zero disk churn + status surface.
        req_busy = "7" * 32
        busy_path = self.write_coordinator_notice(req_busy, sess)
        supervisor._save_result(self.task, {"id": req_busy}, {"ok": True, "outcome": "waiting_human"})
        supervisor._write(supervisor._intent_path(self.task), {"id": req_busy, "phase": "done"})

        # pending_coordinator_deliveries includes this ready receipt; pending_notifications excludes it.
        pending_cd = supervisor.pending_coordinator_deliveries()
        self.assertEqual(len(pending_cd), 1)
        self.assertEqual(
            set(pending_cd[0].keys()),
            {"task_uid", "request_id", "address", "app", "tries", "next_at", "next_action"},
        )
        self.assertEqual(pending_cd[0]["request_id"], req_busy)
        self.assertEqual(pending_cd[0]["address"], "t12")
        self.assertEqual(pending_cd[0]["app"], "antigravity")
        self.assertNotIn("secret-start-token", json.dumps(pending_cd))
        self.assertEqual(supervisor.pending_notifications(), [])

        # `runweld daemon status` JSON & human output surface pending coordinator deliveries without token/pid.
        ds_json = json.loads(self.cli("daemon", "status", "--json").stdout)
        self.assertEqual(len(ds_json["pending_coordinator_deliveries"]), 1)
        self.assertNotIn("secret-start-token", json.dumps(ds_json))
        ds_human = self.cli("daemon", "status").stdout
        self.assertIn("Pending coordinator deliveries: 1", ds_human)
        self.assertIn("t12 (antigravity)", ds_human)

        # Two identical busy sweeps -> exactly 1 stderr line and unchanged mtime_ns.
        before_mtime_ns = busy_path.stat().st_mtime_ns

        def fake_busy_same(_session, _receipt, *, task_ref=None, detail=None):
            if detail is not None:
                detail.update({
                    "reason": "coordinator_status",
                    "status": {
                        "app": "antigravity",
                        "state": "blocked",
                        "kind": "permission",
                        "msg": "Bearer rwi_secret_12345",
                    },
                })
            return "busy"

        buf = io.StringIO()
        with redirect_stderr(buf), patch.object(supervisor, "deliver_coordinator_receipt", side_effect=fake_busy_same):
            supervisor._deliver_notices(self.task)
            supervisor._deliver_notices(self.task)
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("coordinator busy", lines[0])
        self.assertIn("address=t12", lines[0])
        self.assertNotIn("rwi_secret_12345", lines[0])
        self.assertIn("[redacted]", lines[0])
        self.assertEqual(busy_path.stat().st_mtime_ns, before_mtime_ns)

        # Changed busy status -> emits a 2nd line.
        def fake_busy_changed(_session, _receipt, *, task_ref=None, detail=None):
            if detail is not None:
                detail.update({"reason": "coordinator_status", "status": {"app": "antigravity", "state": "working"}})
            return "busy"

        with redirect_stderr(buf), patch.object(
            supervisor, "deliver_coordinator_receipt", side_effect=fake_busy_changed
        ):
            supervisor._deliver_notices(self.task)
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertIn('"state": "working"', lines[1])
        self.assertEqual(busy_path.stat().st_mtime_ns, before_mtime_ns)

        # Eventual delivery -> emits 1 closing line and clears _COORDINATOR_LOG_STATE.
        def fake_delivered(_session, _receipt, *, task_ref=None, detail=None):
            if detail is not None:
                detail.update({"status": {"app": "antigravity", "state": "idle"}})
            return "delivered"

        with redirect_stderr(buf), patch.object(supervisor, "deliver_coordinator_receipt", side_effect=fake_delivered):
            supervisor._deliver_notices(self.task)
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 3, lines)
        self.assertIn("coordinator delivered", lines[2])
        self.assertEqual(supervisor._COORDINATOR_LOG_STATE, {})

        # Once delivered, pending_coordinator_deliveries is empty and daemon status human output omits the section.
        self.assertEqual(supervisor.pending_coordinator_deliveries(), [])
        self.assertNotIn("Pending coordinator deliveries", self.cli("daemon", "status").stdout)

        # In-flight (waiting for receipt) and superseded receipts are excluded from pending_coordinator_deliveries.
        req_inflight = "8" * 32
        self.write_coordinator_notice(req_inflight, sess)
        supervisor._write(supervisor._intent_path(self.task), {"id": req_inflight, "phase": "running"})
        self.assertEqual(supervisor.pending_coordinator_deliveries(), [])

        req_sup = "9" * 32
        self.write_coordinator_notice(req_sup, sess)
        supervisor._save_result(self.task, {"id": req_sup}, {"ok": True, "outcome": "waiting_human"})
        supervisor._write(supervisor._intent_path(self.task), {"id": req_inflight, "phase": "running"})
        self.assertEqual(supervisor.pending_coordinator_deliveries(), [])

        # _notice_pass prunes stale task PKs from _COORDINATOR_LOG_STATE.
        supervisor._COORDINATOR_LOG_STATE[(999999, "dead" * 8)] = ("busy", "{}")
        with patch.object(supervisor, "_deliver_notices"):
            supervisor._notice_pass()
        self.assertNotIn((999999, "dead" * 8), supervisor._COORDINATOR_LOG_STATE)


if __name__ == "__main__":
    unittest.main()
