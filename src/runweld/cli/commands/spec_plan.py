"""CLI adapters for OpenSpec helpers (`spec`) and Stage 3 (`plan`) handlers."""

from __future__ import annotations

from runweld.cli.commands.runtime_ops import cmd_plan_baseline_run
from runweld.cli.common import cli_handler
from runweld.workflow.baseline import (
    baseline_accept,
    baseline_record,
    baseline_status,
)
from runweld.workflow.spec_plan import (
    _validate_summary,
    compute_live_plan_revision,
    parse_plan_markdown,
    plan_approve,
    plan_base,
    plan_compile,
    plan_guide,
    plan_import,
    plan_review,
    plan_start,
    spec_apply,
    spec_check,
    spec_guide,
    spec_list,
    spec_show,
    spec_start,
)

cmd_spec_guide = cli_handler(spec_guide)
cmd_spec_list = cli_handler(spec_list)
cmd_spec_show = cli_handler(spec_show)
cmd_spec_start = cli_handler(spec_start)
cmd_spec_check = cli_handler(spec_check)
cmd_spec_apply = cli_handler(spec_apply)

cmd_plan_guide = cli_handler(plan_guide)
cmd_plan_start = cli_handler(plan_start)
cmd_plan_import = cli_handler(plan_import)
cmd_plan_compile = cli_handler(plan_compile)
cmd_plan_review = cli_handler(plan_review)
cmd_plan_approve = cli_handler(plan_approve)
cmd_plan_base = cli_handler(plan_base)
cmd_plan_baseline_status = cli_handler(baseline_status)
cmd_plan_baseline_record = cli_handler(baseline_record)
cmd_plan_baseline_accept = cli_handler(baseline_accept)

__all__ = [
    "_validate_summary",
    "cmd_plan_approve",
    "cmd_plan_base",
    "cmd_plan_baseline_accept",
    "cmd_plan_baseline_record",
    "cmd_plan_baseline_run",
    "cmd_plan_baseline_status",
    "cmd_plan_compile",
    "cmd_plan_guide",
    "cmd_plan_import",
    "cmd_plan_review",
    "cmd_plan_start",
    "cmd_spec_apply",
    "cmd_spec_check",
    "cmd_spec_guide",
    "cmd_spec_list",
    "cmd_spec_show",
    "cmd_spec_start",
    "compute_live_plan_revision",
    "parse_plan_markdown",
]
