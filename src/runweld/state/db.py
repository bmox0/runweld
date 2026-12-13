"""SQLite3 WAL persistence layer for Runweld v9 Global Factory."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import time
from typing import Any, Callable, Iterator

from runweld.errors import RunweldError
from runweld.factory.models import (
    FactoryRef,
    ProjectRef,
    TaskRef,
    db_path,
    default_factories_root,
    factories_root_from_env,
)
from runweld.state.schema import SCHEMA_VERSION, utc_now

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
    owner_pid INTEGER,
    worker_pid INTEGER,
    worker_pgid INTEGER
);

CREATE TABLE IF NOT EXISTS task_leases (
    task_pk INTEGER PRIMARY KEY REFERENCES tasks(pk) ON DELETE CASCADE,
    owner_pid INTEGER NOT NULL,
    owner_kind TEXT NOT NULL DEFAULT 'cli',
    worker_pid INTEGER,
    worker_pgid INTEGER,
    worktree_path TEXT NOT NULL DEFAULT '',
    acquired_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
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

CREATE INDEX IF NOT EXISTS idx_projects_factory ON projects(factory_name);
CREATE INDEX IF NOT EXISTS idx_tasks_project_status ON tasks(project_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_worktree ON tasks(worktree_path);
CREATE INDEX IF NOT EXISTS idx_tasks_active_port ON tasks(port) WHERE status = 'active' AND port IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_task_events_task_pk ON task_events(task_pk, id);
CREATE INDEX IF NOT EXISTS idx_task_attempts_task_pk ON task_attempts(task_pk, id);
CREATE INDEX IF NOT EXISTS idx_task_messages_task_pk ON task_messages(task_pk, id);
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
    if "worker_pid" not in attempt_cols:
        conn.execute("ALTER TABLE task_attempts ADD COLUMN worker_pid INTEGER")
    if "worker_pgid" not in attempt_cols:
        conn.execute("ALTER TABLE task_attempts ADD COLUMN worker_pgid INTEGER")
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


@contextlib.contextmanager
def transaction(db_file: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open an exclusive write transaction (`BEGIN IMMEDIATE`) with WAL concurrency."""
    conn = connect(db_file)
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@contextlib.contextmanager
def readonly(db_file: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(db_file)
    try:
        yield conn
    finally:
        conn.close()


def _row_to_factory(row: sqlite3.Row) -> FactoryRef:
    return FactoryRef(name=row["name"], root=Path(row["path"]))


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


def _row_to_project(row: sqlite3.Row) -> ProjectRef:
    factory = FactoryRef(name=row["factory_name"], root=Path(row["factory_path"]))
    return ProjectRef(
        id=int(row["id"]),
        factory=factory,
        slug=row["slug"],
        checkout=Path(row["checkout_path"]),
        remote_url=row["remote_url"] or "",
    )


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


_PROJECT_SELECT = """
SELECT p.id, p.factory_name, f.path AS factory_path, p.slug, p.checkout_path, p.remote_url
FROM projects p
JOIN factories f ON f.name = p.factory_name
"""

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


# ---------------------------------------------------------------------------
# Factory CRUD
# ---------------------------------------------------------------------------

def register_factory(name: str, root: Path, *, db_file: Path | None = None) -> FactoryRef:
    resolved = root.expanduser().resolve()
    now = utc_now()
    with transaction(db_file) as conn:
        existing_name = conn.execute("SELECT name, path FROM factories WHERE name = ?", (name,)).fetchone()
        if existing_name is not None:
            if Path(existing_name["path"]) == resolved:
                return FactoryRef(name=name, root=resolved)
            raise RunweldError(
                "factory-exists",
                f"factory {name!r} is already registered at {existing_name['path']}",
                f"choose another name or run `runweld factory remove {name}` first",
            )
        existing_path = conn.execute("SELECT name FROM factories WHERE path = ?", (str(resolved),)).fetchone()
        if existing_path is not None:
            raise RunweldError(
                "factory-path-exists",
                f"path {resolved} is already registered as factory {existing_path['name']!r}",
                "reuse the existing factory name",
            )
        conn.execute(
            "INSERT INTO factories(name, path, created_at) VALUES (?, ?, ?)",
            (name, str(resolved), now),
        )
    return FactoryRef(name=name, root=resolved)


def get_factory(name: str, *, db_file: Path | None = None) -> FactoryRef | None:
    with readonly(db_file) as conn:
        row = conn.execute("SELECT name, path FROM factories WHERE name = ?", (name,)).fetchone()
    return _row_to_factory(row) if row else None


def list_factories(*, db_file: Path | None = None) -> list[FactoryRef]:
    with readonly(db_file) as conn:
        rows = conn.execute("SELECT name, path FROM factories ORDER BY name ASC").fetchall()
    return [_row_to_factory(r) for r in rows]


def remove_factory(name: str, *, force: bool = False, db_file: Path | None = None) -> bool:
    with transaction(db_file) as conn:
        row = conn.execute("SELECT name FROM factories WHERE name = ?", (name,)).fetchone()
        if row is None:
            return False
        proj_count = conn.execute(
            "SELECT COUNT(*) AS c FROM projects WHERE factory_name = ?", (name,)
        ).fetchone()["c"]
        if proj_count > 0 and not force:
            raise RunweldError(
                "factory-in-use",
                f"factory {name!r} still has {proj_count} linked project(s)",
                f"unlink those projects first or pass `--force` to `runweld factory remove {name}`",
            )
        if force:
            conn.execute("DELETE FROM projects WHERE factory_name = ?", (name,))
        conn.execute("DELETE FROM factories WHERE name = ?", (name,))
        return True


# ---------------------------------------------------------------------------
# Project CRUD
# ---------------------------------------------------------------------------

def register_project(
    factory_name: str,
    slug: str,
    checkout: Path,
    *,
    remote_url: str = "",
    db_file: Path | None = None,
) -> ProjectRef:
    resolved = checkout.expanduser().resolve()
    now = utc_now()
    with transaction(db_file) as conn:
        frow = conn.execute("SELECT name, path FROM factories WHERE name = ?", (factory_name,)).fetchone()
        if frow is None:
            raise RunweldError(
                "no-factory",
                f"factory {factory_name!r} is not registered",
                f"run `runweld factory init {factory_name} [path]` or `runweld factory clone {factory_name} <git-url>`",
            )
        by_checkout = conn.execute(
            _PROJECT_SELECT + " WHERE p.checkout_path = ?",
            (str(resolved),),
        ).fetchone()
        if by_checkout is not None:
            if by_checkout["factory_name"] == factory_name and by_checkout["slug"] == slug:
                conn.execute(
                    "UPDATE projects SET remote_url = ?, updated_at = ? WHERE id = ?",
                    (remote_url, now, by_checkout["id"]),
                )
                refreshed = conn.execute(_PROJECT_SELECT + " WHERE p.id = ?", (by_checkout["id"],)).fetchone()
                return _row_to_project(refreshed)
            raise RunweldError(
                "checkout-already-linked",
                f"checkout {resolved} is already linked as {by_checkout['factory_name']}/{by_checkout['slug']}",
                "unlink it first with `runweld project unlink`",
            )
        by_key = conn.execute(
            _PROJECT_SELECT + " WHERE p.factory_name = ? AND p.slug = ?",
            (factory_name, slug),
        ).fetchone()
        if by_key is not None:
            raise RunweldError(
                "project-slug-exists",
                f"project {factory_name}/{slug} is already linked to {by_key['checkout_path']}",
                "choose another `--slug` or unlink the existing checkout",
            )
        cur = conn.execute(
            "INSERT INTO projects(factory_name, slug, checkout_path, remote_url, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (factory_name, slug, str(resolved), remote_url, now, now),
        )
        row = conn.execute(_PROJECT_SELECT + " WHERE p.id = ?", (cur.lastrowid,)).fetchone()
        return _row_to_project(row)


def get_project_by_checkout(checkout: Path, *, db_file: Path | None = None) -> ProjectRef | None:
    resolved = checkout.expanduser().resolve()
    with readonly(db_file) as conn:
        row = conn.execute(_PROJECT_SELECT + " WHERE p.checkout_path = ?", (str(resolved),)).fetchone()
    return _row_to_project(row) if row else None


def get_project_by_key(factory_name: str, slug: str, *, db_file: Path | None = None) -> ProjectRef | None:
    with readonly(db_file) as conn:
        row = conn.execute(
            _PROJECT_SELECT + " WHERE p.factory_name = ? AND p.slug = ?",
            (factory_name, slug),
        ).fetchone()
    return _row_to_project(row) if row else None


def find_projects_by_slug(
    slug: str,
    *,
    factory_name: str | None = None,
    db_file: Path | None = None,
) -> list[ProjectRef]:
    with readonly(db_file) as conn:
        if factory_name:
            rows = conn.execute(
                _PROJECT_SELECT + " WHERE p.factory_name = ? AND p.slug = ? ORDER BY p.factory_name, p.slug",
                (factory_name, slug),
            ).fetchall()
        else:
            rows = conn.execute(
                _PROJECT_SELECT + " WHERE p.slug = ? ORDER BY p.factory_name, p.slug",
                (slug,),
            ).fetchall()
    return [_row_to_project(r) for r in rows]


def list_projects(*, factory_name: str | None = None, db_file: Path | None = None) -> list[ProjectRef]:
    with readonly(db_file) as conn:
        if factory_name:
            rows = conn.execute(
                _PROJECT_SELECT + " WHERE p.factory_name = ? ORDER BY p.factory_name, p.slug",
                (factory_name,),
            ).fetchall()
        else:
            rows = conn.execute(_PROJECT_SELECT + " ORDER BY p.factory_name, p.slug").fetchall()
    return [_row_to_project(r) for r in rows]


def unlink_project(project_id: int, *, db_file: Path | None = None) -> bool:
    with transaction(db_file) as conn:
        cur = conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Task CRUD & Transactional State Mutation
# ---------------------------------------------------------------------------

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
                str(state.get("stage", "grill")),
                str(state.get("goal", "")),
                1 if state.get("bug") else 0,
                int(port) if isinstance(port, int) else None,
                encoded,
                str(state.get("created_at") or now),
                now,
            ),
        )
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
                str(state.get("stage", "grill")),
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
                    conn.execute("UPDATE tasks SET port = ?, updated_at = ? WHERE pk = ?", (candidate, utc_now(), task_pk))
                return candidate
    raise RunweldError("no-port", "could not find a free local port", "close unused local servers and retry")


