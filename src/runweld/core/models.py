"""Core Factory, Project, and Task reference models and runtime paths."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re

from runweld.errors import RunweldError

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DEFAULT_UI_PORT = 7340


def validate_slug(value: str, label: str = "slug") -> str:
    if not value or not SLUG_RE.match(value):
        raise RunweldError(
            f"bad-{label}",
            f"invalid {label} {value!r} (expected lowercase letters, digits, hyphens)",
            f"use a lowercase slug like `work` or `billing-api` for {label}",
        )
    return value


def state_dir() -> Path:
    """Return the machine-local Runweld runtime directory ($RUNWELD_STATE_DIR)."""
    explicit = os.environ.get("RUNWELD_STATE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg:
        return (Path(xdg).expanduser() / "runweld").resolve()
    return (Path.home() / ".local" / "state" / "runweld").resolve()


def db_path() -> Path:
    return state_dir() / "runweld.db"


def daemon_meta_path() -> Path:
    return state_dir() / "daemon.json"


def daemon_log_path() -> Path:
    return state_dir() / "daemon.log"


def host_inbox_path() -> Path:
    """Return the machine-local host-level Runweld Inbox config/token path (mode 0600, never committed)."""
    return state_dir() / "local" / "inbox.toml"


def default_factories_root() -> Path:
    """Return the default unified directory where factory repos are stored."""
    return state_dir() / "factories"


def factories_root_from_env() -> Path | None:
    """Return an explicit $RUNWELD_FACTORIES_DIR override if configured."""
    explicit = os.environ.get("RUNWELD_FACTORIES_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    return None


@dataclass(frozen=True)
class FactoryRef:
    """A registered git-backed Factory knowledge & config repository."""

    name: str
    root: Path

    @property
    def config_path(self) -> Path:
        return self.root / "factory.toml"

    @property
    def projects_dir(self) -> Path:
        return self.root / "projects"

    @property
    def shared_dir(self) -> Path:
        return self.root / "shared"

    @property
    def shared_lessons_path(self) -> Path:
        return self.shared_dir / "lessons.md"

    @property
    def local_inbox_path(self) -> Path:
        return state_dir() / "local" / self.name / "inbox.toml"


@dataclass(frozen=True)
class ProjectRef:
    """A local repository checkout bound to a project inside a Factory."""

    id: int
    factory: FactoryRef
    slug: str
    checkout: Path
    remote_url: str = ""

    @property
    def key(self) -> str:
        return f"{self.factory.name}/{self.slug}"

    @property
    def project_dir(self) -> Path:
        return self.factory.projects_dir / self.slug

    @property
    def config_path(self) -> Path:
        return self.project_dir / "project.toml"

    @property
    def agents_path(self) -> Path:
        return self.project_dir / "AGENTS.md"

    @property
    def knowledge_path(self) -> Path:
        return self.project_dir / "knowledge.md"

    @property
    def lessons_path(self) -> Path:
        return self.project_dir / "lessons.md"

    @property
    def local_secrets_path(self) -> Path:
        return state_dir() / "local" / self.factory.name / f"{self.slug}.toml"

    @property
    def tasks_root(self) -> Path:
        return state_dir() / "tasks" / self.factory.name / self.slug

    @property
    def trees_root(self) -> Path:
        return state_dir() / "trees" / self.factory.name / self.slug


@dataclass(frozen=True)
class TaskRef:
    """A concrete task belonging to a registered Project."""

    pk: int
    project: ProjectRef
    task_id: str
    folder: str
    task_dir: Path
    worktree: Path

    @property
    def full_id(self) -> str:
        return f"{self.project.key}:{self.task_id}"
