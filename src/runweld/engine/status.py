"""Centralized canonical task display status classifier shared by CLI (`task list`, `next`) and Dashboard."""

from __future__ import annotations

from typing import Any

from runweld.errors import RunweldError
from runweld.factory.models import TaskRef
from runweld.state import db
from runweld.state.store import task_worktree_path

TASK_DISPLAY_STATUSES = ("waiting", "running", "blocked", "idle", "completed", "cancelled")

STATUS_LABELS: dict[str, str] = {
    "completed": "Completed",
    "cancelled": "Cancelled",
    "waiting": "Waiting on you",
    "running": "Running",
    "blocked": "Blocked",
    "idle": "Idle",
}


def _latest_stage_attempt(attempts: list[dict[str, Any]], stage: str) -> dict[str, Any] | None:
    for att in reversed(attempts):
        if att.get("stage") == stage:
            return att
    return None


def _latest_live_attempt(attempts: list[dict[str, Any]]) -> dict[str, Any] | None:
    for att in reversed(attempts):
        if att.get("status") == "running" and db.attempt_process_alive(att):
            return att
    return None


def classify_task_status(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    routed: dict[str, Any] | None = None,
    live_process: dict[str, Any] | bool | None = None,
    attempts: list[dict[str, Any]] | None = None,
    direct: bool = False,
) -> dict[str, Any]:
    """Compute canonical display status with strict priority order.

    Priority:
    1. cancelled — archived cancelled task
    2. completed — completed or cleanly merged task
    3. waiting   — active task awaiting an explicit human decision (`kind == "ask"`)
    4. running   — active task with a verified live lease/worker process
    5. blocked   — non-running task stopped by an active error/blocker/cleanup/failed attempt
    6. idle      — active task with no live worker, no required human decision, and no blocker
    """
    raw_status = str(st.get("status") or "active")
    stage = str(st.get("stage") or "clarify")
    tid = str(st.get("id") or task_ref.task_id)
    outcome_obj = st.get("outcome") if isinstance(st.get("outcome"), dict) else None

    def _result(
        state: str,
        reason: str,
        *,
        outcome: str = "",
        checkpoint: str | None = None,
        next_action: str = "",
    ) -> dict[str, Any]:
        return {
            "state": state,
            "label": STATUS_LABELS[state],
            "stage": stage,
            "outcome": outcome,
            "reason": reason,
            "checkpoint": checkpoint,
            "next_action": next_action,
            "needs_human": state == "waiting",
            "is_running": state == "running",
            "is_blocked": state == "blocked",
        }

    # 1. Cancelled (distinct archive status)
    if raw_status == "cancelled":
        reason = str((outcome_obj or {}).get("reason") or "Task cancelled")
        return _result("cancelled", reason, outcome="cancelled")

    # 2. Completed / cleanly merged
    if raw_status == "completed":
        reason = str((outcome_obj or {}).get("reason") or "Task completed")
        return _result("completed", reason, outcome="completed")

    if raw_status == "merged":
        pending = (st.get("finish") or {}).get("cleanup_pending") or []
        if pending:
            return _result(
                "blocked",
                f"Finish cleanup pending: {', '.join(str(p) for p in pending)}",
                outcome="cleanup_pending",
                next_action=f"runweld finish cleanup {tid}",
            )
        return _result("completed", f"Merged into {(st.get('run') or {}).get('finish', {}).get('target', 'main')}", outcome="merged")

    # Resolve routed actions lazily if caller did not supply them
    if routed is None:
        from runweld.engine.next_router import _route_task

        try:
            routed = _route_task(task_ref, st, direct=direct)
        except (RunweldError, OSError, KeyError, UnicodeError) as exc:
            msg = exc.message if isinstance(exc, RunweldError) else str(exc)
            routed = {"actions": [{"kind": "wait", "summary": msg or "Task records unavailable"}]}

    actions = list(routed.get("actions") or [])
    ask_actions = [a for a in actions if a.get("kind") == "ask"]
    wait_actions = [a for a in actions if a.get("kind") == "wait"]

    # 3. Waiting on human decision
    if ask_actions:
        first = ask_actions[0]
        return _result(
            "waiting",
            str(first.get("summary") or "Waiting on human decision"),
            outcome="waiting_human",
            checkpoint=first.get("checkpoint"),
            next_action=str(first.get("command") or ""),
        )

    # Resolve live process & attempts for active non-waiting tasks
    if attempts is None:
        attempts = db.list_attempts(task_ref.pk)

    if live_process is None:
        tree = task_worktree_path(task_ref, st)
        live_proc = db.has_live_task_process(task_ref.pk, worktree_path=str(tree))
        is_live = live_proc is not None
    elif isinstance(live_process, bool):
        live_proc = None
        is_live = live_process
    else:
        live_proc = live_process
        is_live = True

    # 4. Running (verified live lease or worker process — takes precedence over failed checks being fixed)
    if is_live:
        live_att = _latest_live_attempt(attempts)
        if live_att is not None:
            sub = live_att.get("subkey") or live_att.get("role") or stage
            model = live_att.get("model") or live_att.get("provider") or ""
            reason = f"Running {live_att.get('stage') or stage}/{sub}" + (f" ({model})" if model else "")
        elif isinstance(live_proc, dict) and live_proc.get("herdr_terminal"):
            reason = f"Running {stage} in Herdr `{live_proc['herdr_terminal']}`"
        else:
            reason = f"Running {stage}"
        return _result("running", reason, outcome="running", next_action=f"runweld stop {tid}")

    # 5. Blocked (not waiting, not running, stopped due to an actual problem)
    if wait_actions:
        first_wait = wait_actions[0]
        return _result(
            "blocked",
            str(first_wait.get("summary") or "Task blocked"),
            outcome="blocked",
            next_action=str(first_wait.get("command") or ""),
        )

    blocker = st.get("build_blocker")
    if isinstance(blocker, dict) and blocker:
        msg = str(blocker.get("question") or blocker.get("reason") or "Build blocked")
        return _result("blocked", msg, outcome="blocked", next_action=f"runweld next {tid}")

    # Failed mandatory check with no open fix / no live fixer
    for act in actions:
        summary = str(act.get("summary") or "")
        if summary.startswith("Mandatory check(s) failed"):
            return _result("blocked", summary, outcome="check_failed", next_action=f"runweld run {tid}")

    latest_att = _latest_stage_attempt(attempts, stage)
    if latest_att is not None and latest_att.get("status") == "failed":
        err = str(latest_att.get("error") or "").strip()
        sub = latest_att.get("subkey") or latest_att.get("role") or stage
        reason = f"{stage}/{sub} failed: {err}" if err else f"{stage}/{sub} failed"
        return _result("blocked", reason, outcome="failed", next_action=f"runweld run {tid}")

    # 6. Idle (active, no live worker, no required human decision, no blocker)
    if latest_att is not None and latest_att.get("status") == "stopped":
        return _result(
            "idle",
            f"Stopped during {stage}; ready to resume",
            outcome="stopped",
            next_action=f"runweld run {tid}",
        )

    first_any = actions[0] if actions else {}
    reason = str(first_any.get("summary") or f"Idle in {stage}")
    return _result(
        "idle",
        reason,
        outcome="idle",
        next_action=str(first_any.get("command") or (f"runweld run {tid}" if stage in ("build", "review", "judge") else f"runweld next {tid}")),
    )
