"""Centralized canonical task display status classifier shared by CLI (`task list`, `next`) and Dashboard."""

from __future__ import annotations

from contextlib import suppress
import json
import os
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote

from runweld.core.io import atomic_write_text, read_direct_bytes, sha256_text
from runweld.core.models import TaskRef
from runweld.core.structured import (
    StructuredValidationError,
    extract_json_object,
    summarize_structured_result,
    validate_planner_turn,
)
from runweld.errors import RunweldError
from runweld.git_ops.verify import head_sha, tracked_dirty_paths
from runweld.state import db
from runweld.state.notifications import NOTIFICATION_RESOLUTION_ACTIONS, notification_lock, notifications_dir
from runweld.state.repos.resource_slots import request_is_queued, slot_snapshot
from runweld.state.store import load_state, task_worktree_path

TASK_DISPLAY_STATUSES = ("waiting", "running", "queued", "blocked", "idle", "completed", "cancelled")

STATUS_LABELS: dict[str, str] = {
    "completed": "Completed",
    "cancelled": "Cancelled",
    "waiting": "Waiting on you",
    "running": "Running",
    "queued": "Queued",
    "blocked": "Blocked",
    "idle": "Idle",
}

_STEP_PROGRESS = {
    "clarify": {"clarify.start", "clarify.save", "clarify.bug.start", "clarify.bug.save", "prototype.save"},
    "prototype": {"prototype.start", "prototype.save"},
    "spec": {"spec.start", "spec.check"},
    "plan": {
        "plan.start", "plan.compile", "plan.migrate", "plan.import",
        "plan.baseline.run", "plan.baseline.record", "plan.baseline.accept",
        "spec.start", "spec.check", "prototype.save",
    },
    "build": {"build.start", "build.phase.start", "build.phase.report", "build.phase.done",
              "build.grant", "build.decision", "build.blocked", "build.round.report"},
    "review": {"review.checks.record", "review.finding", "review.complete", "review.verify.result",
               "review.fix.start", "review.fix.report", "review.fix.done", "review.deviation.approve"},
    "judge": {"judge.verdict.pass", "judge.land.backup", "judge.land.record", "judge.land.revert",
              "review.deviation.approve"},
}


def run_log_path(task_ref: TaskRef) -> Path:
    return task_ref.task_dir / "logs" / "run.log"


