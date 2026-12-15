"""State machine guards: re-exports pure guards from `runweld.core.machine` plus project registration check."""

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
from runweld.core.models import ProjectRef
from runweld.errors import RunweldError
from runweld.factory.config import load_effective_project_config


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


__all__ = [
    "has_open_questions",
    "question_text",
    "record_history",
    "require_active_task",
    "require_registered",
    "require_stage",
    "transition",
]
