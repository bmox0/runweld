"""Thin CLI adapters for Stage 4 (build) and Stage 5 (review) commands (Layer 4)."""

from __future__ import annotations

from typing import Any

from runweld.cli.common import cli_handler, emit_workflow_result
from runweld.errors import RunweldError
from runweld.workflow.build import (
    _all_phases_done,
    _current_cycle,
    _open_round,
    _phase_by_n,
    build_decision,
    build_grant,
    build_guide,
    build_owner,
    build_phase_brief,
    build_phase_done,
    build_phase_report,
    build_phase_start,
    build_round_brief,
    build_round_done,
    build_round_report,
    build_round_start,
    build_start,
    judge_round_count,
    open_human_notes,
    project_knowledge_lines,
    project_knowledge_summary,
    require_round_limit_verdict,
    round_human_notes,
    start_feedback_round,
    unreported_phase_changes,
)
from runweld.workflow.common import WorkflowResult, resolve_task
from runweld.workflow.review import (
    MAX_FIXES_PER_CYCLE,
    _open_fix,
    _previous_cycle,
    _review_assignment,
    checks_satisfied,
    open_defects_and_failures,
    prior_cycle_review_notes,
    require_cycle_evidence_ready,
    review_brief,
    review_checks_record,
    review_complete,
    review_deviation_approve,
    review_deviation_list,
    review_finding,
    review_fix_brief,
    review_fix_done,
    review_fix_report,
    review_fix_start,
    review_guide,
    review_start,
    review_verify_brief,
    review_verify_browser,
    review_verify_result,
)

# ---------------------------------------------------------------------------
# Stage 4: build CLI adapters
# ---------------------------------------------------------------------------

cmd_build_guide = cli_handler(build_guide)
cmd_build_start = cli_handler(build_start)
cmd_build_phase_start = cli_handler(build_phase_start)
cmd_build_phase_brief = cli_handler(build_phase_brief)
cmd_build_phase_report = cli_handler(build_phase_report)
cmd_build_phase_done = cli_handler(build_phase_done)
cmd_build_owner = cli_handler(build_owner)
cmd_build_grant = cli_handler(build_grant)
cmd_build_decision = cli_handler(build_decision)


def cmd_build_round_start(args: Any) -> int:
    res = build_round_start(args)
    if not getattr(args, "run", False):
        return emit_workflow_result(res, as_json=bool(getattr(args, "json", False)))
    task_ref = resolve_task(args)
    tid = task_ref.task_id
    rnd = res.data
    runner_bins: dict[str, str] = {}
    for item in getattr(args, "runner_bin", None) or []:
        if "=" not in item:
            raise RunweldError("bad-runner-bin", f"expected NAME=PATH, got {item!r}")
        k, v = item.split("=", 1)
        runner_bins[k.strip().lower()] = v.strip()
    from runweld.engine.supervisor import run_supervised

    run_res = run_supervised(task_ref, detach=getattr(args, "detach", False), runner_bins=runner_bins)
    payload = {**rnd, "run": run_res} if run_res is not None else rnd
    lines = [
        f"Started Round {rnd['n']} ({rnd['kind']}) for `{tid}` (`stage = build`)."
        + (f" Run: outcome={run_res.get('outcome')} · stage={run_res.get('stage')}" if isinstance(run_res, dict) else ""),
        *([str(run_res["error"])] if run_res and run_res.get("error") else []),
    ]
    exit_code = int(run_res is not None and not run_res.get("ok"))
    return emit_workflow_result(
        WorkflowResult(data=payload, lines=lines, exit_code=exit_code),
        as_json=bool(getattr(args, "json", False)),
    )


cmd_build_round_brief = cli_handler(build_round_brief)
cmd_build_round_report = cli_handler(build_round_report)
cmd_build_round_done = cli_handler(build_round_done)

# ---------------------------------------------------------------------------
# Stage 5: review CLI adapters
# ---------------------------------------------------------------------------

cmd_review_guide = cli_handler(review_guide)
cmd_review_start = cli_handler(review_start)
cmd_review_checks_record = cli_handler(review_checks_record)
cmd_review_brief = cli_handler(review_brief)
cmd_review_finding = cli_handler(review_finding)
cmd_review_complete = cli_handler(review_complete)
cmd_review_verify_brief = cli_handler(review_verify_brief)
cmd_review_verify_result = cli_handler(review_verify_result)
cmd_review_verify_browser = cli_handler(review_verify_browser)
cmd_review_fix_start = cli_handler(review_fix_start)
cmd_review_fix_brief = cli_handler(review_fix_brief)
cmd_review_fix_report = cli_handler(review_fix_report)
cmd_review_fix_done = cli_handler(review_fix_done)
cmd_review_deviation_list = cli_handler(review_deviation_list)
cmd_review_deviation_approve = cli_handler(review_deviation_approve)

__all__ = [
    "MAX_FIXES_PER_CYCLE",
    "_all_phases_done",
    "_current_cycle",
    "_open_fix",
    "_open_round",
    "_phase_by_n",
    "_previous_cycle",
    "_review_assignment",
    "checks_satisfied",
    "cmd_build_decision",
    "cmd_build_grant",
    "cmd_build_guide",
    "cmd_build_owner",
    "cmd_build_phase_brief",
    "cmd_build_phase_done",
    "cmd_build_phase_report",
    "cmd_build_phase_start",
    "cmd_build_round_brief",
    "cmd_build_round_done",
    "cmd_build_round_report",
    "cmd_build_round_start",
    "cmd_build_start",
    "cmd_review_brief",
    "cmd_review_checks_record",
    "cmd_review_complete",
    "cmd_review_deviation_approve",
    "cmd_review_deviation_list",
    "cmd_review_finding",
    "cmd_review_fix_brief",
    "cmd_review_fix_done",
    "cmd_review_fix_report",
    "cmd_review_fix_start",
    "cmd_review_guide",
    "cmd_review_start",
    "cmd_review_verify_brief",
    "cmd_review_verify_browser",
    "cmd_review_verify_result",
    "judge_round_count",
    "open_defects_and_failures",
    "open_human_notes",
    "prior_cycle_review_notes",
    "project_knowledge_lines",
    "project_knowledge_summary",
    "require_cycle_evidence_ready",
    "require_round_limit_verdict",
    "round_human_notes",
    "start_feedback_round",
    "unreported_phase_changes",
]
