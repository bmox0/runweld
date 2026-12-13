"""Central State Machine and uniform guards (Runweld)."""

from __future__ import annotations

from typing import Any

from runweld.errors import RunweldError
from runweld.factory.config import load_effective_project_config
from runweld.factory.models import ProjectRef
from runweld.state.schema import STAGES, utc_now


def require_registered(project: ProjectRef) -> dict[str, Any]:
    """Validate that a linked project's factory & project config exist and are complete."""
    if not project.factory.root.is_dir():
        raise RunweldError(
            "missing-factory",
            f"factory directory {project.factory.root} does not exist",
            f"restore {project.factory.root} or update factory registration",
        )
    if not project.checkout.is_dir():
        raise RunweldError(
            "missing-checkout",
            f"project checkout {project.checkout} does not exist",
            f"restore {project.checkout} or re-link with `runweld project link`",
        )
    cfg = load_effective_project_config(project, required=True)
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


def question_text(item: Any) -> str:
    """Return the question string from either a structured question dict or a plain value."""
    if isinstance(item, dict):
        raw = item.get("question")
        return raw if isinstance(raw, str) else ("" if raw is None else str(raw))
    if item is None:
        return ""
    return item if isinstance(item, str) else str(item)


def has_open_questions(bucket: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for item in bucket.get("questions", []) or []:
        if isinstance(item, (str, dict)):
            txt = question_text(item).strip()
            if txt:
                out.append(txt)
    return out
