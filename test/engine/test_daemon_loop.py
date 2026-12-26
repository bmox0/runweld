"""Tests for event-driven daemon loop, lazy state loading, and targeted supervisor queries."""

from __future__ import annotations

import json
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from runweld.core.models import ProjectRef, TaskRef
from runweld.core.schema import initial_task_state
from runweld.engine import supervisor
from runweld.state import db
from runweld.state.notifications import notifications_dir
from runweld.state.repos import resource_slots

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN_RUNWELD = REPO_ROOT / "bin" / "runweld"


def _minimal_run_cfg() -> dict[str, object]:
    return {
        "tiers": {
            "primary": {"provider": "claude", "model": "claude-opus"},
            "secondary": {"provider": "codex", "model": "gpt-5"},
        },
        "executors": {},
        "checks": {"full": [], "required": [], "phases": {}},
        "runtime": {},
        "requirements": {},
        "finish": {"how": "ff-only", "target": "main"},
    }


class TestDaemonLoop(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-daemon-loop-")
        self.root = Path(self._tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_file = self.state_dir / "runweld.db"
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "RUNWELD_STATE_DIR": str(self.state_dir),
                "RUNWELD_DISABLE_INBOX_WAKE": "1",
                "RUNWELD_DISABLE_FINAL_REPORT_WAKE": "1",
            },
            clear=False,
        )
        self._env_patch.start()
        self.project = self._register_project("personal", "demo")

    def tearDown(self) -> None:
        with mock.patch.dict(os.environ, {"RUNWELD_STATE_DIR": str(self.state_dir)}, clear=False):
            meta = supervisor._read(supervisor._daemon_record())
            pid = supervisor._live_pid(meta)
            if pid is not None and pid != os.getpid():
                supervisor.stop_daemon()
        supervisor._COORDINATOR_LOG_STATE.clear()
        self._env_patch.stop()
        self._tmp.cleanup()

    def _register_project(self, factory_name: str, slug: str) -> ProjectRef:
        factory_root = self.root / "factories" / factory_name
        factory_root.mkdir(parents=True, exist_ok=True)
        db.register_factory(factory_name, factory_root, db_file=self.db_file)
        existing = db.get_project_by_key(factory_name, slug, db_file=self.db_file)
        if existing is not None:
            return existing
        checkout = self.root / "repos" / factory_name / slug
        checkout.mkdir(parents=True, exist_ok=True)
        return db.register_project(factory_name, slug, checkout, db_file=self.db_file)

    def _insert_task(
        self,
        task_id: str,
        *,
        status: str = "active",
        poison_state_json: bool = False,
    ) -> TaskRef:
        worktree = self.root / "worktrees" / self.project.factory.name / self.project.slug / task_id
        worktree.mkdir(parents=True, exist_ok=True)
        task_dir = self.project.factory.root / "projects" / self.project.slug / "tasks" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        state = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal=f"Goal for {task_id}",
            bug=False,
            branch=f"task/{task_id}",
            base="a" * 40,
            worktree=str(worktree),
            run_config=_minimal_run_cfg(),
        )
        state["status"] = status
        tref = db.insert_task(
            self.project,
            task_id=task_id,
            folder=task_id,
            task_dir=task_dir,
            worktree=worktree,
            state=state,
            db_file=self.db_file,
        )
        if poison_state_json:
            with db.transaction(self.db_file) as conn:
                conn.execute("UPDATE tasks SET state_json = '{corrupt' WHERE pk = ?", (tref.pk,))
        return tref

    def test_idle_helpers_and_daemon_status_never_decode_closed_state_json(self) -> None:
        self._insert_task("closed-merged", status="merged", poison_state_json=True)
        self._insert_task("closed-completed", status="completed", poison_state_json=True)
        self._insert_task("closed-cancelled", status="cancelled", poison_state_json=True)
        self._insert_task("active-idle", status="active")

        with (
            mock.patch.object(db, "list_tasks", side_effect=AssertionError("db.list_tasks must not be called")),
            mock.patch.object(supervisor, "load_state", side_effect=AssertionError("load_state must not be called")),
        ):
            self.assertEqual(supervisor.pending_notifications(), [])
            self.assertEqual(supervisor.pending_coordinator_deliveries(), [])
            status = supervisor.daemon_status()
            self.assertFalse(status["running"])
            supervisor._notice_pass(settled_closed=set())
            supervisor._cleanup_pass(set(), [0], settled_closed=set())
            supervisor._stop_pass(settled_closed=set())

        env = {
            **os.environ,
            "RUNWELD_STATE_DIR": str(self.state_dir),
            "RUNWELD_DISABLE_INBOX_WAKE": "1",
            "RUNWELD_DISABLE_FINAL_REPORT_WAKE": "1",
        }
        proc = subprocess.run(
            [str(BIN_RUNWELD), "daemon", "status", "--json"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["pending_notifications"], [])
        self.assertEqual(payload["pending_coordinator_deliveries"], [])

    def test_idle_selector_uses_3s_sweep_and_wakes_immediately_on_inprocess_inbox_and_sigchld(self) -> None:
        self._insert_task("closed-1", status="merged", poison_state_json=True)
        self._insert_task("active-1", status="active")

        timeouts: list[float | None] = []
        second_select_entered = threading.Event()
        real_selector_cls = selectors.DefaultSelector

        class RecordingSelector:
            def __init__(self) -> None:
                self._inner = real_selector_cls()

            def register(self, fileobj, events, data=None):
                return self._inner.register(fileobj, events, data)

            def select(self, timeout: float | None = None):
                timeouts.append(timeout)
                if len(timeouts) == 2:
                    second_select_entered.set()
                return self._inner.select(timeout)

            def close(self) -> None:
                self._inner.close()

        def _trigger_wake_and_stop() -> None:
            self.assertTrue(second_select_entered.wait(timeout=3.0))
            t0 = time.monotonic()
            # In-process inbox wake invokes _DAEMON_WAKE_CALLBACK and wakes selector immediately.
            with mock.patch.dict(os.environ, {"RUNWELD_DISABLE_INBOX_WAKE": "0"}, clear=False):
                self.assertTrue(supervisor.wake_inbox_daemon())
            # Wait briefly for wake to be consumed, then stop via SIGTERM.
            deadline = time.monotonic() + 1.5
            while len(timeouts) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.0, f"in-process inbox wake took too long: {elapsed:.2f}s")
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(db, "list_tasks", side_effect=AssertionError("db.list_tasks must not be called")),
            mock.patch.object(supervisor, "load_state", side_effect=AssertionError("load_state must not be called")),
            mock.patch.object(supervisor, "_inbox_pass"),
            mock.patch.object(selectors, "DefaultSelector", RecordingSelector),
        ):
            driver = threading.Thread(target=_trigger_wake_and_stop, daemon=True)
            driver.start()
            t_start = time.monotonic()
            supervisor._serve_daemon()
            total_elapsed = time.monotonic() - t_start
            driver.join(timeout=2.0)

        self.assertGreaterEqual(len(timeouts), 2)
        self.assertIsNotNone(timeouts[0])
        assert timeouts[0] is not None
        self.assertGreaterEqual(timeouts[0], 0.0)
        self.assertLessEqual(timeouts[0], supervisor._DAEMON_ACTIVE_POLL_SECONDS)
        self.assertIsNotNone(timeouts[1])
        assert timeouts[1] is not None
        self.assertGreater(timeouts[1], 2.0)
        self.assertLessEqual(timeouts[1], supervisor._DAEMON_IDLE_SWEEP_SECONDS)
        self.assertLess(total_elapsed, 1.5)

    def test_live_daemon_wakes_immediately_on_socket_events_and_sigterm(self) -> None:
        self._insert_task("unrelated-closed", status="completed", poison_state_json=True)
        merged = self._insert_task("closed-merged", status="merged")
        active = self._insert_task("active-idle", status="active")

        started = supervisor.start_daemon()
        self.assertTrue(started["running"])
        control = supervisor._read(supervisor._daemon_record())
        port = int(control["port"])
        auth = str(control["auth"])

        # Let daemon enter its idle 3s selector sleep.
        time.sleep(0.15)

        # 1. inbox_wake over socket wakes immediately.
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            supervisor._send(sock, {"token": auth, "inbox_wake": True})
            ack = supervisor._receive(sock)
        self.assertTrue(ack["ok"])
        self.assertLess(time.monotonic() - t0, 0.8)

        # 2. final_report message over socket wakes immediately.
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            supervisor._send(
                sock,
                {
                    "token": auth,
                    "final_report": {
                        "project": self.project.key,
                        "task_id": merged.task_id,
                        "generation_id": "gen-test-1",
                        "runner_bins": {},
                        "hc_bin": None,
                        "env": {},
                    },
                },
            )
            ack = supervisor._receive(sock)
        self.assertTrue(ack["ok"])
        self.assertLess(time.monotonic() - t0, 0.8)
        self.assertTrue((merged.task_dir / ".final-report-hints.json").is_file())

        # 3. Run request over socket wakes immediately.
        req_id = "a" * 32
        t0 = time.monotonic()
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
            supervisor._send(
                sock,
                {
                    "token": auth,
                    "request": {
                        "id": req_id,
                        "project": self.project.key,
                        "task_id": active.task_id,
                        "runner_bins": {},
                        "max_parallel": 1,
                        "hc_bin": None,
                        "herdr_bin": None,
                        "grant_round": False,
                        "clear_blocker": False,
                        "prep": False,
                        "message": None,
                        "baseline_only": False,
                        "env": {},
                    },
                },
            )
            ack = supervisor._receive(sock)
        self.assertTrue(ack["ok"])
        self.assertLess(time.monotonic() - t0, 0.8)

        # 4. SIGTERM via stop_daemon shuts down immediately (well under 3s).
        t0 = time.monotonic()
        stopped = supervisor.stop_daemon()
        self.assertFalse(stopped["running"])
        self.assertLess(time.monotonic() - t0, 1.5)

    def test_sigchld_wakes_selector_immediately_on_child_exit(self) -> None:
        tref = self._insert_task("child-wake", status="active")
        req_id = "b" * 32
        supervisor._write(
            supervisor._intent_path(tref),
            {
                "id": req_id,
                "project": tref.project.key,
                "task_id": tref.task_id,
                "task_pk": tref.pk,
                "phase": "queued",
                "starts": 0,
            },
        )

        launched: list[subprocess.Popen[bytes]] = []
        select_calls: list[tuple[float, float | None]] = []
        real_selector_cls = selectors.DefaultSelector

        class TrackingSelector:
            def __init__(self) -> None:
                self._inner = real_selector_cls()

            def register(self, fileobj, events, data=None):
                return self._inner.register(fileobj, events, data)

            def select(self, timeout: float | None = None):
                t0 = time.monotonic()
                res = self._inner.select(timeout)
                select_calls.append((time.monotonic() - t0, timeout))
                return res

            def close(self) -> None:
                self._inner.close()

        def _fake_launch(_tref, _st, _intent, _env):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.08)"])
            launched.append(proc)
            # Write result immediately so daemon does not restart once child exits.
            supervisor._save_result(_tref, _intent, {"ok": True, "outcome": "waiting_human"})
            return proc

        def _stop_after_reap() -> None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if launched and launched[0].poll() is not None and len(select_calls) >= 2:
                    time.sleep(0.05)
                    break
                time.sleep(0.01)
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(supervisor, "_launch_driver", side_effect=_fake_launch),
            mock.patch.object(supervisor, "_inbox_pass"),
            mock.patch.object(selectors, "DefaultSelector", TrackingSelector),
        ):
            stopper = threading.Thread(target=_stop_after_reap, daemon=True)
            stopper.start()
            supervisor._serve_daemon()
            stopper.join(timeout=2.0)

        # Verify SIGCHLD wakes selector immediately even when active poll timeout is much longer.
        self.assertEqual(len(launched), 1)
        self.assertIsNotNone(launched[0].poll())
        active_timeouts = [t for _dur, t in select_calls[1:] if t is not None and t <= supervisor._DAEMON_ACTIVE_POLL_SECONDS + 1e-6]
        self.assertTrue(active_timeouts, f"expected active 0.25s timeout while child live, got {select_calls}")

    def test_tracked_forwarded_closed_task_still_reconciled_in_daemon_loop(self) -> None:
        tref = self._insert_task("forwarded-then-closed", status="active")
        req_id = "1" * 32

        # Submit via socket while active, then mark task closed before reconcile completes.
        def _close_after_submit(task_ref: TaskRef, request: dict[str, object], forwarded: dict[tuple[int, str], dict[str, str]]):
            ack = real_submit(task_ref, request, forwarded)
            st = db.load_task_state(task_ref.pk, db_file=self.db_file)
            st["status"] = "merged"
            with db.transaction(self.db_file) as conn:
                conn.execute(
                    "UPDATE tasks SET status = 'merged', state_json = ? WHERE pk = ?",
                    (json.dumps(st), task_ref.pk),
                )
            return ack

        real_submit = supervisor._submit
        daemon_ready = threading.Event()
        reconcile_done = threading.Event()
        real_reconcile = supervisor._reconcile

        def _spy_reconcile(task_ref: TaskRef, forwarded, children, hosts):
            res = real_reconcile(task_ref, forwarded, children, hosts)
            if task_ref.pk == tref.pk and supervisor._read(supervisor._intent_path(tref)).get("phase") == "done":
                reconcile_done.set()
            return res

        def _client_and_stop() -> None:
            try:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    ctrl = supervisor._read(supervisor._daemon_record())
                    if ctrl.get("port") and ctrl.get("auth"):
                        daemon_ready.set()
                        break
                    time.sleep(0.01)
                if not daemon_ready.is_set():
                    return
                ctrl = supervisor._read(supervisor._daemon_record())
                with socket.create_connection(("127.0.0.1", int(ctrl["port"])), timeout=2.0) as sock:
                    supervisor._send(
                        sock,
                        {
                            "token": ctrl["auth"],
                            "request": {
                                "id": req_id,
                                "project": self.project.key,
                                "task_id": tref.task_id,
                                "runner_bins": {},
                                "max_parallel": 1,
                                "hc_bin": None,
                                "herdr_bin": None,
                                "grant_round": False,
                                "clear_blocker": False,
                                "prep": False,
                                "message": None,
                                "baseline_only": False,
                                "env": {},
                            },
                        },
                    )
                    supervisor._receive(sock)
                reconcile_done.wait(timeout=2.0)
            finally:
                os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(supervisor, "_submit", side_effect=_close_after_submit),
            mock.patch.object(supervisor, "_reconcile", side_effect=_spy_reconcile),
            mock.patch.object(supervisor, "_inbox_pass"),
        ):
            client = threading.Thread(target=_client_and_stop, daemon=True)
            client.start()
            supervisor._serve_daemon()
            client.join(timeout=2.0)

        self.assertTrue(reconcile_done.is_set())
        self.assertEqual(supervisor._read(supervisor._intent_path(tref)).get("phase"), "done")

    def test_reconcile_lazy_load_state_out_of_band_intent_and_crash_recovery(self) -> None:
        idle = self._insert_task("idle-no-intent", status="active")
        active = self._insert_task("out-of-band", status="active")
        forwarded: dict[tuple[int, str], dict[str, str]] = {}
        children: dict[int, subprocess.Popen[bytes]] = {}
        wake_called = threading.Event()
        hosts = supervisor._RecoveryHosts(on_probe_done=wake_called.set)

        # Idle task without intent never calls load_state.
        with mock.patch.object(supervisor, "load_state", side_effect=AssertionError("should not load state")):
            self.assertFalse(supervisor._reconcile(idle, forwarded, children, hosts))

        # Out-of-band queued intent is picked up and launches a driver.
        req_id = "c" * 32
        supervisor._write(
            supervisor._intent_path(active),
            {
                "id": req_id,
                "project": active.project.key,
                "task_id": active.task_id,
                "task_pk": active.pk,
                "phase": "queued",
                "starts": 0,
                "hc_bin": "/fake/hc",
            },
        )
        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.pid = 424242
        supervisor._write(supervisor._daemon_record(), {"pid": os.getpid(), "token": db.process_start_token(os.getpid()), "accepting": True})
        with mock.patch.object(supervisor, "_launch_driver", return_value=fake_proc) as launch_mock:
            self.assertTrue(supervisor._reconcile(active, forwarded, children, hosts))
            self.assertEqual(launch_mock.call_count, 1)
            self.assertIn(424242, children)

        # While supervisor PID is live, _reconcile returns True without calling load_state.
        supervisor._write(
            active.task_dir / ".supervisor.json",
            {"pid": os.getpid(), "token": db.process_start_token(os.getpid())},
        )
        with mock.patch.object(supervisor, "load_state", side_effect=AssertionError("should not load state while live")):
            self.assertTrue(supervisor._reconcile(active, forwarded, children, hosts))

        # Simulate driver crash (dead supervisor PID) with an active agents ticket requiring host probe.
        supervisor._write(active.task_dir / ".supervisor.json", {"pid": 999999, "token": "dead"})
        with mock.patch.object(
            resource_slots,
            "tickets",
            return_value=[{"task_pk": active.pk, "request_id": req_id, "kind": "agents"}],
        ):
            with mock.patch.object(supervisor, "hc_status", return_value={"server_running": True}):
                # First pass sees host not yet probed -> returns True (keeps active 0.25s cadence) and schedules probe.
                with mock.patch.object(supervisor, "_launch_driver", return_value=fake_proc) as launch_mock:
                    self.assertTrue(supervisor._reconcile(active, forwarded, children, hosts))
                    self.assertEqual(launch_mock.call_count, 0)
                hosts.refresh()
                self.assertTrue(wake_called.wait(timeout=2.0))
                # Second pass records key as still needed, then refresh ingests the completed probe result.
                with mock.patch.object(supervisor, "_launch_driver", return_value=fake_proc) as launch_mock:
                    self.assertTrue(supervisor._reconcile(active, forwarded, children, hosts))
                    self.assertEqual(launch_mock.call_count, 0)
                hosts.refresh()
                self.assertTrue(hosts.active())
                # Third pass sees host ready -> relaunches crashed driver!
                with mock.patch.object(supervisor, "_launch_driver", return_value=fake_proc) as launch_mock:
                    self.assertTrue(supervisor._reconcile(active, forwarded, children, hosts))
                    self.assertEqual(launch_mock.call_count, 1)

    def test_reconcile_final_reports_short_circuits_and_targets_only_pending_merged_pks(self) -> None:
        unrelated_closed = self._insert_task("unrelated-closed", status="completed", poison_state_json=True)
        merged = self._insert_task("merged-report", status="merged", poison_state_json=True)
        hosts = supervisor._RecoveryHosts()
        report_children: dict[int, subprocess.Popen[bytes]] = {}
        forwarded_reports: dict[tuple[int, str], dict[str, object]] = {}

        # Empty pending reports short-circuits without querying list_task_refs.
        with mock.patch.object(db, "list_task_refs", side_effect=AssertionError("must short-circuit")):
            self.assertFalse(supervisor._reconcile_final_reports(forwarded_reports, report_children, hosts))

        # Pending final report for merged task queries only that task_pk and never decodes state_json.
        gen_id = "gen-targeted-1"
        db.upsert_final_report_record(
            merged.pk,
            status="pending",
            revision=1,
            generation_id=gen_id,
            db_file=self.db_file,
        )
        supervisor._write(
            supervisor._daemon_record(),
            {"pid": os.getpid(), "token": db.process_start_token(os.getpid()), "accepting": True},
        )
        fake_proc = mock.MagicMock(spec=subprocess.Popen)
        fake_proc.pid = 515151
        real_list_task_refs = db.list_task_refs
        seen_task_pks: list[list[int]] = []

        def _spy_list_task_refs(*, task_pks=None, **kwargs):
            if task_pks is not None:
                seen_task_pks.append(list(task_pks))
            return real_list_task_refs(task_pks=task_pks, **kwargs)

        with (
            mock.patch.object(db, "list_task_refs", side_effect=_spy_list_task_refs),
            mock.patch.object(db, "list_tasks", side_effect=AssertionError("db.list_tasks must not be called")),
            mock.patch.object(supervisor, "load_state", side_effect=AssertionError("load_state must not be called")),
            mock.patch.object(supervisor, "_launch_report_driver", return_value=fake_proc) as launch_mock,
        ):
            self.assertTrue(supervisor._reconcile_final_reports(forwarded_reports, report_children, hosts))
            self.assertEqual(launch_mock.call_count, 1)
            self.assertEqual(seen_task_pks, [[merged.pk]])
            self.assertNotIn(unrelated_closed.pk, seen_task_pks[0])

    def test_reconcile_slots_short_circuits_and_withdraws_closed_ticket_without_state_decode(self) -> None:
        closed = self._insert_task("closed-slot", status="cancelled", poison_state_json=True)
        with mock.patch.object(db, "list_task_refs", side_effect=AssertionError("must short-circuit")):
            self.assertEqual(supervisor._reconcile_slots(), set())

        # Insert an unauthorized waiting ticket on the closed task.
        fake_ticket = {
            "id": 77,
            "task_pk": closed.pk,
            "kind": "agents",
            "attempt_id": None,
            "request_id": "d" * 32,
            "owner_pid": 999999,
            "owner_start_token": "dead",
            "launch_started": 0,
        }
        with (
            mock.patch.object(resource_slots, "tickets", return_value=[fake_ticket]),
            mock.patch.object(resource_slots, "withdraw") as withdraw_mock,
            mock.patch.object(db, "list_tasks", side_effect=AssertionError("db.list_tasks must not be called")),
            mock.patch.object(supervisor, "load_state", side_effect=AssertionError("load_state must not be called")),
        ):
            ticket_pks = supervisor._reconcile_slots()
        self.assertEqual(ticket_pks, {closed.pk})
        withdraw_mock.assert_called_once_with(closed.pk, ticket_id=77, owner_pid=999999)

    def test_cleanup_notice_and_stop_passes_cache_settled_closed_tasks_and_recheck_on_new_attempt(self) -> None:
        closed = self._insert_task("closed-settled", status="merged", poison_state_json=True)
        stopping_task = self._insert_task("active-stopping", status="active")

        # Put pending operator + coordinator notices on the closed task.
        ndir = notifications_dir(closed)
        ndir.mkdir(parents=True, exist_ok=True)
        op_notice = ndir / "op.json"
        coord_notice = ndir / "coord.json"
        supervisor._write(
            op_notice,
            {
                "task_uid": closed.full_id,
                "outcome": "waiting",
                "cause": "needs human",
                "next_action": "runweld approve",
                "title": "t",
                "body": "b",
                "delivered": False,
            },
        )
        supervisor._write(
            coord_notice,
            {
                "task_uid": closed.full_id,
                "request_id": "e" * 32,
                "coordinator": {"address": "t1", "app": "herdr"},
                "delivered": False,
            },
        )

        # Notice pass dismisses both notices without decoding closed state_json, then caches closed PK.
        settled_notices: set[int] = set()
        with mock.patch.object(supervisor, "load_state", side_effect=AssertionError("load_state must not be called")):
            supervisor._notice_pass(settled_closed=settled_notices)
        self.assertIn(closed.pk, settled_notices)
        self.assertTrue(supervisor._read(op_notice)["delivered"])
        self.assertEqual(supervisor._read(op_notice)["dismissed"], "task_merged")
        self.assertTrue(supervisor._read(coord_notice)["delivered"])
        self.assertEqual(supervisor._read(coord_notice)["dismissed"], "task_merged")

        # Second notice pass skips the settled closed task completely.
        with mock.patch.object(supervisor, "_deliver_notices") as deliver_mock:
            supervisor._notice_pass(settled_closed=settled_notices)
        called_pks = [call.args[0].pk for call in deliver_mock.call_args_list]
        self.assertNotIn(closed.pk, called_pks)
        self.assertIn(stopping_task.pk, called_pks)

        # Cleanup pass settles closed task after first sweep, skips it on second sweep,
        # and re-checks it when a new finished attempt candidate appears.
        cleaned: set[int] = set()
        cursor = [0]
        settled_cleanup: set[int] = set()
        with (
            mock.patch.object(db, "list_tasks", side_effect=AssertionError("db.list_tasks must not be called")),
            mock.patch.object(supervisor, "load_state", side_effect=AssertionError("load_state must not be called")),
            mock.patch("runweld.workflow.workspace.cleanup_phase_worktrees_for_task", return_value=[]) as wt_mock,
        ):
            supervisor._cleanup_pass(cleaned, cursor, settled_closed=settled_cleanup)
            self.assertIn(closed.pk, settled_cleanup)
            # Verify {"status": "merged"} was passed to cleanup_phase_worktrees_for_task.
            closed_calls = [c for c in wt_mock.call_args_list if c.args[0].pk == closed.pk]
            self.assertEqual(len(closed_calls), 1)
            self.assertEqual(closed_calls[0].args[1], {"status": "merged"})

            # Second sweep skips the settled closed task.
            wt_mock.reset_mock()
            supervisor._cleanup_pass(cleaned, cursor, settled_closed=settled_cleanup)
            self.assertFalse(any(c.args[0].pk == closed.pk for c in wt_mock.call_args_list))

            # Insert a new finished non-shell attempt on the closed task -> must evict from settled and clean it!
            att = db.insert_attempt(
                closed.pk,
                stage="finish",
                subkey="final-report",
                role="reporter",
                provider="codex",
                model="gpt-5",
                status="running",
                db_file=self.db_file,
            )
            db.finish_attempt(att["id"], status="failed", error="boom", db_file=self.db_file)
            with mock.patch("runweld.engine.worker.cleanup_applied_worker", return_value=True) as worker_clean_mock:
                supervisor._cleanup_pass(cleaned, cursor, settled_closed=settled_cleanup)
            worker_clean_mock.assert_called_once_with(closed, att["id"])
            self.assertIn(att["id"], cleaned)
            self.assertIn(closed.pk, settled_cleanup)

        # Stop pass handles stopping active task and caches settled closed task.
        supervisor._write(
            supervisor._intent_path(stopping_task),
            {
                "id": "f" * 32,
                "project": stopping_task.project.key,
                "task_id": stopping_task.task_id,
                "task_pk": stopping_task.pk,
                "phase": "stopping",
            },
        )
        settled_stops: set[int] = set()
        with mock.patch.object(supervisor, "_stop_locked") as stop_locked_mock:
            supervisor._stop_pass(settled_closed=settled_stops)
        stop_locked_mock.assert_called_once_with(stopping_task)
        self.assertIn(closed.pk, settled_stops)

    def test_reconcile_and_daemon_loop_prune_stale_forwarded_entries(self) -> None:
        merged = self._insert_task("forwarded-merged", status="merged")
        missing_intent = self._insert_task("forwarded-no-intent", status="active")
        stopped_intent = self._insert_task("forwarded-stopped", status="active")
        forwarded: dict[tuple[int, str], dict[str, str]] = {}
        children: dict[int, subprocess.Popen[bytes]] = {}
        hosts = supervisor._RecoveryHosts()

        # 1. Submitting and reconciling a merged task finalizes intent and clears forwarded.
        req_merged = "2" * 32
        ack = supervisor._submit(
            merged,
            {
                "id": req_merged,
                "runner_bins": {},
                "max_parallel": 1,
                "hc_bin": None,
                "herdr_bin": None,
                "grant_round": False,
                "clear_blocker": False,
                "prep": False,
                "message": None,
                "baseline_only": False,
                "env": {"FOO": "bar"},
            },
            forwarded,
        )
        self.assertTrue(ack["ok"])
        self.assertIn((merged.pk, req_merged), forwarded)
        self.assertFalse(supervisor._reconcile(merged, forwarded, children, hosts))
        self.assertEqual(supervisor._read(supervisor._intent_path(merged)).get("phase"), "done")
        self.assertNotIn((merged.pk, req_merged), forwarded)

        # 2. Missing intent file prunes forwarded entry.
        req_missing = "3" * 32
        forwarded[(missing_intent.pk, req_missing)] = {}
        self.assertFalse(supervisor._reconcile(missing_intent, forwarded, children, hosts))
        self.assertNotIn((missing_intent.pk, req_missing), forwarded)

        # 3. Intent already in phase='stopping' prunes forwarded entry.
        req_stopped = "4" * 32
        supervisor._write(
            supervisor._intent_path(stopped_intent),
            {
                "id": req_stopped,
                "project": stopped_intent.project.key,
                "task_id": stopped_intent.task_id,
                "task_pk": stopped_intent.pk,
                "phase": "stopping",
                "starts": 0,
            },
        )
        forwarded[(stopped_intent.pk, req_stopped)] = {}
        self.assertFalse(supervisor._reconcile(stopped_intent, forwarded, children, hosts))
        self.assertNotIn((stopped_intent.pk, req_stopped), forwarded)

        # 4. In _serve_daemon, a forwarded request on a merged task settles and returns to 3.0s idle sweep.
        timeouts: list[float | None] = []
        idle_after_reconcile = threading.Event()
        real_selector_cls = selectors.DefaultSelector
        merged2 = self._insert_task("forwarded-merged-daemon", status="merged")
        req_daemon = "5" * 32

        class IdleCheckSelector:
            def __init__(self) -> None:
                self._inner = real_selector_cls()

            def register(self, fileobj, events, data=None):
                return self._inner.register(fileobj, events, data)

            def select(self, timeout: float | None = None):
                timeouts.append(timeout)
                if (
                    supervisor._read(supervisor._intent_path(merged2)).get("phase") == "done"
                    and timeout is not None
                    and timeout > 2.0
                ):
                    idle_after_reconcile.set()
                return self._inner.select(timeout)

            def close(self) -> None:
                self._inner.close()

        def _send_and_stop() -> None:
            try:
                deadline = time.monotonic() + 3.0
                ctrl: dict[str, object] = {}
                while time.monotonic() < deadline:
                    ctrl = supervisor._read(supervisor._daemon_record())
                    if ctrl.get("port") and ctrl.get("auth"):
                        break
                    time.sleep(0.01)
                with socket.create_connection(("127.0.0.1", int(str(ctrl["port"]))), timeout=2.0) as sock:
                    supervisor._send(
                        sock,
                        {
                            "token": ctrl["auth"],
                            "request": {
                                "id": req_daemon,
                                "project": self.project.key,
                                "task_id": merged2.task_id,
                                "runner_bins": {},
                                "max_parallel": 1,
                                "hc_bin": None,
                                "herdr_bin": None,
                                "grant_round": False,
                                "clear_blocker": False,
                                "prep": False,
                                "message": None,
                                "baseline_only": False,
                                "env": {},
                            },
                        },
                    )
                    supervisor._receive(sock)
                idle_after_reconcile.wait(timeout=2.5)
            finally:
                os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(supervisor, "_inbox_pass"),
            mock.patch.object(selectors, "DefaultSelector", IdleCheckSelector),
        ):
            client = threading.Thread(target=_send_and_stop, daemon=True)
            client.start()
            supervisor._serve_daemon()
            client.join(timeout=2.0)

        self.assertTrue(
            idle_after_reconcile.is_set(),
            f"daemon stayed pinned in active polling instead of 3s idle sweep; timeouts={timeouts}",
        )

    def test_closed_task_with_unfinished_intent_reconciled_across_restart_and_after_driver_launch(self) -> None:
        # Unrelated closed task with poisoned state_json must never be decoded.
        unrelated_closed = self._insert_task("closed-poison", status="completed", poison_state_json=True)
        # Case A: Closed task already has an unfinished intent with empty forwarded (simulates daemon restart).
        restarted_merged = self._insert_task("closed-restart-intent", status="merged")
        req_restart = "6" * 32
        supervisor._write(
            supervisor._intent_path(restarted_merged),
            {
                "id": req_restart,
                "project": restarted_merged.project.key,
                "task_id": restarted_merged.task_id,
                "task_pk": restarted_merged.pk,
                "phase": "running",
                "starts": 1,
            },
        )
        # Case B: Active task launches a driver (popping forwarded), then transitions to merged before driver exits.
        closing_active = self._insert_task("active-then-closed", status="active")
        req_active = "7" * 32
        supervisor._write(
            supervisor._intent_path(closing_active),
            {
                "id": req_active,
                "project": closing_active.project.key,
                "task_id": closing_active.task_id,
                "task_pk": closing_active.pk,
                "phase": "queued",
                "starts": 0,
            },
        )

        launched: list[subprocess.Popen[bytes]] = []
        idle_settled = threading.Event()
        real_selector_cls = selectors.DefaultSelector

        class SettledSelector:
            def __init__(self) -> None:
                self._inner = real_selector_cls()

            def register(self, fileobj, events, data=None):
                return self._inner.register(fileobj, events, data)

            def select(self, timeout: float | None = None):
                if (
                    supervisor._read(supervisor._intent_path(restarted_merged)).get("phase") == "done"
                    and supervisor._read(supervisor._intent_path(closing_active)).get("phase") == "done"
                    and timeout is not None
                    and timeout > 2.0
                ):
                    idle_settled.set()
                return self._inner.select(timeout)

            def close(self) -> None:
                self._inner.close()

        def _fake_launch(tref, _st, _intent, _env):
            # Mark task merged in DB while the driver is running (forwarded has already been popped).
            st = db.load_task_state(tref.pk, db_file=self.db_file)
            st["status"] = "merged"
            with db.transaction(self.db_file) as conn:
                conn.execute(
                    "UPDATE tasks SET status = 'merged', state_json = ? WHERE pk = ?",
                    (json.dumps(st), tref.pk),
                )
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.05)"])
            launched.append(proc)
            return proc

        def _stop_when_settled() -> None:
            idle_settled.wait(timeout=3.0)
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(supervisor, "_launch_driver", side_effect=_fake_launch),
            mock.patch.object(supervisor, "_inbox_pass"),
            mock.patch.object(selectors, "DefaultSelector", SettledSelector),
        ):
            stopper = threading.Thread(target=_stop_when_settled, daemon=True)
            stopper.start()
            supervisor._serve_daemon()
            stopper.join(timeout=2.0)

        self.assertTrue(idle_settled.is_set(), "closed tasks with unfinished intents were not settled to idle")
        self.assertEqual(supervisor._read(supervisor._intent_path(restarted_merged)).get("phase"), "done")
        self.assertEqual(supervisor._read(supervisor._result_path(restarted_merged, req_restart)).get("id"), req_restart)
        self.assertEqual(supervisor._read(supervisor._intent_path(closing_active)).get("phase"), "done")
        self.assertEqual(supervisor._read(supervisor._result_path(closing_active, req_active)).get("id"), req_active)
        self.assertEqual(len(launched), 1)
        self.assertFalse(supervisor._intent_path(unrelated_closed).exists())

    def test_serve_daemon_teardown_restores_signals_before_closing_wake_pipe_and_guards_probe_wake(self) -> None:
        events: list[str] = []
        captured_wake_fds: set[int] = set()
        captured_probe_callbacks: list[object] = []

        real_pipe = os.pipe
        real_close = os.close
        real_write = os.write
        real_signal = signal.signal
        real_hosts_cls = supervisor._RecoveryHosts
        write_after_close_fds: list[int] = []

        def _spy_pipe():
            r, w = real_pipe()
            if not captured_wake_fds:
                captured_wake_fds.update((r, w))
            return r, w

        def _spy_close(fd: int) -> None:
            if fd in captured_wake_fds:
                events.append(f"close:{fd}")
            real_close(fd)

        def _spy_write(fd: int, data: bytes) -> int:
            if fd in captured_wake_fds and f"close:{fd}" in events:
                write_after_close_fds.append(fd)
            return real_write(fd, data)

        def _spy_signal(sig, handler):
            if captured_wake_fds and sig in (signal.SIGTERM, signal.SIGINT, signal.SIGCHLD):
                events.append(f"signal:{sig.name}")
            return real_signal(sig, handler)

        def _spy_hosts(*, on_probe_done=None):
            captured_probe_callbacks.append(on_probe_done)
            return real_hosts_cls(on_probe_done=on_probe_done)

        def _stop_soon() -> None:
            time.sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(os, "pipe", side_effect=_spy_pipe),
            mock.patch.object(os, "close", side_effect=_spy_close),
            mock.patch.object(os, "write", side_effect=_spy_write),
            mock.patch.object(signal, "signal", side_effect=_spy_signal),
            mock.patch.object(supervisor, "_RecoveryHosts", side_effect=_spy_hosts),
            mock.patch.object(supervisor, "_inbox_pass"),
        ):
            stopper = threading.Thread(target=_stop_soon, daemon=True)
            stopper.start()
            supervisor._serve_daemon()
            stopper.join(timeout=2.0)

            # Invoking on_probe_done after teardown must not write to a closed wake_w fd.
            self.assertEqual(len(captured_probe_callbacks), 1)
            cb = captured_probe_callbacks[0]
            assert callable(cb)
            cb()

        close_indices = [i for i, e in enumerate(events) if e.startswith("close:")]
        self.assertEqual(len(close_indices), 2, f"expected 2 wake pipe closes, got {events}")
        first_close = min(close_indices)
        # First 3 signal calls install handlers; the next 3 restore them and must happen before closing wake fds.
        signal_indices = [i for i, e in enumerate(events) if e.startswith("signal:")]
        self.assertEqual(len(signal_indices), 6, f"expected 6 signal calls, got {events}")
        self.assertLess(max(signal_indices), first_close, f"signals restored after wake pipe close: {events}")
        self.assertEqual(write_after_close_fds, [], f"post-close write attempted on wake fd: {write_after_close_fds}")

    def test_reconcile_final_reports_prunes_stale_and_live_forwarded_entries(self) -> None:
        merged = self._insert_task("fr-merged", status="merged")
        active = self._insert_task("fr-active", status="active")
        hosts = supervisor._RecoveryHosts()
        report_children: dict[int, subprocess.Popen[bytes]] = {}

        # 1. Empty pending final reports clears forwarded_reports.
        forwarded_reports: dict[tuple[int, str], dict[str, object]] = {
            (merged.pk, "gen-stale"): {"env": {}, "runner_bins": {}, "hc_bin": None},
        }
        self.assertFalse(supervisor._reconcile_final_reports(forwarded_reports, report_children, hosts))
        self.assertEqual(forwarded_reports, {})

        # 2. Live report driver pops its own key, and stale/superseded/non-merged keys are pruned.
        gen_live = "gen-live-1"
        db.upsert_final_report_record(
            merged.pk,
            status="pending",
            revision=1,
            generation_id=gen_live,
            db_file=self.db_file,
        )
        forwarded_reports = {
            (merged.pk, gen_live): {"env": {}, "runner_bins": {}, "hc_bin": None},
            (merged.pk, "gen-superseded"): {"env": {}, "runner_bins": {}, "hc_bin": None},
            (active.pk, "gen-active"): {"env": {}, "runner_bins": {}, "hc_bin": None},
            (999999, "gen-deleted"): {"env": {}, "runner_bins": {}, "hc_bin": None},
        }
        with mock.patch("runweld.engine.final_report.live_report_driver_pid", return_value=4242):
            self.assertTrue(supervisor._reconcile_final_reports(forwarded_reports, report_children, hosts))
        self.assertEqual(forwarded_reports, {})

        # 3. End-to-end in _serve_daemon: final_report socket wake with no pending record returns to 3s idle sweep.
        db.upsert_final_report_record(
            merged.pk,
            status="ready",
            revision=2,
            generation_id=gen_live,
            db_file=self.db_file,
        )
        timeouts: list[float | None] = []
        sent_wake = threading.Event()
        idle_after_wake = threading.Event()
        real_selector_cls = selectors.DefaultSelector

        class ReportIdleSelector:
            def __init__(self) -> None:
                self._inner = real_selector_cls()

            def register(self, fileobj, events, data=None):
                return self._inner.register(fileobj, events, data)

            def select(self, timeout: float | None = None):
                timeouts.append(timeout)
                if sent_wake.is_set() and timeout is not None and timeout > 2.0:
                    idle_after_wake.set()
                return self._inner.select(timeout)

            def close(self) -> None:
                self._inner.close()

        def _send_and_stop() -> None:
            try:
                deadline = time.monotonic() + 3.0
                ctrl: dict[str, object] = {}
                while time.monotonic() < deadline:
                    ctrl = supervisor._read(supervisor._daemon_record())
                    if ctrl.get("port") and ctrl.get("auth"):
                        break
                    time.sleep(0.01)
                with socket.create_connection(("127.0.0.1", int(str(ctrl["port"]))), timeout=2.0) as sock:
                    supervisor._send(
                        sock,
                        {
                            "token": ctrl["auth"],
                            "final_report": {
                                "project": self.project.key,
                                "task_id": merged.task_id,
                                "generation_id": "gen-not-pending",
                                "runner_bins": {},
                                "hc_bin": None,
                                "env": {},
                            },
                        },
                    )
                    supervisor._receive(sock)
                sent_wake.set()
                idle_after_wake.wait(timeout=2.5)
            finally:
                os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(supervisor, "_inbox_pass"),
            mock.patch.object(selectors, "DefaultSelector", ReportIdleSelector),
        ):
            client = threading.Thread(target=_send_and_stop, daemon=True)
            client.start()
            supervisor._serve_daemon()
            client.join(timeout=2.0)

        self.assertTrue(
            idle_after_wake.is_set(),
            f"daemon stayed pinned in active polling after non-pending final_report wake; timeouts={timeouts}",
        )

    def test_wake_inbox_daemon_uses_locked_callback_and_cannot_write_after_teardown(self) -> None:
        self.assertFalse(hasattr(supervisor, "_DAEMON_WAKE_FD"))
        captured_wake_fds: set[int] = set()
        closed_wake_fds: set[int] = set()
        write_after_close_fds: list[int] = []
        captured_callbacks: list[object] = []

        real_pipe = os.pipe
        real_close = os.close
        real_write = os.write

        def _spy_pipe():
            r, w = real_pipe()
            if not captured_wake_fds:
                captured_wake_fds.update((r, w))
            return r, w

        def _spy_close(fd: int) -> None:
            if fd in captured_wake_fds:
                closed_wake_fds.add(fd)
            real_close(fd)

        def _spy_write(fd: int, data: bytes) -> int:
            if fd in closed_wake_fds:
                write_after_close_fds.append(fd)
            return real_write(fd, data)

        def _capture_and_stop() -> None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                cb = getattr(supervisor, "_DAEMON_WAKE_CALLBACK", None)
                if cb is not None:
                    captured_callbacks.append(cb)
                    break
                time.sleep(0.01)
            os.kill(os.getpid(), signal.SIGTERM)

        with (
            mock.patch.object(os, "pipe", side_effect=_spy_pipe),
            mock.patch.object(os, "close", side_effect=_spy_close),
            mock.patch.object(os, "write", side_effect=_spy_write),
            mock.patch.object(supervisor, "_inbox_pass"),
        ):
            driver = threading.Thread(target=_capture_and_stop, daemon=True)
            driver.start()
            supervisor._serve_daemon()
            driver.join(timeout=2.0)

            self.assertIsNone(getattr(supervisor, "_DAEMON_WAKE_CALLBACK", "missing"))
            self.assertEqual(len(captured_callbacks), 1)
            cb = captured_callbacks[0]
            assert callable(cb)
            # Simulates an unjoined background thread invoking the callback it read right before teardown.
            cb()

        self.assertEqual(write_after_close_fds, [], f"post-close write attempted on wake fd: {write_after_close_fds}")


if __name__ == "__main__":
    unittest.main()