# ---------------------------------------------------------------------------
# Task Attempts & Messages (Timeline, Runner & Chat Telemetry)
# ---------------------------------------------------------------------------

def pid_alive(pid: int | None) -> bool:
    if pid is None or int(pid) <= 1:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def pgid_alive(pgid: int | None) -> bool:
    if pgid is None or int(pgid) <= 1:
        return False
    try:
        os.killpg(int(pgid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def attempt_process_alive(attempt: dict[str, Any] | sqlite3.Row) -> bool:
    worker_pgid = attempt["worker_pgid"] if "worker_pgid" in attempt.keys() else None
    worker_pid = attempt["worker_pid"] if "worker_pid" in attempt.keys() else None
    owner_pid = attempt["owner_pid"] if "owner_pid" in attempt.keys() else None
    if pgid_alive(worker_pgid):
        return True
    if pid_alive(worker_pid):
        return True
    if pid_alive(owner_pid):
        return True
    return False


def _row_to_lease(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "task_pk": int(row["task_pk"]),
        "owner_pid": int(row["owner_pid"]),
        "owner_kind": str(row["owner_kind"] or "cli"),
        "worker_pid": int(row["worker_pid"]) if row["worker_pid"] is not None else None,
        "worker_pgid": int(row["worker_pgid"]) if row["worker_pgid"] is not None else None,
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
        "owner_pid": int(row["owner_pid"]) if row["owner_pid"] is not None else None,
        "worker_pid": int(row["worker_pid"]) if row["worker_pid"] is not None else None,
        "worker_pgid": int(row["worker_pgid"]) if row["worker_pgid"] is not None else None,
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
    worker_pid: int | None = None,
    worker_pgid: int | None = None,
    db_file: Path | None = None,
) -> dict[str, Any]:
    now = started_at or utc_now()
    with transaction(db_file) as conn:
        cur = conn.execute(
            """
            INSERT INTO task_attempts(
                task_pk, stage, subkey, role, provider, model, effort,
                status, started_at, session_id, log_path,
                owner_pid, worker_pid, worker_pgid
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                owner_pid,
                worker_pid,
                worker_pgid,
            ),
        )
        row = conn.execute("SELECT * FROM task_attempts WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_attempt(row)


def update_attempt_process(
    attempt_id: int,
    *,
    worker_pid: int | None = None,
    worker_pgid: int | None = None,
    owner_pid: int | None = None,
    db_file: Path | None = None,
) -> None:
    with transaction(db_file) as conn:
        row = conn.execute(
            "SELECT owner_pid, worker_pid, worker_pgid FROM task_attempts WHERE id = ?",
            (attempt_id,),
        ).fetchone()
        if row is None:
            return
        conn.execute(
            "UPDATE task_attempts SET owner_pid = ?, worker_pid = ?, worker_pgid = ? WHERE id = ?",
            (
                row["owner_pid"] if owner_pid is None else int(owner_pid),
                row["worker_pid"] if worker_pid is None else int(worker_pid),
                row["worker_pgid"] if worker_pgid is None else int(worker_pgid),
                attempt_id,
            ),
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
                result_json = ?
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
            if check_alive and attempt_process_alive(row):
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
    db_file: Path | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Atomically acquire a cross-process execution lease for a task (and its worktree)."""
    now = utc_now()
    norm_tree = str(Path(worktree_path).resolve()) if worktree_path else ""
    with transaction(db_file) as conn:
        # 1. Check existing lease on this task or on the same worktree path
        existing_rows = conn.execute(
            "SELECT * FROM task_leases WHERE task_pk = ? OR (? != '' AND worktree_path = ?)",
            (task_pk, norm_tree, norm_tree),
        ).fetchall()
        for row in existing_rows:
            if attempt_process_alive(row):
                return False, _row_to_lease(row)
            conn.execute("DELETE FROM task_leases WHERE task_pk = ?", (row["task_pk"],))

        # 2. Check live running attempts for this task (or same worktree) even if lease was absent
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
        for arow in att_rows:
            if attempt_process_alive(arow):
                return False, {
                    "task_pk": int(arow["task_pk"]),
                    "owner_pid": int(arow["owner_pid"]) if arow["owner_pid"] is not None else 0,
                    "owner_kind": "attempt",
                    "worker_pid": int(arow["worker_pid"]) if arow["worker_pid"] is not None else None,
                    "worker_pgid": int(arow["worker_pgid"]) if arow["worker_pgid"] is not None else None,
                    "worktree_path": str(arow["worktree_path"] or ""),
                    "acquired_at": str(arow["started_at"]),
                    "updated_at": str(arow["started_at"]),
                }
            conn.execute(
                "UPDATE task_attempts SET status = 'stopped', ended_at = ?, "
                "error = COALESCE(NULLIF(error, ''), 'previous process exited') WHERE id = ?",
                (now, arow["id"]),
            )

        conn.execute(
            """
            INSERT INTO task_leases(task_pk, owner_pid, owner_kind, worker_pid, worker_pgid, worktree_path, acquired_at, updated_at)
            VALUES (?, ?, ?, NULL, NULL, ?, ?, ?)
            """,
            (task_pk, int(owner_pid), owner_kind, norm_tree, now, now),
        )
        new_row = conn.execute("SELECT * FROM task_leases WHERE task_pk = ?", (task_pk,)).fetchone()
    return True, _row_to_lease(new_row)


def update_task_lease_worker(
    task_pk: int,
    *,
    worker_pid: int | None,
    worker_pgid: int | None,
    db_file: Path | None = None,
) -> None:
    now = utc_now()
    with transaction(db_file) as conn:
        conn.execute(
            "UPDATE task_leases SET worker_pid = ?, worker_pgid = ?, updated_at = ? WHERE task_pk = ?",
            (worker_pid, worker_pgid, now, task_pk),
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


def stop_external_task_processes(task_pk: int, *, db_file: Path | None = None) -> bool:
    """Terminate live external worker/owner processes for a task (never signaling current process)."""
    self_pid = os.getpid()
    try:
        self_pgid = os.getpgid(self_pid)
    except OSError:
        self_pgid = self_pid
    targets_pgid: set[int] = set()
    targets_pid: set[int] = set()
    with readonly(db_file) as conn:
        for row in conn.execute("SELECT owner_pid, worker_pid, worker_pgid FROM task_leases WHERE task_pk = ?", (task_pk,)).fetchall():
            if row["worker_pgid"] and int(row["worker_pgid"]) != self_pgid and pgid_alive(row["worker_pgid"]):
                targets_pgid.add(int(row["worker_pgid"]))
            elif row["worker_pid"] and int(row["worker_pid"]) != self_pid and pid_alive(row["worker_pid"]):
                targets_pid.add(int(row["worker_pid"]))
            if row["owner_pid"] and int(row["owner_pid"]) != self_pid and pid_alive(row["owner_pid"]):
                targets_pid.add(int(row["owner_pid"]))
        for row in conn.execute(
            "SELECT owner_pid, worker_pid, worker_pgid FROM task_attempts WHERE task_pk = ? AND status = 'running'",
            (task_pk,),
        ).fetchall():
            if row["worker_pgid"] and int(row["worker_pgid"]) != self_pgid and pgid_alive(row["worker_pgid"]):
                targets_pgid.add(int(row["worker_pgid"]))
            elif row["worker_pid"] and int(row["worker_pid"]) != self_pid and pid_alive(row["worker_pid"]):
                targets_pid.add(int(row["worker_pid"]))
            if row["owner_pid"] and int(row["owner_pid"]) != self_pid and pid_alive(row["owner_pid"]):
                targets_pid.add(int(row["owner_pid"]))

    if not targets_pgid and not targets_pid:
        return False

    for pgid in targets_pgid:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
    for pid in targets_pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not any(pgid_alive(g) for g in targets_pgid) and not any(pid_alive(p) for p in targets_pid):
            break
        time.sleep(0.05)

    for pgid in targets_pgid:
        if pgid_alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
    for pid in targets_pid:
        if pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    mark_running_attempts_stopped(task_pk, reason="stopped by user", check_alive=True, db_file=db_file)
    return True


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


def db_fingerprint(*, db_file: Path | None = None) -> dict[str, Any]:
    with readonly(db_file) as conn:
        f_count = conn.execute("SELECT COUNT(*) AS c FROM factories").fetchone()["c"]
        p_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(updated_at), '') AS m FROM projects").fetchone()
        t_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(updated_at), '') AS m FROM tasks").fetchone()
        a_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(id), 0) AS m FROM task_attempts").fetchone()
        m_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(id), 0) AS m FROM task_messages").fetchone()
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
            "this CLI is Runweld v9",
        )
    return data
