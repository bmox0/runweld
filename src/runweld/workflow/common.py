"""Shared workflow result container and argument helpers (Layer 2 — no stdout printing)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from runweld.core.models import TaskRef
from runweld.state.store import resolve_task_ref


@dataclass(frozen=True)
class WorkflowResult:
    """Structured return value for workflow operations consumed by CLI adapters or in-process dispatch."""

    data: Any
    lines: list[str] | None = None
    raw_text: str | None = None
    exit_code: int = 0


def resolve_task(args: Any) -> TaskRef:
    return resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=getattr(args, "id", None),
    )


def fmt_exec(ec: dict[str, Any] | None) -> str:
    if not isinstance(ec, dict):
        return "-"
    parts = [str(ec.get("provider") or ""), str(ec.get("model") or "")]
    if ec.get("effort"):
        parts.append(str(ec["effort"]))
    return " / ".join(p for p in parts if p) or "-"
