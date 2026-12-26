"""Stage 8 domain logic (`finish`: merge / PR integration, report writing, and worktree cleanup — Layer 2)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from runweld.core.final_report import (
    CANONICAL_SECTION_IDS,
    FINAL_REPORT_FILENAME,
    FINAL_REPORT_SCHEMA_VERSION,
    final_report_schema,
    redact_report_secrets,
    sanitize_text,
    validate_final_report,
)
from runweld.core.io import read_direct_bytes
from runweld.core.models import TaskRef
from runweld.core.retro import evaluate_retro_recommendation
from runweld.core.schema import require_nonempty, require_single_line, utc_now
from runweld.errors import RunweldError
from runweld.factory.config import factory_retention_days
from runweld.git_ops.land_finish import (
    check_branch_divergence,
    delete_merged_branch,
    delete_task_backups,
    local_merge,
)
from runweld.git_ops.verify import (
    current_branch,
    head_sha,
    require_clean_tree,
    require_on_branch,
    resolve_commit,
)
from runweld.git_ops.worktree import cleanup_task_worktree
from runweld.guides.loader import load_stage_guide
from runweld.state import db
from runweld.state.store import load_state, mutate_state, task_worktree_path
from runweld.workflow.common import WorkflowResult, resolve_task
from runweld.workflow.final_report import (
    finalize_closed_task,
    refresh_final_report_cleanup,
    request_final_report_generation,
    sanitized_task_title,
    snapshot_evidence_before_cleanup,
    task_forbidden_roots,
    task_report_secrets,
)
from runweld.workflow.guards import record_history, require_registered, require_stage
from runweld.workflow.human_gate import compute_live_human_gate_page_revision
from runweld.workflow.judge import _require_judge_passed
from runweld.workflow.report import prune_expired_ephemeral_files, write_task_report


def finish_guide(_args: Any) -> WorkflowResult:
    text = load_stage_guide("finish")
    return WorkflowResult(data={"stage": "finish", "guide": text}, raw_text=text.removesuffix("\n"))


def _finalize_branches(project: Path, st: dict[str, Any]) -> tuple[list[str], bool]:
    """Delete recorded backups and merged task branch according to finish settings (after worktree removal)."""
    fin = st["run"]["finish"]
    deleted_backups: list[str] = []
    if fin.get("delete_backups", True):
        deleted_backups = delete_task_backups(project, st["judge"]["land"]["backups"])
    deleted_branch = False
    if fin.get("delete_branch", True):
        finish_state = st.get("finish") or {}
        expected_replayed_head = (
            finish_state.get("accepted_head")
            if finish_state.get("replayed") is True
            else None
        )
        deleted_branch = delete_merged_branch(
            project,
            st["branch"],
            expected_replayed_head=expected_replayed_head,
        )
    return deleted_backups, deleted_branch


def _complete_merge_and_cleanup(task_ref: TaskRef, st: dict[str, Any]) -> dict[str, Any]:
    leftovers = cleanup_task_worktree(task_ref, st)
    deleted_backups: list[str] = []
    deleted_branch = False
    if not leftovers:
        deleted_backups, deleted_branch = _finalize_branches(task_ref.project.checkout, st)
    st["status"] = "merged"
    st["finish"]["merged_at"] = utc_now()
    st["finish"]["cleanup_pending"] = leftovers
    record_history(
        st,
        "finish.merged",
        f"leftovers={len(leftovers)} deleted_branch={deleted_branch}",
    )
    return {
        "deleted_backups": deleted_backups,
        "deleted_branch": deleted_branch,
        "cleanup_pending": leftovers,
    }


def _write_report_and_prune(task_ref: TaskRef, final_state: dict[str, Any]) -> tuple[Path, list[dict[str, Any]]]:
    report_path = write_task_report(task_ref, final_state)
    pruned = prune_expired_ephemeral_files(
        retention_days=factory_retention_days(task_ref.project.factory),
    )
    return report_path, pruned


def _verify_finish_prerequisites(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    action: str,
    divergence_out: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Independently verify mode, judge, land, live guide.md, acceptance, and HEAD before any finish operation."""
    tid = task_ref.task_id
    require_stage(st, "finish")

    fin = (st.get("run") or {}).get("finish") or {}
    how = fin.get("how", "ff-only")
    if action in ("link", "confirm") and how != "merge-request":
        raise RunweldError(
            "wrong-finish-mode",
            f"finish mode is `{how}`, not `merge-request`",
            f"run `runweld finish apply {tid}` for `{how}` integration",
        )

    _require_judge_passed(st, task_ref.task_dir / "artifacts")
    land_v = (st.get("judge") or {}).get("land", {}).get("verified")
    if not isinstance(land_v, dict) or not land_v.get("head"):
        raise RunweldError("no-land", "verified land record is required before finish", f"run `runweld judge land verify {tid}`")

    page = (st.get("human_gate") or {}).get("page")
    if not isinstance(page, dict) or not page.get("head"):
        raise RunweldError("no-page", "published human-gate page is required before finish")
    if page.get("head") != land_v.get("head"):
        raise RunweldError("page-stale", "human-gate page HEAD does not match verified land HEAD")

    cur_page_rev, guide_drifted = compute_live_human_gate_page_revision(task_ref.task_dir, page, direct=False)
    if guide_drifted:
        raise RunweldError(
            "page-stale",
            "guide.md changed or is missing on disk after publication",
            f"re-publish and re-accept the human-gate page for `{tid}`",
        )

    acc = (st.get("human_gate") or {}).get("acceptance")
    if not isinstance(acc, dict) or not acc.get("by") or not acc.get("words") or not acc.get("head"):
        raise RunweldError("not-accepted", "human acceptance is required before finish")
    if acc.get("head") != page.get("head"):
        raise RunweldError("acceptance-stale", "accepted commit does not match published human-gate page")
    if acc.get("page_at") and acc.get("page_at") != page.get("at"):
        raise RunweldError("acceptance-stale", "human-gate page was updated after acceptance")
    if acc.get("page_revision") and acc.get("page_revision") != cur_page_rev:
        raise RunweldError("acceptance-stale", "acceptance page revision no longer matches published page")

    tree = task_worktree_path(task_ref, st)
    project = task_ref.project.checkout
    branch = st["branch"]
    expected_head = acc["head"]

    if action in ("apply", "link"):
        require_on_branch(tree, branch)
        require_clean_tree(tree)
        if head_sha(tree) != expected_head:
            raise RunweldError("acceptance-stale", "HEAD changed after acceptance")
    elif action == "confirm":
        if st.get("workspace", "worktree") == "worktree":
            if tree.is_dir():
                require_on_branch(tree, branch)
                require_clean_tree(tree)
                if head_sha(tree) != expected_head:
                    raise RunweldError("acceptance-stale", "HEAD changed after acceptance")
        else:
            if tree.is_dir() and current_branch(tree) == branch:
                require_clean_tree(tree)
                if head_sha(tree) != expected_head:
                    raise RunweldError("acceptance-stale", "HEAD changed after acceptance")
        try:
            branch_sha = resolve_commit(project, f"refs/heads/{branch}")
        except RunweldError:
            branch_sha = None
        if branch_sha is not None and branch_sha != expected_head:
            raise RunweldError("acceptance-stale", "HEAD changed after acceptance")

    if action == "apply":
        target = str(fin.get("target") or "main")
        div = check_branch_divergence(
            project,
            tree,
            base=str(st.get("base") or ""),
            branch=branch,
            target=target,
            how=str(how),
        )
        if divergence_out is not None:
            divergence_out.update(div)
        if div["blocks"]:
            conflict_note = f"Sync {branch} with {target} ({how})"
            raise RunweldError(
                "branch-diverged",
                str(div.get("reason") or f"target branch `{target}` diverged from `{branch}`"),
                f'run `runweld build round start {tid} --conflict "{conflict_note}"` to sync with `{target}` and re-verify',
                details={"divergence": div},
            )

    return fin, acc


