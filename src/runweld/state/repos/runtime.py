"""SQLite CRUD repository for Task Attempts, Execution Leases, Live-Process Queries, and Messages."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterable

from runweld.core.schema import utc_now
from runweld.errors import RunweldError
from runweld.state.connection import readonly, transaction
from runweld.state.process import (
    _row_field,
    attempt_process_alive,
    pid_matches,
    process_start_token,
)


def _row_to_lease(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "task_pk": int(row["task_pk"]),
        "owner_pid": int(row["owner_pid"]),
        "owner_start_token": str(_row_field(row, "owner_start_token", "") or ""),
        "owner_kind": str(row["owner_kind"] or "cli"),
        "worker_pid": int(row["worker_pid"]) if row["worker_pid"] is not None else None,
        "worker_pgid": int(row["worker_pgid"]) if row["worker_pgid"] is not None else None,
        "worker_start_token": str(_row_field(row, "worker_start_token", "") or ""),
        "herdr_terminal": str(_row_field(row, "herdr_terminal", "") or ""),
        "worktree_path": str(row["worktree_path"] or ""),
        "acquired_at": str(row["acquired_at"]),
        "updated_at": str(row["updated_at"]),
    }


def _row_to_attempt(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "task_pk": int(row["task_pk"]),
        "stage": str(row["stage"]),
        "subkey": str(row["subkey"]),
        "role": str(row["role"]),
        "provider": str(row["provider"]),
        "model": str(row["model"]),
        "effort": str(row["effort"]),
        "status": str(row["status"]),
        "started_at": str(row["started_at"]),
        "ended_at": str(row["ended_at"]) if row["ended_at"] else None,
        "input_tokens": int(row["input_tokens"] or 0),
        "output_tokens": int(row["output_tokens"] or 0),
        "cached_tokens": int(row["cached_tokens"] or 0),
        "session_id": str(row["session_id"] or ""),
        "summary": str(row["summary"] or ""),
        "log_path": str(row["log_path"] or ""),
        "error": str(row["error"] or ""),
        "result_json": str(row["result_json"] or ""),
        "assignment_json": str(row["assignment_json"] or ""),
        "result_head": str(row["result_head"] or ""),
        "applied_at": str(row["applied_at"]) if row["applied_at"] else None,
        "owner_pid": int(row["owner_pid"]) if row["owner_pid"] is not None else None,
        "owner_start_token": str(_row_field(row, "owner_start_token", "") or ""),
        "worker_pid": int(row["worker_pid"]) if row["worker_pid"] is not None else None,
        "worker_pgid": int(row["worker_pgid"]) if row["worker_pgid"] is not None else None,
        "worker_start_token": str(_row_field(row, "worker_start_token", "") or ""),
    }


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    try:
        meta = json.loads(row["meta_json"] or "{}")
    except json.JSONDecodeError:
        meta = {}
    return {
        "id": int(row["id"]),
        "task_pk": int(row["task_pk"]),
        "channel": str(row["channel"]),
        "role": str(row["role"]),
        "stage": str(row["stage"]),
        "text": str(row["text"]),
        "meta": meta if isinstance(meta, dict) else {},
        "created_at": str(row["created_at"]),
    }


def insert_attempt(
    task_pk: int,
    *,
    stage: str,
    subkey: str = "",
    role: str = "",
    provider: str = "",
    model: str = "",
    effort: str = "",
    status: str = "running",
    started_at: str | None = None,
    session_id: str = "",
    log_path: str = "",
    owner_pid: int | None = None,
    owner_start_token: str | None = None,
    worker_pid: int | None = None,
    worker_pgid: int | None = None,
    worker_start_token: str | None = None,
    assignment: dict[str, Any] | None = None,
    db_file: Path | None = None,
) -> dict[str, Any]:
    if assignment is not None and status != "running":
        raise RunweldError("invalid-reservation", "a structured attempt must be reserved before completion")
    now = started_at or utc_now()
    resolved_owner_token = (
        str(owner_start_token)
        if owner_start_token is not None
        else (process_start_token(owner_pid) if owner_pid is not None else "")
    )
    resolved_worker_token = (
        str(worker_start_token)
        if worker_start_token is not None
        else (process_start_token(worker_pid) if worker_pid is not None else "")
    )
    with transaction(db_file) as conn:
        cur = conn.execute(
            """
            INSERT INTO task_attempts(
                task_pk, stage, subkey, role, provider, model, effort,
                status, started_at, session_id, log_path, assignment_json,
                owner_pid, owner_start_token, worker_pid, worker_pgid, worker_start_token
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_pk,
                stage,
                subkey,
                role,
                provider,
                model,
                effort,
                status,
                now,
                session_id,
                log_path,
                json.dumps(assignment, ensure_ascii=False) if assignment is not None else "",
                owner_pid,
                resolved_owner_token,
                worker_pid,
                worker_pgid,
                resolved_worker_token,
            ),
        )
        row = conn.execute("SELECT * FROM task_attempts WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_attempt(row)


def update_attempt_process(
    attempt_id: int,
    *,
    worker_pid: int | None = None,
    worker_pgid: int | None = None,
    worker_start_token: str | None = None,
    owner_pid: int | None = None,
    owner_start_token: str | None = None,
    db_file: Path | None = None,
) -> None:
    resolved_owner_token = (
        str(owner_start_token)
        if owner_start_token is not None
        else (process_start_token(owner_pid) if owner_pid is not None else None)
    )
    resolved_worker_token = (
        str(worker_start_token)
        if worker_start_token is not None
        else (process_start_token(worker_pid) if worker_pid is not None else None)
    )
    with transaction(db_file) as conn:
        row = conn.execute(
            "SELECT owner_pid, owner_start_token, worker_pid, worker_pgid, worker_start_token FROM task_attempts WHERE id = ?",
            (attempt_id,),
        ).fetchone()
        if row is None:
            return
        conn.execute(
            """
            UPDATE task_attempts
            SET owner_pid = ?, owner_start_token = ?, worker_pid = ?, worker_pgid = ?, worker_start_token = ?
            WHERE id = ?
            """,
            (
                row["owner_pid"] if owner_pid is None else int(owner_pid),
                row["owner_start_token"] if resolved_owner_token is None else resolved_owner_token,
                row["worker_pid"] if worker_pid is None else int(worker_pid),
                row["worker_pgid"] if worker_pgid is None else int(worker_pgid),
                row["worker_start_token"] if resolved_worker_token is None else resolved_worker_token,
                attempt_id,
            ),
        )


def can_recover_stopped_result(attempt: dict[str, Any] | sqlite3.Row) -> bool:
    return bool(
        attempt["assignment_json"] and attempt["status"] == "stopped"
        and attempt["error"] == "stopped by user"
        and not (attempt["result_json"] or attempt["result_head"] or attempt["applied_at"])
    )


def finish_attempt(
    attempt_id: int,
    *,
    status: str = "done",
    ended_at: str | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    cached_tokens: int | None = None,
    session_id: str | None = None,
    summary: str | None = None,
    error: str | None = None,
    result_json: str | dict[str, Any] | list[Any] | None = None,
    result_head: str | None = None,
    recover_stopped: bool = False,
    recover_failed: bool = False,
    reject_unapplied: bool = False,
    db_file: Path | None = None,
) -> dict[str, Any] | None:
    now = ended_at or utc_now()
    encoded_result: str | None
    if result_json is None:
        encoded_result = None
    elif isinstance(result_json, (dict, list)):
        encoded_result = json.dumps(result_json, ensure_ascii=False)
    else:
        encoded_result = str(result_json)
    with transaction(db_file) as conn:
        cur_row = conn.execute("SELECT * FROM task_attempts WHERE id = ?", (attempt_id,)).fetchone()
        if cur_row is None:
            return None
        if cur_row["assignment_json"]:
            if status == "done" and (not isinstance(result_json, dict) or not result_json or not result_head):
                raise RunweldError("unvalidated-attempt", f"attempt {attempt_id} needs a validated result and revision")
            if cur_row["status"] != "running" and not (
                (recover_stopped and status == "done" and can_recover_stopped_result(cur_row))
                or (
                    recover_failed
                    and status == "done"
                    and cur_row["status"] == "failed"
                    and not cur_row["applied_at"]
                )
                or (
                    reject_unapplied
                    and status == "failed"
                    and cur_row["status"] == "done"
                    and not cur_row["applied_at"]
                )
                or (
                    recover_failed
                    and status == "failed"
                    and cur_row["status"] == "failed"
                    and not cur_row["applied_at"]
                )
            ):
                raise RunweldError("attempt-not-running", f"attempt {attempt_id} is already {cur_row['status']}")
        conn.execute(
            """
            UPDATE task_attempts
            SET status = ?,
                ended_at = ?,
                input_tokens = ?,
                output_tokens = ?,
                cached_tokens = ?,
                session_id = ?,
                summary = ?,
                error = ?,
                result_json = ?,
                result_head = ?
            WHERE id = ?
            """,
            (
                status,
                now,
                int(cur_row["input_tokens"]) if input_tokens is None else int(input_tokens),
                int(cur_row["output_tokens"]) if output_tokens is None else int(output_tokens),
                int(cur_row["cached_tokens"]) if cached_tokens is None else int(cached_tokens),
                str(cur_row["session_id"]) if session_id is None else str(session_id),
                str(cur_row["summary"]) if summary is None else str(summary),
                str(cur_row["error"]) if error is None else str(error),
                str(cur_row["result_json"] or "") if encoded_result is None else encoded_result,
                cur_row["result_head"] if result_head is None else result_head,
                attempt_id,
            ),
        )
        row = conn.execute("SELECT * FROM task_attempts WHERE id = ?", (attempt_id,)).fetchone()
    return _row_to_attempt(row) if row else None


def list_attempts(task_pk: int, *, db_file: Path | None = None) -> list[dict[str, Any]]:
    with readonly(db_file) as conn:
        rows = conn.execute(
            "SELECT * FROM task_attempts WHERE task_pk = ? ORDER BY id ASC",
            (task_pk,),
        ).fetchall()
    return [_row_to_attempt(r) for r in rows]


_SQLITE_NOT_IN_LIMIT = 500


def list_cleanup_attempt_candidates(
    *,
    exclude_ids: Iterable[int] = (),
    db_file: Path | None = None,
) -> list[tuple[int, int]]:
    """Return `(attempt_id, task_pk)` ordered by `id ASC` for finished non-shell attempts eligible for cleanup."""
    excluded = {int(attempt_id) for attempt_id in exclude_ids}
    base_sql = (
        "SELECT id, task_pk FROM task_attempts "
        "WHERE provider != 'shell' "
        "AND (status IN ('failed', 'stopped') OR (status = 'done' AND applied_at IS NOT NULL AND applied_at != ''))"
    )
    with readonly(db_file) as conn:
        if excluded and len(excluded) <= _SQLITE_NOT_IN_LIMIT:
            sorted_excluded = sorted(excluded)
            placeholders = ", ".join("?" for _ in sorted_excluded)
            rows = conn.execute(
                base_sql + f" AND id NOT IN ({placeholders}) ORDER BY id ASC",
                tuple(sorted_excluded),
            ).fetchall()
            return [(int(r["id"]), int(r["task_pk"])) for r in rows]
        rows = conn.execute(base_sql + " ORDER BY id ASC").fetchall()
    if excluded:
        return [(int(r["id"]), int(r["task_pk"])) for r in rows if int(r["id"]) not in excluded]
    return [(int(r["id"]), int(r["task_pk"])) for r in rows]


def _recoverable_reservation(row: sqlite3.Row) -> bool:
    return bool(row["assignment_json"]) or (
        row["provider"] == "shell" and row["subkey"].startswith("check-v11-")
    )


def mark_running_attempts_stopped(
    task_pk: int | None = None,
    *,
    reason: str = "interrupted",
    check_alive: bool = True,
    db_file: Path | None = None,
) -> int:
    now = utc_now()
    stopped_count = 0
    with transaction(db_file) as conn:
        if task_pk is not None:
            rows = conn.execute(
                "SELECT * FROM task_attempts WHERE task_pk = ? AND status = 'running'",
                (task_pk,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM task_attempts WHERE status = 'running'").fetchall()
        for row in rows:
            if check_alive and (
                attempt_process_alive(row)
                or (_recoverable_reservation(row) and reason != "stopped by user")
            ):
                continue
            conn.execute(
                "UPDATE task_attempts SET status = 'stopped', ended_at = ?, error = COALESCE(NULLIF(error, ''), ?) "
                "WHERE id = ?",
                (now, reason, row["id"]),
            )
            stopped_count += 1

        # Prune dead leases (never delete leases whose owner or worker process is still alive)
        if task_pk is not None:
            leases = conn.execute("SELECT * FROM task_leases WHERE task_pk = ?", (task_pk,)).fetchall()
        else:
            leases = conn.execute("SELECT * FROM task_leases").fetchall()
        for lease in leases:
            if check_alive and attempt_process_alive(lease):
                continue
            conn.execute("DELETE FROM task_leases WHERE task_pk = ?", (lease["task_pk"],))
    return stopped_count


def acquire_task_lease(
    task_pk: int,
    *,
    owner_pid: int,
    owner_kind: str = "cli",
    worktree_path: str = "",
    herdr_terminal: str = "",
    owner_start_token: str | None = None,
    db_file: Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically acquire a cross-process execution lease for a task (and its worktree)."""
    now = utc_now()
    norm_tree = str(Path(worktree_path).resolve()) if worktree_path else ""
    resolved_token = str(owner_start_token) if owner_start_token is not None else process_start_token(owner_pid)
    resolved_herdr = str(herdr_terminal or os.environ.get("RUNWELD_HERDR_TERMINAL") or "").strip()
    with transaction(db_file) as conn:
        att_rows = conn.execute(
            """
            SELECT a.*, t.worktree_path
            FROM task_attempts a
            JOIN tasks t ON t.pk = a.task_pk
            WHERE a.status = 'running'
              AND (a.task_pk = ? OR (? != '' AND t.worktree_path = ?))
            """,
            (task_pk, norm_tree, norm_tree),
        ).fetchall()
        existing_rows = conn.execute(
            "SELECT * FROM task_leases WHERE task_pk = ? OR (? != '' AND worktree_path = ?)",
            (task_pk, norm_tree, norm_tree),
        ).fetchall()
        for row in existing_rows:
            adoptable_worker = row["task_pk"] == task_pk and not pid_matches(
                row["owner_pid"], row["owner_start_token"]
            ) and row["worker_pid"] is not None and any(
                attempt["task_pk"] == task_pk
                and _recoverable_reservation(attempt)
                and attempt["worker_pid"] == row["worker_pid"]
                and attempt["worker_start_token"] == row["worker_start_token"]
                for attempt in att_rows
            )
            if attempt_process_alive(row) and not adoptable_worker:
                return False, _row_to_lease(row)

        for arow in att_rows:
            reserved = _recoverable_reservation(arow)
            if reserved and arow["task_pk"] == task_pk and (
                arow["owner_pid"] == owner_pid or not pid_matches(arow["owner_pid"], arow["owner_start_token"])
            ):
                continue
            if reserved or attempt_process_alive(arow):
                return False, {
                    "task_pk": int(arow["task_pk"]),
                    "owner_pid": int(arow["owner_pid"]) if arow["owner_pid"] is not None else 0,
                    "owner_start_token": str(_row_field(arow, "owner_start_token", "") or ""),
                    "owner_kind": "attempt",
                    "worker_pid": int(arow["worker_pid"]) if arow["worker_pid"] is not None else None,
                    "worker_pgid": int(arow["worker_pgid"]) if arow["worker_pgid"] is not None else None,
                    "worker_start_token": str(_row_field(arow, "worker_start_token", "") or ""),
                    "herdr_terminal": "",
                    "worktree_path": str(arow["worktree_path"] or ""),
                    "acquired_at": str(arow["started_at"]),
                    "updated_at": str(arow["started_at"]),
                }
            conn.execute(
                "UPDATE task_attempts SET status = 'stopped', ended_at = ?, "
                "error = COALESCE(NULLIF(error, ''), 'previous process exited') WHERE id = ?",
                (now, arow["id"]),
            )

        for row in existing_rows:
            conn.execute("DELETE FROM task_leases WHERE task_pk = ?", (row["task_pk"],))

        conn.execute(
            """
            INSERT INTO task_leases(
                task_pk, owner_pid, owner_start_token, owner_kind,
                worker_pid, worker_pgid, worker_start_token, herdr_terminal,
                worktree_path, acquired_at, updated_at
            )
            VALUES (?, ?, ?, ?, NULL, NULL, '', ?, ?, ?, ?)
            """,
            (task_pk, int(owner_pid), resolved_token, owner_kind, resolved_herdr, norm_tree, now, now),
        )
        new_row = conn.execute("SELECT * FROM task_leases WHERE task_pk = ?", (task_pk,)).fetchone()
    return True, _row_to_lease(new_row)


def get_task_lease(task_pk: int, *, db_file: Path | None = None) -> dict[str, Any] | None:
    with readonly(db_file) as conn:
        row = conn.execute("SELECT * FROM task_leases WHERE task_pk = ?", (task_pk,)).fetchone()
    return _row_to_lease(row) if row is not None else None


def update_task_lease_worker(
    task_pk: int,
    *,
    worker_pid: int | None,
    worker_pgid: int | None,
    worker_start_token: str | None = None,
    db_file: Path | None = None,
) -> None:
    now = utc_now()
    resolved_token = (
        str(worker_start_token)
        if worker_start_token is not None
        else (process_start_token(worker_pid) if worker_pid is not None else "")
    )
    with transaction(db_file) as conn:
        conn.execute(
            "UPDATE task_leases SET worker_pid = ?, worker_pgid = ?, worker_start_token = ?, updated_at = ? WHERE task_pk = ?",
            (worker_pid, worker_pgid, resolved_token, now, task_pk),
        )


def release_task_lease(
    task_pk: int,
    *,
    owner_pid: int | None = None,
    db_file: Path | None = None,
) -> None:
    with transaction(db_file) as conn:
        if owner_pid is not None:
            conn.execute("DELETE FROM task_leases WHERE task_pk = ? AND owner_pid = ?", (task_pk, int(owner_pid)))
        else:
            conn.execute("DELETE FROM task_leases WHERE task_pk = ?", (task_pk,))


def has_live_task_process(task_pk: int, *, worktree_path: str = "", db_file: Path | None = None) -> dict[str, Any] | None:
    """Return live lease/attempt metadata if a live orchestrator or worker owns this task/worktree."""
    norm_tree = str(Path(worktree_path).resolve()) if worktree_path else ""
    with readonly(db_file) as conn:
        leases = conn.execute(
            "SELECT * FROM task_leases WHERE task_pk = ? OR (? != '' AND worktree_path = ?)",
            (task_pk, norm_tree, norm_tree),
        ).fetchall()
        for row in leases:
            if attempt_process_alive(row):
                return _row_to_lease(row)
        atts = conn.execute(
            """
            SELECT a.*, t.worktree_path
            FROM task_attempts a
            JOIN tasks t ON t.pk = a.task_pk
            WHERE a.status = 'running'
              AND (a.task_pk = ? OR (? != '' AND t.worktree_path = ?))
            ORDER BY a.id DESC
            """,
            (task_pk, norm_tree, norm_tree),
        ).fetchall()
        for arow in atts:
            if attempt_process_alive(arow):
                return {
                    "task_pk": int(arow["task_pk"]),
                    "owner_pid": int(arow["owner_pid"]) if arow["owner_pid"] is not None else None,
                    "worker_pid": int(arow["worker_pid"]) if arow["worker_pid"] is not None else None,
                    "worker_pgid": int(arow["worker_pgid"]) if arow["worker_pgid"] is not None else None,
                    "worktree_path": str(arow["worktree_path"] or ""),
                }
    return None


def list_live_running_task_uids(*, db_file: Path | None = None) -> list[str]:
    """Return task UIDs (`factory/slug:task_id`) with any live lease or live running attempt."""
    uids: list[str] = []
    seen: set[str] = set()
    with readonly(db_file) as conn:
        lease_rows = conn.execute(
            """
            SELECT l.*, p.factory_name, p.slug, t.task_id
            FROM task_leases l
            JOIN tasks t ON t.pk = l.task_pk
            JOIN projects p ON p.id = t.project_id
            """
        ).fetchall()
        for row in lease_rows:
            if attempt_process_alive(row):
                uid = f"{row['factory_name']}/{row['slug']}:{row['task_id']}"
                if uid not in seen:
                    seen.add(uid)
                    uids.append(uid)
        att_rows = conn.execute(
            """
            SELECT a.*, p.factory_name, p.slug, t.task_id
            FROM task_attempts a
            JOIN tasks t ON t.pk = a.task_pk
            JOIN projects p ON p.id = t.project_id
            WHERE a.status = 'running'
            """
        ).fetchall()
        for row in att_rows:
            if attempt_process_alive(row):
                uid = f"{row['factory_name']}/{row['slug']}:{row['task_id']}"
                if uid not in seen:
                    seen.add(uid)
                    uids.append(uid)
    return uids


def list_live_session_task_uids(*, db_file: Path | None = None) -> list[str]:
    """Return task UIDs (`factory/slug:task_id`) with a live interactive planner/handoff attempt."""
    uids: list[str] = []
    seen: set[str] = set()
    with readonly(db_file) as conn:
        rows = conn.execute(
            """
            SELECT a.*, p.factory_name, p.slug, t.task_id
            FROM task_attempts a
            JOIN tasks t ON t.pk = a.task_pk
            JOIN projects p ON p.id = t.project_id
            WHERE a.status = 'running'
              AND (a.subkey LIKE 'session-%' OR a.subkey LIKE 'handoff-%')
            """
        ).fetchall()
        for row in rows:
            if attempt_process_alive(row):
                uid = f"{row['factory_name']}/{row['slug']}:{row['task_id']}"
                if uid not in seen:
                    seen.add(uid)
                    uids.append(uid)
    return uids


def insert_message(
    task_pk: int,
    *,
    channel: str = "chat",
    role: str = "user",
    stage: str = "",
    text: str = "",
    meta: dict[str, Any] | None = None,
    created_at: str | None = None,
    db_file: Path | None = None,
) -> dict[str, Any]:
    now = created_at or utc_now()
    encoded = json.dumps(meta or {}, ensure_ascii=False)
    with transaction(db_file) as conn:
        cur = conn.execute(
            """
            INSERT INTO task_messages(task_pk, channel, role, stage, text, meta_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (task_pk, channel, role, stage, text, encoded, now),
        )
        row = conn.execute("SELECT * FROM task_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_message(row)


def list_messages(
    task_pk: int,
    *,
    channel: str | None = None,
    limit: int = 200,
    db_file: Path | None = None,
) -> list[dict[str, Any]]:
    with readonly(db_file) as conn:
        if channel:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM task_messages WHERE task_pk = ? AND channel = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                (task_pk, channel, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM task_messages WHERE task_pk = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                (task_pk, limit),
            ).fetchall()
    return [_row_to_message(r) for r in rows]
