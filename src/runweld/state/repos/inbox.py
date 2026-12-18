"""SQLite durable outbox repository for opt-in Runweld Inbox v1 publication (Layer 1)."""

from __future__ import annotations

import datetime
from pathlib import Path
import sqlite3
from typing import Any

from runweld.core.inbox import is_inbox_enabled_for_paths, redact_inbox_secret
from runweld.core.schema import utc_now
from runweld.errors import RunweldError
from runweld.state.connection import (
    consume_inbox_wake_needed,
    mark_inbox_wake_needed,
    readonly,
    transaction,
)

INBOX_OUTBOX_KINDS = ("session", "final_report")
INBOX_OUTBOX_STATUSES = ("pending", "delivered", "paused", "failed")

_MAX_ERROR_LEN = 500

_OUTBOX_SELECT = """
SELECT o.task_pk, o.kind, o.status, o.seq, o.delivered_seq, o.attempts,
       o.next_attempt_at, o.last_attempt_at, o.last_delivered_at,
       o.last_http_status, o.last_error_code, o.last_error, o.last_notify_key,
       o.created_at, o.updated_at,
       t.task_id, t.folder, p.slug AS project_slug, p.factory_name
FROM inbox_outbox o
JOIN tasks t ON t.pk = o.task_pk
JOIN projects p ON p.id = t.project_id
JOIN factories f ON f.name = p.factory_name
"""


def _validate_kind(kind: str) -> str:
    if kind not in INBOX_OUTBOX_KINDS:
        raise RunweldError(
            "bad-inbox-kind",
            f"invalid Inbox outbox kind {kind!r} (expected {' | '.join(INBOX_OUTBOX_KINDS)})",
        )
    return kind


def _validate_status(status: str) -> str:
    if status not in INBOX_OUTBOX_STATUSES:
        raise RunweldError(
            "bad-inbox-status",
            f"invalid Inbox outbox status {status!r} (expected {' | '.join(INBOX_OUTBOX_STATUSES)})",
        )
    return status


def _add_seconds_iso(iso_ts: str, seconds: int) -> str:
    text = iso_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(text).astimezone(datetime.timezone.utc)
    shifted = dt + datetime.timedelta(seconds=max(0, int(seconds)))
    return shifted.strftime("%Y-%m-%dT%H:%M:%SZ")


def _sanitize_error(error: str) -> str:
    redacted = redact_inbox_secret(error).strip()
    if len(redacted) > _MAX_ERROR_LEN:
        return redacted[: _MAX_ERROR_LEN - 3] + "..."
    return redacted


def _row_to_outbox(row: sqlite3.Row) -> dict[str, Any]:
    factory_name = str(row["factory_name"])
    project_slug = str(row["project_slug"])
    return {
        "task_pk": int(row["task_pk"]),
        "kind": str(row["kind"]),
        "status": str(row["status"]),
        "seq": int(row["seq"]),
        "delivered_seq": int(row["delivered_seq"]),
        "attempts": int(row["attempts"]),
        "next_attempt_at": str(row["next_attempt_at"]),
        "last_attempt_at": row["last_attempt_at"],
        "last_delivered_at": row["last_delivered_at"],
        "last_http_status": int(row["last_http_status"]) if row["last_http_status"] is not None else None,
        "last_error_code": str(row["last_error_code"] or ""),
        "last_error": str(row["last_error"] or ""),
        "last_notify_key": str(row["last_notify_key"] or ""),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "factory": factory_name,
        "project": f"{factory_name}/{project_slug}",
        "project_slug": project_slug,
        "task_id": str(row["task_id"]),
        "folder": str(row["folder"]),
    }


def _resolve_task_config_paths(conn: sqlite3.Connection, task_pk: int) -> tuple[Path, Path] | None:
    row = conn.execute(
        """
        SELECT f.path AS factory_path, p.slug AS project_slug
        FROM tasks t
        JOIN projects p ON p.id = t.project_id
        JOIN factories f ON f.name = p.factory_name
        WHERE t.pk = ?
        """,
        (int(task_pk),),
    ).fetchone()
    if row is None:
        return None
    factory_root = Path(str(row["factory_path"]))
    return (
        factory_root / "factory.toml",
        factory_root / "projects" / str(row["project_slug"]) / "project.toml",
    )


