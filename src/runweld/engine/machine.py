"""State machine guards: re-exports pure guards from `runweld.core.machine` plus project registration check."""

from __future__ import annotations

from runweld.core.machine import (
    has_open_questions,
    question_text,
    record_history,
    require_active_task,
    require_stage,
    transition,
)
from runweld.workflow.guards import require_registered


__all__ = [
    "has_open_questions",
    "question_text",
    "record_history",
    "require_active_task",
    "require_registered",
    "require_stage",
    "transition",
]
