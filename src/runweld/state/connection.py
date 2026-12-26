"""SQLite3 WAL connection lifecycle, schema migrations, settings, and state decoding."""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator

from runweld.core.models import (
    db_path,
    default_factories_root,
    factories_root_from_env,
)
from runweld.core.schema import SCHEMA_VERSION
from runweld.errors import RunweldError

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS factories (
    name TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    factory_name TEXT NOT NULL REFERENCES factories(name) ON DELETE RESTRICT,
    slug TEXT NOT NULL,
    checkout_path TEXT NOT NULL UNIQUE,
    remote_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(factory_name, slug)
);

CREATE TABLE IF NOT EXISTS tasks (
    pk INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL,
    folder TEXT NOT NULL,
    task_dir TEXT NOT NULL UNIQUE,
    worktree_path TEXT NOT NULL,
    branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    goal TEXT NOT NULL,
    bug INTEGER NOT NULL DEFAULT 0,
    port INTEGER,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, task_id)
);

CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_pk INTEGER NOT NULL REFERENCES tasks(pk) ON DELETE CASCADE,
    at TEXT NOT NULL,
    action TEXT NOT NULL,
    stage TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS task_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_pk INTEGER NOT NULL REFERENCES tasks(pk) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    subkey TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    effort TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    started_at TEXT NOT NULL,
    ended_at TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    session_id TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    log_path TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '',
    assignment_json TEXT NOT NULL DEFAULT '',
    result_head TEXT NOT NULL DEFAULT '',
    applied_at TEXT,
    owner_pid INTEGER,
    owner_start_token TEXT NOT NULL DEFAULT '',
    worker_pid INTEGER,
    worker_pgid INTEGER,
    worker_start_token TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS task_leases (
    task_pk INTEGER PRIMARY KEY REFERENCES tasks(pk) ON DELETE CASCADE,
    owner_pid INTEGER NOT NULL,
    owner_start_token TEXT NOT NULL DEFAULT '',
    owner_kind TEXT NOT NULL DEFAULT 'cli',
    worker_pid INTEGER,
    worker_pgid INTEGER,
    worker_start_token TEXT NOT NULL DEFAULT '',
    herdr_terminal TEXT NOT NULL DEFAULT '',
    worktree_path TEXT NOT NULL DEFAULT '',
    acquired_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resource_slots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_pk INTEGER NOT NULL REFERENCES tasks(pk) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('agents', 'checks')),
    stage TEXT NOT NULL,
    role TEXT NOT NULL,
    subkey TEXT NOT NULL,
    request_id TEXT NOT NULL,
    owner_pid INTEGER NOT NULL,
    owner_start_token TEXT NOT NULL,
    queued_at TEXT NOT NULL,
    attempt_id INTEGER UNIQUE REFERENCES task_attempts(id) ON DELETE CASCADE,
    launch_started INTEGER NOT NULL DEFAULT 0,
    UNIQUE (task_pk, kind, stage, role, subkey, request_id)
);

