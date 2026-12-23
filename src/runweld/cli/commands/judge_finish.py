"""Thin CLI adapter for Stage 6 (`judge`), Stage 7 (`human-gate`), and Stage 8 (`finish`)."""

from __future__ import annotations

from typing import Any

from runweld.cli.common import cli_handler, emit_data, emit_workflow_result
from runweld.errors import RunweldError
from runweld.workflow.common import resolve_task
from runweld.workflow.finish import (
    _complete_merge_and_cleanup,
    _finalize_branches,
    _verify_finish_prerequisites,
    _write_report_and_prune,
    finish_apply,
    finish_cleanup,
    finish_confirm,
    finish_guide,
    finish_link,
    finish_report,
    finish_report_check,
    finish_report_schema,
)
from runweld.workflow.retro import finish_retro
from runweld.workflow.human_gate import (
    _write_notes_md,
    compute_live_human_gate_page_revision,
    human_gate_accept,
    human_gate_guide,
    human_gate_note_add,
    human_gate_note_drop,
    human_gate_note_edit,
    human_gate_page_revision,
    human_gate_page_show,
    human_gate_page_write,
)
from runweld.workflow.judge import (
    MAX_CONSECUTIVE_JUDGE_ROUNDS,
    _check_landed_tree,
    _current_land_backup,
    _require_judge_passed,
    judge_answer,
    judge_brief,
    judge_guide,
    judge_land_accept_diff,
    judge_land_backup,
    judge_land_record,
    judge_land_revert,
    judge_land_verify,
    judge_verdict,
    landing_record_matches,
    record_judge_answer,
)

# ---------------------------------------------------------------------------
# Stage 6: judge {brief|answer|verdict|land|guide}
# ---------------------------------------------------------------------------

cmd_judge_guide = cli_handler(judge_guide)
cmd_judge_brief = cli_handler(judge_brief)


def cmd_judge_answer(args: Any) -> int:
    """Explicitly record the human's answer to a pending judge question."""
    if not getattr(args, "run", False):
        return emit_workflow_result(judge_answer(args), as_json=bool(getattr(args, "json", False)))

    task_ref = resolve_task(args)
    pq = record_judge_answer(task_ref, args.text)
    tid = task_ref.task_id
    runner_bins: dict[str, str] = {}
    for item in getattr(args, "runner_bin", None) or []:
        if "=" not in item:
            raise RunweldError("bad-runner-bin", f"expected NAME=PATH, got {item!r}")
        k, v = item.split("=", 1)
        runner_bins[k.strip().lower()] = v.strip()
    from runweld.engine.supervisor import run_supervised

    run_res: dict[str, Any] | None = run_supervised(
        task_ref,
        detach=getattr(args, "detach", False),
        runner_bins=runner_bins,
    )
    payload = {**pq, "run": run_res} if run_res is not None else pq
    emit_data(
        payload,
        as_json=bool(getattr(args, "json", False)),
        lines=[
            f"Recorded human answer for `{tid}`."
            + (
                f" Run: outcome={run_res.get('outcome')} · stage={run_res.get('stage')}"
                if isinstance(run_res, dict)
                else f" Next: `runweld run {tid}`."
            ),
            *([str(run_res["error"])] if run_res and run_res.get("error") else []),
        ],
    )
    return int(run_res is not None and not run_res.get("ok"))


def cmd_judge_verdict(args: Any, *, kind: str) -> int:
    """Record a judge verdict (pass | round | question | evidence-owed)."""
    return emit_workflow_result(judge_verdict(args, kind=kind), as_json=bool(getattr(args, "json", False)))


cmd_judge_land_backup = cli_handler(judge_land_backup)
cmd_judge_land_record = cli_handler(judge_land_record)
cmd_judge_land_verify = cli_handler(judge_land_verify)
cmd_judge_land_accept_diff = cli_handler(judge_land_accept_diff)
cmd_judge_land_revert = cli_handler(judge_land_revert)

# ---------------------------------------------------------------------------
# Stage 7: human-gate {page {write|show}|note {add|edit|drop}|accept|guide}
# ---------------------------------------------------------------------------

cmd_human_gate_guide = cli_handler(human_gate_guide)
cmd_human_gate_page_write = cli_handler(human_gate_page_write)
cmd_human_gate_page_show = cli_handler(human_gate_page_show)
cmd_human_gate_note_add = cli_handler(human_gate_note_add)
cmd_human_gate_note_edit = cli_handler(human_gate_note_edit)
cmd_human_gate_note_drop = cli_handler(human_gate_note_drop)
cmd_human_gate_accept = cli_handler(human_gate_accept)

