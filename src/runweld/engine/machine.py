"""Central State Machine and uniform guards (zero guard holes by design)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from runweld.errors import RunweldError
from runweld.state.schema import STAGES, utc_now
from runweld.state.store import read_project_config, read_project_lock


def require_onboarded(project: Path) -> dict[str, Any]:
    """Enforce BOTH runweld.lock and complete .runweld/config.toml (closes 7.3 Hole #1)."""
    lock = read_project_lock(project)
    if lock is None:
        raise RunweldError(
            "not-onboarded",
            "runweld.lock is missing in this repository",
            "run `runweld onboard check` then `runweld onboard apply`",
        )
    cfg = read_project_config(project, required=True)
    assert cfg is not None
    return cfg


def require_active_task(state: dict[str, Any]) -> None:
    """Block ALL stage mutations on completed, cancelled, or merged tasks."""
    status = state.get("status")
    if status != "active":
        raise RunweldError(
            "task-closed",
            f"task `{state['id']}` is `{status}` and cannot be modified",
            "start a new task with `runweld task start <id> --goal \"...\"`",
        )


def require_stage(state: dict[str, Any], *allowed: str) -> None:
    """Single centralized stage guard called by every stage mutation handler."""
    require_active_task(state)
    current = state.get("stage")
    if current not in allowed:
        expected = " or ".join(allowed)
        raise RunweldError(
            "wrong-stage",
            f"this command requires stage `{expected}`, but task `{state['id']}` is at stage `{current}`",
            f"run `runweld next {state['id']}` to see what is due now",
        )


def transition(state: dict[str, Any], to_stage: str, *, action: str, detail: str = "") -> None:
    """Move a task cleanly to a validated next stage and append an audit entry."""
    if to_stage not in STAGES:
        raise ValueError(f"invalid stage: {to_stage}")
    prev = state.get("stage")
    state["stage"] = to_stage
    record_history(state, action, detail or f"{prev} -> {to_stage}")


def record_history(state: dict[str, Any], action: str, detail: str = "") -> None:
    state.setdefault("history", []).append(
        {
            "at": utc_now(),
            "action": action,
            "stage": state.get("stage"),
            "detail": detail,
        }
    )


def has_open_questions(bucket: dict[str, Any]) -> list[str]:
    return [q for q in bucket.get("questions", []) if isinstance(q, str) and q.strip()]