def enqueue_inbox_in_tx(
    conn: sqlite3.Connection,
    *,
    task_pk: int,
    kind: str = "session",
    factory_config_path: Path | None = None,
    project_config_path: Path | None = None,
    now: str | None = None,
    force: bool = False,
) -> bool:
    """Coalesce an Inbox outbox entry inside an existing write transaction.

    Checks effective Inbox enablement via pure Layer-0 `is_inbox_enabled_for_paths` unless `force=True`.
    Returns True if an outbox row was inserted or coalesced, False if skipped.
    """
    valid_kind = _validate_kind(kind)
    if not force:
        if factory_config_path is None:
            paths = _resolve_task_config_paths(conn, task_pk)
            if paths is None:
                return False
            factory_config_path, project_config_path = paths
        if not is_inbox_enabled_for_paths(factory_config_path, project_config_path):
            return False

    ts = now or utc_now()
    conn.execute(
        """
        INSERT INTO inbox_outbox(
            task_pk, kind, status, seq, delivered_seq, attempts,
            next_attempt_at, last_attempt_at, last_delivered_at,
            last_http_status, last_error_code, last_error, last_notify_key,
            created_at, updated_at
        ) VALUES (?, ?, 'pending', 1, 0, 0, ?, NULL, NULL, NULL, '', '', '', ?, ?)
        ON CONFLICT(task_pk, kind) DO UPDATE SET
            status = 'pending',
            seq = inbox_outbox.seq + 1,
            attempts = CASE WHEN inbox_outbox.status = 'pending' THEN inbox_outbox.attempts ELSE 0 END,
            next_attempt_at = excluded.next_attempt_at,
            updated_at = excluded.updated_at
        """,
        (int(task_pk), valid_kind, ts, ts, ts),
    )
    mark_inbox_wake_needed()
    return True


def enqueue_inbox_for_task(
    task_pk: int,
    *,
    kind: str = "session",
    now: str | None = None,
    force: bool = False,
    db_file: Path | None = None,
) -> bool:
    """Atomically enqueue or coalesce an Inbox outbox item for `task_pk` if Inbox is enabled."""
    with transaction(db_file) as conn:
        return enqueue_inbox_in_tx(conn, task_pk=task_pk, kind=kind, now=now, force=force)


def claim_due_inbox_items(
    *,
    limit: int = 20,
    now: str | None = None,
    due_before: str | None = None,
    lease_seconds: int = 30,
    factory_name: str | None = None,
    project_id: int | None = None,
    task_pk: int | None = None,
    kind: str | None = None,
    db_file: Path | None = None,
) -> list[dict[str, Any]]:
    """Atomically claim due `pending` Inbox outbox rows and apply an optional in-flight lease."""
    lease_base = now or utc_now()
    due_cutoff = due_before or lease_base
    clauses = ["o.status = 'pending'", "o.next_attempt_at <= ?"]
    params: list[Any] = [due_cutoff]
    if factory_name is not None:
        clauses.append("p.factory_name = ?")
        params.append(factory_name)
    if project_id is not None:
        clauses.append("t.project_id = ?")
        params.append(int(project_id))
    if task_pk is not None:
        clauses.append("o.task_pk = ?")
        params.append(int(task_pk))
    if kind is not None:
        clauses.append("o.kind = ?")
        params.append(_validate_kind(kind))

    sql = (
        _OUTBOX_SELECT
        + " WHERE "
        + " AND ".join(clauses)
        + " ORDER BY o.next_attempt_at ASC, o.updated_at ASC, o.task_pk ASC, "
        + "CASE WHEN o.kind = 'session' THEN 0 ELSE 1 END ASC "
        + "LIMIT ?"
    )
    params.append(max(1, int(limit)))

    with transaction(db_file) as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
        claimed = [_row_to_outbox(r) for r in rows]
        if claimed and lease_seconds > 0:
            lease_anchor = max(lease_base, due_cutoff)
            lease_until = _add_seconds_iso(lease_anchor, lease_seconds)
            for item in claimed:
                conn.execute(
                    """
                    UPDATE inbox_outbox
                    SET next_attempt_at = ?, last_attempt_at = ?
                    WHERE task_pk = ? AND kind = ?
                    """,
                    (lease_until, lease_base, item["task_pk"], item["kind"]),
                )
    return claimed