# ---------------------------------------------------------------------------
# Stage 8: finish {apply|link|confirm|cleanup|report|guide}
# ---------------------------------------------------------------------------

def _wake_report_if_pending(
    args: Any,
    payload: Any,
    *,
    task_ref: Any = None,
    runner_bins: dict[str, str] | None = None,
) -> None:
    if not isinstance(payload, dict):
        return
    fr = payload.get("final_report") if isinstance(payload.get("final_report"), dict) else payload
    if fr.get("status") not in ("pending", "running"):
        return
    gen_id = str(fr.get("generation_id") or "")
    if not gen_id:
        return
    from runweld.engine.supervisor import wake_final_report_daemon

    if task_ref is None:
        proj = payload.get("project")
        tid = payload.get("id")
        if isinstance(proj, str) and "/" in proj and isinstance(tid, str) and tid:
            from runweld.state.store import resolve_task_ref

            fname, slug = proj.split("/", 1)
            task_ref = resolve_task_ref(factory_name=fname, project_slug=slug, task_id=tid)
        else:
            task_ref = resolve_task(args)
    wake_final_report_daemon(task_ref, generation_id=gen_id, runner_bins=runner_bins)


cmd_finish_guide = cli_handler(finish_guide)


def cmd_finish_apply(args: Any) -> int:
    task_ref = resolve_task(args)
    res = finish_apply(args)
    if isinstance(res.data, dict) and (res.data.get("final_report") or {}).get("status") == "pending":
        _wake_report_if_pending(args, res.data, task_ref=task_ref)
    return emit_workflow_result(res, as_json=bool(getattr(args, "json", False)))


cmd_finish_link = cli_handler(finish_link)


def cmd_finish_confirm(args: Any) -> int:
    task_ref = resolve_task(args)
    res = finish_confirm(args)
    if isinstance(res.data, dict) and (res.data.get("final_report") or {}).get("status") == "pending":
        _wake_report_if_pending(args, res.data, task_ref=task_ref)
    return emit_workflow_result(res, as_json=bool(getattr(args, "json", False)))


cmd_finish_cleanup = cli_handler(finish_cleanup)
cmd_finish_retro = cli_handler(finish_retro)


def cmd_finish_report(args: Any) -> int:
    action = getattr(args, "action_or_id", None)
    runner_bins: dict[str, str] = {}
    for item in getattr(args, "runner_bin", None) or []:
        if "=" not in item:
            raise RunweldError("bad-runner-bin", f"expected NAME=PATH, got {item!r}")
        k, v = item.split("=", 1)
        runner_bins[k.strip().lower()] = v.strip()
    res = finish_report(args)
    if action not in ("schema", "check") and isinstance(res.data, dict):
        _wake_report_if_pending(args, res.data, runner_bins=runner_bins or None)
    return emit_workflow_result(res, as_json=bool(getattr(args, "json", False)))

__all__ = [
    "MAX_CONSECUTIVE_JUDGE_ROUNDS",
    "_check_landed_tree",
    "_complete_merge_and_cleanup",
    "_current_land_backup",
    "_finalize_branches",
    "_require_judge_passed",
    "_verify_finish_prerequisites",
    "_write_notes_md",
    "_write_report_and_prune",
    "cmd_finish_apply",
    "cmd_finish_cleanup",
    "cmd_finish_confirm",
    "cmd_finish_guide",
    "cmd_finish_link",
    "cmd_finish_report",
    "cmd_finish_retro",
    "finish_report",
    "finish_report_check",
    "finish_report_schema",
    "finish_retro",
    "cmd_human_gate_accept",
    "cmd_human_gate_guide",
    "cmd_human_gate_note_add",
    "cmd_human_gate_note_drop",
    "cmd_human_gate_note_edit",
    "cmd_human_gate_page_show",
    "cmd_human_gate_page_write",
    "cmd_judge_answer",
    "cmd_judge_brief",
    "cmd_judge_guide",
    "cmd_judge_land_accept_diff",
    "cmd_judge_land_backup",
    "cmd_judge_land_record",
    "cmd_judge_land_revert",
    "cmd_judge_land_verify",
    "cmd_judge_verdict",
    "compute_live_human_gate_page_revision",
    "human_gate_page_revision",
    "landing_record_matches",
]