CREATE TABLE IF NOT EXISTS task_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_pk INTEGER NOT NULL REFERENCES tasks(pk) ON DELETE CASCADE,
    channel TEXT NOT NULL DEFAULT 'chat',
    role TEXT NOT NULL DEFAULT 'user',
    stage TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_final_reports (
    task_pk INTEGER PRIMARY KEY REFERENCES tasks(pk) ON DELETE CASCADE,
    status TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    mode TEXT,
    generated_at TEXT,
    error TEXT,
    generation_id TEXT NOT NULL DEFAULT '',
    requested_at TEXT,
    attempt_id INTEGER,
    recorded_facts_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_final_report_candidates (
    task_pk INTEGER NOT NULL REFERENCES tasks(pk) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'final',
    status TEXT NOT NULL,
    source_case TEXT,
    unavailable_reason TEXT,
    mime_type TEXT,
    size_bytes INTEGER,
    sha256 TEXT,
    data_blob BLOB,
    PRIMARY KEY (task_pk, candidate_id)
);

CREATE TABLE IF NOT EXISTS inbox_outbox (
    task_pk INTEGER NOT NULL REFERENCES tasks(pk) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    seq INTEGER NOT NULL DEFAULT 1,
    delivered_seq INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    last_attempt_at TEXT,
    last_delivered_at TEXT,
    last_http_status INTEGER,
    last_error_code TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    last_notify_key TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (task_pk, kind)
);

CREATE INDEX IF NOT EXISTS idx_projects_factory ON projects(factory_name);
CREATE INDEX IF NOT EXISTS idx_tasks_project_status ON tasks(project_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_worktree ON tasks(worktree_path);
CREATE INDEX IF NOT EXISTS idx_tasks_active_port ON tasks(port) WHERE status = 'active' AND port IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_task_events_task_pk ON task_events(task_pk, id);
CREATE INDEX IF NOT EXISTS idx_task_attempts_task_pk ON task_attempts(task_pk, id);
CREATE INDEX IF NOT EXISTS idx_resource_slots_fifo ON resource_slots(kind, id);
CREATE INDEX IF NOT EXISTS idx_task_messages_task_pk ON task_messages(task_pk, id);
CREATE INDEX IF NOT EXISTS idx_task_final_reports_status ON task_final_reports(status);
CREATE INDEX IF NOT EXISTS idx_task_final_report_candidates_seq ON task_final_report_candidates(task_pk, seq);
CREATE INDEX IF NOT EXISTS idx_inbox_outbox_due ON inbox_outbox(status, next_attempt_at, task_pk);
CREATE INDEX IF NOT EXISTS idx_inbox_outbox_updated ON inbox_outbox(updated_at);
"""


def connect(db_file: Path | None = None) -> sqlite3.Connection:
    target = db_file or db_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    ensure_schema(conn)
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    attempt_cols = {r["name"] for r in conn.execute("PRAGMA table_info(task_attempts)").fetchall()}
    if "result_json" not in attempt_cols:
        conn.execute("ALTER TABLE task_attempts ADD COLUMN result_json TEXT NOT NULL DEFAULT ''")
    if "owner_pid" not in attempt_cols:
        conn.execute("ALTER TABLE task_attempts ADD COLUMN owner_pid INTEGER")
    if "owner_start_token" not in attempt_cols:
        conn.execute("ALTER TABLE task_attempts ADD COLUMN owner_start_token TEXT NOT NULL DEFAULT ''")
    if "worker_pid" not in attempt_cols:
        conn.execute("ALTER TABLE task_attempts ADD COLUMN worker_pid INTEGER")
    if "worker_pgid" not in attempt_cols:
        conn.execute("ALTER TABLE task_attempts ADD COLUMN worker_pgid INTEGER")
    if "worker_start_token" not in attempt_cols:
        conn.execute("ALTER TABLE task_attempts ADD COLUMN worker_start_token TEXT NOT NULL DEFAULT ''")
    result_columns = {
        "assignment_json": "TEXT NOT NULL DEFAULT ''",
        "result_head": "TEXT NOT NULL DEFAULT ''",
        "applied_at": "TEXT",
    }
    if result_columns.keys() - attempt_cols:
        conn.execute("BEGIN IMMEDIATE")
        try:
            attempt_cols = {r["name"] for r in conn.execute("PRAGMA table_info(task_attempts)")}
            for column, definition in result_columns.items():
                if column not in attempt_cols:
                    conn.execute(f"ALTER TABLE task_attempts ADD COLUMN {column} {definition}")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")
    lease_cols = {r["name"] for r in conn.execute("PRAGMA table_info(task_leases)").fetchall()}
    if "owner_start_token" not in lease_cols:
        conn.execute("ALTER TABLE task_leases ADD COLUMN owner_start_token TEXT NOT NULL DEFAULT ''")
    if "worker_start_token" not in lease_cols:
        conn.execute("ALTER TABLE task_leases ADD COLUMN worker_start_token TEXT NOT NULL DEFAULT ''")
    if "herdr_terminal" not in lease_cols:
        conn.execute("ALTER TABLE task_leases ADD COLUMN herdr_terminal TEXT NOT NULL DEFAULT ''")
    cand_cols = {r["name"] for r in conn.execute("PRAGMA table_info(task_final_report_candidates)").fetchall()}
    if "kind" not in cand_cols:
        conn.execute("ALTER TABLE task_final_report_candidates ADD COLUMN kind TEXT NOT NULL DEFAULT 'final'")
    row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    if row is None:
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
    elif row["value"] != str(SCHEMA_VERSION):
        raise RunweldError(
            "bad-db-version",
            f"unsupported Runweld DB schema version {row['value']!r} (expected {SCHEMA_VERSION})",
            "recreate the local state DB or upgrade Runweld",
        )


_write_connection: ContextVar[tuple[Path, sqlite3.Connection] | None] = ContextVar(
    "runweld_write_connection", default=None,
)

_inbox_wake_lock = threading.Lock()
_inbox_wake_needed = False
_tx_inbox_wake_stack: ContextVar[list[bool] | None] = ContextVar(
    "runweld_tx_inbox_wake_stack", default=None,
)


def mark_inbox_wake_needed() -> None:
    """Record that an Inbox outbox mutation occurred; promoted to process-wide flag on commit."""
    global _inbox_wake_needed
    stack = _tx_inbox_wake_stack.get()
    if stack is not None:
        stack[-1] = True
        return
    with _inbox_wake_lock:
        _inbox_wake_needed = True


def consume_inbox_wake_needed() -> bool:
    """Return True if any committed transaction enqueued Inbox work since the last check, and reset."""
    global _inbox_wake_needed
    with _inbox_wake_lock:
        was = _inbox_wake_needed
        _inbox_wake_needed = False
        return was


@contextlib.contextmanager
def transaction(db_file: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open a write transaction or join the current synchronous command batch."""
    global _inbox_wake_needed
    target = (db_file or db_path()).resolve()
    current = _write_connection.get()
    if current and current[0] == target:
        conn = current[1]
        stack = _tx_inbox_wake_stack.get()
        if stack is not None:
            stack.append(False)
        conn.execute("SAVEPOINT command")
        try:
            yield conn
        except BaseException:
            if stack is not None:
                stack.pop()
            conn.execute("ROLLBACK TO command")
            raise
        else:
            if stack is not None:
                child_wake = stack.pop()
                if child_wake:
                    stack[-1] = True
        finally:
            conn.execute("RELEASE command")
        return

    conn = connect(target)
    token = _write_connection.set((target, conn))
    wake_stack: list[bool] = [False]
    wake_token = _tx_inbox_wake_stack.set(wake_stack)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
        if wake_stack[0]:
            with _inbox_wake_lock:
                _inbox_wake_needed = True
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        _tx_inbox_wake_stack.reset(wake_token)
        _write_connection.reset(token)
        conn.close()


@contextlib.contextmanager
def readonly(db_file: Path | None = None) -> Iterator[sqlite3.Connection]:
    target = (db_file or db_path()).resolve()
    current = _write_connection.get()
    if current and current[0] == target:
        yield current[1]
        return
    conn = connect(target)
    try:
        yield conn
    finally:
        conn.close()


def get_setting(key: str, *, db_file: Path | None = None) -> str | None:
    with readonly(db_file) as conn:
        row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (f"setting:{key}",)).fetchone()
    return str(row["value"]) if row is not None else None


def set_setting(key: str, value: str | None, *, db_file: Path | None = None) -> None:
    full_key = f"setting:{key}"
    with transaction(db_file) as conn:
        if value is None or not str(value).strip():
            conn.execute("DELETE FROM schema_meta WHERE key = ?", (full_key,))
        else:
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (full_key, str(value).strip()),
            )