def finish_apply(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    project = task_ref.project.checkout
    tid = task_ref.task_id
    final_state: dict[str, Any] = {}
    pre_snapshot: dict[str, Any] | None = None
    div_info: dict[str, Any] = {}
    with mutate_state(task_ref) as st:
        fin, acc = _verify_finish_prerequisites(task_ref, st, action="apply", divergence_out=div_info)
        how = fin["how"]
        if how == "merge-request":
            mr_data: dict[str, Any] = {"id": tid, "how": how, "branch": st["branch"], "target": fin["target"]}
            mr_lines = [
                f"Finish mode is `merge-request` for `{tid}`.",
                f"Push `{st['branch']}` and open a PR/MR to `{fin['target']}`, then run:",
                f"  runweld finish link <PR_URL> {tid}",
            ]
            if div_info.get("warning"):
                mr_data["divergence"] = div_info
                mr_lines.append(f"Warning: {div_info['warning']}")
            return WorkflowResult(data=mr_data, lines=mr_lines)

        msg = (st["human_gate"].get("page") or {}).get("message")
        merge_info = local_merge(
            project,
            branch=st["branch"],
            target=fin["target"],
            how=how,
            message=msg,
            expected_head=acc["head"],
        )
        st["finish"]["accepted_head"] = merge_info.get("accepted_head") or acc["head"]
        st["finish"]["merged_commit"] = merge_info.get("merged_head") or head_sha(project)
        st["finish"]["replayed"] = bool(merge_info.get("replayed", False))
        pre_snapshot = snapshot_evidence_before_cleanup(task_ref, st)
        cleanup = _complete_merge_and_cleanup(task_ref, st)
        final_state = json.loads(json.dumps(st))

    closure = finalize_closed_task(task_ref, final_state, pre_cleanup_snapshot=pre_snapshot)
    report_path = closure["report_path"]
    pruned = closure["pruned"]
    retro_info = evaluate_retro_recommendation(tid, final_state)
    payload: dict[str, Any] = {
        "id": tid,
        "status": "merged",
        **merge_info,
        **cleanup,
        "report": str(report_path),
        "final_report": {
            "path": str(closure["final_report_path"]),
            "status": closure["final_report_status"],
            "revision": closure["final_report_revision"],
            "generation_id": closure["final_report_generation_id"],
            "error": closure["final_report_error"],
        },
        "retro": retro_info,
        "pruned": pruned,
    }
    if merge_info.get("replayed"):
        accepted_short = str(merge_info.get("accepted_head") or final_state["finish"]["accepted_head"])[:12]
        merged_short = str(merge_info["merged_head"])[:12]
        lines = [
            f"Merged `{final_state['branch']}` into `{fin['target']}` ({how}, replayed {accepted_short} -> {merged_short})."
        ]
    else:
        lines = [f"Merged `{final_state['branch']}` into `{fin['target']}` ({how}, {merge_info['merged_head'][:12]})."]
    if div_info.get("warning"):
        payload["divergence"] = div_info
        lines.append(f"Warning: {div_info['warning']}")
    if cleanup["cleanup_pending"]:
        lines.append(f"Cleanup pending (unknown ignored files): {', '.join(cleanup['cleanup_pending'])}")
        lines.append(f"Remove them and run `runweld finish cleanup {tid}`.")
    else:
        lines.append("Worktree and allocated runtime cleaned up. Task complete.")
    lines.append(f"Report: {report_path}")
    if retro_info["recommended"]:
        lines.append(
            f"Retro recommended ({retro_info['reason']}). Run `{retro_info['command']}` to review candidate lessons? "
            "(Preview only — nothing is written until you approve.)"
        )
    return WorkflowResult(data=payload, lines=lines)


def finish_link(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    url = require_single_line(args.url, "URL")
    if not url.startswith(("http://", "https://")):
        raise RunweldError("bad-url", f"expected an http(s) PR/MR URL, got {url!r}")
    with mutate_state(task_ref) as st:
        _verify_finish_prerequisites(task_ref, st, action="link")
        st["finish"]["request_url"] = url
        record_history(st, "finish.link", url)
    return WorkflowResult(
        data={"id": tid, "request_url": url},
        lines=[f"Linked PR/MR for `{tid}`: {url}", f"Once merged, run `runweld finish confirm {tid}`."],
    )


def finish_confirm(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    final_state: dict[str, Any] = {}
    pre_snapshot: dict[str, Any] | None = None
    with mutate_state(task_ref) as st:
        _fin, acc = _verify_finish_prerequisites(task_ref, st, action="confirm")
        if not st["finish"].get("request_url"):
            raise RunweldError("no-request-url", "link the PR/MR URL before confirming merge", f"run `runweld finish link <URL> {tid}`")
        st["finish"]["accepted_head"] = acc["head"]
        st["finish"]["replayed"] = False
        pre_snapshot = snapshot_evidence_before_cleanup(task_ref, st)
        cleanup = _complete_merge_and_cleanup(task_ref, st)
        final_state = json.loads(json.dumps(st))

    closure = finalize_closed_task(task_ref, final_state, pre_cleanup_snapshot=pre_snapshot)
    report_path = closure["report_path"]
    pruned = closure["pruned"]
    retro_info = evaluate_retro_recommendation(tid, final_state)
    lines = [f"Confirmed merge of `{tid}` ({final_state['finish']['request_url']})."]
    if cleanup["cleanup_pending"]:
        lines.append(f"Cleanup pending: {', '.join(cleanup['cleanup_pending'])}. Run `runweld finish cleanup {tid}`.")
    lines.append(f"Report: {report_path}")
    if retro_info["recommended"]:
        lines.append(
            f"Retro recommended ({retro_info['reason']}). Run `{retro_info['command']}` to review candidate lessons? "
            "(Preview only — nothing is written until you approve.)"
        )
    return WorkflowResult(
        data={
            "id": tid,
            "status": "merged",
            **cleanup,
            "report": str(report_path),
            "final_report": {
                "path": str(closure["final_report_path"]),
                "status": closure["final_report_status"],
                "revision": closure["final_report_revision"],
                "generation_id": closure["final_report_generation_id"],
                "error": closure["final_report_error"],
            },
            "retro": retro_info,
            "pruned": pruned,
        },
        lines=lines,
    )


def finish_cleanup(args: Any) -> WorkflowResult:
    """Retry cleanup ONLY when status == merged and cleanup_pending is non-empty."""
    task_ref = resolve_task(args)
    project = task_ref.project.checkout
    tid = task_ref.task_id
    deleted_backups: list[str] = []
    deleted_branch = False
    with mutate_state(task_ref) as st:
        if st["status"] != "merged":
            raise RunweldError("not-merged", f"task `{tid}` is `{st['status']}`, not `merged`")
        leftovers = cleanup_task_worktree(task_ref, st)
        st["finish"]["cleanup_pending"] = leftovers
        if not leftovers:
            deleted_backups, deleted_branch = _finalize_branches(project, st)
        record_history(st, "finish.cleanup", f"remaining={len(leftovers)} deleted_branch={deleted_branch}")
        refresh_final_report_cleanup(task_ref, st)
    if leftovers:
        raise RunweldError(
            "cleanup-pending",
            f"unrecognized ignored files remain in worktree: {', '.join(leftovers)}",
            f"remove them manually and rerun `runweld finish cleanup {tid}`",
        )
    return WorkflowResult(
        data={"id": tid, "cleanup_pending": [], "deleted_backups": deleted_backups, "deleted_branch": deleted_branch},
        lines=[f"Cleanup complete for `{tid}`."],
    )


def cancel_task(
    task_ref: TaskRef,
    *,
    by: str,
    reason: str,
) -> dict[str, Any]:
    """Record cancellation at the current stage and preserve its evidence."""
    clean_by = require_single_line(by, "--by")
    clean_reason = require_nonempty(reason, "--reason")
    final_state: dict[str, Any] = {}
    newly_closed = False
    with mutate_state(task_ref) as st:
        if st["status"] == "cancelled":
            outcome = st["outcome"]
        elif st["status"] != "active":
            raise RunweldError(
                "already-closed",
                f"task `{task_ref.task_id}` is already `{st['status']}`",
                "a closed or merged task cannot change outcome",
            )
        else:
            outcome = {
                "kind": "cancelled",
                "stage": st["stage"],
                "by": clean_by,
                "reason": clean_reason,
                "at": utc_now(),
            }
            st["status"] = "cancelled"
            st["outcome"] = outcome
            record_history(st, "task.cancelled", f"by {clean_by}: {clean_reason}")
            newly_closed = True
        final_state = json.loads(json.dumps(st))

    existing_meta = db.get_final_report_meta(task_ref.pk)
    if newly_closed or existing_meta is None:
        closure = finalize_closed_task(task_ref, final_state)
    else:
        report_path, pruned = _write_report_and_prune(task_ref, final_state)
        closure = {
            "report_path": report_path,
            "final_report_path": task_ref.task_dir / FINAL_REPORT_FILENAME,
            "final_report_status": existing_meta["status"],
            "final_report_revision": existing_meta["revision"],
            "final_report_generation_id": existing_meta["generation_id"],
            "final_report_error": existing_meta["error"],
            "pruned": pruned,
        }

    return {
        "project": task_ref.project.key,
        "id": task_ref.task_id,
        "status": "cancelled",
        "outcome": outcome,
        "report": str(closure["report_path"]),
        "final_report": {
            "path": str(closure["final_report_path"]),
            "status": closure["final_report_status"],
            "revision": closure["final_report_revision"],
            "generation_id": closure["final_report_generation_id"],
            "error": closure["final_report_error"],
        },
        "pruned": closure["pruned"],
    }


def _task_forbidden_roots(task_ref: TaskRef, st: dict[str, Any]) -> list[str]:
    return task_forbidden_roots(task_ref, st)


def _check_doc_against_task_state(
    doc: dict[str, Any],
    st: dict[str, Any],
    *,
    forbidden_roots: list[str],
    secrets: tuple[str, ...] = (),
) -> list[str]:
    """Check task-level deterministic facts from SQLite task state against `doc`."""
    errors: list[str] = []
    status = doc.get("status")
    if status == "ready":
        sections = doc.get("sections")
        if not isinstance(sections, list) or len(sections) != len(CANONICAL_SECTION_IDS):
            return errors
        by_id = {s["id"]: s for s in sections if isinstance(s, dict) and "id" in s}
        goal_actual = by_id.get("goal", {}).get("original")
        integ = by_id.get("integration")
    elif status in ("pending", "running", "failed"):
        rf = doc.get("recorded_facts")
        if not isinstance(rf, dict):
            return errors
        goal_actual = rf.get("goal")
        integ = rf.get("integration")
    else:
        return errors

    if "title" in doc:
        expected_title = sanitized_task_title(st, forbidden_roots=forbidden_roots, secrets=secrets)
        if doc.get("title") != expected_title:
            errors.append(
                f"title: recorded title does not match task state (expected {expected_title!r}, got {doc.get('title')!r})"
            )

    raw_goal = st.get("goal")
    if isinstance(raw_goal, str) and raw_goal.strip():
        expected_goal = redact_report_secrets(
            sanitize_text(raw_goal.strip(), forbidden_roots=forbidden_roots),
            *secrets,
        )
        if goal_actual != expected_goal:
            safe_actual = (
                redact_report_secrets(goal_actual, *secrets)
                if isinstance(goal_actual, str)
                else goal_actual
            )
            errors.append(
                f"goal: recorded goal does not match task state (expected {expected_goal!r}, got {safe_actual!r})"
            )

    if not isinstance(integ, dict):
        return errors

    task_status = st.get("status")
    if task_status in ("merged", "completed", "cancelled"):
        if integ.get("outcome") != task_status:
            errors.append(
                f"integration.outcome: expected {task_status!r} from task state, got {integ.get('outcome')!r}"
            )
        if task_status == "merged":
            fin_cfg = (st.get("run") or {}).get("finish") or {}
            expected_mode = fin_cfg.get("how", "ff-only")
            expected_target = fin_cfg.get("target", "main")
            if integ.get("mode") != expected_mode:
                errors.append(
                    f"integration.mode: expected {expected_mode!r} from task state, got {integ.get('mode')!r}"
                )
            if integ.get("target") != expected_target:
                errors.append(
                    f"integration.target: expected {expected_target!r} from task state, got {integ.get('target')!r}"
                )
            fin_state = st.get("finish") or {}
            merged_commit = fin_state.get("merged_commit")
            if isinstance(merged_commit, str) and merged_commit.strip():
                if integ.get("merge_sha") != merged_commit.strip():
                    errors.append(
                        f"integration.merge_sha: expected {merged_commit.strip()!r}, got {integ.get('merge_sha')!r}"
                    )
                if integ.get("merge_sha_known") is not True:
                    errors.append("integration.merge_sha_known: expected true when merged_commit is recorded")
            accepted_head = fin_state.get("accepted_head")
            if not (isinstance(accepted_head, str) and accepted_head.strip()):
                acc_rec = (st.get("human_gate") or {}).get("acceptance")
                if isinstance(acc_rec, dict) and isinstance(acc_rec.get("head"), str) and acc_rec["head"].strip():
                    accepted_head = acc_rec["head"]
            if isinstance(accepted_head, str) and accepted_head.strip():
                exp_accepted = accepted_head.strip()
                if "accepted_head" in integ or isinstance(fin_state.get("accepted_head"), str):
                    if integ.get("accepted_head") != exp_accepted:
                        errors.append(
                            f"integration.accepted_head: expected {exp_accepted!r}, got {integ.get('accepted_head')!r}"
                        )
            if "replayed" in fin_state and isinstance(fin_state["replayed"], bool):
                expected_replayed = fin_state["replayed"]
                if "replayed" in integ or expected_replayed is True:
                    if integ.get("replayed") is not expected_replayed:
                        errors.append(
                            f"integration.replayed: expected {expected_replayed!r}, got {integ.get('replayed')!r}"
                        )
            elif "replayed" in integ and integ.get("replayed") is not False:
                errors.append(
                    f"integration.replayed: expected False from task state, got {integ.get('replayed')!r}"
                )
            req_url = fin_state.get("request_url")
            if isinstance(req_url, str) and req_url.strip() and integ.get("request_url") != req_url.strip():
                errors.append(
                    f"integration.request_url: expected {req_url.strip()!r}, got {integ.get('request_url')!r}"
                )
        else:
            outcome_rec = st.get("outcome") if isinstance(st.get("outcome"), dict) else {}
            if outcome_rec.get("stage") and integ.get("stage") != outcome_rec["stage"]:
                errors.append(
                    f"integration.stage: expected {outcome_rec['stage']!r}, got {integ.get('stage')!r}"
                )
            raw_by = outcome_rec.get("by")
            if isinstance(raw_by, str) and raw_by.strip():
                exp_by = redact_report_secrets(
                    sanitize_text(raw_by.strip(), forbidden_roots=forbidden_roots),
                    *secrets,
                )
                if integ.get("by") != exp_by:
                    safe_by = (
                        redact_report_secrets(integ.get("by"), *secrets)
                        if isinstance(integ.get("by"), str)
                        else integ.get("by")
                    )
                    errors.append(
                        f"integration.by: expected {exp_by!r}, got {safe_by!r}"
                    )
            raw_reason = outcome_rec.get("reason")
            if isinstance(raw_reason, str) and raw_reason.strip():
                exp_reason = redact_report_secrets(
                    sanitize_text(raw_reason.strip(), forbidden_roots=forbidden_roots),
                    *secrets,
                )
                if integ.get("reason") != exp_reason:
                    safe_reason = (
                        redact_report_secrets(integ.get("reason"), *secrets)
                        if isinstance(integ.get("reason"), str)
                        else integ.get("reason")
                    )
                    errors.append(
                        f"integration.reason: expected {exp_reason!r}, got {safe_reason!r}"
                    )
            if outcome_rec.get("at") and integ.get("at") != outcome_rec["at"]:
                errors.append(
                    f"integration.at: expected {outcome_rec['at']!r}, got {integ.get('at')!r}"
                )
    return errors


def finish_report_schema(args: Any) -> WorkflowResult:
    """Describe the versioned portable final report contract offline."""
    if getattr(args, "target_id", None):
        raise RunweldError(
            "bad-args",
            f"unexpected argument {args.target_id!r} for `finish report schema`",
            "run `runweld finish report schema --json`",
        )
    schema = final_report_schema()
    lines = [
        f"Runweld Final Report Contract (schema_version={FINAL_REPORT_SCHEMA_VERSION}, file={FINAL_REPORT_FILENAME})",
        f"Statuses: {', '.join(schema['statuses'])}",
        f"Canonical sections ({len(CANONICAL_SECTION_IDS)}): {', '.join(CANONICAL_SECTION_IDS)}",
        (
            f"Image limits: {', '.join(schema['image_limits']['allowed_mime_types'])}; "
            f"max {schema['image_limits']['max_decoded_bytes']} bytes (3 MiB); "
            f"caption <= {schema['image_limits']['max_caption_chars']} chars"
        ),
        "Run with `--json` for the complete machine-readable contract.",
    ]
    return WorkflowResult(data=schema, lines=lines)


def finish_report_check(args: Any) -> WorkflowResult:
    """Strictly validate a task's portable final report without mutating task state."""
    args.id = getattr(args, "target_id", None)
    task_ref = resolve_task(args)
    tid = task_ref.task_id
    st = load_state(task_ref)
    forbidden_roots = _task_forbidden_roots(task_ref, st)

    use_stdin = bool(getattr(args, "stdin", False))
    errors: list[str] = []
    doc: Any = None
    source_label = "stdin" if use_stdin else FINAL_REPORT_FILENAME

    if use_stdin:
        raw_text = sys.stdin.read()
        try:
            doc = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            errors.append(f"stdin: invalid JSON ({exc})")
    else:
        report_path = task_ref.task_dir / FINAL_REPORT_FILENAME
        if not report_path.exists() and not report_path.is_symlink():
            errors.append(f"{FINAL_REPORT_FILENAME}: file is missing for task `{tid}`")
        else:
            try:
                raw_bytes = read_direct_bytes(report_path)
                doc = json.loads(raw_bytes.decode("utf-8"))
            except (RunweldError, UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
                errors.append(f"{FINAL_REPORT_FILENAME}: cannot read valid JSON ({exc})")

    if not errors:
        stored_rec = db.get_final_report_record(task_ref.pk)
        expected_facts = stored_rec["recorded_facts"] if (stored_rec and stored_rec.get("recorded_facts")) else None
        stored_candidates = (
            db.list_final_report_candidates(task_ref.pk, include_data=True)
            if stored_rec is not None
            else None
        )
        secrets = task_report_secrets(task_ref)
        errors.extend(
            validate_final_report(
                doc,
                expected_facts=expected_facts,
                candidates=stored_candidates,
                expected_task_id=tid,
                expected_project=task_ref.project.key,
                forbidden_roots=forbidden_roots,
                secrets=secrets,
            )
        )
        if isinstance(doc, dict):
            errors.extend(
                _check_doc_against_task_state(
                    doc,
                    st,
                    forbidden_roots=forbidden_roots,
                    secrets=secrets,
                )
            )

    valid = len(errors) == 0
    payload: dict[str, Any] = {
        "ok": valid,
        "valid": valid,
        "task_id": tid,
        "project": task_ref.project.key,
        "source": source_label,
        "status": doc.get("status") if isinstance(doc, dict) else None,
        "revision": doc.get("revision") if isinstance(doc, dict) else None,
        "errors": errors,
    }
    if valid:
        lines = [
            f"Final report OK (`{tid}`, status={payload['status']}, revision={payload['revision']}, source={source_label})."
        ]
    else:
        lines = [f"Final report INVALID (`{tid}`, source={source_label}):"] + [f"  - {e}" for e in errors]
    return WorkflowResult(data=payload, lines=lines, exit_code=0 if valid else 1)


def finish_report_request(args: Any) -> WorkflowResult:
    """Enqueue or coalesce asynchronous final report generation for an integrated task."""
    if getattr(args, "target_id", None):
        raise RunweldError(
            "bad-args",
            f"unexpected argument {args.target_id!r} for `finish report <TASK_ID>`",
            "run `runweld finish report <TASK_ID>`",
        )
    args.id = getattr(args, "action_or_id", None)
    task_ref = resolve_task(args)
    st = load_state(task_ref)
    payload = request_final_report_generation(task_ref, st)
    if payload["coalesced"]:
        lines = [
            f"Final report generation already {payload['status']} for `{task_ref.task_id}` (generation={payload['generation_id'][:12]}).",
        ]
    else:
        lines = [
            f"Queued final report generation for `{task_ref.task_id}` (status={payload['status']}, revision={payload['revision']}).",
        ]
    return WorkflowResult(data=payload, lines=lines)


def finish_report(args: Any) -> WorkflowResult:
    """Dispatch `runweld finish report {schema|check|<id>}`."""
    action = getattr(args, "action_or_id", None)
    if action == "schema":
        return finish_report_schema(args)
    if action == "check":
        return finish_report_check(args)
    return finish_report_request(args)
