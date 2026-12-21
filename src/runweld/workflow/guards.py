"""Workflow-layer project registration and state-machine guards."""

from __future__ import annotations

from typing import Any

from runweld.core.machine import (
    has_open_questions,
    question_text,
    record_history,
    require_active_task,
    require_stage,
    transition,
)
from runweld.core.models import ProjectRef, TaskRef
from runweld.core.schema import validate_run_executors
from runweld.errors import RunweldError
from runweld.factory.config import load_effective_project_config, read_factory_config, read_project_file
from runweld.state.store import load_state


def require_registered(ref: ProjectRef | TaskRef) -> dict[str, Any]:
    """Validate registration and retain a task's own executor selection."""
    project = ref.project if isinstance(ref, TaskRef) else ref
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
    if isinstance(ref, TaskRef):
        state = load_state(ref)
        run = state["run"]
        problems = validate_run_executors(run, allow_pending=not bool((state.get("plan") or {}).get("approved")))
        if problems:
            raise RunweldError("bad-run-config", "; ".join(problems))
        read_factory_config(project.factory)
        read_project_file(project)
        return run
    cfg = load_effective_project_config(project, required=True)
    assert cfg is not None
    return cfg


__all__ = [
    "has_open_questions",
    "question_text",
    "record_history",
    "require_active_task",
    "require_registered",
    "require_stage",
    "transition",
]
