"""Unit tests for lightweight daemon task-ref and cleanup-attempt SQLite queries."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from runweld.core.models import ProjectRef, TaskRef
from runweld.core.schema import initial_task_state, utc_now
from runweld.errors import RunweldError
from runweld.state import db, repos
from runweld.state.repos import runtime as runtime_repo
from runweld.state.repos import tasks as tasks_repo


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


class TestDaemonTaskQueries(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="runweld-daemon-queries-")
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

    def tearDown(self) -> None:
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
        project: ProjectRef,
        task_id: str,
        *,
        folder: str | None = None,
        status: str = "active",
    ) -> TaskRef:
        folder_name = folder or task_id
        worktree = self.root / "worktrees" / project.factory.name / project.slug / task_id
        worktree.mkdir(parents=True, exist_ok=True)
        task_dir = project.factory.root / "projects" / project.slug / "tasks" / folder_name
        task_dir.mkdir(parents=True, exist_ok=True)
        state = initial_task_state(
            task_id=task_id,
            folder=folder_name,
            goal=f"Goal for {task_id}",
            bug=False,
            branch=f"task/{task_id}",
            base="a" * 40,
            worktree=str(worktree),
            run_config=_minimal_run_cfg(),
        )
        state["status"] = status
        return db.insert_task(
            project,
            task_id=task_id,
            folder=folder_name,
            task_dir=task_dir,
            worktree=worktree,
            state=state,
            db_file=self.db_file,
        )

    def test_reexports_match_repository_functions(self) -> None:
        self.assertIs(db.list_task_refs, repos.list_task_refs)
        self.assertIs(db.list_task_refs, tasks_repo.list_task_refs)
        self.assertIs(db.list_cleanup_attempt_candidates, repos.list_cleanup_attempt_candidates)
        self.assertIs(db.list_cleanup_attempt_candidates, runtime_repo.list_cleanup_attempt_candidates)

    def test_list_task_refs_ordering_and_filters(self) -> None:
        proj_z = self._register_project("z-factory", "beta")
        proj_a_beta = self._register_project("a-factory", "beta")
        proj_a_alpha = self._register_project("a-factory", "alpha")

        t1 = self._insert_task(proj_z, "t1", folder="2026-02-01-t1", status="merged")
        t2 = self._insert_task(proj_a_beta, "t2", folder="2026-02-02-t2", status="active")
        t3 = self._insert_task(proj_a_alpha, "t3", folder="2026-02-03-t3", status="cancelled")
        t4 = self._insert_task(proj_a_alpha, "t4", folder="2026-01-01-t4", status="active")

        all_refs = db.list_task_refs(db_file=self.db_file)
        self.assertEqual(
            [(ref.pk, status) for ref, status in all_refs],
            [
                (t4.pk, "active"),
                (t3.pk, "cancelled"),
                (t2.pk, "active"),
                (t1.pk, "merged"),
            ],
        )
        # TaskRef fields match db.list_tasks()
        full_refs = [ref for ref, _st in db.list_tasks(db_file=self.db_file)]
        self.assertEqual([ref for ref, _status in all_refs], full_refs)

        # Filter by statuses (iterable / generator)
        active_refs = db.list_task_refs(statuses=("active",), db_file=self.db_file)
        self.assertEqual([ref.pk for ref, _s in active_refs], [t4.pk, t2.pk])

        closed_refs = db.list_task_refs(
            statuses=(s for s in ("merged", "cancelled")),
            db_file=self.db_file,
        )
        self.assertEqual([(ref.pk, s) for ref, s in closed_refs], [(t3.pk, "cancelled"), (t1.pk, "merged")])

        # Filter by task_pks (with duplicates and missing ID)
        by_pks = db.list_task_refs(task_pks=[t1.pk, t4.pk, t1.pk, 999999], db_file=self.db_file)
        self.assertEqual([(ref.pk, s) for ref, s in by_pks], [(t4.pk, "active"), (t1.pk, "merged")])

        # Filter by project_id and factory_name
        by_project = db.list_task_refs(project_id=proj_a_alpha.id, db_file=self.db_file)
        self.assertEqual([ref.pk for ref, _s in by_project], [t4.pk, t3.pk])

        by_factory = db.list_task_refs(factory_name="a-factory", statuses=("active",), db_file=self.db_file)
        self.assertEqual([ref.pk for ref, _s in by_factory], [t4.pk, t2.pk])

        # Combined filters
        combined = db.list_task_refs(
            statuses=("active", "cancelled"),
            task_pks=(t3.pk, t4.pk, t2.pk),
            project_id=proj_a_alpha.id,
            factory_name="a-factory",
            db_file=self.db_file,
        )
        self.assertEqual([(ref.pk, s) for ref, s in combined], [(t4.pk, "active"), (t3.pk, "cancelled")])

    def test_list_task_refs_empty_iterables_return_empty(self) -> None:
        proj = self._register_project("personal", "demo")
        self._insert_task(proj, "t1", status="active")

        self.assertEqual(db.list_task_refs(task_pks=[], db_file=self.db_file), [])
        self.assertEqual(db.list_task_refs(task_pks=(pk for pk in ()), db_file=self.db_file), [])
        self.assertEqual(db.list_task_refs(statuses=(), db_file=self.db_file), [])

    def test_list_task_refs_never_decodes_state_json(self) -> None:
        proj = self._register_project("personal", "demo")
        active = self._insert_task(proj, "t-active", status="active")
        closed = self._insert_task(proj, "t-closed", status="merged")

        with db.transaction(self.db_file) as conn:
            conn.execute("UPDATE tasks SET state_json = '{corrupt-json' WHERE pk = ?", (closed.pk,))

        # Sanity check: list_tasks fails because it decodes state_json
        with self.assertRaises(RunweldError):
            db.list_tasks(db_file=self.db_file)

        # list_task_refs must not invoke _decode_state and succeeds even with corrupt state_json
        with (
            mock.patch.object(
                tasks_repo,
                "_decode_state",
                side_effect=AssertionError("list_task_refs must not decode state_json"),
            ),
            mock.patch.object(
                db,
                "_decode_state",
                side_effect=AssertionError("list_task_refs must not decode state_json"),
            ),
        ):
            refs = db.list_task_refs(db_file=self.db_file)

        self.assertEqual(
            [(ref.pk, status) for ref, status in refs],
            [(active.pk, "active"), (closed.pk, "merged")],
        )

    def test_list_task_refs_chunks_over_500_pks_and_preserves_global_order(self) -> None:
        proj_a = self._register_project("a-factory", "alpha")
        proj_z = self._register_project("z-factory", "zeta")

        now = utc_now()
        pks: list[int] = []
        # Insert 525 tasks in one transaction: first 505 in z-factory, last 20 in a-factory
        # so the second chunk (>500) must sort before the first chunk in global output order.
        with db.transaction(self.db_file) as conn:
            for idx in range(525):
                is_early_chunk = idx < 505
                proj = proj_z if is_early_chunk else proj_a
                task_id = f"t-{idx:04d}"
                folder = f"f-{525 - idx:04d}"
                task_dir = str(proj.factory.root / "projects" / proj.slug / "tasks" / folder)
                worktree = str(self.root / "wt" / task_id)
                cur = conn.execute(
                    """
                    INSERT INTO tasks(
                        project_id, task_id, folder, task_dir, worktree_path,
                        branch, base_sha, status, stage, goal, bug, port,
                        state_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, '{not-decoded', ?, ?)
                    """,
                    (
                        proj.id,
                        task_id,
                        folder,
                        task_dir,
                        worktree,
                        f"task/{task_id}",
                        "a" * 40,
                        "merged" if idx % 2 == 0 else "active",
                        "done",
                        "bulk",
                        now,
                        now,
                    ),
                )
                assert cur.lastrowid is not None
                pks.append(int(cur.lastrowid))

        # Pass duplicated and reversed >500 PKs
        query_pks = list(reversed(pks)) + pks[:10]
        rows = db.list_task_refs(task_pks=query_pks, db_file=self.db_file)
        self.assertEqual(len(rows), 525)
        self.assertEqual(len({ref.pk for ref, _s in rows}), 525)

        sort_keys = [(ref.project.factory.name, ref.project.slug, ref.folder) for ref, _s in rows]
        self.assertEqual(sort_keys, sorted(sort_keys))
        # First 20 entries must be from a-factory even though they were inserted after PK 505
        self.assertTrue(all(ref.project.factory.name == "a-factory" for ref, _s in rows[:20]))

    def test_list_cleanup_attempt_candidates_filtering_ordering_and_exclude_ids(self) -> None:
        proj = self._register_project("personal", "demo")
        t1 = self._insert_task(proj, "t1", status="active")
        t2 = self._insert_task(proj, "t2", status="merged")

        # Corrupt t2 state_json to prove attempt query never touches state_json
        with db.transaction(self.db_file) as conn:
            conn.execute("UPDATE tasks SET state_json = '{corrupt' WHERE pk = ?", (t2.pk,))

        # 1. running non-shell -> excluded
        a_running = db.insert_attempt(t1.pk, stage="build", provider="codex", status="running", db_file=self.db_file)
        # 2. failed non-shell -> included
        a_failed = db.insert_attempt(t1.pk, stage="build", provider="codex", status="failed", db_file=self.db_file)
        # 3. stopped non-shell -> included
        a_stopped = db.insert_attempt(t2.pk, stage="review", provider="claude", status="stopped", db_file=self.db_file)
        # 4. done non-shell without applied_at -> excluded
        a_done_unapplied = db.insert_attempt(t1.pk, stage="build", provider="codex", status="done", db_file=self.db_file)
        # 5. done non-shell with empty-string applied_at -> excluded
        a_done_empty = db.insert_attempt(t1.pk, stage="build", provider="codex", status="done", db_file=self.db_file)
        # 6. done non-shell with applied_at -> included
        a_done_applied = db.insert_attempt(t2.pk, stage="plan", provider="claude", status="done", db_file=self.db_file)
        # 7. shell attempts (failed, stopped, done+applied) -> all excluded
        a_shell_failed = db.insert_attempt(t1.pk, stage="build", provider="shell", status="failed", db_file=self.db_file)
        a_shell_stopped = db.insert_attempt(t1.pk, stage="build", provider="shell", status="stopped", db_file=self.db_file)
        a_shell_done = db.insert_attempt(t2.pk, stage="build", provider="shell", status="done", db_file=self.db_file)

        now = utc_now()
        with db.transaction(self.db_file) as conn:
            conn.execute("UPDATE task_attempts SET applied_at = '' WHERE id = ?", (a_done_empty["id"],))
            conn.execute("UPDATE task_attempts SET applied_at = ? WHERE id = ?", (now, a_done_applied["id"]))
            conn.execute("UPDATE task_attempts SET applied_at = ? WHERE id = ?", (now, a_shell_done["id"]))

        # Sanity check unused locals
        self.assertGreater(a_running["id"], 0)
        self.assertGreater(a_done_unapplied["id"], 0)
        self.assertGreater(a_shell_failed["id"], 0)
        self.assertGreater(a_shell_stopped["id"], 0)

        with mock.patch.object(
            db,
            "_decode_state",
            side_effect=AssertionError("list_cleanup_attempt_candidates must not decode state_json"),
        ):
            all_candidates = db.list_cleanup_attempt_candidates(db_file=self.db_file)

        self.assertEqual(
            all_candidates,
            [
                (a_failed["id"], t1.pk),
                (a_stopped["id"], t2.pk),
                (a_done_applied["id"], t2.pk),
            ],
        )

        # Exclude specific IDs
        filtered = db.list_cleanup_attempt_candidates(
            exclude_ids=[a_stopped["id"]],
            db_file=self.db_file,
        )
        self.assertEqual(
            filtered,
            [
                (a_failed["id"], t1.pk),
                (a_done_applied["id"], t2.pk),
            ],
        )

        # Large exclude_ids (> 1000) must not hit SQLite variable limit
        large_exclude = set(range(10_000, 11_200)) | {a_failed["id"], a_done_applied["id"]}
        filtered_large = db.list_cleanup_attempt_candidates(
            exclude_ids=large_exclude,
            db_file=self.db_file,
        )
        self.assertEqual(filtered_large, [(a_stopped["id"], t2.pk)])


if __name__ == "__main__":
    unittest.main()