def _fetch_outbox_row(conn: sqlite3.Connection, task_pk: int, kind: str) -> sqlite3.Row | None:
    return conn.execute(
        _OUTBOX_SELECT + " WHERE o.task_pk = ? AND o.kind = ?",
        (int(task_pk), kind),
    ).fetchone()


def record_inbox_delivery_success(
    task_pk: int,
    kind: str,
    *,
    delivered_seq: int,
    http_status: int = 200,
    notify_key: str = "",
    now: str | None = None,
    db_file: Path | None = None,
) -> dict[str, Any] | None:
    """Record a successful Inbox delivery; stays `pending` if a newer `seq` arrived while in-flight."""
    valid_kind = _validate_kind(kind)
    ts = now or utc_now()
    with transaction(db_file) as conn:
        row = _fetch_outbox_row(conn, task_pk, valid_kind)
        if row is None:
            return None
        current_seq = int(row["seq"])
        new_delivered_seq = max(int(row["delivered_seq"]), int(delivered_seq))
        new_status = "delivered" if new_delivered_seq >= current_seq else "pending"
        next_attempt = ts if new_status == "pending" else str(row["next_attempt_at"])
        eff_notify_key = str(notify_key) if notify_key else str(row["last_notify_key"] or "")
        conn.execute(
            """
            UPDATE inbox_outbox
            SET status = ?,
                delivered_seq = ?,
                attempts = 0,
                next_attempt_at = ?,
                last_attempt_at = ?,
                last_delivered_at = ?,
                last_http_status = ?,
                last_error_code = '',
                last_error = '',
                last_notify_key = ?,
                updated_at = ?
            WHERE task_pk = ? AND kind = ?
            """,
            (
                new_status,
                new_delivered_seq,
                next_attempt,
                ts,
                ts,
                int(http_status),
                eff_notify_key,
                ts,
                int(task_pk),
                valid_kind,
            ),
        )
        updated = _fetch_outbox_row(conn, task_pk, valid_kind)
    return _row_to_outbox(updated) if updated is not None else None


def record_inbox_delivery_retry(
    task_pk: int,
    kind: str,
    *,
    error_code: str,
    error: str,
    next_attempt_at: str,
    http_status: int | None = None,
    now: str | None = None,
    db_file: Path | None = None,
) -> dict[str, Any] | None:
    """Schedule a bounded retry backoff after a transient transport/server error."""
    valid_kind = _validate_kind(kind)
    ts = now or utc_now()
    safe_error = _sanitize_error(error)
    with transaction(db_file) as conn:
        row = _fetch_outbox_row(conn, task_pk, valid_kind)
        if row is None:
            return None
        if str(row["status"]) == "delivered" and int(row["delivered_seq"]) >= int(row["seq"]):
            return _row_to_outbox(row)
        conn.execute(
            """
            UPDATE inbox_outbox
            SET status = 'pending',
                attempts = attempts + 1,
                next_attempt_at = ?,
                last_attempt_at = ?,
                last_http_status = ?,
                last_error_code = ?,
                last_error = ?,
                updated_at = ?
            WHERE task_pk = ? AND kind = ?
            """,
            (
                str(next_attempt_at),
                ts,
                int(http_status) if http_status is not None else None,
                str(error_code or "retry"),
                safe_error,
                ts,
                int(task_pk),
                valid_kind,
            ),
        )
        updated = _fetch_outbox_row(conn, task_pk, valid_kind)
    return _row_to_outbox(updated) if updated is not None else None


