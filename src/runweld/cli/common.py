"""Shared CLI stdout formatting and workflow-handler adapter helpers (Layer 4)."""

from __future__ import annotations

import json
from typing import Any, Callable

from runweld.workflow.common import WorkflowResult


def emit_data(data: Any, *, as_json: bool = False, lines: list[str] | None = None) -> int:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    elif lines is not None:
        print("\n".join(lines))
    else:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def emit_workflow_result(res: WorkflowResult | int, *, as_json: bool = False) -> int:
    if isinstance(res, int):
        return res
    if as_json:
        print(json.dumps(res.data, indent=2, ensure_ascii=False))
    elif res.raw_text is not None:
        print(res.raw_text)
    elif res.lines is not None:
        print("\n".join(res.lines))
    else:
        print(json.dumps(res.data, indent=2, ensure_ascii=False))
    return res.exit_code


def cli_handler(workflow_fn: Callable[[Any], WorkflowResult | int]) -> Callable[[Any], int]:
    """Wrap a Layer 2 workflow function returning WorkflowResult into a CLI command handler."""

    def _wrapped(args: Any) -> int:
        res = workflow_fn(args)
        return emit_workflow_result(res, as_json=bool(getattr(args, "json", False)))

    _wrapped.__name__ = getattr(workflow_fn, "__name__", "_wrapped")
    _wrapped.__doc__ = getattr(workflow_fn, "__doc__", None)
    return _wrapped
