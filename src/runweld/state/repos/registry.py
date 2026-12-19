"""SQLite CRUD repository for Factories and Projects."""

from __future__ import annotations

from pathlib import Path
import sqlite3

from runweld.core.inbox import is_host_inbox_enabled
from runweld.core.models import FactoryRef, ProjectRef
from runweld.core.schema import utc_now
from runweld.errors import RunweldError
from runweld.state.connection import mark_inbox_wake_needed, readonly, transaction

_PROJECT_SELECT = """
SELECT p.id, p.factory_name, f.path AS factory_path, p.slug, p.checkout_path, p.remote_url
FROM projects p
JOIN factories f ON f.name = p.factory_name
"""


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
        if is_host_inbox_enabled():
            mark_inbox_wake_needed()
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
        if is_host_inbox_enabled():
            mark_inbox_wake_needed()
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
        if is_host_inbox_enabled():
            mark_inbox_wake_needed()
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
        removed = cur.rowcount > 0
        if removed and is_host_inbox_enabled():
            mark_inbox_wake_needed()
        return removed