def record_inbox_delivery_paused(
    task_pk: int,
    kind: str,
    *,
    error_code: str,
    error: str,
    http_status: int | None = None,
    attempted_seq: int | None = None,
    now: str | None = None,
    db_file: Path | None = None,
) -> dict[str, Any] | None:
    """Pause delivery for missing local token or authentication failure (401/403).

    If `attempted_seq` is older than the current row `seq`, keeps the row `pending`
    and immediately due so the newer coalesced mutation is not dropped.
    """
    valid_kind = _validate_kind(kind)
    ts = now or utc_now()
    safe_error = _sanitize_error(error)
    with transaction(db_file) as conn:
        row = _fetch_outbox_row(conn, task_pk, valid_kind)
        if row is None:
            return None
        if str(row["status"]) == "delivered" and int(row["delivered_seq"]) >= int(row["seq"]):
            return _row_to_outbox(row)
        stale = attempted_seq is not None and int(row["seq"]) > int(attempted_seq)
        new_status = "pending" if stale else "paused"
        next_attempt = ts if stale else str(row["next_attempt_at"])
        conn.execute(
            """
            UPDATE inbox_outbox
            SET status = ?,
                attempts = attempts + 1,
                next_attempt_at = ?,
                last_attempt_at = ?,
                last_http_status = ?,
                last_error_code = ?,
                last_error = ?,
                updated_at = ?
            WHERE task_pk = ? AND kind = ?
            """,
            (
                new_status,
                next_attempt,
                ts,
                int(http_status) if http_status is not None else None,
                str(error_code or "paused"),
                safe_error,
                ts,
                int(task_pk),
                valid_kind,
            ),
        )
        updated = _fetch_outbox_row(conn, task_pk, valid_kind)
    return _row_to_outbox(updated) if updated is not None else None


def record_inbox_delivery_failure(
    task_pk: int,
    kind: str,
    *,
    error_code: str,
    error: str,
    http_status: int | None = None,
    attempted_seq: int | None = None,
    now: str | None = None,
    db_file: Path | None = None,
) -> dict[str, Any] | None:
    """Record a permanent 4xx/validation failure without tight retry loops.

    If `attempted_seq` is older than the current row `seq`, keeps the row `pending`
    and immediately due so the newer coalesced mutation is not dropped.
    """
    valid_kind = _validate_kind(kind)
    ts = now or utc_now()
    safe_error = _sanitize_error(error)
    with transaction(db_file) as conn:
        row = _fetch_outbox_row(conn, task_pk, valid_kind)
        if row is None:
            return None
        if str(row["status"]) == "delivered" and int(row["delivered_seq"]) >= int(row["seq"]):
            return _row_to_outbox(row)
        stale = attempted_seq is not None and int(row["seq"]) > int(attempted_seq)
        new_status = "pending" if stale else "failed"
        next_attempt = ts if stale else str(row["next_attempt_at"])
        conn.execute(
            """
            UPDATE inbox_outbox
            SET status = ?,
                attempts = attempts + 1,
                next_attempt_at = ?,
                last_attempt_at = ?,
                last_http_status = ?,
                last_error_code = ?,
                last_error = ?,
                updated_at = ?
            WHERE task_pk = ? AND kind = ?
            """,
            (
                new_status,
                next_attempt,
                ts,
                int(http_status) if http_status is not None else None,
                str(error_code or "failed"),
                safe_error,
                ts,
                int(task_pk),
                valid_kind,
            ),
        )
        updated = _fetch_outbox_row(conn, task_pk, valid_kind)
    return _row_to_outbox(updated) if updated is not None else None


def list_inbox_outbox(
    *,
    factory_name: str | None = None,
    project_id: int | None = None,
    task_pk: int | None = None,
    kind: str | None = None,
    status: str | None = None,
    limit: int | None = None,
    db_file: Path | None = None,
) -> list[dict[str, Any]]:
    """List Inbox outbox entries filtered by factory, project, task, kind, or status."""
    clauses: list[str] = []
    params: list[Any] = []
    if factory_name is not None:
        clauses.append("p.factory_name = ?")
        params.append(factory_name)
    if project_id is not None:
        clauses.append("t.project_id = ?")
        params.append(int(project_id))
    if task_pk is not None:
        clauses.append("o.task_pk = ?")
        params.append(int(task_pk))
    if kind is not None:
        clauses.append("o.kind = ?")
        params.append(_validate_kind(kind))
    if status is not None:
        clauses.append("o.status = ?")
        params.append(_validate_status(status))

    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = _OUTBOX_SELECT + where + " ORDER BY o.updated_at DESC, o.task_pk ASC, o.kind ASC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(1, int(limit)))

    with readonly(db_file) as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    return [_row_to_outbox(r) for r in rows]