def read_run_status_record(task_ref: TaskRef) -> dict[str, Any]:
    try:
        data = json.loads(read_direct_bytes(task_ref.task_dir / ".run-status.json"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _run_revision(st: dict[str, Any]) -> dict[str, Any]:
    return {"stage": st["stage"], "history_revision": len(st.get("history") or [])}


def _is_note_update(event: dict[str, Any]) -> bool:
    return str(event.get("action", "")).startswith("human-gate.note.")


def run_step_checkpoint(
    started: dict[str, Any], current: dict[str, Any], *, attempt_stage: str | None = None,
) -> dict[str, Any]:
    # Internal step progress can commit before the callback returns, including a sibling's blocker.
    stages = {started["stage"], attempt_stage}
    updates = (current.get("history") or [])[len(started.get("history") or []):]
    if current["stage"] in stages and all(
        event.get("stage") in stages
        and (_is_note_update(event) or event.get("action") in _STEP_PROGRESS.get(event["stage"], ()))
        for event in updates
    ):
        return current
    return started


def _inspection_scope(st: dict[str, Any]) -> dict[str, Any]:
    stage = st["stage"]
    history = st.get("history") or []
    prior_stage = next((i for i in range(len(history), 0, -1) if history[i - 1].get("stage") != stage), 0)
    return {"stage": stage, "stage_start": prior_stage}


def _round_inputs_match(task_ref: TaskRef, st: dict[str, Any], rnd: dict[str, Any]) -> bool:
    tree = task_worktree_path(task_ref, st)
    with suppress(OSError, RunweldError):
        return head_sha(tree) == rnd["before_head"] and not tracked_dirty_paths(tree)
    return False


def run_inspection(
    task_ref: TaskRef, st: dict[str, Any], record: dict[str, Any], *,
    attempts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    # History can advance within a stage without resolving an interrupted step.
    scope = _inspection_scope(st)
    saved = record.get("inspection")
    if isinstance(saved, dict) and all(saved.get(k) == v for k, v in scope.items()):
        return saved
    if record.get("stage") != scope["stage"] or record.get("stage_start", scope["stage_start"]) != scope["stage_start"]:
        return {}
    if record.get("needs_inspection"):
        return {
            **scope, "step": record.get("step"),
            "error": record.get("error") or "The interrupted step has no recorded outcome. Inspect the run log and worktree.",
        }
    if record.get("outcome") != "running" or db.pid_matches(record.get("pid"), record.get("token")):
        return {}
    if record.get("request_id") and request_is_queued(task_ref.pk, record["request_id"]):
        return {}
    if attempts is None:
        attempts = db.list_attempts(task_ref.pk)
    stages = ("review", "judge") if scope["stage"] == "review" else (scope["stage"],)
    if any(a["stage"] in stages and (
        a["id"] > record.get("prior_attempt_id", -1)
        or (not a.get("applied_at") and a["status"] in ("running", "done")
            and (a.get("assignment_json") or a["subkey"].startswith("check-v11-")))
    ) for a in attempts):
        return {}
    rounds = st.get("rounds") or []
    rnd = rounds[-1] if rounds else {}
    # With setup complete, the granted round has no worktree effects before its attempt is reserved.
    if (record.get("step") == scope["stage"] == "build" and record.get("request_id")
            and rnd.get("grant_request_id") == record["request_id"] and rnd["status"] == "open"
            and not rnd.get("report") and st["alloc"].get("setup_done")
            and _round_inputs_match(task_ref, st, rnd)):
        return {}
    return {
        **scope, "step": record.get("step"),
        "error": "The supervisor exited mid-step without a recoverable attempt. Inspect the run log and worktree.",
    }


def inspection_command(task_ref: TaskRef) -> str:
    return f"runweld run {task_ref.task_id} --clear-blocker"


def default_resume_command(task_id: str, stage: str, *, step: str = "") -> str:
    step_norm = step.strip().lower()
    if stage == "plan" and "baseline" in step_norm:
        return f"runweld plan baseline run {task_id}"
    is_prep_step = (
        step_norm.startswith("prep")
        or "/prep" in step_norm
        or step_norm.startswith(("scout", "prototyper", "planner"))
        or "/scout" in step_norm
        or "/prototyper" in step_norm
        or "/planner" in step_norm
    )
    if stage in ("clarify", "prototype") and is_prep_step:
        return f"runweld run {task_id} --prep --detach"
    return f"runweld run {task_id} --detach"


def acknowledged_legacy_attempt_ids(record: dict[str, Any]) -> set[int]:
    ack = record.get("inspection_ack")
    ids = ack.get("legacy_attempt_ids") if isinstance(ack, dict) else None
    return {i for i in ids if type(i) is int} if isinstance(ids, list) else set()


def acknowledged_failed_attempt_ids(record: dict[str, Any]) -> set[int]:
    ack = record.get("inspection_ack")
    ids = ack.get("failed_attempt_ids") if isinstance(ack, dict) else None
    return {i for i in ids if type(i) is int} if isinstance(ids, list) else set()


def acknowledge_failed_attempts(
    task_ref: TaskRef, attempt_ids: list[int], *, state: dict[str, Any] | None = None,
) -> None:
    if not attempt_ids:
        return
    st = state or load_state(task_ref)
    previous = read_run_status_record(task_ref)
    prev_ack = previous.get("inspection_ack") if isinstance(previous.get("inspection_ack"), dict) else {}
    merged = sorted(acknowledged_failed_attempt_ids(previous) | {int(i) for i in attempt_ids})
    write_run_status(
        task_ref,
        {
            **previous,
            "inspection": previous.get("inspection") if isinstance(previous.get("inspection"), dict) else {},
            "inspection_ack": {**prev_ack, "failed_attempt_ids": merged},
        },
        state=st,
    )


def pending_run_inspection(
    task_ref: TaskRef, st: dict[str, Any], record: dict[str, Any],
    attempts: list[dict[str, Any]], previous_lease: dict[str, Any] | None,
) -> dict[str, Any]:
    from runweld.engine.supervisor import is_unstarted_dispatch

    scope = _inspection_scope(st)
    inspection = run_inspection(task_ref, st, record, attempts=attempts)
    messages = [inspection["error"]] if inspection else []
    rounds = st.get("rounds") or []
    rnd = rounds[-1] if rounds else {}
    # Dispatch discards paused reservations and starts fresh from the worktree.
    if (not inspection and scope["stage"] == "build" and rnd.get("grant_request_id")
            and rnd["status"] == "open" and not rnd.get("report")
            and not any(a["stage"] == "build" and a["subkey"] == f"round-{rnd['n']}" and not is_unstarted_dispatch(a)
                        for a in attempts)
            and not _round_inputs_match(task_ref, st, rnd)):
        messages.append("The granted round's HEAD or tracked worktree changed before its worker launched. Inspect the worktree.")
    attempt_ids = set(inspection.get("legacy_attempt_ids") or [])
    seen = attempt_ids | acknowledged_legacy_attempt_ids(record)
    stages = ("review", "judge") if scope["stage"] == "review" else (scope["stage"],)
    for attempt in attempts:
        if attempt["stage"] not in stages or attempt["id"] in seen:
            continue
        if attempt.get("assignment_json") or attempt["subkey"].startswith("check-v11-"):
            continue
        if attempt["role"] not in ("scout", "planner", "prototyper", "implementer", "reviewer", "verifier", "judge", "lander", "checks"):
            continue
        dead_running = attempt["status"] == "running" and not db.attempt_process_alive(attempt)
        interrupted = attempt["status"] == "stopped" and attempt.get("error") in ("previous run exited", "previous process exited")
        if dead_running or interrupted:
            attempt_ids.add(attempt["id"])
            messages.append(f"Unverified attempt #{attempt['id']} ({attempt['subkey']}) has an uncertain outcome. Inspect its log and worktree.")
    if previous_lease and previous_lease["owner_kind"] != "supervisor" and (
        record.get("pid"), record.get("token")
    ) != (previous_lease["owner_pid"], previous_lease["owner_start_token"]):
        messages.append("Found an execution lease without a recorded outcome. Inspect the worktree.")
    if not messages:
        return {}
    return {
        **scope, "step": inspection.get("step") or scope["stage"], "error": _redact(task_ref, " ".join(messages)),
        "legacy_attempt_ids": sorted(attempt_ids),
    }


def _runtime_is_current(record: dict[str, Any], st: dict[str, Any]) -> bool:
    if not record or st.get("status") != "active":
        return False
    revision = record.get("history_revision")
    history = st.get("history") or []
    if record.get("stage") != st.get("stage") or type(revision) is not int or not 0 <= revision <= len(history):
        return False
    # A driver stamps the running step before it starts waiting phases.
    running = record.get("outcome") == "running"
    return all(
        event.get("stage") == st.get("stage")
        and (_is_note_update(event) or (running and event.get("action") == "build.phase.start"))
        for event in history[revision:]
    )


def read_run_status(task_ref: TaskRef, *, state: dict[str, Any] | None = None) -> dict[str, Any]:
    record = read_run_status_record(task_ref)
    if not record:
        return {}
    st = state or load_state(task_ref)
    return record if _runtime_is_current(record, st) else {}


def write_run_status(task_ref: TaskRef, status: dict[str, Any], *, state: dict[str, Any] | None = None) -> None:
    st = state or load_state(task_ref)
    previous = read_run_status_record(task_ref)
    inspection = status["inspection"] if "inspection" in status else run_inspection(task_ref, st, previous)
    record = {
        "inspection_ack": previous.get("inspection_ack"),
        **status, "inspection": inspection, **_inspection_scope(st), **_run_revision(st),
        "request_id": os.environ.get("RUNWELD_SUPERVISOR_REQUEST"),
    }
    atomic_write_text(task_ref.task_dir / ".run-status.json", json.dumps(record) + "\n", mode=0o600)
    try:
        enqueued = db.enqueue_inbox_for_task(task_ref.pk, kind="session")
    except Exception:
        enqueued = False
    if enqueued:
        try:
            from runweld.engine.supervisor import wake_inbox_daemon

            wake_inbox_daemon()
        except Exception:
            pass


def queue_run_notice(
    task_ref: TaskRef,
    outcome: str,
    cause: str,
    next_action: str,
    *,
    request_id: str | None = None,
    notice_id: str = "",
    state: dict[str, Any] | None = None,
    history_revision: int | None = None,
) -> None:
    st = state
    if st is None:
        try:
            st = load_state(task_ref)
        except (RunweldError, OSError):
            st = None
    if st is not None and st.get("status") != "active":
        return
    eff_request_id = request_id or os.environ.get("RUNWELD_SUPERVISOR_REQUEST")
    cause = _redact(task_ref, cause)
    notice: dict[str, Any] = {
        "task_uid": task_ref.full_id, "outcome": outcome, "cause": cause, "next_action": next_action,
        "title": f"Runweld · {task_ref.task_id} {outcome}", "body": f"{cause}\n{next_action}",
        "delivered": False,
    }
    if eff_request_id:
        notice["request_id"] = eff_request_id
    rev: int | None = None
    if st is not None:
        rev = history_revision if type(history_revision) is int else len(st.get("history") or [])
        notice["stage"] = st["stage"]
        notice["history_revision"] = rev
    if notice_id:
        digest = notice_id
    else:
        key_parts: list[Any] = [eff_request_id, outcome, cause, next_action]
        if eff_request_id is None and st is not None:
            key_parts.extend([st["stage"], rev])
        digest = sha256_text(json.dumps(key_parts))
    directory = notifications_dir(task_ref)
    path = directory / f"{digest}.json"
    if path.exists():
        return
    with notification_lock(task_ref):
        if not path.exists():
            atomic_write_text(path, json.dumps(notice) + "\n", mode=0o600)


def is_notice_stale(
    task_ref: TaskRef,
    st: dict[str, Any],
    notice: dict[str, Any],
    *,
    intent: dict[str, Any] | None = None,
) -> bool:
    """Return True when a pending operator notice has been superseded by newer task or run state."""
    del task_ref
    if st.get("status") != "active":
        return True
    notice_req = notice.get("request_id")
    intent_id = (intent or {}).get("id")
    intent_phase = (intent or {}).get("phase")
    if notice_req and intent_id and intent_id != notice_req:
        return True
    outcome = notice.get("outcome")
    if outcome == "recovering" and (
        not intent_id or intent_phase == "done" or (notice_req and intent_id != notice_req)
    ):
        return True
    notice_stage = notice.get("stage")
    if notice_stage and notice_stage != st.get("stage"):
        return True
    rev = notice.get("history_revision")
    if type(rev) is int:
        history = st.get("history") or []
        if rev < 0 or rev > len(history):
            return True
        later = history[rev:]
        if outcome == "waiting":
            if any(not (isinstance(ev, dict) and _is_note_update(ev)) for ev in later):
                return True
        elif outcome == "blocked":
            if any(
                not isinstance(ev, dict)
                or ev.get("stage") != st.get("stage")
                or ev.get("action") in NOTIFICATION_RESOLUTION_ACTIONS
                for ev in later
            ):
                return True
    if not (notice_stage and type(rev) is int) and outcome == "waiting" and intent_phase in ("queued", "running"):
        return True
    return False


def _waiting_notice(task_ref: TaskRef, st: dict[str, Any], request_id: str | None) -> dict[str, str] | None:
    from runweld.engine.next_router import _route_task

    try:
        actions = _route_task(task_ref, st).get("actions", [])
    except (RunweldError, OSError, KeyError, UnicodeError):
        return None
    ask = next((a for a in actions if a.get("kind") == "ask"), None)
    if ask is None:
        return None
    cause = _redact(task_ref, str(ask.get("summary") or "Waiting on human decision"))
    action = str(ask.get("command") or "")
    return {"cause": cause, "next_action": action,
            "id": sha256_text(json.dumps([request_id, "waiting", cause, action]))}


def record_run_waiting(task_ref: TaskRef, step: str) -> None:
    st = load_state(task_ref)
    request_id = os.environ.get("RUNWELD_SUPERVISOR_REQUEST")
    runtime = {"outcome": "waiting_human", "step": step, **_run_revision(st), "request_id": request_id,
               "notice": _waiting_notice(task_ref, st, request_id)}
    write_run_status(task_ref, runtime, state=st)
    recover_waiting_notice(task_ref, runtime, state=st)


def recover_waiting_notice(
    task_ref: TaskRef, runtime: dict[str, Any], *, state: dict[str, Any] | None = None,
) -> None:
    if runtime.get("outcome") != "waiting_human":
        return
    st = state or load_state(task_ref)
    if st.get("status") != "active" or not _runtime_is_current(runtime, st):
        return
    notice = runtime.get("notice")
    if "notice" not in runtime:
        notice = _waiting_notice(task_ref, st, runtime.get("request_id"))
    if notice:
        queue_run_notice(
            task_ref, "waiting", notice["cause"], notice["next_action"],
            request_id=runtime.get("request_id"), notice_id=notice["id"],
            state=st, history_revision=runtime.get("history_revision"),
        )


def _redact(task_ref: TaskRef, detail: str) -> str:
    from runweld.factory.config import read_local_secrets

    secret_keys = re.compile(r"(?:SECRET|TOKEN|PASSWORD|PASS|CREDENTIALS?|API_KEY|PRIVATE_KEY|AUTHORIZATION)$", re.I)
    values = [value for key, value in os.environ.items() if secret_keys.search(key)]
    try:
        values.extend((read_local_secrets(task_ref.project).get("env") or {}).values())
    except (OSError, RunweldError, ValueError):
        pass
    for value in sorted({v for v in values if isinstance(v, str) and len(v) >= 4}, key=len, reverse=True):
        detail = detail.replace(value, "[redacted]")
    return detail


def _redact_value(task_ref: TaskRef, value: Any) -> Any:
    if isinstance(value, str):
        return _redact(task_ref, value)
    if isinstance(value, list):
        return [_redact_value(task_ref, item) for item in value]
    if isinstance(value, dict):
        return {k: _redact_value(task_ref, v) for k, v in value.items()}
    return value


def _diagnostic_wait_reason(diagnostics: dict[str, Any] | None) -> str | None:
    if not isinstance(diagnostics, dict):
        return None
    proc = diagnostics.get("process")
    if isinstance(proc, dict):
        state = str(proc.get("state") or "")
        if state in ("running_check", "stalled_worker"):
            return state
    act = diagnostics.get("last_activity")
    if isinstance(act, dict):
        during = str(act.get("interrupted_during") or "")
        if during in ("running_check", "stalled_worker", "timeout", "stopped", "interrupted"):
            return during
    return None


def record_run_failure(
    task_ref: TaskRef, step: str, error: str, *, next_action: str = "",
    state: dict[str, Any] | None = None,
    workers_started: int | None = None,
    needs_inspection: bool = False,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:

    st = state or load_state(task_ref)
    safe_diag = _redact_value(task_ref, diagnostics) if isinstance(diagnostics, dict) else None
    wait_reason = _diagnostic_wait_reason(safe_diag)
    owner_options = list(safe_diag.get("owner_options") or []) if isinstance(safe_diag, dict) else []
    inspection = run_inspection(task_ref, st, read_run_status_record(task_ref))
    if needs_inspection and not inspection:
        inspection = {**_inspection_scope(st), "step": step, "error": _redact(task_ref, error)}
    if inspection and safe_diag is not None:
        inspection = {
            **inspection,
            "diagnostics": safe_diag,
            **({"wait_reason": wait_reason} if wait_reason else {}),
            **({"owner_options": owner_options} if owner_options else {}),
        }
    log_path = run_log_path(task_ref)
    failure: dict[str, Any] = {
        "step": step, "error": _redact(task_ref, error) or "Engine failed without an error message",
        "log_path": str(log_path),
        "next_action": next_action or (
            inspection_command(task_ref)
            if inspection
            else default_resume_command(task_ref.task_id, st["stage"], step=step)
        ),
    }
    if workers_started is not None:
        failure["workers_started"] = workers_started
    if safe_diag is not None:
        failure["diagnostics"] = safe_diag
    if wait_reason:
        failure["wait_reason"] = wait_reason
    if owner_options:
        failure["owner_options"] = owner_options
    write_run_status(task_ref, {"outcome": "failed", "inspection": inspection, **failure}, state=st)
    log_path.parent.mkdir(exist_ok=True)
    prefix = f"{step} failed (0 workers started)" if (workers_started == 0 and not inspection) else f"{step} failed"
    with log_path.open("a", encoding="utf-8") as log:
        log.write(f"{prefix}: {failure['error']}\n")
        if wait_reason:
            log.write(f"Reason: {wait_reason}\n")
        for opt in owner_options[:5]:
            log.write(f"Option: {opt}\n")
        log.write(f"Next: {failure['next_action']}\n")
    queue_run_notice(task_ref, "blocked", failure["error"], failure["next_action"], state=st)
    return failure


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


def resource_counts(slots: dict[str, Any]) -> dict[str, Any]:
    return {kind: slots[kind] for kind in ("agents", "checks")}


def queue_lines(queue: list[dict[str, Any]], slots: dict[str, Any]) -> list[str]:
    lines = []
    for item in queue:
        kind = item["kind"]
        counts = slots[kind]
        limit = counts["limit"] if counts["limit"] is not None else "?"
        assignment = (item["subkey"] or item["role"]) if kind == "agents" else "check"
        lines.append(
            f"Queued {item['stage']}/{assignment} — {item['reason']}, position {item['position']}, "
            f"waited {item['wait_seconds']}s ({counts['running']}/{limit} {kind[:-1]} slots occupied)"
        )
    return lines


def phase_display_status(phase: dict[str, Any], queue: list[dict[str, Any]]) -> str:
    subkey = f"phase-{phase.get('n')}"
    status = phase.get("status") or "waiting"
    if status != "done" and any(
        item["stage"] == "build" and (item["subkey"] == subkey or item["subkey"].startswith(f"{subkey}-repair-"))
        for item in queue
    ):
        return "queued"
    return status


def classify_task_status(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    routed: dict[str, Any] | None = None,
    live_process: dict[str, Any] | bool | None = None,
    attempts: list[dict[str, Any]] | None = None,
    slots: dict[str, Any] | None = None,
    direct: bool = False,
) -> dict[str, Any]:
    """Compute canonical display status with strict priority order.

    Priority:
    1. cancelled — archived cancelled task
    2. completed — completed or cleanly merged task
    3. waiting   — active task awaiting an explicit human decision (`kind == "ask"`)
    4. running   — active task with admitted work or verified live work
    5. queued    — active task waiting for a host resource slot
    6. blocked   — non-running task stopped by an active error/blocker/cleanup/failed attempt
    7. idle      — active task with no live worker, no required human decision, and no blocker
    """
    raw_status = str(st.get("status") or "active")
    stage = str(st.get("stage") or "clarify")
    tid = str(st.get("id") or task_ref.task_id)
    outcome_obj = st.get("outcome") if isinstance(st.get("outcome"), dict) else None
    if slots is None:
        slots = slot_snapshot()
    queue = slots["tasks"].get(task_ref.pk, [])
    admitted = bool(slots["active"].get(task_ref.pk))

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
            "queue": queue,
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

    runtime = read_run_status(task_ref, state=st)
    run_outcome = runtime.get("outcome")
    lost_owner = run_outcome == "running" and not db.pid_matches(runtime.get("pid"), runtime.get("token"))
    if lost_owner and queue and runtime.get("request_id") and request_is_queued(task_ref.pk, runtime["request_id"]):
        lost_owner = False
    inspection = run_inspection(task_ref, st, runtime, attempts=attempts)
    if run_outcome == "failed" or lost_owner or inspection:
        step = str(runtime.get("step") or inspection.get("step") or stage)
        error = str(runtime.get("error") or inspection.get("error") or "Supervisor exited before recording the outcome")
        log_path = str(runtime.get("log_path") or run_log_path(task_ref))
        next_action = str(
            runtime.get("next_action")
            or (inspection_command(task_ref) if inspection else default_resume_command(tid, stage, step=step))
        )
        zero_workers = runtime.get("workers_started") == 0 and not inspection
        prefix = f"{step} failed (0 workers started)" if zero_workers else f"{step} failed"
        out: dict[str, Any] = {
            **_result("blocked", f"{prefix}: {error.rstrip('.')}. Log: {log_path}. Next: {next_action}",
                      outcome="failed", next_action=next_action),
            "step": step, "error": error, "log_path": log_path,
        }
        if zero_workers:
            out["workers_started"] = 0
        diag = runtime.get("diagnostics") or (inspection.get("diagnostics") if isinstance(inspection, dict) else None)
        wait_reason = runtime.get("wait_reason") or (
            inspection.get("wait_reason") if isinstance(inspection, dict) else None
        ) or _diagnostic_wait_reason(diag)
        owner_options = runtime.get("owner_options") or (
            inspection.get("owner_options") if isinstance(inspection, dict) else None
        )
        if isinstance(diag, dict):
            out["diagnostics"] = diag
        if wait_reason:
            out["wait_reason"] = wait_reason
        if isinstance(owner_options, list) and owner_options:
            out["owner_options"] = owner_options
        return out
    if run_outcome == "stopped":
        step = str(runtime.get("step") or stage)
        return _result("idle", f"Stopped by user during {step}",
                       outcome="stopped", next_action=default_resume_command(tid, stage, step=step))

    # Resolve routed actions lazily if caller did not supply them
    if routed is None:
        from runweld.engine.next_router import _route_task

        try:
            routed = _route_task(task_ref, st, direct=direct, slots=slots)
        except (RunweldError, OSError, KeyError, UnicodeError) as exc:
            msg = exc.message if isinstance(exc, RunweldError) else str(exc)
            routed = {"actions": [{"kind": "wait", "summary": msg or "Task records unavailable"}]}

    actions = list(routed.get("actions") or [])
    ask_actions = [a for a in actions if a.get("kind") == "ask"]
    wait_actions = [a for a in actions if a.get("kind") == "wait"]

    # 3. Waiting on human decision
    if ask_actions and not any(
        item["stage"] == stage and item["role"] in ("planner", "scout", "prototyper") for item in queue
    ):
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

    live_att = _latest_live_attempt(attempts) if admitted or is_live or queue else None

    # 4. Running (takes precedence over failed checks being fixed)
    if admitted or live_att is not None or (is_live and not queue):
        live_wait_reason: str | None = None
        if live_att is not None:
            sub = live_att.get("subkey") or live_att.get("role") or stage
            model = live_att.get("model") or live_att.get("provider") or ""
            if live_att.get("provider") == "shell":
                live_wait_reason = "running_check"
                reason = f"Running check {model or sub}"
            else:
                reason = f"Running {live_att.get('stage') or stage}/{sub}" + (f" ({model})" if model else "")
                if not direct:
                    with suppress(Exception):
                        from runweld.engine.recovery import inspect_worker_activity

                        wdir = task_ref.task_dir.resolve() / "logs" / f"attempt-{int(live_att['id'])}.worker"
                        if wdir.is_dir():
                            checks_cfg = (st.get("run") or {}).get("checks") or {}
                            known_checks: list[str] = [
                                *list(checks_cfg.get("phase") or []),
                                *list(checks_cfg.get("full") or []),
                                *list(checks_cfg.get("required") or []),
                            ]
                            for cmds in (checks_cfg.get("phases") or {}).values():
                                if isinstance(cmds, list):
                                    known_checks.extend(str(c) for c in cmds)
                            act = inspect_worker_activity(wdir, configured_checks=known_checks, attempt=live_att)
                            proc_state = act["process"]["state"]
                            live_wait_reason = act["process"]["wait_reason"]
                            if proc_state == "running_check":
                                chk = act["process"]["running_checks"][0]["command"]
                                reason = f"Running test/check for {live_att.get('stage') or stage}/{sub}: {chk}"
                            elif proc_state == "stalled_worker":
                                reason = f"Stalled worker on {live_att.get('stage') or stage}/{sub}: {act['process']['detail']}"
        elif isinstance(live_proc, dict) and live_proc.get("herdr_terminal"):
            reason = f"Running {stage} in Herdr `{live_proc['herdr_terminal']}`"
        else:
            reason = f"Running {stage}"
        out_running = _result("running", reason, outcome="running", next_action=f"runweld stop {tid}")
        if live_wait_reason:
            out_running["wait_reason"] = live_wait_reason
        return out_running

    if queue and run_outcome != "paused":
        return _result(
            "queued", queue[0]["reason"], outcome="queued", next_action=f"runweld task status {tid}",
        )

    # 6. Blocked (not waiting, not running, stopped due to an actual problem)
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
            return _result("blocked", summary, outcome="check_failed", next_action=default_resume_command(tid, stage))

    latest_att = _latest_stage_attempt(attempts, stage)
    if latest_att is not None and latest_att.get("status") == "failed":
        err = str(latest_att.get("error") or "").strip()
        sub = str(latest_att.get("subkey") or latest_att.get("role") or stage)
        reason = f"{stage}/{sub} failed: {err}" if err else f"{stage}/{sub} failed"
        return _result("blocked", reason, outcome="failed", next_action=default_resume_command(tid, stage, step=sub))

    # 7. Idle (active, no live worker, no required human decision, no blocker)
    if run_outcome == "paused":
        return _result("idle", "Coordination paused", outcome="paused", next_action="runweld daemon start")

    if latest_att is not None and latest_att.get("status") == "stopped":
        sub = str(latest_att.get("subkey") or latest_att.get("role") or stage)
        return _result(
            "idle",
            f"Stopped during {stage}; ready to resume",
            outcome="stopped",
            next_action=default_resume_command(tid, stage, step=sub),
        )

    first_any = actions[0] if actions else {}
    reason = str(first_any.get("summary") or f"Idle in {stage}")
    return _result(
        "idle",
        reason,
        outcome="idle",
        checkpoint=first_any.get("checkpoint"),
        next_action=str(
            first_any.get("command")
            or (default_resume_command(tid, stage) if stage in ("build", "review", "judge") else f"runweld next {tid}")
        ),
    )


def active_workers_for_task(
    task_ref: TaskRef,
    attempts: list[dict[str, Any]] | None = None,
    *,
    direct: bool = False,
) -> list[dict[str, Any]]:
    """Return confirmed active workers lazily without hard top-level coupling to `worker.py`."""
    if direct:
        return []
    try:
        from runweld.engine import worker as worker_mod

        fn = getattr(worker_mod, "confirmed_active_workers", None)
        if callable(fn):
            return list(fn(task_ref, attempts=attempts, direct=direct))
    except Exception:
        return []
    return []


def task_dashboard_url(task_ref: TaskRef, *, direct: bool = False) -> str | None:
    """Return the read-only `runweld ui` task URL when the UI daemon is running, else `None`."""
    if direct:
        return None
    try:
        from runweld.state.ui_meta import read_ui_daemon_status

        dstat = read_ui_daemon_status()
        if dstat.get("running") and dstat.get("url"):
            return (
                f"{dstat['url']}/?project={quote(task_ref.project.key, safe='')}"
                f"&task={quote(task_ref.task_id, safe='')}"
            )
    except Exception:
        return None
    return None


def worker_result(task_ref: TaskRef, attempt: dict[str, Any]) -> dict[str, Any]:
    try:
        data = json.loads(attempt.get("result_json") or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    worker_status = "done" if data.get("application_error") else attempt["status"]
    if not data and attempt["role"] == "planner" and attempt["status"] in ("running", "stopped"):
        from runweld.engine.worker import saved_worker_result

        try:
            saved = saved_worker_result(task_ref, attempt, task_ref.worktree)
            if saved and saved[0].ok:
                data = validate_planner_turn(extract_json_object(saved[0].text), stage=attempt["stage"])
                worker_status = "done"
        except (RunweldError, StructuredValidationError):
            pass
    raw_summary = str(attempt.get("summary") or "").strip()
    if raw_summary.startswith("```"):
        raw_summary = ""
    result = {
        "attempt_id": attempt["id"], "stage": attempt["stage"], "subkey": attempt["subkey"],
        "worker_status": worker_status,
        "applied": bool(attempt.get("applied_at")),
        "summary": _redact(task_ref, raw_summary),
        "error": _redact(task_ref, attempt.get("error") or ""),
    }
    for key in ("reply", "settled", "summary", "became", "stage_action", "reason", "question", "application_error"):
        if isinstance(data.get(key), str) and data[key]:
            result[key] = _redact(task_ref, data[key])
    if isinstance(data.get("questions"), list) and data["questions"]:
        result["questions"] = [_redact(task_ref, q) for q in data["questions"] if isinstance(q, str)]
    if data.get("status") == "blocked":
        result["worker_status"] = "blocked"
    if not result["summary"] or result["summary"].lstrip().startswith("```"):
        fallback = summarize_structured_result(data, error=str(attempt.get("error") or ""))[1]
        result["summary"] = _redact(task_ref, fallback) if fallback else (
            result.get("settled") or result.get("became") or result.get("reply", "")
        )
    if attempt["status"] == "done" and result["error"] and not result["applied"]:
        result["application_error"] = result["error"]
    return result


def last_worker_result(task_ref: TaskRef, attempts: list[dict[str, Any]]) -> dict[str, Any] | None:
    for attempt in reversed(attempts):
        if attempt["provider"] != "shell" and attempt["status"] != "running":
            return worker_result(task_ref, attempt)
    return None


def sanitize_attempts_for_status(
    task_ref: TaskRef,
    attempts: list[dict[str, Any]],
    *,
    active_workers: list[dict[str, Any]] | None = None,
    recent_limit: int = 20,
) -> list[dict[str, Any]]:
    """Project all running attempts plus recent attempts into sanitized public diagnostic records."""
    terminals_by_id: dict[int, str | None] = {}
    alive_worker_ids: set[int] = set()
    for worker in active_workers or ():
        aid = worker.get("attempt_id")
        if isinstance(aid, int):
            alive_worker_ids.add(aid)
            terminals_by_id[aid] = worker.get("terminal") if isinstance(worker.get("terminal"), str) else None

    recent = attempts[-recent_limit:] if recent_limit > 0 else []
    selected_by_id: dict[int, dict[str, Any]] = {}
    for att in attempts:
        if att.get("status") == "running":
            selected_by_id[int(att["id"])] = att
    for att in recent:
        selected_by_id[int(att["id"])] = att

    out: list[dict[str, Any]] = []
    for aid in sorted(selected_by_id):
        att = selected_by_id[aid]
        is_running = att.get("status") == "running"
        alive = bool(is_running and (aid in alive_worker_ids or db.attempt_process_alive(att)))
        item: dict[str, Any] = {
            "id": aid,
            "stage": str(att.get("stage") or ""),
            "subkey": str(att.get("subkey") or ""),
            "role": str(att.get("role") or ""),
            "provider": str(att.get("provider") or ""),
            "model": str(att.get("model") or ""),
            "status": str(att.get("status") or ""),
            "started_at": str(att.get("started_at") or ""),
            "ended_at": str(att["ended_at"]) if att.get("ended_at") else None,
            "summary": _redact(task_ref, str(att.get("summary") or "")),
            "error": _redact(task_ref, str(att.get("error") or "")),
            "log_path": str(att.get("log_path") or ""),
            "result_head": str(att.get("result_head") or ""),
            "applied": bool(att.get("applied_at")),
            "applied_at": str(att["applied_at"]) if att.get("applied_at") else None,
            "alive": alive,
            "terminal": terminals_by_id.get(aid) if is_running else None,
        }
        if att.get("effort"):
            item["effort"] = str(att["effort"])
        if (att.get("result_json") or att["role"] == "planner") and att["provider"] != "shell":
            item["worker_result"] = worker_result(task_ref, att)
        out.append(item)
    return out


def task_runtime_diagnostics(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    disp: dict[str, Any],
    attempts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build sanitized runtime/inspection diagnostics reusing canonical status classification."""
    is_active = str(st.get("status") or "active") == "active"
    runtime = read_run_status(task_ref, state=st) if is_active else {}
    inspection = run_inspection(task_ref, st, runtime, attempts=attempts) if is_active else {}
    run_log = run_log_path(task_ref)
    log_path = disp.get("log_path") or (str(run_log) if run_log.is_file() else None)
    diag: dict[str, Any] = {
        "state": str(disp.get("state") or ""),
        "outcome": str(disp.get("outcome") or ""),
        "reason": str(disp.get("reason") or ""),
        "next_action": str(disp.get("next_action") or ""),
        "log_path": str(log_path) if log_path else None,
        "needs_inspection": bool(inspection),
        "inspection": (
            {
                "stage": str(inspection.get("stage") or st.get("stage") or ""),
                "step": str(inspection.get("step") or ""),
                "error": _redact(task_ref, str(inspection.get("error") or "")),
            }
            if inspection
            else None
        ),
        "runtime_outcome": str(runtime["outcome"]) if runtime.get("outcome") else None,
        "runtime_step": str(runtime["step"]) if runtime.get("step") else None,
    }
    if runtime.get("workers_started") is not None:
        diag["workers_started"] = runtime["workers_started"]
    return diag
