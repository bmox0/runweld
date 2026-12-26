"""SQLite CRUD repository for Tasks, transactional state mutations, and port allocation."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterable, Iterator

from runweld.core.models import ProjectRef, TaskRef
from runweld.core.schema import utc_now
from runweld.errors import RunweldError
from runweld.state.connection import _decode_state, readonly, transaction
from runweld.state.repos.inbox import enqueue_inbox_in_tx
from runweld.state.repos.registry import _row_to_project

_TASK_SELECT = """
SELECT t.pk, t.project_id AS id, p.factory_name, f.path AS factory_path,
       p.slug, p.checkout_path, p.remote_url,
       t.task_id, t.folder, t.task_dir, t.worktree_path,
       t.branch, t.base_sha, t.status, t.stage, t.goal, t.bug, t.port,
       t.state_json, t.created_at, t.updated_at
FROM tasks t
JOIN projects p ON p.id = t.project_id
JOIN factories f ON f.name = p.factory_name
"""

_TASK_REF_SELECT = """
SELECT t.pk, t.project_id AS id, p.factory_name, f.path AS factory_path,
       p.slug, p.checkout_path, p.remote_url,
       t.task_id, t.folder, t.task_dir, t.worktree_path,
       t.status
FROM tasks t
JOIN projects p ON p.id = t.project_id
JOIN factories f ON f.name = p.factory_name
"""

_SQLITE_IN_CHUNK_SIZE = 500


def _row_to_task(row: sqlite3.Row) -> TaskRef:
    project = _row_to_project(row)
    return TaskRef(
        pk=int(row["pk"]),
        project=project,
        task_id=row["task_id"],
        folder=row["folder"],
        task_dir=Path(row["task_dir"]),
        worktree=Path(row["worktree_path"]),
    )


def insert_task(
    project: ProjectRef,
    *,
    task_id: str,
    folder: str,
    task_dir: Path,
    worktree: Path,
    state: dict[str, Any],
    db_file: Path | None = None,
) -> TaskRef:
    now = utc_now()
    port = (state.get("alloc") or {}).get("port")
    encoded = json.dumps(state, ensure_ascii=False)
    with transaction(db_file) as conn:
        dup = conn.execute(
            "SELECT pk FROM tasks WHERE project_id = ? AND task_id = ?",
            (project.id, task_id),
        ).fetchone()
        if dup is not None:
            raise RunweldError(
                "task-exists",
                f"task {task_id!r} already exists in {project.key}",
                "choose a different task id",
            )
        cur = conn.execute(
            """
            INSERT INTO tasks(
                project_id, task_id, folder, task_dir, worktree_path,
                branch, base_sha, status, stage, goal, bug, port,
                state_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project.id,
                task_id,
                folder,
                str(task_dir.resolve()),
                str(worktree.resolve()),
                str(state.get("branch", "")),
                str(state.get("base", "")),
                str(state.get("status", "active")),
                str(state.get("stage", "clarify")),
                str(state.get("goal", "")),
                1 if state.get("bug") else 0,
                int(port) if isinstance(port, int) else None,
                encoded,
                str(state.get("created_at") or now),
                now,
            ),
        )
        assert cur.lastrowid is not None
        pk = int(cur.lastrowid)
        for ev in state.get("history") or []:
            conn.execute(
                "INSERT INTO task_events(task_pk, at, action, stage, detail) VALUES (?, ?, ?, ?, ?)",
                (
                    pk,
                    str(ev.get("at") or now),
                    str(ev.get("action") or ""),
                    str(ev.get("stage") or ""),
                    str(ev.get("detail") or ""),
                ),
            )
        enqueue_inbox_in_tx(
            conn,
            task_pk=pk,
            kind="session",
            factory_config_path=project.factory.config_path,
            project_config_path=project.config_path,
            now=now,
        )
        row = conn.execute(_TASK_SELECT + " WHERE t.pk = ?", (pk,)).fetchone()
        return _row_to_task(row)


def get_task(project_id: int, task_id: str, *, db_file: Path | None = None) -> tuple[TaskRef, dict[str, Any]] | None:
    with readonly(db_file) as conn:
        row = conn.execute(
            _TASK_SELECT + " WHERE t.project_id = ? AND t.task_id = ?",
            (project_id, task_id),
        ).fetchone()
    if row is None:
        return None
    return _row_to_task(row), _decode_state(row)