def summarize_inbox_outbox(
    *,
    factory_name: str | None = None,
    project_id: int | None = None,
    now: str | None = None,
    db_file: Path | None = None,
) -> dict[str, int]:
    """Return lightweight secret-free counts of Inbox outbox entries by status and due state."""
    ts = now or utc_now()
    clauses: list[str] = []
    params: list[Any] = []
    if factory_name is not None:
        clauses.append("p.factory_name = ?")
        params.append(factory_name)
    if project_id is not None:
        clauses.append("t.project_id = ?")
        params.append(int(project_id))

    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = f"""
        SELECT o.status,
               COUNT(*) AS c,
               SUM(CASE WHEN o.status = 'pending' AND o.next_attempt_at <= ? THEN 1 ELSE 0 END) AS due_c
        FROM inbox_outbox o
        JOIN tasks t ON t.pk = o.task_pk
        JOIN projects p ON p.id = t.project_id
        {where}
        GROUP BY o.status
    """
    counts = {st: 0 for st in INBOX_OUTBOX_STATUSES}
    due = 0
    with readonly(db_file) as conn:
        rows = conn.execute(sql, tuple([ts, *params])).fetchall()
    for r in rows:
        st = str(r["status"])
        c = int(r["c"] or 0)
        if st in counts:
            counts[st] = c
        if st == "pending":
            due = int(r["due_c"] or 0)
    total = sum(counts.values())
    return {
        "total": total,
        "pending": counts["pending"],
        "due": due,
        "delivered": counts["delivered"],
        "paused": counts["paused"],
        "failed": counts["failed"],
    }


def reset_inbox_outbox_backoff(
    *,
    factory_name: str | None = None,
    project_id: int | None = None,
    task_pk: int | None = None,
    kind: str | None = None,
    include_paused: bool = True,
    include_failed: bool = True,
    now: str | None = None,
    db_file: Path | None = None,
) -> int:
    """Reset non-delivered outbox rows to immediately due `pending` state (preserving `delivered` rows)."""
    ts = now or utc_now()
    statuses = ["pending"]
    if include_paused:
        statuses.append("paused")
    if include_failed:
        statuses.append("failed")

    placeholders = ", ".join("?" for _ in statuses)
    clauses = [f"status IN ({placeholders})"]
    params: list[Any] = list(statuses)

    if task_pk is not None:
        clauses.append("task_pk = ?")
        params.append(int(task_pk))
    if kind is not None:
        clauses.append("kind = ?")
        params.append(_validate_kind(kind))
    if factory_name is not None or project_id is not None:
        sub_clauses: list[str] = []
        if factory_name is not None:
            sub_clauses.append("p.factory_name = ?")
            params.append(factory_name)
        if project_id is not None:
            sub_clauses.append("t.project_id = ?")
            params.append(int(project_id))
        clauses.append(
            "task_pk IN (SELECT t.pk FROM tasks t JOIN projects p ON p.id = t.project_id WHERE "
            + " AND ".join(sub_clauses)
            + ")"
        )

    sql = (
        "UPDATE inbox_outbox "
        "SET status = 'pending', attempts = 0, next_attempt_at = ?, updated_at = ? "
        "WHERE " + " AND ".join(clauses)
    )
    with transaction(db_file) as conn:
        cur = conn.execute(sql, tuple([ts, ts, *params]))
        updated = int(cur.rowcount or 0)
        if updated > 0:
            mark_inbox_wake_needed()
    return updated


__all__ = [
    "INBOX_OUTBOX_KINDS",
    "INBOX_OUTBOX_STATUSES",
    "claim_due_inbox_items",
    "consume_inbox_wake_needed",
    "enqueue_inbox_for_task",
    "enqueue_inbox_in_tx",
    "list_inbox_outbox",
    "record_inbox_delivery_failure",
    "record_inbox_delivery_paused",
    "record_inbox_delivery_retry",
    "record_inbox_delivery_success",
    "reset_inbox_outbox_backoff",
    "summarize_inbox_outbox",
]