def get_factories_root(*, db_file: Path | None = None) -> tuple[Path, str]:
    """Return `(factories_root_path, source)` where source is `env`, `configured`, or `default`."""
    env_root = factories_root_from_env()
    if env_root is not None:
        return env_root, "env"
    stored = get_setting("factories_root", db_file=db_file)
    if stored:
        return Path(stored).expanduser().resolve(), "configured"
    return default_factories_root(), "default"


def set_factories_root(path: Path | None, *, db_file: Path | None = None) -> Path:
    if path is None:
        set_setting("factories_root", None, db_file=db_file)
        return default_factories_root()
    resolved = path.expanduser().resolve()
    set_setting("factories_root", str(resolved), db_file=db_file)
    return resolved


def db_fingerprint(*, db_file: Path | None = None) -> dict[str, Any]:
    with readonly(db_file) as conn:
        f_count = conn.execute("SELECT COUNT(*) AS c FROM factories").fetchone()["c"]
        p_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(updated_at), '') AS m FROM projects").fetchone()
        t_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(updated_at), '') AS m FROM tasks").fetchone()
        a_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(id), 0) AS m FROM task_attempts").fetchone()
        m_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(id), 0) AS m FROM task_messages").fetchone()
        fr_row = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(MAX(updated_at), '') AS m, COALESCE(SUM(revision), 0) AS r FROM task_final_reports"
        ).fetchone()
    return {
        "factories": int(f_count),
        "projects": int(p_row["c"]),
        "projects_max": str(p_row["m"]),
        "tasks": int(t_row["c"]),
        "tasks_max": str(t_row["m"]),
        "attempts": int(a_row["c"]),
        "attempts_max": int(a_row["m"]),
        "messages": int(m_row["c"]),
        "messages_max": int(m_row["m"]),
        "final_reports": int(fr_row["c"]),
        "final_reports_max": str(fr_row["m"]),
        "final_reports_rev": int(fr_row["r"]),
    }


def _decode_state(row: sqlite3.Row) -> dict[str, Any]:
    try:
        data = json.loads(row["state_json"])
    except (TypeError, json.JSONDecodeError) as exc:
        raise RunweldError("corrupt-state", f"cannot decode task state JSON: {exc}") from None
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise RunweldError(
            "bad-state-version",
            f"unsupported state schema version {data.get('schema_version')!r} (expected {SCHEMA_VERSION})",
            "check the configured state directory and use a CLI compatible with its schema",
        )
    return data
