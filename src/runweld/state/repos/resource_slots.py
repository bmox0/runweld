"""Durable FIFO tickets and their admitted attempts."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any

from runweld.core.schema import utc_now
from runweld.errors import RunweldError
from runweld.state.connection import readonly, transaction
from runweld.state.repos.inbox import enqueue_inbox_in_tx


def _limits() -> dict[str, int | None]:
    from runweld.core.resources import slot_limits

    try:
        out: dict[str, int | None] = {k: v for k, v in slot_limits().items()}
        return out
    except RunweldError as exc:
        if exc.code != "resource-config":
            raise
        return {"agents": None, "checks": None}


def _signal(conn: sqlite3.Connection, tasks: Iterable[int]) -> None:
    for task_pk in sorted(set(tasks)):
        enqueue_inbox_in_tx(conn, task_pk=task_pk)


def _positions_changed(conn: sqlite3.Connection, rows: Iterable[sqlite3.Row]) -> None:
    first: dict[str, int] = {}
    tasks = set()
    for row in rows:
        tasks.add(row["task_pk"])
        kind, ticket_id = row["kind"], row["id"]
        first[kind] = min(first.get(kind, ticket_id), ticket_id)
    for kind, ticket_id in first.items():
        tasks.update(row["task_pk"] for row in conn.execute(
            "SELECT DISTINCT task_pk FROM resource_slots WHERE kind = ? AND id > ? AND attempt_id IS NULL",
            (kind, ticket_id),
        ))
    _signal(conn, tasks)


def admit(
    task_pk: int, *, kind: str, stage: str, role: str, subkey: str, request_id: str,
    owner_pid: int, owner_start_token: str, reserve: Callable[[], dict[str, Any]], db_file: Path | None = None,
) -> tuple[int, dict[str, Any] | None]:
    """Enqueue or grant one ticket and atomically bind the new attempt."""
    identity = (task_pk, kind, stage, role, subkey, request_id)
    with transaction(db_file) as conn:
        row = conn.execute(
            "SELECT * FROM resource_slots WHERE task_pk = ? AND kind = ? AND stage = ? AND role = ? "
            "AND subkey = ? AND request_id = ?", identity,
        ).fetchone()
        new = row is None
        if new:
            slot_id = conn.execute(
                "INSERT INTO resource_slots(task_pk, kind, stage, role, subkey, request_id, "
                "owner_pid, owner_start_token, queued_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*identity, owner_pid, owner_start_token, utc_now()),
            ).lastrowid
            row = conn.execute("SELECT * FROM resource_slots WHERE id = ?", (slot_id,)).fetchone()
        if row["attempt_id"] is not None:
            raise RunweldError("slot-already-admitted", "The assignment already has an admitted attempt")
        if not new and (row["owner_pid"], row["owner_start_token"]) != (owner_pid, owner_start_token):
            conn.execute(
                "UPDATE resource_slots SET owner_pid = ?, owner_start_token = ? WHERE id = ?",
                (owner_pid, owner_start_token, row["id"]),
            )
        limit = _limits()[kind]
        counts = conn.execute(
            "SELECT COUNT(attempt_id) AS running, MIN(CASE WHEN attempt_id IS NULL THEN id END) AS first "
            "FROM resource_slots WHERE kind = ?", (kind,),
        ).fetchone()
        if limit is None or counts["running"] >= limit or counts["first"] != row["id"]:
            if new:
                _signal(conn, [task_pk])
            return row["id"], None
        attempt = reserve()
        conn.execute("UPDATE resource_slots SET attempt_id = ? WHERE id = ?", (attempt["id"], row["id"]))
        _positions_changed(conn, [row])
        return row["id"], attempt


def eligible(ticket_id: int, kind: str) -> bool | None:
    with readonly() as conn:
        counts = conn.execute(
            "SELECT COUNT(attempt_id) AS running, MIN(CASE WHEN attempt_id IS NULL THEN id END) AS first, "
            "COUNT(CASE WHEN id = ? THEN 1 END) AS present FROM resource_slots WHERE kind = ?", (ticket_id, kind),
        ).fetchone()
    if not counts["present"]:
        return None
    if counts["first"] != ticket_id:
        return False
    limit = _limits()[kind]
    return limit is not None and counts["running"] < limit


def withdraw(
    task_pk: int, *, request_id: str | None = None, ticket_id: int | None = None, owner_pid: int | None = None,
) -> None:
    """Withdraw waiting tickets only, preserving admitted work for reconciliation."""
    with transaction() as conn:
        rows = conn.execute(
            "DELETE FROM resource_slots WHERE task_pk = ? AND attempt_id IS NULL "
            "AND (? IS NULL OR request_id = ?) AND (? IS NULL OR id = ?) "
            "AND (? IS NULL OR owner_pid = ?) RETURNING *",
            (task_pk, request_id, request_id, ticket_id, ticket_id, owner_pid, owner_pid),
        ).fetchall()
        _positions_changed(conn, rows)


def release_in_tx(conn: sqlite3.Connection, attempt_id: int, *, defer: bool = False, unlaunched: bool = False) -> bool:
    """Return confirmed idle capacity. An unstarted pause retains queue order."""
    sql = "UPDATE resource_slots SET attempt_id = NULL, launch_started = 0" if defer else "DELETE FROM resource_slots"
    row = conn.execute(
        f"{sql} WHERE attempt_id = ? AND (? = 0 OR launch_started = 0) RETURNING *",
        (attempt_id, unlaunched),
    ).fetchone()
    if row is not None:
        _positions_changed(conn, [row])
        return True
    return False


def release(attempt_id: int, *, unlaunched: bool = False) -> None:
    with transaction() as conn:
        release_in_tx(conn, attempt_id, unlaunched=unlaunched)


def mark_launch(attempt_id: int) -> None:
    with transaction() as conn:
        conn.execute("UPDATE resource_slots SET launch_started = 1 WHERE attempt_id = ?", (attempt_id,))


def tickets(task_pk: int | None = None) -> list[sqlite3.Row]:
    with readonly() as conn:
        return conn.execute(
            "SELECT * FROM resource_slots WHERE (? IS NULL OR task_pk = ?) ORDER BY id", (task_pk, task_pk),
        ).fetchall()


def held_tasks(*, db_file: Path | None = None) -> set[int]:
    with readonly(db_file) as conn:
        return {row["task_pk"] for row in conn.execute(
            """SELECT DISTINCT s.task_pk FROM resource_slots s
               LEFT JOIN task_final_reports r ON r.task_pk = s.task_pk AND s.role = 'reporter'
               JOIN tasks t ON t.pk = s.task_pk
               WHERE s.attempt_id IS NOT NULL
                 OR (t.status = 'merged' AND r.status IN ('pending', 'running')
                     AND s.request_id = 'report:' || r.generation_id)""",
        )}


def request_is_queued(task_pk: int, request_id: str) -> bool:
    with readonly() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS tickets, COUNT(attempt_id) AS admitted FROM resource_slots "
            "WHERE task_pk = ? AND request_id = ?",
            (task_pk, request_id),
        ).fetchone()
    return row["tickets"] > 0 and row["admitted"] == 0


def slot_snapshot(*, db_file: Path | None = None) -> dict[str, Any]:
    """Read global occupancy and each task's pending assignments in FIFO order."""
    limits = _limits()
    summary = {kind: {"limit": limit, "running": 0, "queued": 0} for kind, limit in limits.items()}
    active: dict[int, int] = {}
    tasks: dict[int, list[dict[str, Any]]] = {}
    now = datetime.now(timezone.utc)
    with readonly(db_file) as conn:
        rows = conn.execute("SELECT * FROM resource_slots ORDER BY id").fetchall()
    for row in rows:
        kind = row["kind"]
        pk = row["task_pk"]
        if row["attempt_id"] is not None:
            summary[kind]["running"] += 1
            active[pk] = active.get(pk, 0) + 1
            continue
        summary[kind]["queued"] += 1
        entry = {key: row[key] for key in ("kind", "stage", "role", "subkey", "queued_at")}
        entry["position"] = summary[kind]["queued"]
        entry["wait_seconds"] = max(0, int((now - datetime.fromisoformat(row["queued_at"])).total_seconds()))
        entry["reason"] = (
            "Host slot limits are unavailable" if limits[kind] is None else
            "Waiting for an agent slot" if kind == "agents" else "Waiting for a check slot"
        )
        tasks.setdefault(pk, []).append(entry)
    return {**summary, "tasks": tasks, "active": active}
