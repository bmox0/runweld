"""Autonomous parallel async orchestrator for Runweld tasks (Spec/Plan drafting, Phase DAG, Review, Judge, Land)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from typing import Any, Callable

from runweld.core.machine import (
    active_round_number,
    display_stage_for_state,
    display_stage_label,
)
from runweld.core.models import TaskRef
from runweld.core.structured import extract_json_object
from runweld.engine.attempts import (
    AttemptMixin,
    PostCheckFn,
    StructuredValidator,
    _worktree_git_writable_dirs,
)
from runweld.engine.handoff import (
    _fmt_exec,
    _knowledge_block,
    _sanitize_guide_markdown,
    render_durable_handoff_markdown,
    synthesize_deterministic_handoff,
    write_durable_handoff,
)
from runweld.engine.stages import (
    BaselineStageMixin,
    BuildStageMixin,
    DraftingStageMixin,
    JudgeStageMixin,
    ReviewStageMixin,
)
from runweld.engine.stages.baseline import (
    MAX_BASELINE_PLANNER_REPAIRS,
    format_baseline_planner_repair_prompt,
)
from runweld.engine.stages.build import (
    MAX_AUTO_GRANT_PATHS_PER_PHASE,
    MAX_AUTO_GRANTS_PER_PHASE,
    _infer_commits,
    _is_test_only_path,
    _validate_auto_grant_paths,
)
from runweld.engine.stages.drafting import (
    AUTO_IMPORT_PLAN_PROMPT,
    AUTO_PLAN_PROMPT,
    AUTO_PREP_PROMPT,
    MAX_PROTOTYPE_SPAWNS_PER_TURN,
    MAX_SCOUT_ROUNDS_PER_TURN,
)
from runweld.engine.status import classify_task_status
from runweld.errors import RunweldError
from runweld.runners import DEFAULT_REGISTRY, RunnerRegistry
from runweld.state import db
from runweld.state.repos import resource_slots
from runweld.state.store import effective_task_run, executor_selection, load_state, mutate_state, task_worktree_path
from runweld.workflow.build import start_feedback_round
from runweld.workflow.human_gate import compute_live_human_gate_page_revision
from runweld.workflow.spec_plan import plan_readiness

BusListener = Callable[[dict[str, Any]], None]

__all__ = [
    "AUTO_PLAN_PROMPT",
    "AUTO_PREP_PROMPT",
    "MAX_AUTO_GRANTS_PER_PHASE",
    "MAX_AUTO_GRANT_PATHS_PER_PHASE",
    "MAX_BASELINE_PLANNER_REPAIRS",
    "MAX_PROTOTYPE_SPAWNS_PER_TURN",
    "MAX_SCOUT_ROUNDS_PER_TURN",
    "BusListener",
    "StructuredValidator",
    "PostCheckFn",
    "extract_json_object",
    "_sanitize_guide_markdown",
    "render_durable_handoff_markdown",
    "write_durable_handoff",
    "synthesize_deterministic_handoff",
    "_validate_auto_grant_paths",
    "_is_test_only_path",
    "_infer_commits",
    "_fmt_exec",
    "_knowledge_block",
    "_worktree_git_writable_dirs",
    "TaskOrchestrator",
]


class TaskOrchestrator(
    AttemptMixin,
    BaselineStageMixin,
    DraftingStageMixin,
    BuildStageMixin,
    ReviewStageMixin,
    JudgeStageMixin,
):
    """Drives Runweld tasks asynchronously using pluggable CLI runners and full Inversion of Control."""

    def __init__(
        self,
        *,
        registry: RunnerRegistry | None = None,
        binary_overrides: dict[str, str] | None = None,
        max_parallel_phases: int = 3,
        max_parallel_tasks: int = 2,
        owner_kind: str = "cli",
    ) -> None:
        self.registry = registry or DEFAULT_REGISTRY
        self.binary_overrides = dict(binary_overrides or {})
        self.max_parallel_phases = max(1, int(max_parallel_phases))
        self.max_parallel_tasks = max(1, int(max_parallel_tasks))
        self.owner_kind = owner_kind
        self._listeners: list[BusListener] = []
        self._cancels: dict[str, asyncio.Event] = {}
        self._running: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._paused_dispatch: set[str] = set()
        self._last_errors: dict[str, str] = {}
        self._last_diagnostics: dict[str, dict[str, Any]] = {}
        self._needs_inspection: set[str] = set()
        self._clear_failed_up_to: dict[str, int] = {}
        self._task_sem = asyncio.Semaphore(self.max_parallel_tasks)

    def subscribe(self, fn: BusListener) -> Callable[[], None]:
        self._listeners.append(fn)

        def _unsub() -> None:
            if fn in self._listeners:
                self._listeners.remove(fn)

        return _unsub

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {"type": event_type, "at": datetime.now(timezone.utc).isoformat(), **payload}
        for fn in list(self._listeners):
            try:
                fn(event)
            except Exception:
                continue

    def recover(self, task_pk: int | None = None) -> int:
        return db.mark_running_attempts_stopped(task_pk, reason="previous run exited", check_alive=True)

    def is_running(self, task_uid: str) -> bool:
        t = self._running.get(task_uid)
        return t is not None and not t.done()

    def has_live_process(self, task_ref: TaskRef) -> dict[str, Any] | None:
        st = load_state(task_ref)
        tree = task_worktree_path(task_ref, st)
        return db.has_live_task_process(task_ref.pk, worktree_path=str(tree))

    def stop_task(self, task_uid: str, *, task_pk: int | None = None) -> bool:
        ev = self._cancels.get(task_uid)
        if ev is not None:
            ev.set()
            self._emit("run.stopping", {"task_uid": task_uid})
            return True
        if task_pk is not None and db.stop_external_task_processes(task_pk):
            self._emit("run.stopping", {"task_uid": task_uid})
            self._emit("task.updated", {"task_uid": task_uid})
            return True
        return False

    async def shutdown(self, *, grace: float = 5.0) -> None:
        """Gracefully cancel in-flight tasks and wait for worker process groups to terminate."""
        for uid, ev in list(self._cancels.items()):
            ev.set()
            self._emit("run.stopping", {"task_uid": uid})
        pending = [t for t in list(self._running.values()) if not t.done()]
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=grace)
            except asyncio.TimeoutError:
                for t in pending:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

    def _extract_json_object(self, text: str) -> dict[str, Any] | None:
        return extract_json_object(text)

    async def drive_baseline(
        self,
        task_ref: TaskRef,
        *,
        cancel_event: asyncio.Event | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Run baseline preflight on the clean task base revision without drafting or advancing stages."""
        return await self.drive_task(
            task_ref,
            cancel_event=cancel_event,
            baseline_only=True,
            request_id=request_id,
        )

    async def drive_task(
        self,
        task_ref: TaskRef,
        *,
        cancel_event: asyncio.Event | None = None,
        grant_round: bool = False,
        owner_comment: str | None = None,
        round_decision: dict[str, Any] | None = None,
        clear_blocker: bool = False,
        prep: bool = False,
        message: str | None = None,
        baseline_only: bool = False,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Drive a task autonomously across the full lifecycle until the next human gate, stop, or completion.

        Handles:
        - `clarify` / `prototype` (plain `run`) -> returns routed waiting_human without spawning an LLM
        - `clarify` / `prototype` (with `prep=True` or `message`) -> reactive hot Planner + Scouts + Prototyper loop
        - `plan` (pending/uncompiled or with `message`) -> reactive hot Planner drafting -> pause at Iron Gate #1
        - `build` -> `review` -> `judge` -> `land` -> pause at Iron Gate #2 (`human-gate`, or judge question / blocker)
        """
        from runweld.engine.status import (
            _redact,
            acknowledged_failed_attempt_ids,
            acknowledged_legacy_attempt_ids,
            inspection_command,
            pending_run_inspection,
            read_run_status_record,
            record_run_failure,
            record_run_waiting,
            run_log_path,
            run_step_checkpoint,
            write_run_status,
        )
        from runweld.engine.supervisor import has_unresolved_hc_worker, recover_unlaunched_agents, require_hc
        from runweld.engine.task_terminal import append_task_timeline, close_task_terminal
        from runweld.engine.worker import worker_result_path

        uid = task_ref.full_id
        current = asyncio.current_task()
        existing = self._running.get(uid)
        if existing is not None and existing is not current and not existing.done():
            return {"ok": False, "outcome": "already_running", "task_uid": uid}

        prep_message = message.strip() if isinstance(message, str) and message.strip() else None
        prep_requested = bool(prep or prep_message)
        eff_request_id = (request_id or os.environ.get("RUNWELD_SUPERVISOR_REQUEST") or "").strip() or None
        st0 = load_state(task_ref)
        recover_unlaunched_agents(task_ref.pk)
        if st0["status"] == "active" and baseline_only and st0["stage"] not in ("plan", "spec"):
            raise RunweldError(
                "invalid-baseline-stage",
                f"baseline preflight can only run in stage `plan` (current stage: `{st0['stage']}`)",
                f"inspect `runweld next {task_ref.task_id}` for the current stage",
            )
        if st0["status"] == "active" and prep_requested and st0["stage"] not in ("clarify", "prototype", "plan", "spec"):
            raise RunweldError(
                "invalid-prep-stage",
                f"--prep/--message is only valid during preparation stages (current stage: `{st0['stage']}`)",
                f"run `runweld run {task_ref.task_id}` without --prep/--message or inspect `runweld next {task_ref.task_id}`",
            )
        if st0["status"] == "active" and (
            st0["stage"] in ("spec", "plan", "build", "review", "judge")
            or (st0["stage"] in ("clarify", "prototype") and prep_requested)
        ):
            run_cfg, _, _ = effective_task_run(task_ref.task_dir, st0)
            if executor_selection(st0, run_cfg)["state"] == "selected":
                needs_hc = True
                if baseline_only:
                    from runweld.workflow.baseline import evaluate_task_baseline

                    bl_eval0 = evaluate_task_baseline(st0, run_cfg, probe_tools=True)
                    needs_hc = any(
                        s["needs_run"] and s["executor"] == "verifier" for s in bl_eval0.get("steps") or []
                    )
                if needs_hc:
                    require_hc(allow_autostart=not has_unresolved_hc_worker(task_ref))
        pending_clear = bool(clear_blocker)
        with db.transaction():
            st0 = load_state(task_ref)
            tree0 = task_worktree_path(task_ref, st0)
            previous_lease = db.get_task_lease(task_ref.pk)
            acquired, holder = db.acquire_task_lease(
                task_ref.pk,
                owner_pid=os.getpid(),
                owner_kind=self.owner_kind,
                worktree_path=str(tree0),
                owner_start_token=db.process_start_token(os.getpid()),
            )
            if acquired:
                previous = read_run_status_record(task_ref)
                previous_attempts = db.list_attempts(task_ref.pk)
                inspection = pending_run_inspection(task_ref, st0, previous, previous_attempts, previous_lease)
                if inspection and pending_clear and not any(
                    a["status"] == "running" and db.attempt_process_alive(a) for a in previous_attempts
                ):
                    acknowledged = acknowledged_legacy_attempt_ids(previous)
                    acknowledged_failed = acknowledged_failed_attempt_ids(previous)
                    write_run_status(task_ref, {
                        "outcome": "idle", "inspection": {},
                        "inspection_ack": {
                            **inspection, "history_revision": len(st0.get("history") or []),
                            "legacy_attempt_ids": sorted(acknowledged | set(inspection["legacy_attempt_ids"])),
                            **({"failed_attempt_ids": sorted(acknowledged_failed)} if acknowledged_failed else {}),
                        },
                    }, state=st0)
                    inspection = {}
                    pending_clear = False
                    previous = {}
                elif inspection:
                    # The lease replacement can erase the only trace of a legacy run.
                    write_run_status(task_ref, {
                        "outcome": "failed", "inspection": inspection, "step": inspection["step"],
                        "error": inspection["error"], "next_action": inspection_command(task_ref),
                    }, state=st0)
        if not acquired:
            if current is not None and self._running.get(uid) is current:
                self._running.pop(uid, None)
            return {"ok": False, "outcome": "already_running", "task_uid": uid, "holder": holder}

        if current is not None:
            self._running[uid] = current
        cancel = cancel_event or asyncio.Event()
        self._cancels[uid] = cancel
        self._last_errors.pop(uid, None)
        self._last_diagnostics.pop(uid, None)
        self._needs_inspection.discard(uid)
        self._emit("run.started", {"task_uid": uid, "task_id": task_ref.task_id})
        rn0 = active_round_number(st0)
        disp0 = display_stage_for_state(st0)
        start_ev: dict[str, Any] = {
            "kind": "run.started",
            "stage": st0["stage"],
            "display_stage": disp0,
            "msg": f"Starting {display_stage_label(disp0)}",
        }
        if rn0 is not None:
            start_ev["round"] = rn0
        append_task_timeline(task_ref, start_ev)
        outcome = "waiting_human"
        error = ""
        last_turn: dict[str, Any] | None = None
        last_baseline: dict[str, Any] | None = None
        commented_grant = owner_comment is not None or round_decision is not None
        pending_grant = bool(grant_round) and not commented_grant
        stage = st0["stage"]
        step_name = stage
        step_state = st0
        last_attempt_id = previous_attempts[-1]["id"] if previous_attempts else 0
        if clear_blocker and last_attempt_id > 0:
            self._clear_failed_up_to[uid] = last_attempt_id
        else:
            self._clear_failed_up_to.pop(uid, None)
        identity = {"pid": os.getpid(), "token": holder["owner_start_token"]}
        failure: dict[str, Any] = {}
        review_needs_inspection = False
        first_step = True

        def start_step(label: str, st: dict[str, Any]) -> None:
            nonlocal step_name, step_state, last_attempt_id, first_step
            with self._dispatch_permit(task_ref):
                step_name = label
                step_state = st
                if (first_step and previous.get("outcome") == "running" and previous.get("step") == label
                    and previous.get("stage") == st["stage"]
                ):
                    last_attempt_id = previous.get("prior_attempt_id", last_attempt_id)
                else:
                    attempts = db.list_attempts(task_ref.pk)
                    last_attempt_id = attempts[-1]["id"] if attempts else 0
                first_step = False
                write_run_status(task_ref, {
                    "outcome": "running", "step": label, "prior_attempt_id": last_attempt_id, **identity,
                }, state=st)
                rn = active_round_number(st)
                disp = display_stage_for_state(st)
                if rn is not None:
                    tl_step = f"Round {rn} ({label})"
                    step_ev: dict[str, Any] = {
                        "kind": "stage.changed",
                        "stage": st["stage"],
                        "display_stage": disp,
                        "round": rn,
                        "step": tl_step,
                        "msg": f"Stage: {tl_step}",
                    }
                else:
                    step_ev = {
                        "kind": "stage.changed",
                        "stage": st["stage"],
                        "display_stage": disp,
                        "step": label,
                        "msg": f"Stage: {label}",
                    }
                append_task_timeline(task_ref, step_ev)

        def pending_assignment() -> bool:
            stages = ("review", "judge") if stage == "review" else (stage,)
            recover_stopped = getattr(db, "can_recover_stopped_result", lambda _attempt: False)
            return any(
                att["stage"] in stages and not att.get("applied_at") and (
                    (att["status"] in ("running", "done")
                     and (att.get("assignment_json") or att["subkey"].startswith("check-v11-")))
                    or (att["status"] == "stopped" and recover_stopped(att)
                        and worker_result_path(task_ref, att["id"]).is_file())
                )
                for att in previous_attempts
            )

        try:
            if inspection:
                step_name = inspection["step"]
                raise RunweldError("uncertain-run", inspection["error"])

            self.recover(task_ref.pk)
            self._recover_planner_drafts(task_ref, st0, previous_attempts)
            async with self._task_sem:
                if commented_grant and not cancel.is_set():
                    if owner_comment is None or round_decision is None or not eff_request_id:
                        raise RunweldError("invalid-request", "the owner comment has no authorized round decision")
                    with self._dispatch_permit(task_ref):
                        start_feedback_round(task_ref, decision=round_decision, owner_comment=owner_comment,
                                             request_id=eff_request_id)
                    pending_clear = False
                while not cancel.is_set():
                    st = load_state(task_ref)
                    if st["status"] != "active":
                        outcome = st["status"]
                        break
                    stage = st["stage"]

                    if stage in ("clarify", "prototype"):
                        if not prep_requested:
                            outcome = "waiting_human"
                            break
                        start_step(f"prep ({stage})", st)
                        last_turn = await self._drive_prep_step(
                            task_ref,
                            user_text=prep_message,
                            prep=bool(prep),
                            request_id=eff_request_id,
                            cancel_event=cancel,
                        )
                        if last_turn.get("stopped") or cancel.is_set():
                            outcome = "stopped"
                        elif not last_turn.get("ok"):
                            outcome = "failed"
                            error = str(last_turn.get("error") or f"{stage} preparation failed")
                        else:
                            outcome = "waiting_human"
                        break

                    if baseline_only:
                        if stage not in ("plan", "spec"):
                            raise RunweldError(
                                "invalid-baseline-stage",
                                f"baseline preflight can only run in stage `plan` (current stage: `{stage}`)",
                            )
                        start_step("baseline preflight", st)
                        bl_res = await self._run_baseline_preflight(task_ref, cancel_event=cancel)
                        last_baseline = bl_res.get("baseline")
                        if bl_res.get("stopped") or cancel.is_set():
                            outcome = "stopped"
                        else:
                            if bl_res["outcome"] != "passed":
                                self._notify_baseline_failure(task_ref, bl_res["baseline"], repairs_exhausted=False)
                            outcome = "waiting_human"
                        break

                    if stage in ("plan", "spec"):
                        ps_now = self._planner_session(st)
                        completed_req = bool(eff_request_id and ps_now.get("last_completed_request_id") == eff_request_id)
                        readiness = plan_readiness(task_ref.task_dir, st) if stage == "plan" else None
                        has_plan_qs = bool(readiness and readiness["open_questions"])
                        is_internal_repair = False
                        if stage == "plan" and not pending_assignment() and (not prep_message or completed_req):
                            if (readiness and readiness["ready_for_approval"]) or (has_plan_qs and not prep):
                                outcome = "waiting_human"
                                break
                            # Plan is already compiled and contract-valid, but baseline is pending/stale/failed:
                            # run selective baseline preflight directly (routing config_error back to hot Planner).
                            if (
                                readiness is not None
                                and readiness["technically_valid"]
                                and not readiness["contract_problems"]
                                and not readiness["imported_pending"]
                                and st["plan"].get("ready_for_approval") is not False
                                and readiness["baseline"]["blocks_approval"]
                            ):
                                start_step("baseline preflight", st)
                                bl_res = await self._run_baseline_preflight(task_ref, cancel_event=cancel)
                                last_baseline = bl_res.get("baseline")
                                if bl_res.get("stopped") or cancel.is_set():
                                    outcome = "stopped"
                                    break
                                if bl_res["outcome"] == "passed":
                                    outcome = "waiting_human"
                                    break
                                if bl_res["outcome"] == "config_error":
                                    st_bl = load_state(task_ref)
                                    repairs = int((st_bl["plan"].get("baseline") or {}).get("repair_attempts") or 0)
                                    if repairs < MAX_BASELINE_PLANNER_REPAIRS:
                                        with mutate_state(task_ref) as mst:
                                            bl_obj = mst["plan"].get("baseline")
                                            if isinstance(bl_obj, dict):
                                                bl_obj["repair_attempts"] = repairs + 1
                                        prep_message = format_baseline_planner_repair_prompt(
                                            task_ref, bl_res["config_error_steps"]
                                        )
                                        is_internal_repair = True
                                    else:
                                        self._notify_baseline_failure(
                                            task_ref, bl_res["baseline"], repairs_exhausted=True
                                        )
                                        outcome = "waiting_human"
                                        break
                                else:
                                    self._notify_baseline_failure(
                                        task_ref, bl_res["baseline"], repairs_exhausted=False
                                    )
                                    outcome = "waiting_human"
                                    break
                        imp = (st.get("plan") or {}).get("imported")
                        default_plan_prompt = (
                            AUTO_IMPORT_PLAN_PROMPT
                            if (stage == "plan" and isinstance(imp, dict) and not imp.get("processed"))
                            else AUTO_PLAN_PROMPT
                        )
                        start_step("plan draft", st)
                        last_turn = await self._drive_prep_step(
                            task_ref,
                            user_text=prep_message or default_plan_prompt,
                            prep=bool(prep),
                            stage="plan",
                            request_id=eff_request_id,
                            cancel_event=cancel,
                            internal_prompt=is_internal_repair,
                        )
                        if last_turn.get("baseline") is not None:
                            last_baseline = last_turn["baseline"]
                        if last_turn.get("stopped") or cancel.is_set():
                            outcome = "stopped"
                        elif not last_turn.get("ok"):
                            outcome = "failed"
                            error = str(last_turn.get("error") or "plan drafting failed")
                        else:
                            outcome = "waiting_human"
                        break

                    if stage in ("human-gate", "finish"):
                        outcome = "waiting_human"
                        break

                    if stage in ("build", "review", "judge"):
                        with self._dispatch_permit(task_ref):
                            blocker = self._resolve_blocker_before_run(
                                task_ref,
                                grant_round=pending_grant,
                                clear_blocker=pending_clear,
                            )
                        pending_grant = False
                        pending_clear = False
                        if blocker is not None:
                            outcome = "waiting_human"
                            break
                        st = load_state(task_ref)
                        if st["stage"] != stage:
                            continue

                    start_step(stage, st)
                    if stage == "build":
                        step = await self._drive_build_step(task_ref, st, cancel)
                    elif stage == "review":
                        step = await self._drive_review_step(task_ref, st, cancel)
                    elif stage == "judge":
                        step = await self._drive_judge_step(task_ref, st, cancel)
                    else:
                        outcome = "waiting_human"
                        break

                    if step == "continue":
                        continue
                    outcome = step
                    if step == "failed" and not error:
                        error = self._last_errors.pop(uid, "")
                    break
                else:
                    outcome = "stopped"
        except asyncio.CancelledError:
            outcome = "stopped"
        except RunweldError as exc:
            if exc.code == "executor-selection-required":
                outcome = "waiting_human"
            else:
                outcome = "failed"
                error = exc.message
                review_needs_inspection = exc.code in (
                    "review-recovery-blocked",
                    "attempt-recovery-blocked",
                    "worker-stalled",
                    "worker-inactive",
                    "worker-check-running",
                    "worker-uncertain",
                )
        except Exception as exc:
            outcome = "failed"
            error = str(exc) or type(exc).__name__
        finally:
            try:
                if outcome == "stopped" and uid in self._paused_dispatch and not cancel.is_set():
                    outcome = "paused"
                final_st = load_state(task_ref)
                if outcome == "failed":
                    atts = db.list_attempts(task_ref.pk)
                    attempted = [a for a in atts if a["id"] > last_attempt_id]
                    evidence = next((a for a in reversed(attempted) if a["status"] in ("failed", "running")), None)
                    if evidence is None and attempted:
                        evidence = attempted[-1]
                    if evidence is not None:
                        prefix = "apply " if evidence["status"] == "done" else ""
                        step_name = f"{prefix}{evidence['stage']}/{evidence['subkey'] or evidence['role']}"
                        error = error or evidence.get("error") or "Attempt outcome is unresolved"
                        if evidence.get("log_path"):
                            error = f"{error.rstrip('.')}. Attempt #{evidence['id']} log: {evidence['log_path']}"
                    failure_state = run_step_checkpoint(step_state, final_st, attempt_stage=evidence["stage"] if evidence else None)
                    failed_needs_inspection = review_needs_inspection or (uid in self._needs_inspection)
                    self._needs_inspection.discard(uid)
                    if (
                        not failed_needs_inspection
                        and evidence is not None
                        and evidence["status"] == "failed"
                        and evidence.get("assignment_json")
                    ):
                        try:
                            ev_meta = json.loads(evidence["assignment_json"])
                        except ValueError:
                            ev_meta = {}
                        ev_schema = ev_meta.get("schema") if isinstance(ev_meta, dict) else None
                        if ev_schema and ev_schema not in ("planner_turn", "scout", "prototyper"):
                            failed_needs_inspection = True
                    failure_diag = self._last_diagnostics.pop(uid, None)
                    if failure_diag is None:
                        diag_att = evidence or next(
                            (
                                a for a in reversed(atts)
                                if a.get("stage") == failure_state.get("stage")
                                and a.get("assignment_json")
                                and not a.get("applied_at")
                            ),
                            None,
                        )
                        if diag_att is not None and diag_att.get("assignment_json"):
                            try:
                                from runweld.engine.recovery import inspect_attempt_recovery

                                failure_diag = inspect_attempt_recovery(
                                    task_ref,
                                    failure_state,
                                    diag_att,
                                    error_message=error,
                                )
                            except Exception:
                                failure_diag = None
                    failure = record_run_failure(
                        task_ref, step_name, error, state=failure_state, workers_started=len(attempted),
                        needs_inspection=failed_needs_inspection,
                        diagnostics=failure_diag,
                    )
                elif outcome == "paused":
                    write_run_status(task_ref, {"outcome": outcome, "step": step_name, **identity}, state=final_st)
                elif outcome == "waiting_human":
                    record_run_waiting(task_ref, step_name)
                else:
                    status_state = run_step_checkpoint(step_state, final_st) if outcome == "stopped" else final_st
                    write_run_status(task_ref, {"outcome": outcome, "step": step_name}, state=status_state)
            finally:
                self._clear_failed_up_to.pop(uid, None)
                self._paused_dispatch.discard(uid)
                self._cancels.pop(uid, None)
                if current is None or self._running.get(uid) is current:
                    self._running.pop(uid, None)
                db.release_task_lease(task_ref.pk, owner_pid=os.getpid())
                if outcome != "paused":
                    resource_slots.withdraw(task_ref.pk, request_id=eff_request_id or "")

        final_st = load_state(task_ref)
        from runweld.engine.next_router import _route_task

        try:
            routed = _route_task(task_ref, final_st)
        except (RunweldError, OSError, KeyError, UnicodeError):
            routed = {"actions": []}
        display = classify_task_status(task_ref, final_st, routed=routed, live_process=False)
        revision = last_turn.get("revision") if isinstance(last_turn, dict) else None
        final_plan_readiness = plan_readiness(task_ref.task_dir, final_st) if final_st["stage"] == "plan" else None
        if not revision and final_plan_readiness is not None:
            revision = final_plan_readiness["revision"]
        elif not revision and final_st["stage"] == "human-gate":
            page = (final_st.get("human_gate") or {}).get("page")
            if isinstance(page, dict):
                revision, _drifted = compute_live_human_gate_page_revision(task_ref.task_dir, page)

        redacted_actions = [
            {**a, "summary": _redact(task_ref, str(a["summary"]))} if isinstance(a, dict) and a.get("summary") else a
            for a in (routed.get("actions") or [])
        ]
        result: dict[str, Any] = {
            "ok": outcome in ("waiting_human", "merged", "completed"),
            "outcome": outcome,
            "state": display["state"],
            "reason": _redact(task_ref, str(display["reason"] or "")),
            "checkpoint": display["checkpoint"],
            "next_action": _redact(task_ref, str(display["next_action"] or "")),
            "actions": redacted_actions,
            "task_uid": uid,
            "task_id": task_ref.task_id,
            "stage": final_st["stage"],
            "status": final_st["status"],
            "error": failure.get("error"),
            "log_path": str(run_log_path(task_ref)),
        }
        if outcome == "failed":
            if failure.get("workers_started") is not None:
                result["workers_started"] = failure["workers_started"]
            if failure.get("diagnostics") is not None:
                result["diagnostics"] = failure["diagnostics"]
            if failure.get("wait_reason"):
                result["wait_reason"] = failure["wait_reason"]
            if failure.get("owner_options"):
                result["owner_options"] = failure["owner_options"]
        if revision:
            result["revision"] = revision
        if isinstance(last_turn, dict):
            if last_turn.get("reply"):
                result["reply"] = _redact(task_ref, str(last_turn["reply"]))
            if last_turn.get("questions"):
                result["questions"] = [_redact(task_ref, str(q)) for q in last_turn["questions"]]
            if last_turn.get("question_items"):
                redacted_qitems: list[dict[str, Any]] = []
                for qi in last_turn["question_items"]:
                    if isinstance(qi, dict):
                        redacted_qitems.append({
                            "question": _redact(task_ref, str(qi.get("question") or "")),
                            "context": _redact(task_ref, str(qi["context"])) if qi.get("context") is not None else None,
                            "options": [_redact(task_ref, str(o)) for o in (qi.get("options") or [])],
                        })
                result["question_items"] = redacted_qitems
            if last_turn.get("scout_reports"):
                redacted_scouts: list[dict[str, Any]] = []
                for sr in last_turn["scout_reports"]:
                    if isinstance(sr, dict):
                        redacted_scouts.append({
                            **sr,
                            "focus": _redact(task_ref, str(sr.get("focus") or "")),
                            "summary": _redact(task_ref, str(sr.get("summary") or "")),
                            "findings": [_redact(task_ref, str(f)) for f in (sr.get("findings") or [])],
                            "risks": [_redact(task_ref, str(r)) for r in (sr.get("risks") or [])],
                        })
                result["scout_reports"] = redacted_scouts
            if last_turn.get("prototype_artifact"):
                result["prototype_artifact"] = last_turn["prototype_artifact"]
            result["ready_for_approval"] = bool(last_turn.get("ready_for_approval"))
        elif final_plan_readiness is not None:
            result["ready_for_approval"] = bool(final_plan_readiness["ready_for_approval"])
            if final_plan_readiness["open_questions"]:
                result["questions"] = [_redact(task_ref, str(q)) for q in final_plan_readiness["open_questions"]]
        if last_baseline is not None:
            result["baseline"] = last_baseline
        elif final_plan_readiness is not None and final_plan_readiness.get("baseline") is not None:
            result["baseline"] = final_plan_readiness["baseline"]
        self._emit("run.finished", result)
        self._emit("task.updated", {"task_uid": uid, "task_id": task_ref.task_id})
        if outcome != "paused":
            state_map = {
                "merged": ("done", ""),
                "completed": ("done", ""),
                "waiting_human": ("blocked", "question"),
                "failed": ("error", ""),
                "stopped": ("idle", ""),
            }
            final_state, final_kind = state_map.get(outcome, ("idle", ""))
            final_msg = str(result.get("error") or result.get("reason") or outcome)
            rn_fin = active_round_number(final_st)
            timeline_event: dict[str, Any] = {
                "kind": "run.finished",
                "outcome": outcome,
                "stage": final_st["stage"],
                "display_stage": display_stage_for_state(final_st),
                "state": final_state,
                "msg": final_msg,
            }
            if rn_fin is not None:
                timeline_event["round"] = rn_fin
            if outcome == "failed" and failure.get("workers_started") is not None:
                timeline_event["workers_started"] = failure["workers_started"]
            append_task_timeline(task_ref, timeline_event)
            try:
                close_task_terminal(
                    task_ref,
                    final_state=final_state,
                    final_msg=final_msg,
                    final_kind=final_kind,
                )
            except Exception:
                pass
        return result

    def start_background(self, task_ref: TaskRef) -> asyncio.Task[dict[str, Any]]:
        uid = task_ref.full_id
        existing = self._running.get(uid)
        if existing is not None and not existing.done():
            return existing
        task = asyncio.create_task(self.drive_task(task_ref))
        self._running[uid] = task
        return task
