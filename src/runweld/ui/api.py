"""Strictly read-only REST API query handlers for `runweld ui`."""

from __future__ import annotations

import asyncio
import shutil
from typing import Any

from runweld.engine.herdr import hc_status
from runweld.errors import RunweldError
from runweld.factory.config import (
    load_effective_project_config,
    load_project_knowledge,
    read_factory_config,
    read_local_secrets,
    read_project_file,
)
from runweld.factory.models import ProjectRef, TaskRef
from runweld.runners import DEFAULT_REGISTRY
from runweld.state import db
from runweld.state.schema import utc_now


def resolve_project_by_key(project_key: str) -> ProjectRef:
    if not project_key or "/" not in project_key:
        raise RunweldError("bad-project", f"invalid project key {project_key!r} (expected <factory>/<slug>)")
    fname, slug = project_key.split("/", 1)
    pref = db.get_project_by_key(fname, slug)
    if pref is None:
        raise RunweldError("no-project", f"project {project_key!r} is not linked")
    return pref


def resolve_task_by_key(project_key: str | None, task_id: str) -> TaskRef:
    if project_key:
        pref = resolve_project_by_key(project_key)
        found = db.get_task(pref.id, task_id)
        if found is None:
            raise RunweldError("no-task", f"task {task_id!r} not found in {project_key}")
        return found[0]
    matches = [tref for tref, _st in db.list_tasks() if tref.task_id == task_id]
    if len(matches) != 1:
        raise RunweldError("no-task", f"task {task_id!r} not found or ambiguous")
    return matches[0]


def api_get_tools() -> dict[str, Any]:
    probes = asyncio.run(DEFAULT_REGISTRY.probe_all())
    git_path = shutil.which("git")
    herdr_info = hc_status()
    return {
        "tools": [p.to_dict() for p in probes],
        "runners": DEFAULT_REGISTRY.describe_all(),
        "herdr": herdr_info,
        "health": {
            "checked_at": utc_now(),
            "git": {"available": bool(git_path), "path": git_path or "Not found"},
            "herdr": herdr_info,
            "api": {"connected": True, "host": "127.0.0.1", "read_only": True},
        },
    }


def api_get_factory_config(name: str) -> dict[str, Any]:
    fref = db.get_factory(name)
    if fref is None:
        raise RunweldError("no-factory", f"factory {name!r} not found")
    cfg = read_factory_config(fref, required=True)
    assert cfg is not None
    return {"name": fref.name, "path": str(fref.root), "config": cfg}


def api_get_project_config(project_key: str) -> dict[str, Any]:
    pref = resolve_project_by_key(project_key)
    raw = read_project_file(pref, required=True) or {}
    effective = load_effective_project_config(pref, required=True)
    return {
        "project": pref.key,
        "path": str(pref.checkout),
        "config_path": str(pref.config_path),
        "raw": raw,
        "effective": effective,
    }


def api_get_project_env(project_key: str) -> dict[str, Any]:
    """Return strictly redacted local-secrets metadata (key names only, zero plaintext values)."""
    pref = resolve_project_by_key(project_key)
    sec = read_local_secrets(pref)
    raw_env = sec.get("env") if isinstance(sec.get("env"), dict) else {}
    raw_accounts = sec.get("accounts") if isinstance(sec.get("accounts"), dict) else {}
    raw_notes = sec.get("notes") if isinstance(sec.get("notes"), dict) else {}
    env_entries = [
        {"key": str(k), "configured": v is not None and str(v) != ""}
        for k, v in sorted(raw_env.items(), key=lambda kv: str(kv[0]))
        if str(k).strip()
    ]
    return {
        "project": pref.key,
        "path": str(pref.local_secrets_path),
        "exists": pref.local_secrets_path.is_file(),
        "env_keys": [e["key"] for e in env_entries],
        "env_entries": env_entries,
        "account_keys": sorted(str(k) for k in raw_accounts.keys() if str(k).strip()),
        "note_keys": sorted(str(k) for k in raw_notes.keys() if str(k).strip()),
        "redacted": True,
    }


def api_get_project_knowledge(project_key: str) -> dict[str, Any]:
    pref = resolve_project_by_key(project_key)
    kn = load_project_knowledge(pref)
    return {"project": pref.key, **kn}
