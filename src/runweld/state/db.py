"""SQLite3 WAL persistence layer for Runweld v9 Global Factory."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator

from runweld.errors import RunweldError
from runweld.factory.models import FactoryRef, ProjectRef, TaskRef, db_path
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

CREATE INDEX IF NOT EXISTS idx_projects_factory ON projects(factory_name);
CREATE INDEX IF NOT EXISTS idx_tasks_project_status ON tasks(project_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_worktree ON tasks(worktree_path);
CREATE INDEX IF NOT EXISTS idx_tasks_active_port ON tasks(port) WHERE status = 'active' AND port IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_task_events_task_pk ON task_events(task_pk, id);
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
                f"run `runweld factory init {factory_name} <path>` or `runweld factory add {factory_name} <path>`",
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
            _TASK_SELECT + " WHERE t.worktree_path = ?",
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


def db_fingerprint(*, db_file: Path | None = None) -> dict[str, Any]:
    with readonly(db_file) as conn:
        f_count = conn.execute("SELECT COUNT(*) AS c FROM factories").fetchone()["c"]
        p_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(updated_at), '') AS m FROM projects").fetchone()
        t_row = conn.execute("SELECT COUNT(*) AS c, COALESCE(MAX(updated_at), '') AS m FROM tasks").fetchone()
    return {
        "factories": int(f_count),
        "projects": int(p_row["c"]),
        "projects_max": str(p_row["m"]),
        "tasks": int(t_row["c"]),
        "tasks_max": str(t_row["m"]),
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
