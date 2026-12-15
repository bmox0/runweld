"""Stage 9 domain logic (`finish`: merge / PR integration, report writing, and worktree cleanup — Layer 2)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from runweld.core.models import TaskRef
from runweld.core.schema import require_single_line, utc_now
from runweld.errors import RunweldError
from runweld.factory.config import factory_retention_days
from runweld.git_ops.land_finish import delete_merged_branch, delete_task_backups, local_merge
from runweld.git_ops.verify import (
    current_branch,
    head_sha,
    require_clean_tree,
    require_on_branch,
    resolve_commit,
)
from runweld.git_ops.worktree import cleanup_task_worktree
from runweld.guides.loader import load_stage_guide
from runweld.state.store import mutate_state, task_worktree_path
from runweld.workflow.common import WorkflowResult, resolve_task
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
        deleted_branch = delete_merged_branch(project, st["branch"])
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

    _require_judge_passed(st)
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

    return fin, acc


def finish_apply(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    project = task_ref.project.checkout
    tid = task_ref.task_id
    final_state: dict[str, Any] = {}
    with mutate_state(task_ref) as st:
        fin, _acc = _verify_finish_prerequisites(task_ref, st, action="apply")
        how = fin["how"]
        if how == "merge-request":
            return WorkflowResult(
                data={"id": tid, "how": how, "branch": st["branch"], "target": fin["target"]},
                lines=[
                    f"Finish mode is `merge-request` for `{tid}`.",
                    f"Push `{st['branch']}` and open a PR/MR to `{fin['target']}`, then run:",
                    f"  runweld finish link <PR_URL> {tid}",
                ],
            )

        msg = (st["human_gate"].get("page") or {}).get("message")
        merge_info = local_merge(project, branch=st["branch"], target=fin["target"], how=how, message=msg)
        st["finish"]["merged_commit"] = merge_info.get("merged_head") or head_sha(project)
        cleanup = _complete_merge_and_cleanup(task_ref, st)
        final_state = json.loads(json.dumps(st))

    report_path, pruned = _write_report_and_prune(task_ref, final_state)
    payload = {
        "id": tid,
        "status": "merged",
        **merge_info,
        **cleanup,
        "report": str(report_path),
        "pruned": pruned,
    }
    lines = [f"Merged `{final_state['branch']}` into `{fin['target']}` ({how}, {merge_info['merged_head'][:12]})."]
    if cleanup["cleanup_pending"]:
        lines.append(f"Cleanup pending (unknown ignored files): {', '.join(cleanup['cleanup_pending'])}")
        lines.append(f"Remove them and run `runweld finish cleanup {tid}`.")
    else:
        lines.append("Worktree and allocated runtime cleaned up. Task complete.")
    lines.append(f"Report: {report_path}")
    return WorkflowResult(data=payload, lines=lines)


def finish_link(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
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
    require_registered(task_ref.project)
    tid = task_ref.task_id
    final_state: dict[str, Any] = {}
    with mutate_state(task_ref) as st:
        _verify_finish_prerequisites(task_ref, st, action="confirm")
        if not st["finish"].get("request_url"):
            raise RunweldError("no-request-url", "link the PR/MR URL before confirming merge", f"run `runweld finish link <URL> {tid}`")
        cleanup = _complete_merge_and_cleanup(task_ref, st)
        final_state = json.loads(json.dumps(st))

    report_path, pruned = _write_report_and_prune(task_ref, final_state)
    lines = [f"Confirmed merge of `{tid}` ({final_state['finish']['request_url']})."]
    if cleanup["cleanup_pending"]:
        lines.append(f"Cleanup pending: {', '.join(cleanup['cleanup_pending'])}. Run `runweld finish cleanup {tid}`.")
    lines.append(f"Report: {report_path}")
    return WorkflowResult(
        data={"id": tid, "status": "merged", **cleanup, "report": str(report_path), "pruned": pruned},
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
