"""Behavioral unit tests for SQLite WAL persistence, leases, idempotent apply, and FIFO resource slots."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from runweld.core.models import TaskRef
from runweld.core.resources import set_slot_limits
from runweld.core.schema import initial_task_state
from runweld.engine.results import apply_result, assignment_scope
from runweld.errors import RunweldError
from runweld.git_ops.verify import head_sha
from runweld.state import db
from runweld.state.repos import resource_slots


def _init_git_repo(repo_dir: Path, branch: str = "task/t-1") -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Runweld Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    if branch != "main":
        subprocess.run(["git", "checkout", "-b", branch], cwd=repo_dir, check=True, capture_output=True)
    return head_sha(repo_dir)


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
        "verification": {},
        "finish": {"how": "ff-only", "target": "main"},
    }


def _spawn_dead_pid() -> tuple[int, str]:
    """Spawn a process, record its real start token if observable, wait for exit, and return (dead_pid, token)."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    token = db.process_start_token(proc.pid)
    proc.wait(timeout=5)
    # Wait briefly until the OS fully reaps the PID.
    deadline = time.monotonic() + 2.0
    while db.pid_alive(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    return proc.pid, token


class _IsolatedDbTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-db-test-")
        self.root = Path(self._tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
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
        self.factory_root = self.root / "factory"
        self.factory_root.mkdir(parents=True, exist_ok=True)
        self.factory = db.register_factory("test-factory", self.factory_root)

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _make_task(
        self,
        slug: str = "demo",
        task_id: str = "t-1",
        *,
        worktree: Path | None = None,
        with_git: bool = False,
        stage: str = "plan",
    ) -> tuple[TaskRef, str]:
        checkout = self.root / "repos" / slug
        checkout.mkdir(parents=True, exist_ok=True)
        proj = db.get_project_by_key(self.factory.name, slug)
        if proj is None:
            proj = db.register_project(self.factory.name, slug, checkout)
        tree = worktree or (self.root / "worktrees" / f"{slug}-{task_id}")
        tree.mkdir(parents=True, exist_ok=True)
        base = _init_git_repo(tree, branch=f"task/{task_id}") if with_git else ("a" * 40)
        task_dir = self.factory_root / "projects" / slug / "tasks" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        state = initial_task_state(
            task_id=task_id,
            folder=task_id,
            goal="Verify DB invariants",
            bug=False,
            branch=f"task/{task_id}",
            base=base,
            worktree=str(tree),
            run_config=_minimal_run_cfg(),
        )
        state["stage"] = stage
        ref = db.insert_task(
            proj,
            task_id=task_id,
            folder=task_id,
            task_dir=task_dir,
            worktree=tree,
            state=state,
        )
        return ref, base


class TestWalAndTransactions(_IsolatedDbTestCase):
    def test_connect_enables_wal_and_foreign_keys(self) -> None:
        conn = db.connect()
        try:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(str(journal_mode).lower(), "wal")
        self.assertEqual(int(foreign_keys), 1)

    def test_nested_transaction_savepoint_rollback_preserves_outer_commit(self) -> None:
        with db.transaction():
            db.set_setting("outer_key", "kept")
            with self.assertRaises(RuntimeError):
                with db.transaction():
                    db.set_setting("inner_key", "rolled_back")
                    raise RuntimeError("boom inside savepoint")

        self.assertEqual(db.get_setting("outer_key"), "kept")
        self.assertIsNone(db.get_setting("inner_key"))

    def test_concurrent_readers_and_serialized_state_mutations(self) -> None:
        task_ref, _ = self._make_task(task_id="t-wal")
        n_writers = 6
        increments_per_writer = 8
        barrier = threading.Barrier(n_writers + 2)
        errors: list[BaseException] = []

        def writer(idx: int) -> None:
            try:
                barrier.wait(timeout=5)
                for step in range(increments_per_writer):
                    with db.mutate_task_state(task_ref.pk) as st:
                        st.setdefault("counter", 0)
                        st["counter"] += 1
                        st.setdefault("history", []).append(
                            {"at": db.utc_now(), "action": f"w{idx}.{step}", "stage": st["stage"], "detail": ""}
                        )
            except BaseException as exc:
                errors.append(exc)

        def reader() -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(30):
                    snap = db.load_task_state(task_ref.pk)
                    self.assertEqual(snap["id"], "t-wal")
                    time.sleep(0.001)
            except BaseException as exc:
                errors.append(exc)

        threads = [
            *(threading.Thread(target=writer, args=(i,)) for i in range(n_writers)),
            *(threading.Thread(target=reader) for _ in range(2)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
            self.assertFalse(t.is_alive(), "worker thread timed out")

        self.assertEqual(errors, [])
        final_state = db.load_task_state(task_ref.pk)
        self.assertEqual(final_state["counter"], n_writers * increments_per_writer)


class TestTaskLeaseOwnershipAndPidSafety(_IsolatedDbTestCase):
    def _spawn_sleeper(self) -> subprocess.Popen[bytes]:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        self.addCleanup(self._reap_proc, proc)
        # Ensure OS process metadata is visible.
        deadline = time.monotonic() + 2.0
        while not db.process_start_token(proc.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        return proc

    @staticmethod
    def _reap_proc(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)

    def test_exclusive_lease_blocks_competing_live_owner_and_shared_worktree(self) -> None:
        shared_tree = self.root / "shared-wt"
        task_a, _ = self._make_task(task_id="t-a", worktree=shared_tree)
        task_b, _ = self._make_task(task_id="t-b", worktree=shared_tree)

        sleeper = self._spawn_sleeper()
        ok1, lease1 = db.acquire_task_lease(
            task_a.pk,
            owner_pid=os.getpid(),
            owner_kind="supervisor",
            worktree_path=str(shared_tree),
        )
        self.assertTrue(ok1)
        self.assertEqual(lease1["owner_pid"], os.getpid())
        self.assertTrue(lease1["owner_start_token"])

        # Another live process cannot take over the same task lease.
        ok2, holder2 = db.acquire_task_lease(
            task_a.pk,
            owner_pid=sleeper.pid,
            owner_kind="cli",
            worktree_path=str(shared_tree),
        )
        self.assertFalse(ok2)
        self.assertEqual(holder2["owner_pid"], os.getpid())

        # Another task bound to the same physical worktree is also blocked.
        ok3, holder3 = db.acquire_task_lease(
            task_b.pk,
            owner_pid=sleeper.pid,
            owner_kind="cli",
            worktree_path=str(shared_tree),
        )
        self.assertFalse(ok3)
        self.assertEqual(holder3["task_pk"], task_a.pk)

        # Releasing with the wrong owner_pid does not release the lease.
        db.release_task_lease(task_a.pk, owner_pid=sleeper.pid)
        self.assertIsNotNone(db.get_task_lease(task_a.pk))

        # Releasing with the true owner_pid allows the competing process to acquire.
        db.release_task_lease(task_a.pk, owner_pid=os.getpid())
        self.assertIsNone(db.get_task_lease(task_a.pk))

        ok4, lease4 = db.acquire_task_lease(
            task_b.pk,
            owner_pid=sleeper.pid,
            owner_kind="cli",
            worktree_path=str(shared_tree),
        )
        self.assertTrue(ok4)
        self.assertEqual(lease4["owner_pid"], sleeper.pid)

    def test_concurrent_lease_race_has_single_winner(self) -> None:
        task_ref, _ = self._make_task(task_id="t-race")
        sleepers = [self._spawn_sleeper() for _ in range(4)]
        pids = [os.getpid(), *[p.pid for p in sleepers]]
        barrier = threading.Barrier(len(pids))
        winners: list[int] = []
        lock = threading.Lock()
        errors: list[BaseException] = []

        def contend(pid: int) -> None:
            try:
                barrier.wait(timeout=5)
                ok, _ = db.acquire_task_lease(
                    task_ref.pk,
                    owner_pid=pid,
                    owner_kind="cli",
                    worktree_path=str(task_ref.worktree),
                )
                if ok:
                    with lock:
                        winners.append(pid)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=contend, args=(pid,)) for pid in pids]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            self.assertFalse(t.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(len(winners), 1)
        stored = db.get_task_lease(task_ref.pk)
        assert stored is not None
        self.assertEqual(stored["owner_pid"], winners[0])

    def test_dead_owner_takeover_replaces_stale_lease(self) -> None:
        task_ref, _ = self._make_task(task_id="t-dead")
        dead_pid, dead_token = _spawn_dead_pid()
        self.assertFalse(db.pid_alive(dead_pid))

        now = db.utc_now()
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO task_leases(
                    task_pk, owner_pid, owner_start_token, owner_kind,
                    worker_pid, worker_pgid, worker_start_token, herdr_terminal,
                    worktree_path, acquired_at, updated_at
                ) VALUES (?, ?, ?, 'cli', NULL, NULL, '', '', ?, ?, ?)
                """,
                (task_ref.pk, dead_pid, dead_token, str(task_ref.worktree), now, now),
            )

        ok, lease = db.acquire_task_lease(
            task_ref.pk,
            owner_pid=os.getpid(),
            owner_kind="supervisor",
            worktree_path=str(task_ref.worktree),
        )
        self.assertTrue(ok)
        self.assertEqual(lease["owner_pid"], os.getpid())
        self.assertEqual(lease["owner_kind"], "supervisor")

    def test_pid_reuse_stale_start_token_allows_takeover_and_prevents_misdirected_kill(self) -> None:
        task_ref, _ = self._make_task(task_id="t-pid-reuse")
        sleeper = self._spawn_sleeper()
        real_token = db.process_start_token(sleeper.pid)
        self.assertTrue(real_token, "OS process start token must be available on macOS/Linux")
        stale_token = f"{real_token}.stale-recycled"

        # Same live PID, wrong start token => treated as dead / recycled PID.
        self.assertTrue(db.pid_matches(sleeper.pid, real_token))
        self.assertFalse(db.pid_matches(sleeper.pid, stale_token))
        self.assertFalse(db.pgid_matches(sleeper.pid, sleeper.pid, stale_token))
        self.assertFalse(
            db.attempt_process_alive(
                {
                    "owner_pid": sleeper.pid,
                    "owner_start_token": stale_token,
                    "worker_pid": sleeper.pid,
                    "worker_pgid": sleeper.pid,
                    "worker_start_token": stale_token,
                }
            )
        )

        # Insert a lease claiming sleeper.pid with the stale token (simulating PID reuse).
        now = db.utc_now()
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO task_leases(
                    task_pk, owner_pid, owner_start_token, owner_kind,
                    worker_pid, worker_pgid, worker_start_token, herdr_terminal,
                    worktree_path, acquired_at, updated_at
                ) VALUES (?, ?, ?, 'cli', ?, ?, ?, '', ?, ?, ?)
                """,
                (
                    task_ref.pk,
                    sleeper.pid,
                    stale_token,
                    sleeper.pid,
                    sleeper.pid,
                    stale_token,
                    str(task_ref.worktree),
                    now,
                    now,
                ),
            )

        # stop_task_processes must NOT signal the unrelated live process whose start token mismatches!
        stop_res = db.stop_task_processes(task_ref.pk, grace_seconds=0.2, kill_grace_seconds=0.2)
        self.assertFalse(stop_res["stopped"])
        self.assertEqual(stop_res["signaled_owners"], [])
        self.assertEqual(stop_res["signaled_workers"], [])
        self.assertIsNone(sleeper.poll(), "unrelated process with recycled PID must remain alive")

        # Re-insert stale lease and verify acquire_task_lease safely takes over.
        with db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO task_leases(
                    task_pk, owner_pid, owner_start_token, owner_kind,
                    worker_pid, worker_pgid, worker_start_token, herdr_terminal,
                    worktree_path, acquired_at, updated_at
                ) VALUES (?, ?, ?, 'cli', NULL, NULL, '', '', ?, ?, ?)
                """,
                (task_ref.pk, sleeper.pid, stale_token, str(task_ref.worktree), now, now),
            )
        ok, lease = db.acquire_task_lease(
            task_ref.pk,
            owner_pid=os.getpid(),
            owner_kind="cli",
            worktree_path=str(task_ref.worktree),
        )
        self.assertTrue(ok)
        self.assertEqual(lease["owner_pid"], os.getpid())


class TestAppliedAtIdempotency(_IsolatedDbTestCase):
    def _create_done_structured_attempt(self, task_ref: TaskRef, head: str) -> dict[str, object]:
        st = db.load_task_state(task_ref.pk)
        scope = assignment_scope(task_ref, st, "scout", "scout-1")
        attempt = db.insert_attempt(
            task_ref.pk,
            stage="plan",
            subkey="scout-1",
            role="scout",
            provider="codex",
            model="gpt-5",
            status="running",
            owner_pid=os.getpid(),
            assignment={
                "version": 11,
                "schema": "scout",
                "scope": scope,
                "subkey": "scout-1",
                "before_head": head,
            },
        )
        finished = db.finish_attempt(
            attempt["id"],
            status="done",
            result_json={"summary": "Scanned repository", "findings": []},
            result_head=head,
        )
        assert finished is not None
        return finished

    def test_apply_result_executes_once_and_stamps_applied_at(self) -> None:
        task_ref, head = self._make_task(task_id="t-apply", with_git=True, stage="plan")
        attempt = self._create_done_structured_attempt(task_ref, head)
        calls = 0

        def mutate() -> None:
            nonlocal calls
            calls += 1
            with db.mutate_task_state(task_ref.pk) as st:
                st["applied_count"] = st.get("applied_count", 0) + 1

        first = apply_result(task_ref, attempt, [], mutate=mutate)
        second = apply_result(task_ref, attempt, [], mutate=mutate)

        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(calls, 1)

        st = db.load_task_state(task_ref.pk)
        self.assertEqual(st["applied_count"], 1)

        stored = db.list_attempts(task_ref.pk)[0]
        self.assertIsNotNone(stored["applied_at"])

        # Once applied_at is set, even reject_unapplied cannot retroactively fail the attempt.
        with self.assertRaises(RunweldError) as ctx:
            db.finish_attempt(
                attempt["id"],
                status="failed",
                error="late rejection",
                reject_unapplied=True,
            )
        self.assertEqual(ctx.exception.code, "attempt-not-running")

    def test_concurrent_apply_result_applies_exactly_once(self) -> None:
        task_ref, head = self._make_task(task_id="t-apply-race", with_git=True, stage="plan")
        attempt = self._create_done_structured_attempt(task_ref, head)
        n_threads = 6
        barrier = threading.Barrier(n_threads)
        results: list[bool] = []
        mutate_calls = 0
        lock = threading.Lock()
        errors: list[BaseException] = []

        def mutate() -> None:
            nonlocal mutate_calls
            with lock:
                mutate_calls += 1
            with db.mutate_task_state(task_ref.pk) as st:
                st["applied_count"] = st.get("applied_count", 0) + 1

        def run_apply() -> None:
            try:
                barrier.wait(timeout=5)
                applied = apply_result(task_ref, attempt, [], mutate=mutate)
                with lock:
                    results.append(applied)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=run_apply) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            self.assertFalse(t.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), n_threads - 1)
        self.assertEqual(mutate_calls, 1)
        self.assertEqual(db.load_task_state(task_ref.pk)["applied_count"], 1)


class TestResourceSlotsFifoAndConcurrency(_IsolatedDbTestCase):
    def _reserve_for(self, task_pk: int, subkey: str) -> dict[str, object]:
        return db.insert_attempt(
            task_pk,
            stage="build",
            subkey=subkey,
            role="implementer",
            provider="codex",
            status="running",
            owner_pid=os.getpid(),
        )

    def test_strict_fifo_ordering_blocks_line_jumping_and_preserves_deferred_order(self) -> None:
        set_slot_limits(agents=1, checks=1)
        task_ref, _ = self._make_task(task_id="t-fifo")
        owner_pid = os.getpid()
        owner_token = db.process_start_token(owner_pid)

        # Ticket 1 admitted immediately; Tickets 2 and 3 queued in FIFO order.
        t1, a1 = resource_slots.admit(
            task_ref.pk,
            kind="agents",
            stage="build",
            role="implementer",
            subkey="phase-1",
            request_id="req-1",
            owner_pid=owner_pid,
            owner_start_token=owner_token,
            reserve=lambda: self._reserve_for(task_ref.pk, "phase-1"),
        )
        t2, a2 = resource_slots.admit(
            task_ref.pk,
            kind="agents",
            stage="build",
            role="implementer",
            subkey="phase-2",
            request_id="req-2",
            owner_pid=owner_pid,
            owner_start_token=owner_token,
            reserve=lambda: self._reserve_for(task_ref.pk, "phase-2"),
        )
        t3, a3 = resource_slots.admit(
            task_ref.pk,
            kind="agents",
            stage="build",
            role="implementer",
            subkey="phase-3",
            request_id="req-3",
            owner_pid=owner_pid,
            owner_start_token=owner_token,
            reserve=lambda: self._reserve_for(task_ref.pk, "phase-3"),
        )
        self.assertIsNotNone(a1)
        self.assertIsNone(a2)
        self.assertIsNone(a3)
        self.assertLess(t1, t2)
        self.assertLess(t2, t3)

        snap = resource_slots.slot_snapshot()
        self.assertEqual(snap["agents"]["running"], 1)
        self.assertEqual(snap["agents"]["queued"], 2)
        self.assertEqual([e["subkey"] for e in snap["tasks"][task_ref.pk]], ["phase-2", "phase-3"])
        self.assertEqual([e["position"] for e in snap["tasks"][task_ref.pk]], [1, 2])

        # Defer Ticket 1 (simulating pause before launch): Ticket 1 keeps its earliest ID and stays ahead of Ticket 2!
        assert a1 is not None
        with db.transaction() as conn:
            self.assertTrue(resource_slots.release_in_tx(conn, a1["id"], defer=True))

        self.assertTrue(resource_slots.eligible(t1, "agents"))
        self.assertFalse(resource_slots.eligible(t2, "agents"))
        self.assertFalse(resource_slots.eligible(t3, "agents"))

        # Ticket 2 cannot jump ahead of deferred Ticket 1.
        _, retry_a2 = resource_slots.admit(
            task_ref.pk,
            kind="agents",
            stage="build",
            role="implementer",
            subkey="phase-2",
            request_id="req-2",
            owner_pid=owner_pid,
            owner_start_token=owner_token,
            reserve=lambda: self._reserve_for(task_ref.pk, "phase-2"),
        )
        self.assertIsNone(retry_a2)

        # Re-admit Ticket 1, then release it permanently; now Ticket 2 (not Ticket 3!) must go next.
        _, a1_again = resource_slots.admit(
            task_ref.pk,
            kind="agents",
            stage="build",
            role="implementer",
            subkey="phase-1",
            request_id="req-1",
            owner_pid=owner_pid,
            owner_start_token=owner_token,
            reserve=lambda: self._reserve_for(task_ref.pk, "phase-1"),
        )
        self.assertIsNotNone(a1_again)
        assert a1_again is not None
        resource_slots.release(a1_again["id"])

        self.assertTrue(resource_slots.eligible(t2, "agents"))
        self.assertFalse(resource_slots.eligible(t3, "agents"))

        # Ticket 3 still cannot jump ahead of Ticket 2 even with capacity free!
        _, jump_a3 = resource_slots.admit(
            task_ref.pk,
            kind="agents",
            stage="build",
            role="implementer",
            subkey="phase-3",
            request_id="req-3",
            owner_pid=owner_pid,
            owner_start_token=owner_token,
            reserve=lambda: self._reserve_for(task_ref.pk, "phase-3"),
        )
        self.assertIsNone(jump_a3)

        # Withdraw only removes waiting tickets (attempt_id IS NULL), never admitted work.
        _, a2_admitted = resource_slots.admit(
            task_ref.pk,
            kind="agents",
            stage="build",
            role="implementer",
            subkey="phase-2",
            request_id="req-2",
            owner_pid=owner_pid,
            owner_start_token=owner_token,
            reserve=lambda: self._reserve_for(task_ref.pk, "phase-2"),
        )
        self.assertIsNotNone(a2_admitted)
        assert a2_admitted is not None
        resource_slots.withdraw(task_ref.pk)
        remaining = resource_slots.tickets(task_ref.pk)
        self.assertEqual([r["id"] for r in remaining], [t2])
        self.assertEqual(remaining[0]["attempt_id"], a2_admitted["id"])

    def test_concurrent_threads_respect_capacity_and_fifo_fairness(self) -> None:
        limit = 2
        n_workers = 10
        set_slot_limits(agents=limit, checks=1)
        task_ref, _ = self._make_task(task_id="t-slots-conc")
        owner_pid = os.getpid()
        owner_token = db.process_start_token(owner_pid)

        barrier = threading.Barrier(n_workers)
        lock = threading.Lock()
        active = 0
        max_active = 0
        admission_ticket_order: list[int] = []
        errors: list[BaseException] = []

        def worker(idx: int) -> None:
            nonlocal active, max_active
            subkey = f"phase-{idx}"
            req_id = f"req-{idx}"
            try:
                barrier.wait(timeout=5)
                ticket_id: int | None = None
                attempt: dict[str, object] | None = None
                deadline = time.monotonic() + 15.0
                while attempt is None:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"worker {idx} starved waiting for slot")
                    ready = True if ticket_id is None else resource_slots.eligible(ticket_id, "agents")
                    if ready:
                        ticket_id, attempt = resource_slots.admit(
                            task_ref.pk,
                            kind="agents",
                            stage="build",
                            role="implementer",
                            subkey=subkey,
                            request_id=req_id,
                            owner_pid=owner_pid,
                            owner_start_token=owner_token,
                            reserve=lambda s=subkey: self._reserve_for(task_ref.pk, s),
                        )
                    if attempt is None:
                        time.sleep(0.005)

                assert ticket_id is not None
                with lock:
                    active += 1
                    if active > max_active:
                        max_active = active
                    admission_ticket_order.append(ticket_id)

                time.sleep(0.015)

                with lock:
                    active -= 1
                resource_slots.release(int(attempt["id"]))
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
            self.assertFalse(t.is_alive(), "slot worker timed out")

        self.assertEqual(errors, [])
        self.assertEqual(len(admission_ticket_order), n_workers)
        self.assertLessEqual(max_active, limit, f"observed {max_active} concurrent holders > limit {limit}")
        # Strict FIFO: every admitted ticket id must be strictly increasing (modulo the initial concurrent batch
        # which entered the queue sequentially via SQLite BEGIN IMMEDIATE).
        # Because admission happens inside BEGIN IMMEDIATE checking `counts["first"] == row["id"]`,
        # the global commit order of admissions is strictly sorted by ticket_id!
        self.assertEqual(sorted(admission_ticket_order), list(range(1, n_workers + 1)))
        # Even if two threads race slightly between DB commit and appending to Python's `admission_ticket_order`,
        # no ticket can ever be admitted more than `limit` positions ahead of its FIFO ticket id.
        for pos, tid in enumerate(admission_ticket_order, start=1):
            self.assertLessEqual(
                abs(tid - pos),
                limit,
                f"FIFO fairness violated: ticket {tid} admitted at position {pos} (order={admission_ticket_order})",
            )

        snap = resource_slots.slot_snapshot()
        self.assertEqual(snap["agents"]["running"], 0)
        self.assertEqual(snap["agents"]["queued"], 0)
        with db.readonly() as conn:
            row_count = conn.execute("SELECT COUNT(*) FROM resource_slots").fetchone()[0]
        self.assertEqual(int(row_count), 0)

    def test_duplicate_admit_on_already_admitted_slot_raises(self) -> None:
        set_slot_limits(agents=2, checks=1)
        task_ref, _ = self._make_task(task_id="t-dup-slot")
        owner_pid = os.getpid()
        owner_token = db.process_start_token(owner_pid)

        _, attempt = resource_slots.admit(
            task_ref.pk,
            kind="agents",
            stage="build",
            role="implementer",
            subkey="phase-1",
            request_id="req-dup",
            owner_pid=owner_pid,
            owner_start_token=owner_token,
            reserve=lambda: self._reserve_for(task_ref.pk, "phase-1"),
        )
        self.assertIsNotNone(attempt)
        with self.assertRaises(RunweldError) as ctx:
            resource_slots.admit(
                task_ref.pk,
                kind="agents",
                stage="build",
                role="implementer",
                subkey="phase-1",
                request_id="req-dup",
                owner_pid=owner_pid,
                owner_start_token=owner_token,
                reserve=lambda: self._reserve_for(task_ref.pk, "phase-1"),
            )
        self.assertEqual(ctx.exception.code, "slot-already-admitted")

        # SQLite UNIQUE constraint also ensures no orphaned duplicate rows exist.
        with db.readonly() as conn:
            rows = conn.execute("SELECT COUNT(*) FROM resource_slots WHERE task_pk = ?", (task_ref.pk,)).fetchone()[0]
        self.assertEqual(int(rows), 1)
        assert isinstance(sqlite3.sqlite_version, str)


if __name__ == "__main__":
    unittest.main()
