"""SQLite persistence repository for Final Report metadata, recorded facts, and private image candidates."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import sqlite3
from typing import Any

from runweld.core.schema import utc_now
from runweld.state.connection import readonly, transaction
from runweld.state.repos.inbox import enqueue_inbox_in_tx

_META_COLUMNS = """
task_pk, status, revision, mode, generated_at, error,
generation_id, requested_at, attempt_id, updated_at
"""


def _row_to_meta(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "task_pk": int(row["task_pk"]),
        "status": str(row["status"]),
        "revision": int(row["revision"]),
        "mode": row["mode"],
        "generated_at": row["generated_at"],
        "error": row["error"],
        "generation_id": str(row["generation_id"] or ""),
        "requested_at": row["requested_at"],
        "attempt_id": int(row["attempt_id"]) if row["attempt_id"] is not None else None,
        "updated_at": str(row["updated_at"]),
    }


def get_final_report_meta(
    task_pk: int,
    *,
    db_file: Path | None = None,
) -> dict[str, Any] | None:
    """Return lightweight report metadata (no recorded_facts body, no image blobs)."""
    with readonly(db_file) as conn:
        row = conn.execute(
            f"SELECT {_META_COLUMNS} FROM task_final_reports WHERE task_pk = ?",
            (task_pk,),
        ).fetchone()
    if row is None:
        return None
    return _row_to_meta(row)


def list_final_report_meta(
    task_pks: list[int] | None = None,
    *,
    db_file: Path | None = None,
) -> dict[int, dict[str, Any]]:
    """Return lightweight `{task_pk: meta}` for dashboard polling without reading blobs."""
    if task_pks is not None and not task_pks:
        return {}
    rows: list[sqlite3.Row] = []
    with readonly(db_file) as conn:
        if task_pks is None:
            rows = conn.execute(f"SELECT {_META_COLUMNS} FROM task_final_reports").fetchall()
        else:
            unique_pks = list(dict.fromkeys(int(pk) for pk in task_pks))
            for i in range(0, len(unique_pks), 500):
                chunk = unique_pks[i : i + 500]
                placeholders = ", ".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"SELECT {_META_COLUMNS} FROM task_final_reports WHERE task_pk IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall()
                )
    return {int(r["task_pk"]): _row_to_meta(r) for r in rows}


def get_final_report_record(
    task_pk: int,
    *,
    db_file: Path | None = None,
) -> dict[str, Any] | None:
    """Return full `task_final_reports` record including decoded `recorded_facts`."""
    with readonly(db_file) as conn:
        row = conn.execute(
            f"SELECT {_META_COLUMNS}, recorded_facts_json FROM task_final_reports WHERE task_pk = ?",
            (task_pk,),
        ).fetchone()
    if row is None:
        return None
    rec = _row_to_meta(row)
    raw = row["recorded_facts_json"]
    try:
        facts = json.loads(raw) if raw else {}
    except (TypeError, json.JSONDecodeError):
        facts = {}
    rec["recorded_facts"] = facts if isinstance(facts, dict) else {}
    return rec


def upsert_final_report_record(
    task_pk: int,
    *,
    status: str,
    revision: int,
    mode: str | None = None,
    generated_at: str | None = None,
    error: str | None = None,
    generation_id: str = "",
    requested_at: str | None = None,
    attempt_id: int | None = None,
    recorded_facts: dict[str, Any] | None = None,
    updated_at: str | None = None,
    db_file: Path | None = None,
) -> dict[str, Any]:
    """Atomically insert or update a task's `task_final_reports` row."""
    now = updated_at or utc_now()
    encoded_facts = json.dumps(recorded_facts if recorded_facts is not None else {}, ensure_ascii=False)
    with transaction(db_file) as conn:
        conn.execute(
            """
            INSERT INTO task_final_reports(
                task_pk, status, revision, mode, generated_at, error,
                generation_id, requested_at, attempt_id, recorded_facts_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_pk) DO UPDATE SET
                status = excluded.status,
                revision = excluded.revision,
                mode = excluded.mode,
                generated_at = excluded.generated_at,
                error = excluded.error,
                generation_id = excluded.generation_id,
                requested_at = excluded.requested_at,
                attempt_id = excluded.attempt_id,
                recorded_facts_json = excluded.recorded_facts_json,
                updated_at = excluded.updated_at
            """,
            (
                task_pk,
                status,
                int(revision),
                mode,
                generated_at,
                error,
                str(generation_id or ""),
                requested_at,
                int(attempt_id) if attempt_id is not None else None,
                encoded_facts,
                now,
            ),
        )
        if status == "ready":
            enqueue_inbox_in_tx(conn, task_pk=task_pk, kind="final_report", now=now)
            enqueue_inbox_in_tx(conn, task_pk=task_pk, kind="session", now=now)
        row = conn.execute(
            f"SELECT {_META_COLUMNS} FROM task_final_reports WHERE task_pk = ?",
            (task_pk,),
        ).fetchone()
    assert row is not None
    return _row_to_meta(row)


