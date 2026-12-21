"""Strictly read-only REST API query handlers for `runweld ui`."""

from __future__ import annotations

import asyncio
import shutil
from typing import Any

from runweld.core.schema import task_tier_assignments
from runweld.engine.herdr import hc_status
from runweld.engine.inbox import (
    connect_inbox_host,
    disconnect_inbox_host,
    get_inbox_status,
    probe_inbox_connection,
    sync_inbox_scope,
)
from runweld.errors import RunweldError
from runweld.factory.config import (
    load_effective_project_config,
    load_project_knowledge,
    read_factory_config,
    read_local_secrets,
    read_project_file,
)
from runweld.factory.detect import audit_project_checks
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
        "assignments": task_tier_assignments(effective),
        "check_audit": audit_project_checks(pref.checkout, effective["checks"]),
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


def api_get_inbox_status() -> dict[str, Any]:
    """Return sanitized host-level and per-factory Runweld Inbox status (zero secrets)."""
    return get_inbox_status()


def api_post_inbox_connect(body: dict[str, Any]) -> dict[str, Any]:
    """Pair this Mac with a Runweld Inbox server via a one-time Server Connect Code."""
    url = body.get("url")
    code = body.get("code")
    label = body.get("label")
    if not isinstance(url, str) or not url.strip():
        raise RunweldError("bad-inbox-url", "Server URL is required", "enter an https:// Inbox server URL")
    if not isinstance(code, str) or not code.strip():
        raise RunweldError("bad-connect-code", "Server Connect Code is required", "generate a 6-digit code with `runweld-inbox host code`")
    if label is not None and not isinstance(label, str):
        raise RunweldError("bad-host-label", "Mac label must be a string", "enter a short single-line label or leave it blank")
    return connect_inbox_host(url=url, code=code, label=label)


def api_post_inbox_disconnect(body: dict[str, Any]) -> dict[str, Any]:
    """Disconnect this Mac from Runweld Inbox and return refreshed sanitized status."""
    revoke_remote = body.get("revoke_remote", True)
    if not isinstance(revoke_remote, bool):
        raise RunweldError("bad-request", "revoke_remote must be a boolean")
    res = disconnect_inbox_host(revoke_remote=revoke_remote)
    return {**res, **get_inbox_status()}


def api_post_inbox_test(_body: dict[str, Any]) -> dict[str, Any]:
    """Run an authenticated read-only ping against the connected host Inbox."""
    return probe_inbox_connection(None)


def api_post_inbox_sync(_body: dict[str, Any]) -> dict[str, Any]:
    """Synchronously push host factory catalog and flush Inbox outbox."""
    res = sync_inbox_scope()
    return {**res, "status": get_inbox_status()}