def get_task_by_worktree(worktree_root: Path, *, db_file: Path | None = None) -> tuple[TaskRef, dict[str, Any]] | None:
    resolved = worktree_root.expanduser().resolve()
    with readonly(db_file) as conn:
        row = conn.execute(
            _TASK_SELECT
            + " WHERE t.worktree_path = ? ORDER BY CASE WHEN t.status = 'active' THEN 0 ELSE 1 END, t.pk DESC LIMIT 1",
            (str(resolved),),
        ).fetchone()
    if row is None:
        return None
    return _row_to_task(row), _decode_state(row)


def list_tasks(
    *,
    project_id: int | None = None,
    factory_name: str | None = None,
    db_file: Path | None = None,
) -> list[tuple[TaskRef, dict[str, Any]]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project_id is not None:
        clauses.append("t.project_id = ?")
        params.append(project_id)
    if factory_name is not None:
        clauses.append("p.factory_name = ?")
        params.append(factory_name)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with readonly(db_file) as conn:
        rows = conn.execute(
            _TASK_SELECT + where + " ORDER BY p.factory_name, p.slug, t.folder ASC",
            tuple(params),
        ).fetchall()
    return [(_row_to_task(r), _decode_state(r)) for r in rows]


def list_task_refs(
    *,
    statuses: Iterable[str] | None = None,
    task_pks: Iterable[int] | None = None,
    project_id: int | None = None,
    factory_name: str | None = None,
    db_file: Path | None = None,
) -> list[tuple[TaskRef, str]]:
    """Return `(TaskRef, status)` ordered by `(factory_name, slug, folder)` without decoding `state_json`."""
    base_clauses: list[str] = []
    base_params: list[Any] = []
    if statuses is not None:
        status_list = list(dict.fromkeys(str(s) for s in statuses))
        if not status_list:
            return []
        placeholders = ", ".join("?" for _ in status_list)
        base_clauses.append(f"t.status IN ({placeholders})")
        base_params.extend(status_list)
    if project_id is not None:
        base_clauses.append("t.project_id = ?")
        base_params.append(project_id)
    if factory_name is not None:
        base_clauses.append("p.factory_name = ?")
        base_params.append(factory_name)

    unique_pks: list[int] | None = None
    if task_pks is not None:
        unique_pks = list(dict.fromkeys(int(pk) for pk in task_pks))
        if not unique_pks:
            return []

    rows: list[sqlite3.Row] = []
    with readonly(db_file) as conn:
        if unique_pks is None:
            where = (" WHERE " + " AND ".join(base_clauses)) if base_clauses else ""
            rows = conn.execute(
                _TASK_REF_SELECT + where + " ORDER BY p.factory_name, p.slug, t.folder ASC",
                tuple(base_params),
            ).fetchall()
        else:
            for i in range(0, len(unique_pks), _SQLITE_IN_CHUNK_SIZE):
                chunk = unique_pks[i : i + _SQLITE_IN_CHUNK_SIZE]
                placeholders = ", ".join("?" for _ in chunk)
                clauses = [*base_clauses, f"t.pk IN ({placeholders})"]
                params = [*base_params, *chunk]
                rows.extend(
                    conn.execute(
                        _TASK_REF_SELECT
                        + " WHERE "
                        + " AND ".join(clauses)
                        + " ORDER BY p.factory_name, p.slug, t.folder ASC",
                        tuple(params),
                    ).fetchall()
                )
    out = [(_row_to_task(r), str(r["status"])) for r in rows]
    if unique_pks is not None and len(unique_pks) > _SQLITE_IN_CHUNK_SIZE:
        out.sort(key=lambda item: (item[0].project.factory.name, item[0].project.slug, item[0].folder))
    return out


def task_activity_timestamps(
    task_pks: list[int] | None = None,
    *,
    db_file: Path | None = None,
) -> dict[int, dict[str, str]]:
    """Return `{task_pk: {created_at, updated_at, last_activity_at}}` across state, events, and attempts."""
    if task_pks is not None and not task_pks:
        return {}
    base_sql = """
        SELECT t.pk, t.created_at, t.updated_at,
               (SELECT MAX(e.at) FROM task_events e WHERE e.task_pk = t.pk AND e.at != '') AS last_event_at,
               (SELECT MAX(a.started_at) FROM task_attempts a WHERE a.task_pk = t.pk AND a.started_at != '') AS last_attempt_started_at,
               (SELECT MAX(a.ended_at) FROM task_attempts a WHERE a.task_pk = t.pk AND a.ended_at IS NOT NULL AND a.ended_at != '') AS last_attempt_ended_at,
               (SELECT MAX(a.applied_at) FROM task_attempts a WHERE a.task_pk = t.pk AND a.applied_at IS NOT NULL AND a.applied_at != '') AS last_attempt_applied_at
        FROM tasks t
    """
    rows: list[sqlite3.Row] = []
    with readonly(db_file) as conn:
        if task_pks is None:
            rows = conn.execute(base_sql).fetchall()
        else:
            unique_pks = list(dict.fromkeys(int(pk) for pk in task_pks))
            for i in range(0, len(unique_pks), 500):
                chunk = unique_pks[i : i + 500]
                placeholders = ", ".join("?" for _ in chunk)
                rows.extend(conn.execute(base_sql + f" WHERE t.pk IN ({placeholders})", tuple(chunk)).fetchall())
    out: dict[int, dict[str, str]] = {}
    for r in rows:
        created = str(r["created_at"] or "")
        updated = str(r["updated_at"] or "")
        candidates = [
            ts
            for ts in (
                created,
                updated,
                r["last_event_at"],
                r["last_attempt_started_at"],
                r["last_attempt_ended_at"],
                r["last_attempt_applied_at"],
            )
            if isinstance(ts, str) and ts.strip()
        ]
        last_activity = max(candidates) if candidates else (updated or created)
        out[int(r["pk"])] = {
            "created_at": created,
            "updated_at": updated,
            "last_activity_at": last_activity,
        }
    return out


def load_task_state(task_pk: int, *, db_file: Path | None = None) -> dict[str, Any]:
    with readonly(db_file) as conn:
        row = conn.execute("SELECT state_json FROM tasks WHERE pk = ?", (task_pk,)).fetchone()
    if row is None:
        raise RunweldError("missing-state", f"task pk={task_pk} does not exist in Runweld DB")
    return _decode_state(row)


@contextlib.contextmanager
def mutate_task_state(task_pk: int, *, db_file: Path | None = None) -> Iterator[dict[str, Any]]:
    """Atomically load, yield, and persist task state inside a `BEGIN IMMEDIATE` transaction."""
    with transaction(db_file) as conn:
        row = conn.execute("SELECT state_json FROM tasks WHERE pk = ?", (task_pk,)).fetchone()
        if row is None:
            raise RunweldError("missing-state", f"task pk={task_pk} does not exist in Runweld DB")
        state = _decode_state(row)
        prev_history_len = len(state.get("history") or [])
        yield state
        now = utc_now()
        port = (state.get("alloc") or {}).get("port")
        conn.execute(
            """
            UPDATE tasks
            SET status = ?, stage = ?, base_sha = ?, port = ?, state_json = ?, updated_at = ?
            WHERE pk = ?
            """,
            (
                str(state.get("status", "active")),
                str(state.get("stage", "clarify")),
                str(state.get("base", "")),
                int(port) if isinstance(port, int) else None,
                json.dumps(state, ensure_ascii=False),
                now,
                task_pk,
            ),
        )
        history = state.get("history") or []
        if len(history) > prev_history_len:
            for ev in history[prev_history_len:]:
                conn.execute(
                    "INSERT INTO task_events(task_pk, at, action, stage, detail) VALUES (?, ?, ?, ?, ?)",
                    (
                        task_pk,
                        str(ev.get("at") or now),
                        str(ev.get("action") or ""),
                        str(ev.get("stage") or ""),
                        str(ev.get("detail") or ""),
                    ),
                )
        enqueue_inbox_in_tx(conn, task_pk=task_pk, kind="session", now=now)


def allocate_port_db(
    *,
    preferred: int = 4100,
    is_bindable: Callable[[int], bool],
    task_pk: int | None = None,
    db_file: Path | None = None,
) -> int:
    """Atomically allocate an unused, bindable local port across ALL active tasks on this machine."""
    with transaction(db_file) as conn:
        rows = conn.execute(
            "SELECT port FROM tasks WHERE status = 'active' AND port IS NOT NULL"
        ).fetchall()
        used = {int(r["port"]) for r in rows}
        for candidate in range(preferred, preferred + 500):
            if candidate not in used and is_bindable(candidate):
                if task_pk is not None:
                    state = load_task_state(task_pk, db_file=db_file)
                    state["alloc"]["port"] = candidate
                    conn.execute(
                        "UPDATE tasks SET port = ?, state_json = ?, updated_at = ? WHERE pk = ?",
                        (candidate, json.dumps(state, ensure_ascii=False), utc_now(), task_pk),
                    )
                return candidate
    raise RunweldError("no-port", "could not find a free local port", "close unused local servers and retry")