def list_pending_final_reports(*, db_file: Path | None = None) -> list[dict[str, Any]]:
    """Return lightweight metadata for all explicit `pending` or `running` report requests."""
    with readonly(db_file) as conn:
        rows = conn.execute(
            f"SELECT {_META_COLUMNS} FROM task_final_reports "
            "WHERE status IN ('pending', 'running') ORDER BY updated_at ASC, task_pk ASC"
        ).fetchall()
    return [_row_to_meta(r) for r in rows]


def save_final_report_candidates(
    task_pk: int,
    candidates: list[dict[str, Any]],
    *,
    db_file: Path | None = None,
) -> None:
    """Atomically persist the private candidate screenshot snapshot for `task_pk`."""
    with transaction(db_file) as conn:
        conn.execute("DELETE FROM task_final_report_candidates WHERE task_pk = ?", (task_pk,))
        for seq, cand in enumerate(candidates):
            blob: bytes | None = None
            if cand.get("status") == "available":
                if isinstance(cand.get("data_bytes"), (bytes, bytearray)):
                    blob = bytes(cand["data_bytes"])
                elif isinstance(cand.get("data_base64"), str) and cand["data_base64"]:
                    blob = base64.b64decode(cand["data_base64"].encode("ascii"), validate=True)
            conn.execute(
                """
                INSERT INTO task_final_report_candidates(
                    task_pk, candidate_id, seq, name, kind, status, source_case,
                    unavailable_reason, mime_type, size_bytes, sha256, data_blob
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_pk,
                    str(cand["id"]),
                    seq,
                    str(cand["name"]),
                    str(cand.get("kind") or "final"),
                    str(cand["status"]),
                    cand.get("source_case"),
                    cand.get("unavailable_reason"),
                    cand.get("mime_type"),
                    int(cand["size_bytes"]) if cand.get("size_bytes") is not None else None,
                    cand.get("sha256"),
                    sqlite3.Binary(blob) if blob is not None else None,
                ),
            )


def list_final_report_candidates(
    task_pk: int,
    *,
    include_data: bool = True,
    db_file: Path | None = None,
) -> list[dict[str, Any]]:
    """Load persisted screenshot candidates for `task_pk` in deterministic order."""
    cols = (
        "candidate_id, name, kind, status, source_case, unavailable_reason, mime_type, size_bytes, sha256, data_blob"
        if include_data
        else "candidate_id, name, kind, status, source_case, unavailable_reason, mime_type, size_bytes, sha256"
    )
    with readonly(db_file) as conn:
        rows = conn.execute(
            f"SELECT {cols} FROM task_final_report_candidates WHERE task_pk = ? ORDER BY seq ASC",
            (task_pk,),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item: dict[str, Any] = {
            "id": str(r["candidate_id"]),
            "name": str(r["name"]),
            "kind": str(r["kind"] or "final"),
            "status": str(r["status"]),
            "source_case": r["source_case"],
            "unavailable_reason": r["unavailable_reason"],
            "mime_type": r["mime_type"],
            "size_bytes": int(r["size_bytes"]) if r["size_bytes"] is not None else None,
            "sha256": r["sha256"],
        }
        if include_data:
            raw_blob = r["data_blob"]
            if raw_blob is not None and item["status"] == "available":
                item["data_base64"] = base64.b64encode(bytes(raw_blob)).decode("ascii")
            else:
                item["data_base64"] = None
        out.append(item)
    return out
