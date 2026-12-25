"""Progressive-disclosure `runweld next` router."""

from __future__ import annotations

from typing import Any

from runweld.core.io import read_task_text, sha256_text
from runweld.core.machine import has_open_questions
from runweld.core.models import TaskRef
from runweld.core.schema import NAMED_AGENT_ROLES, effective_task_title, resolve_role_executor, validate_run_executors
from runweld.core.skills import discover_skills
from runweld.engine.status import (
    active_workers_for_task, classify_task_status, last_worker_result, resource_counts, task_dashboard_url,
)
from runweld.errors import RunweldError
from runweld.factory.config import load_effective_project_config, load_project_knowledge, read_factory_config
from runweld.git_ops.verify import (
    has_head_commit,
    head_sha,
    project_root,
    tree_id,
)
from runweld.guides.loader import read_guide_file
from runweld.state import db
from runweld.state.repos.resource_slots import slot_snapshot
from runweld.state.store import (
    TASK_RUN_FILENAME,
    effective_task_run,
    executor_selection,
    infer_task_from_cwd,
    list_project_tasks,
    load_state,
    resolve_project_ref,
    resolve_task_ref,
    task_worktree_path,
)
from runweld.workflow.build import (
    _open_round,
    open_human_notes,
    round_human_notes,
)
from runweld.workflow.human_gate import compute_live_human_gate_page_revision
from runweld.workflow.judge import _current_land_backup, landing_record_matches
from runweld.core.fault_classifier import REVIEW_CHECK_BLOCKER_REASONS
from runweld.workflow.review import (
    _open_fix,
    _review_assignment,
    blocking_check_failures,
    checks_satisfied,
    current_verify_results,
    inspect_check_integrity,
    known_baseline_check_failures,
    missing_verify_cases,
    review_coverage_satisfied,
    review_routing_analysis,
    should_skip_empty_diff_review,
)
from runweld.workflow.spec_plan import _is_placeholder_plan, plan_readiness


def _act(kind: str, summary: str, *, command: str | None = None, role: str | None = None, checkpoint: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {"kind": kind, "summary": summary}
    if command:
        item["command"] = command
    if role:
        item["role"] = role
    if checkpoint:
        item["checkpoint"] = checkpoint
    return item


def _fmt_exec(ec: dict[str, Any] | None) -> str:
    if not isinstance(ec, dict):
        return "-"
    parts = [str(ec.get("provider") or "-"), str(ec.get("model") or "-")]
    if ec.get("effort"):
        parts.append(str(ec["effort"]))
    return " / ".join(parts)


def _executor_selection_action(
    task_ref: TaskRef, run_cfg: dict[str, Any], selection: dict[str, Any],
) -> dict[str, Any]:
    scope = f"{task_ref.task_id} -p {task_ref.project.key}"
    if selection["assignments"]:
        command = f"runweld task config select {scope} --revision {selection['revision']}"
        return _act("ask", "Review and accept the changed executor assignments before dispatch",
                    command=command, checkpoint="executor-selection")

    try:
        profiles = (read_factory_config(task_ref.project.factory, required=False) or {}).get("profiles", {})
    except (RunweldError, UnicodeError):
        profiles = {}
        selection["catalog_error"] = "Fix factory.toml to read the executor preset catalog"
    options = []
    for name, tiers in sorted(profiles.items()):
        cfg = {**run_cfg, "profile": name, "tiers": tiers}
        problems = validate_run_executors(cfg)
        candidate = executor_selection({}, cfg) if not problems else None
        assignments = candidate["assignments"] if candidate else []
        providers = {row["provider"] for row in [*tiers.values(), *assignments]}
        options.append({
            "profile": name,
            "tiers": tiers,
            "assignments": assignments,
            "provider": next(iter(providers)) if len(providers) == 1 and not problems else None,
            "problems": problems,
            "command": f"runweld profile use {name} {scope} --revision {candidate['revision']}" if candidate else None,
        })
    selection["options"] = options
    if any(option["command"] for option in options):
        summary = (
            "Choose an executor preset before dispatch. Use the sole preset whose assignments all match the chat's "
            "known provider, or ask once for a choice"
        )
    else:
        summary = selection.get("catalog_error") or "Define a factory preset or edit the task's Primary and Secondary executors"
    return _act("ask", summary, command=f"runweld next {scope}", checkpoint="executor-selection")


def _max_auto_rounds_actions(tid: str, blocker: dict[str, Any]) -> list[dict[str, Any]]:
    question = str(blocker.get("question") or "Auto-round cap reached; choose whether to run another round or ship as-is")
    return [
        _act(
            "ask",
            f"Auto-round cap reached: {question} — grant one more round & resume",
            command=f"runweld run {tid} --grant-round",
            checkpoint="max-auto-rounds",
        ),
        _act(
            "ask",
            "Or continue to manual review after landing the checked commit",
            command=f'runweld judge verdict pass {tid} --report "Human override after auto-round cap"',
            checkpoint="max-auto-rounds",
        ),
    ]


def _build_durable_context(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    direct: bool = False,
    plan_revision: str | None = None,
    plan_state: dict[str, Any] | None = None,
    human_gate_revision: str | None = None,
    live_proc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tdir = task_ref.task_dir
    handoff_file = tdir / "handoff.md"
    handoff_path: str | None = str(handoff_file) if handoff_file.is_file() else None
    handoff_md: str | None = None
    if handoff_path:
        try:
            handoff_md = read_task_text(handoff_file, direct=direct)
        except (RunweldError, OSError, UnicodeError):
            handoff_md = None

    active_workers = active_workers_for_task(task_ref, direct=direct)

    herdr_terminal: str | None = None
    if isinstance(live_proc, dict) and live_proc.get("herdr_terminal"):
        herdr_terminal = str(live_proc["herdr_terminal"])
    else:
        for w in active_workers:
            if w.get("terminal"):
                herdr_terminal = str(w["terminal"])
                break

    dashboard_url = task_dashboard_url(task_ref, direct=direct)

    return {
        "discovery": st.get("discovery") or {},
        "decisions": st.get("decisions") or [],
        "notes": st.get("notes") or [],
        "handoff_path": handoff_path,
        "handoff_md": handoff_md,
        "handoff_summary": (st.get("handoff") or {}).get("summary"),
        "plan_revision": plan_revision,
        "plan_readiness": plan_state["state"] if isinstance(plan_state, dict) else None,
        "plan_ready_for_approval": bool(plan_state["ready_for_approval"]) if isinstance(plan_state, dict) else None,
        "plan_baseline": plan_state.get("baseline") if isinstance(plan_state, dict) else None,
        "plan_questions": list((st.get("plan") or {}).get("questions") or []),
        "plan_qa": list((st.get("plan") or {}).get("qa") or []),
        "human_gate_revision": human_gate_revision,
        "herdr_terminal": herdr_terminal,
        "active_workers": active_workers,
        "dashboard_url": dashboard_url,
    }


def _route_task(
    task_ref: TaskRef, st: dict[str, Any], *, direct: bool = False, slots: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tdir = task_ref.task_dir
    tree = task_worktree_path(task_ref, st)
    tid = st["id"]
    title = effective_task_title(st)
    goal = st.get("goal", "")
    stage = st["stage"]
    status = st["status"]
    if slots is None:
        slots = slot_snapshot()
    actions: list[dict[str, Any]] = []
    guide_ref: str | None = None
    run_error: str | None = None
    review_head: str | None = None
    try:
        eff_run, _run_src, _run_drifted = effective_task_run(tdir, st, direct=direct)
    except RunweldError as exc:
        eff_run = {}
        run_error = exc.message
    exec_summary = {role: _fmt_exec(resolve_role_executor(eff_run, role)) for role in NAMED_AGENT_ROLES}
    knowledge = load_project_knowledge(task_ref.project)

    live_proc: dict[str, Any] | None = None
    if status == "active":
        try:
            live_proc = db.has_live_task_process(task_ref.pk, worktree_path=str(tree))
        except Exception:
            live_proc = None

    plan_state: dict[str, Any] | None = None
    plan_revision: str | None = None
    if status == "active" and stage in ("plan", "spec"):
        try:
            plan_state = plan_readiness(tdir, st, direct=direct)
            plan_revision = plan_state["revision"]
        except Exception:
            plan_state = None
            plan_revision = None

    human_gate_revision: str | None = None
    if status == "active" and stage == "human-gate":
        hg_page = (st.get("human_gate") or {}).get("page")
        if isinstance(hg_page, dict):
            try:
                human_gate_revision, _drifted = compute_live_human_gate_page_revision(tdir, hg_page, direct=direct)
            except Exception:
                human_gate_revision = None

    context = _build_durable_context(
        task_ref,
        st,
        direct=direct,
        plan_revision=plan_revision,
        plan_state=plan_state,
        human_gate_revision=human_gate_revision,
        live_proc=live_proc,
    )
    run_skills = eff_run.get("skills") if not run_error else (st.get("run") or {}).get("skills")
    context["skills"] = list(run_skills or [])
    if status == "active" and stage in ("clarify", "prototype", "plan"):
        context["available_skills"] = discover_skills(tree)
    ts = db.task_activity_timestamps([task_ref.pk]).get(task_ref.pk, {})
    created_at = ts.get("created_at") or str(st.get("created_at") or "")
    updated_at = ts.get("updated_at") or created_at
    last_activity_at = ts.get("last_activity_at") or updated_at

    # Terminal / cleanup states
    if status == "merged":
        pending = (st.get("finish") or {}).get("cleanup_pending") or []
        if pending:
            actions.append(_act("run", f"Remove leftover ignored files ({', '.join(pending)}) and finish cleanup", command=f"runweld finish cleanup {tid}"))
        display = classify_task_status(task_ref, st, routed={"actions": actions}, live_process=False, direct=direct, slots=slots)
        return {
            "scope": "task",
            "project": task_ref.project.key,
            "id": tid,
            "title": title,
            "goal": goal,
            "status": status,
            "state": display["state"],
            "display_status": display,
            "resources": resource_counts(slots),
            "stage": stage,
            "created_at": created_at,
            "updated_at": updated_at,
            "last_activity_at": last_activity_at,
            "task_dir": str(tdir),
            "worktree": str(tree),
            "branch": st["branch"],
            "executors": exec_summary,
            "actions": actions,
            "guide": None,
            "knowledge": knowledge,
            "context": context,
        }
    if status in ("completed", "cancelled"):
        display = classify_task_status(task_ref, st, routed={"actions": []}, live_process=False, direct=direct, slots=slots)
        return {
            "scope": "task",
            "project": task_ref.project.key,
            "id": tid,
            "title": title,
            "goal": goal,
            "status": status,
            "state": display["state"],
            "display_status": display,
            "resources": resource_counts(slots),
            "stage": stage,
            "created_at": created_at,
            "updated_at": updated_at,
            "last_activity_at": last_activity_at,
            "task_dir": str(tdir),
            "worktree": str(tree),
            "branch": st["branch"],
            "executors": exec_summary,
            "actions": [],
            "guide": None,
            "knowledge": knowledge,
            "context": context,
        }

    # Stage 1: clarify (feature or bug — native-agent led, engine routed)
    if stage == "clarify":
        if st["bug"]:
            b = st["discovery"]["bug"]
            guide_ref = "workflow/bug/GUIDE.md"
            if b["status"] == "pending":
                actions.append(_act("work", "Read the bug reproduction guide", command="runweld clarify bug guide", role="coordinator"))
                actions.append(_act("run", "Start bug reproduction on base commit", command=f"runweld clarify bug start {tid}"))
                actions.append(_act("run", "Or drive bug investigation via reactive Planner + Scouts", command=f"runweld run {tid} --prep --detach"))
            else:
                b_open = has_open_questions(b)
                if b_open:
                    actions.append(
                        _act(
                            "ask",
                            f"Resolve open bug question(s): {'; '.join(b_open)}",
                            command=f'runweld clarify bug save {tid} --clear-questions --answer "<answer>" --result "..."',
                            checkpoint="clarify-bug",
                        )
                    )
                actions.append(_act("run", "Save investigation notes or Q&A", command=f'runweld clarify bug save {tid} --result "..."'))
                if b_open:
                    actions.append(_act("run", "Or reply directly to the reactive Planner", command=f'runweld run {tid} --message "<reply>" --detach'))
                else:
                    actions.append(_act("run", "Or continue bug investigation via reactive Planner + Scouts", command=f"runweld run {tid} --prep --detach"))
                if not b_open and b.get("command") and b.get("artifact"):
                    actions.append(
                        _act(
                            "ask",
                            "Confirm root cause + red test patch with the human, then finish bug reproduction",
                            command=f'runweld clarify bug done {tid} --result "..." --command "..." --artifact <path> --by "<Human>" --words "<unchanged human words>"',
                            checkpoint="clarify-bug-confirm",
                        )
                    )
                    actions.append(_act("run", "Or stage an external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))
                else:
                    actions.append(
                        _act(
                            "run",
                            "Confirm root cause + red test patch",
                            command=f'runweld clarify bug done {tid} --result "..." --command "..." --artifact <path> --by "<Human>" --words "<unchanged human words>"',
                        )
                    )
        else:
            c = st["discovery"]["clarify"]
            guide_ref = "workflow/clarify/GUIDE.md" if c["status"] == "pending" else "workflow/clarify/references/INTERVIEW.md"
            if c["status"] == "pending":
                actions.append(_act("work", "Read the clarify interview guide", command="runweld clarify guide", role="coordinator"))
                actions.append(_act("run", "Start clarify interview with the human", command=f"runweld clarify start {tid}"))
                actions.append(_act("run", "Or drive preparation via reactive Planner + Scouts", command=f"runweld run {tid} --prep --detach"))
                actions.append(_act("run", "Or stage an external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))
            else:
                c_open = has_open_questions(c)
                if c_open:
                    actions.append(
                        _act(
                            "ask",
                            f"Ask human open question(s): {'; '.join(c_open)}",
                            command=f'runweld clarify save {tid} --clear-questions --answer "<answer>" --result "..."',
                            checkpoint="clarify-questions",
                        )
                    )
                actions.append(_act("run", "Save settled answers or clear answered questions", command=f'runweld clarify save {tid} --result "..." [--clear-questions]'))
                if c_open:
                    actions.append(_act("run", "Or send the human reply to the reactive Planner", command=f'runweld run {tid} --message "<reply>" --detach'))
                else:
                    actions.append(_act("run", "Or continue preparation via reactive Planner + Scouts", command=f"runweld run {tid} --prep --detach"))
                actions.append(_act("run", "Or stage an external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))
                if not c_open and (c.get("result") or c.get("qa")):
                    actions.append(
                        _act(
                            "ask",
                            "Confirm shared understanding with the human, then finish clarify",
                            command=f'runweld approve {tid} --by "<Human>" --words "<unchanged human words>"',
                            checkpoint="clarify-confirm",
                        )
                    )

    # Stage 2: prototype (optional, native-agent led or Orchestrator-driven)
    elif stage == "prototype":
        p = st["discovery"]["prototype"]
        guide_ref = "workflow/prototype/GUIDE.md"
        if p["status"] == "pending":
            actions.append(
                _act(
                    "ask",
                    "Ask the human whether to build a prototype or skip straight to plan",
                    command=f'runweld skip {tid} --by "<Human>" --words "<unchanged human words>" --detach',
                    checkpoint="prototype-choice",
                )
            )
            actions.append(_act("work", "Offer the prototype options from the guide", command="runweld prototype guide", role="coordinator"))
            actions.append(_act("run", "Start prototyping", command=f"runweld prototype start {tid}"))
            actions.append(
                _act(
                    "run",
                    "Or skip prototype only after explicit human confirmation",
                    command=f'runweld skip {tid} --by "<Human>" --words "<unchanged human words>" --detach',
                )
            )
            actions.append(_act("run", "Or drive prototyping via reactive Planner + Prototyper", command=f"runweld run {tid} --prep --detach"))
            actions.append(_act("run", "Or stage an external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))
        else:
            p_open = has_open_questions(p)
            if p_open:
                actions.append(
                    _act(
                        "ask",
                        f"Resolve prototype question(s): {'; '.join(p_open)}",
                        command=f'runweld prototype save {tid} --clear-questions --answer "<answer>" --result "..."',
                        checkpoint="prototype-questions",
                    )
                )
            actions.append(_act("run", "Save prototype progress/artifact", command=f'runweld prototype save {tid} --result "..." --artifact <path>'))
            if p_open:
                actions.append(_act("run", "Or send prototype feedback to the reactive Planner", command=f'runweld run {tid} --message "<reply>" --detach'))
            else:
                actions.append(_act("run", "Or continue via reactive Planner + Prototyper", command=f"runweld run {tid} --prep --detach"))
            actions.append(_act("run", "Or stage an external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))
            if not p_open and p.get("artifact"):
                actions.append(
                    _act(
                        "ask",
                        "Have the human pick a variant, then finish prototype",
                        command=f'runweld approve {tid} --by "<Human>" --words "<unchanged human words>" --detach',
                        checkpoint="prototype-choice",
                    )
                )

    # Stage 3: plan (unified spec + plan drafting; Iron Gate #1 — NO skip; approve opens build)
    # Also gracefully handles any legacy task still in stage == "spec".
    elif stage in ("plan", "spec"):
        pl = st["plan"]
        sp = st["spec"]
        guide_ref = "workflow/plan/GUIDE.md"
        spec_file = tdir / "spec.md"
        plan_file = tdir / "plan.md"
        summary_file = tdir / "summary.md"
        pl_state = plan_state or plan_readiness(tdir, st, direct=direct)
        pl_open = pl_state["open_questions"]
        if pl_open:
            actions.append(
                _act(
                    "ask",
                    f"Answer Planner plan question(s): {'; '.join(pl_open)}",
                    command=f'runweld run {tid} --message "<reply>" --detach',
                    checkpoint="plan-questions",
                )
            )
            actions.append(_act("run", "Or stage a different external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))
        elif pl_state["imported_pending"]:
            actions.append(
                _act(
                    "run",
                    "Review, adapt, and summarize the staged external plan via Planner",
                    command=f"runweld run {tid} --prep --detach",
                )
            )
            actions.append(_act("run", "Or send direction to Planner along with the staged external plan", command=f'runweld run {tid} --message "<direction>" --detach'))
        elif stage == "spec" or pl["status"] == "pending" or not plan_file.is_file():
            actions.append(_act("run", "Auto-draft & validate `spec.md` (if rules change), `plan.md`, and `summary.md` via Runweld engine (recommended)", command=f"runweld run {tid} --detach"))
            actions.append(_act("run", "Or stage an external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))
            actions.append(_act("run", "Or initialize implementation plan (`plan.md`) manually", command=f"runweld plan start {tid}"))
            actions.append(_act("work", "Author optional `spec.md` (`runweld spec start`), `plan.md`, and `summary.md` (<= 350 words)", command="runweld plan guide", role="planner"))
        else:
            raw_plan_text = read_task_text(plan_file, direct=direct)
            cur_digest = sha256_text(raw_plan_text)
            spec_drifted = False
            if spec_file.is_file():
                try:
                    spec_digest = sha256_text(read_task_text(spec_file, direct=direct))
                    spec_drifted = bool(sp.get("checked_digest") and sp.get("checked_digest") != spec_digest)
                except (RunweldError, OSError, UnicodeError):
                    spec_drifted = True
            if _is_placeholder_plan(raw_plan_text):
                actions.append(_act("run", "Auto-draft & validate `spec.md`, `plan.md`, and `summary.md` via Runweld engine (recommended)", command=f"runweld run {tid} --detach"))
                actions.append(_act("work", "Replace template `plan.md` with the implementation plan and compile", command=f"runweld plan compile {tid}", role="planner"))
                actions.append(_act("run", "Or stage an external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))
            elif pl.get("compiled_digest") != cur_digest or spec_drifted:
                actions.append(_act("run", "Validate `spec.md` and compile `plan.md` into task state", command=f"runweld plan compile {tid}"))
            elif not summary_file.is_file():
                actions.append(_act("run", "Auto-draft missing `summary.md` via Runweld engine", command=f"runweld run {tid} --detach"))
                actions.append(_act("work", f"Write structured plan summary (<= 350 words) to `{summary_file}`", role="planner"))
            elif not pl_state["ready_for_approval"]:
                bl_eval = pl_state.get("baseline") if isinstance(pl_state.get("baseline"), dict) else {}
                explicit_hold = pl.get("ready_for_approval") is False
                if (
                    not explicit_hold
                    and pl_state.get("technically_valid")
                    and not pl_state.get("contract_problems")
                    and bl_eval.get("blocks_approval")
                ):
                    bl_status = str(bl_eval.get("status") or "pending")
                    failed_ids = list(bl_eval.get("failed_steps") or [])
                    if bl_status == "failed":
                        failed_summary = ", ".join(failed_ids[:3]) or "baseline step(s)"
                        actions.append(
                            _act(
                                "ask",
                                f"Baseline preflight failed on base ({failed_summary}) — repair environment/base and retry, or explicitly accept known failure",
                                command=f"runweld plan baseline run {tid}",
                                checkpoint="baseline-preflight",
                            )
                        )
                        for sid in failed_ids[:3]:
                            actions.append(
                                _act(
                                    "run",
                                    f"Or accept known baseline failure for `{sid}`",
                                    command=f'runweld plan baseline accept {tid} --step {sid} --reason "<why>" --by "<Human>" --words "<acceptance>"',
                                )
                            )
                        actions.append(_act("run", "Inspect baseline preflight status and logs", command=f"runweld plan baseline status {tid}"))
                    elif bl_status == "running":
                        actions.append(_act("run", "Baseline preflight is running on clean base", command=f"runweld plan baseline status {tid}"))
                    else:
                        actions.append(
                            _act(
                                "run",
                                f"Run baseline preflight ({bl_status}) on clean base before Iron Gate #1",
                                command=f"runweld plan baseline run {tid}",
                                checkpoint="baseline-preflight",
                            )
                        )
                        actions.append(_act("run", "Inspect baseline preflight status", command=f"runweld plan baseline status {tid}"))
                else:
                    actions.append(_act("run", "Continue plan preparation with Planner before Iron Gate #1", command=f"runweld run {tid} --prep --detach"))
                    actions.append(_act("run", "Or send feedback to Planner", command=f'runweld run {tid} --message "<feedback>" --detach'))
                    actions.append(_act("run", "Or stage an external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))
            else:
                rev_arg = plan_revision or "<REV>"
                actions.append(_act("run", f"Render spec, plan & run.toml review (`{tdir / TASK_RUN_FILENAME}`) and revision hash", command=f"runweld plan review {tid}"))
                actions.append(
                    _act(
                        "ask",
                        "Present the spec, plan summary, and executors to the human. Approval binds the spec and plan together and opens `build`.",
                        command=f'runweld approve {tid} --revision {rev_arg} --by "<Human>" --words "<approval>" --detach',
                        checkpoint="plan-approval",
                    )
                )
                actions.append(_act("run", "Or send revision feedback to the hot Planner", command=f'runweld run {tid} --message "<feedback>" --detach'))
                actions.append(_act("run", "Or stage an external plan for Planner adaptation", command=f"runweld plan import {tid} --plan <path>"))

    # Stage 4: build (parallel phases OR open feedback round)
    elif stage == "build":
        guide_ref = "workflow/build/GUIDE.md"
        blocker = st.get("build_blocker")
        if isinstance(blocker, dict) and blocker:
            reason = str(blocker.get("reason") or "question")
            if reason == "max_auto_rounds":
                actions.extend(_max_auto_rounds_actions(tid, blocker))
            else:
                question = str(blocker.get("question") or "Build is blocked and requires human input")
                phase_n = blocker.get("phase")
                raw_paths = blocker.get("paths") or []
                paths = [str(p).strip() for p in raw_paths if isinstance(p, str) and p.strip()]
                prefix = f"Phase {phase_n}" if phase_n is not None else "Build"
                summary = f"{prefix} blocked ({reason}): {question}"
                cmd: str | None = None
                if paths:
                    summary += f" (requested paths: {', '.join(paths)})"
                    phase_arg = str(phase_n) if phase_n is not None else "<N>"
                    cmd = f"runweld build grant {phase_arg} {paths[0]} {tid}"
                actions.append(_act("ask", summary, command=cmd, checkpoint="build-blocker"))
        else:
            actions.append(
                _act(
                    "run",
                    "Drive autonomous build -> review -> judge -> land via Runweld engine (recommended)",
                    command=f"runweld run {tid} --detach",
                )
            )
        rnd = _open_round(st)
        imp_label = exec_summary["implementer"]
        if rnd:
            if not rnd.get("report"):
                if not (tdir / "briefs" / f"round-{rnd['n']}.md").is_file():
                    actions.append(_act("run", f"Generate brief for Round {rnd['n']} ({rnd['kind']})", command=f"runweld build round brief {tid}", role=f"implementer: {imp_label}"))
                actions.append(_act("work", f"Implement Round {rnd['n']} changes and report", command=f"runweld build round report {tid} --became \"...\" --commit <sha>", role=f"implementer: {imp_label}"))
            else:
                missing_src = [n["n"] for n in round_human_notes(st, rnd) if not n.get("source")]
                if missing_src:
                    for num in missing_src:
                        actions.append(_act("run", f"Tag root-cause source on human note #{num}", command=f"runweld human-gate note edit {num} {tid} --source <P#|missed>"))
                else:
                    actions.append(_act("run", f"Close Round {rnd['n']} and open verification cycle", command=f"runweld build round done {tid}"))
        else:
            phases = st["plan"]["phases"]
            done_nums = {p["n"] for p in phases if p["status"] == "done"}
            for ph in phases:
                if ph["status"] == "in progress":
                    if ph.get("report"):
                        actions.append(_act("run", f"Verify territory & close Phase {ph['n']} ({ph['title']})", command=f"runweld build phase done {ph['n']} {tid}"))
                    else:
                        if not (tdir / "briefs" / f"phase-{ph['n']}.md").is_file():
                            actions.append(_act("run", f"Generate implementer brief for Phase {ph['n']}", command=f"runweld build phase brief {ph['n']} {tid}", role=f"implementer: {imp_label}"))
                        actions.append(_act("work", f"Implement Phase {ph['n']} and report commits", command=f"runweld build phase report {ph['n']} {tid} --became \"...\" --commit <sha>", role=f"implementer: {imp_label}"))
                elif ph["status"] == "waiting":
                    if all(w in done_nums for w in ph["waits"]):
                        actions.append(_act("run", f"Start ready Phase {ph['n']} ({ph['title']})", command=f"runweld build phase start {ph['n']} {tid}", role=f"implementer: {imp_label}"))
            if phases and len(done_nums) == len(phases):
                actions.append(_act("run", "All phases done — apply spec and open parallel review cycle", command=f"runweld review start {tid}"))

    # Stage 5: review (checks + reviewer + verify; bounded fix loop)
    elif stage == "review":
        guide_ref = "workflow/build/references/gate.md"
        cycle = st["review"]["cycles"][-1]
        cur_head = review_head = head_sha(tree)
        pq = st["judge"].get("pending_question")
        blocker = st.get("build_blocker")
        known_bl = known_baseline_check_failures(st, cycle, cur_head)
        if known_bl:
            context["known_baseline_failures"] = [
                {
                    "cmd": c["cmd"],
                    "exit_code": c["exit_code"],
                    "baseline_match": c.get("baseline_match"),
                    "reason": c.get("reason"),
                    "evidence": c.get("evidence"),
                }
                for c in known_bl
            ]
        blocked_checks = blocking_check_failures(st, cycle, cur_head)
        if blocked_checks:
            context["blocking_check_failures"] = [
                {
                    "cmd": c["cmd"],
                    "exit_code": c["exit_code"],
                    "classification": c.get("classification"),
                    "reason": c.get("reason"),
                    "evidence": c.get("evidence"),
                    "uncertainty": c.get("uncertainty"),
                    "next_step": c.get("next_step"),
                }
                for c in blocked_checks
            ]
        integrity = inspect_check_integrity(st, tdir, tree, head=cur_head)
        if integrity["blocking"] or integrity["approved"]:
            context["check_integrity"] = {
                "head": cur_head,
                "product_changed": integrity["product_changed"],
                "blocking": integrity["blocking"],
                "approved": integrity["approved"],
            }
        review_block_reasons = set(REVIEW_CHECK_BLOCKER_REASONS) | {"requirement_unavailable"}
        is_review_check_blocker = isinstance(blocker, dict) and blocker.get("reason") in review_block_reasons
        if is_review_check_blocker:
            assert isinstance(blocker, dict)
            actions.append(_act(
                "wait",
                str(blocker.get("question") or "Review is blocked on environment or check diagnostics"),
                command=f"runweld run {tid} --clear-blocker",
                checkpoint=str(blocker.get("reason") or "build-blocker"),
            ))
        elif isinstance(blocker, dict) and blocker.get("reason") == "check_integrity":
            blk_items = list(blocker.get("items") or [])
            first_item = blk_items[0]["id"] if blk_items and isinstance(blk_items[0], dict) and blk_items[0].get("id") else "<ITEM_ID>"
            actions.append(_act(
                "ask",
                str(blocker.get("question") or "Judge pass is blocked by unplanned check/baseline weakening"),
                command=f'runweld review deviation approve {tid} --item {first_item} --by "<name>" --reason "..."',
                checkpoint="check-integrity",
            ))
        elif isinstance(blocker, dict) and blocker:
            actions.append(_act(
                "ask",
                str(blocker.get("question") or "Review is blocked and requires human input"),
                command=f"runweld run {tid} --clear-blocker",
                checkpoint="branch-divergence" if blocker.get("reason") == "branch_diverged" else "build-blocker",
            ))
        elif blocked_checks:
            first_blk = blocked_checks[0]
            blk_reason = first_blk.get("reason") or f"exit {first_blk.get('exit_code')}"
            summary = f"Check `{first_blk['cmd']}` blocked ({first_blk.get('classification')}): {blk_reason}"
            actions.append(_act(
                "wait",
                summary,
                command=f"runweld run {tid} --clear-blocker",
                checkpoint=str(first_blk.get("classification") or "check-blocked"),
            ))
        elif not (pq and not pq.get("answer")):
            actions.append(
                _act(
                    "run",
                    "Continue autonomous review -> judge -> land via Runweld engine (recommended)",
                    command=f"runweld run {tid} --detach",
                )
            )
        fix = _open_fix(cycle)
        if fix:
            if not fix.get("report"):
                actions.append(_act("run", f"Generate brief for Fix {fix['n']}", command=f"runweld review fix brief {tid}", role="implementer"))
                actions.append(_act("work", "Fix open items and report", command=f"runweld review fix report {tid} --became \"...\" --commit <sha>", role="implementer"))
            else:
                actions.append(_act("run", f"Close Fix {fix['n']}", command=f"runweld review fix done {tid}"))
        elif not is_review_check_blocker and not blocked_checks:
            all_chk, missing_chk, failed_req = checks_satisfied(st, cycle, cur_head)
            exp_assign, exp_range, scope = _review_assignment(st, cycle, cur_head, tree=tree)
            exec_summary["reviewer"] = _fmt_exec(resolve_role_executor(eff_run, "reviewer", reviewer_scope=scope))
            reviewed = review_coverage_satisfied(st, cycle, cur_head, exp_assign, exp_range)
            skip_empty_review = should_skip_empty_diff_review(cycle, cur_head, exp_range)
            artifacts = tdir / "artifacts"
            rec_cases = current_verify_results(st, cycle, cur_head, artifacts)
            missing_cases = sorted(missing_verify_cases(st, cycle, cur_head, artifacts, rec_cases))

            for cmd_str in missing_chk:
                actions.append(
                    _act(
                        "work",
                        f"Run project check `{cmd_str}` and record outcome at {cur_head[:12]}",
                        command=f"runweld review checks record {tid} --cmd \"{cmd_str}\" --exit 0 --head {cur_head}",
                        role="coordinator",
                    )
                )
            if not reviewed and not skip_empty_review:
                actions.append(_act("run", f"Generate reviewer brief ({exp_assign})", command=f"runweld review brief {tid}", role="reviewer"))
                actions.append(_act("work", f"Review `{exp_range}` and complete review", command=f"runweld review complete {tid} --assignment {exp_assign} --range {exp_range}", role="reviewer"))
            if all_chk and (reviewed or skip_empty_review):
                routing = review_routing_analysis(st, cycle, cur_head)
                if routing["recurrence_history"] or routing["area_churn"]:
                    context["defect_routing"] = {
                        "recurrence_history": routing["recurrence_history"],
                        "area_churn": routing["area_churn"],
                        "same_area_churn": routing["same_area_churn"],
                        "stop_local_fix": routing["stop_local_fix"],
                        "requires_human_escalation": routing["requires_human_escalation"],
                        "escalation_reasons": routing["escalation_reasons"],
                    }
                if routing["can_open_fix"]:
                    fix_items = routing["fixable_items"]
                    actions.append(_act("run", f"Open Fix {len(cycle['fixes']) + 1} for {len(fix_items)} open item(s)", command=f"runweld review fix start {tid}"))
                elif failed_req:
                    actions.append(_act("work", f"Mandatory check(s) failed ({', '.join(failed_req)}) — fix and re-record checks"))
                else:
                    pending_cases = missing_cases or sorted(n for n, result in rec_cases.items() if result["outcome"] != "passed")
                    if pending_cases:
                        cases_arg = ",".join(str(n) for n in pending_cases)
                        actions.append(_act("run", f"Generate verify brief for Done case(s) {pending_cases}", command=f"runweld review verify brief {tid} --cases {cases_arg}", role="verifier"))
                        actions.append(_act("work", f"Run E2E verify for case(s) {pending_cases} and record step evidence", command=f"runweld review verify result {tid} --cycle {cycle['id']} --head {cur_head} --case {pending_cases[0]} --steps-json '<ordered results>'", role="verifier"))
                    if not missing_cases:
                        if pq and not pq.get("answer"):
                            actions.append(_act("ask", f"Ask human pending judge question before next judge brief: {pq['text']}", command=f"runweld judge answer {tid} --text \"<answer>\" --run --detach", checkpoint="judge-question"))
                        else:
                            judge_summary = (
                                "Local Fix loop stopped due to recurrence / same-area churn — hand off to fresh Judge"
                                if routing["stop_local_fix"] and routing["fixable_items"] and not routing["pending_evidence_owed"]
                                else "All verification evidence ready — brief fresh Judge"
                            )
                            actions.append(_act("run", judge_summary, command=f"runweld judge brief {tid}", role="judge"))

    # Stage 6: judge (verdict + hybrid land)
    elif stage == "judge":
        guide_ref = "workflow/build/references/judge.md"
        blocker = st.get("build_blocker")
        pq = st["judge"].get("pending_question")
        verdicts = st["judge"].get("verdicts", [])
        last = verdicts[-1] if verdicts else None
        if pq and not pq.get("answer"):
            actions.append(_act("ask", f"Ask human judge question: {pq['text']}", command=f"runweld judge answer {tid} --text \"<answer>\" --run --detach", checkpoint="judge-question"))
        elif isinstance(blocker, dict) and blocker.get("reason") == "max_auto_rounds":
            actions.extend(_max_auto_rounds_actions(tid, blocker))
        elif isinstance(blocker, dict) and blocker.get("reason") == "check_integrity":
            blk_items = list(blocker.get("items") or [])
            first_item = blk_items[0]["id"] if blk_items and isinstance(blk_items[0], dict) and blk_items[0].get("id") else "<ITEM_ID>"
            actions.append(_act(
                "ask",
                str(blocker.get("question") or "Judge pass is blocked by unplanned check/baseline weakening"),
                command=f'runweld review deviation approve {tid} --item {first_item} --by "<name>" --reason "..."',
                checkpoint="check-integrity",
            ))
        elif isinstance(blocker, dict) and blocker:
            actions.append(_act(
                "ask",
                str(blocker.get("question") or "Judge/land is blocked and requires human input"),
                command=f"runweld run {tid} --clear-blocker",
                checkpoint="branch-divergence" if blocker.get("reason") == "branch_diverged" else "build-blocker",
            ))
        else:
            actions.append(
                _act(
                    "run",
                    "Continue autonomous judge -> land via Runweld engine (recommended)",
                    command=f"runweld run {tid} --detach",
                )
            )
            if last and last["kind"] == "round" and not last.get("stopped"):
                actions.append(_act("run", "Judge ordered a round — start round", command=f"runweld build round start {tid}"))
            elif last and (last["kind"] == "pass" or last.get("stopped")):
                backup = _current_land_backup(st, last)
                if not backup:
                    actions.append(_act("run", "Create land backup branch & record checked tree_id", command=f"runweld judge land backup {tid}"))
                else:
                    landed_head = head_sha(tree)
                    if not landing_record_matches(st, backup, landed_head):
                        actions.append(_act("work", "Prepare reviewable history and record the resulting commit", command=f"runweld judge land record {tid} --head <sha>", role="coordinator"))
                    elif tree_id(tree) == backup["tree_id"]:
                        actions.append(_act("run", "Verify the landed tree against the judged backup", command=f"runweld judge land verify {tid}"))
                    else:
                        actions.append(_act("ask", "The landed tree differs from the checked tree. Revert or explicitly accept the difference.", command=f'runweld judge land accept-diff {tid} --note "<reason>"'))
            else:
                actions.append(_act("run", "Generate fresh Judge brief", command=f"runweld judge brief {tid}", role="judge"))

    # Stage 7: human-gate (Iron Gate #2)
    elif stage == "human-gate":
        guide_ref = "workflow/build/references/rounds.md"
        page = st["human_gate"].get("page")
        open_notes = open_human_notes(st)
        if not page:
            actions.append(_act("run", "Publish human-gate review guide", command=f"runweld human-gate page write {tid} --guide-file <path>"))
        elif open_notes:
            actions.append(_act("ask", f"{len(open_notes)} human feedback note(s) open — authorize a feedback round", command=f"runweld build round start {tid} --run --detach", checkpoint="round-authorization"))
        else:
            rev_flag = f" --revision {human_gate_revision}" if human_gate_revision else ""
            actions.append(
                _act(
                    "ask",
                    "Present human-gate review guide to the human for acceptance (or record feedback notes)",
                    command=f'runweld approve {tid}{rev_flag} --by "<Human>" --words "<acceptance>"',
                    checkpoint="human-acceptance",
                )
            )

    # Stage 8: finish
    elif stage == "finish":
        guide_ref = "workflow/finish/GUIDE.md"
        fin = st["run"]["finish"]
        if fin["how"] == "merge-request":
            if st["finish"].get("request_url"):
                actions.append(_act("ask", f"Wait for PR/MR ({st['finish']['request_url']}) to merge, then confirm", command=f"runweld finish confirm {tid}", checkpoint="mr-merge"))
            else:
                actions.append(_act("work", f"Push `{st['branch']}` and open PR/MR to `{fin['target']}`, then link it", command=f"runweld finish link <PR_URL> {tid}"))
        else:
            actions.append(_act("run", f"Merge `{st['branch']}` into `{fin['target']}` ({fin['how']}) and clean up worktree", command=f"runweld finish apply {tid}"))

    selection = executor_selection(st, eff_run) if not run_error else None
    selection_action = None
    if run_error:
        selection_action = _act(
            "wait",
            f"Fix `{tdir / TASK_RUN_FILENAME}` before dispatch. {run_error}",
            command=f"runweld task config check {tid} -p {task_ref.project.key}",
        )
    elif selection and selection["state"] != "selected":
        selection_action = _executor_selection_action(task_ref, eff_run, selection)
    if selection_action:
        actions = [action for action in actions if not (action.get("command") or "").startswith("runweld run ")]
        actions.insert(0, selection_action)

    guide_text = None
    if guide_ref:
        try:
            end_before = "## The end" if guide_ref == "workflow/clarify/GUIDE.md" else None
            guide_text = read_guide_file(guide_ref, end_before=end_before)
        except RunweldError:
            guide_text = None

    display = classify_task_status(
        task_ref,
        st,
        routed={"actions": actions},
        live_process=(live_proc if live_proc is not None else False),
        direct=direct,
        slots=slots,
    )
    if display["queue"] and display["state"] in ("queued", "running", "idle") and any(
        item["stage"] == stage and item["role"] in ("planner", "scout", "prototyper")
        for item in display["queue"]
    ):
        actions = [_act("run", display["reason"], command=display["next_action"])]
    elif display["state"] == "queued":
        actions = [_act("run", "Check queue progress", command=display["next_action"])]
    return {
        "scope": "task",
        "project": task_ref.project.key,
        "id": tid,
        "title": title,
        "goal": goal,
        "status": status,
        "state": display["state"],
        "display_status": display,
        "resources": resource_counts(slots),
        "stage": stage,
        "bug": st["bug"],
        "created_at": created_at,
        "updated_at": updated_at,
        "last_activity_at": last_activity_at,
        "task_dir": str(tdir),
        "worktree": str(tree),
        "branch": st["branch"],
        "executors": exec_summary,
        "executor_selection": selection,
        "review_head": review_head,
        "build_blocker": st.get("build_blocker"),
        "actions": actions,
        "guide_source": guide_ref,
        "guide": guide_text,
        "knowledge": knowledge,
        "context": context,
    }


def build_next_payload(
    *,
    factory_name: str | None = None,
    project_slug: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    # 1. Explicit task ID or cwd inside a known task worktree
    if task_id or infer_task_from_cwd() is not None:
        if task_id or not project_slug:
            tref = resolve_task_ref(factory_name=factory_name, project_slug=project_slug, task_id=task_id)
            st = load_state(tref)
            return {**_route_task(tref, st), "last_worker_result": last_worker_result(tref, db.list_attempts(tref.pk))}

    # 2. Explicit project or cwd inside a Git repo
    pref = resolve_project_ref(factory_name=factory_name, project_slug=project_slug, required=bool(project_slug))
    if pref is None:
        repo = project_root()
        if repo is not None:
            factories = db.list_factories()
            actions: list[dict[str, Any]] = []
            if not factories:
                actions.append(_act("run", "Initialize a new factory in the unified factories directory", command="runweld factory init personal"))
                actions.append(_act("run", "Or clone an existing remote factory repository", command="runweld factory clone <name> <git-url>"))
            else:
                actions.append(_act("run", "Inspect onboarding requirements for this repository", command="runweld project onboard --check"))
                actions.append(_act("ask", "Onboard or link this repository into a factory (zero files written to repo)", command="runweld project onboard", checkpoint="onboard"))
            onboard_guide_ref = "workflow/run-file/references/project-config.md"
            try:
                onboard_guide = read_guide_file(onboard_guide_ref)
            except RunweldError:
                onboard_guide = None
            froot, _ = db.get_factories_root()
            return {
                "scope": "project",
                "project": str(repo),
                "stage": "onboard",
                "factories_root": str(froot),
                "actions": actions,
                "guide_source": onboard_guide_ref,
                "guide": onboard_guide,
            }

        # Global scope outside any Git repository
        factories = db.list_factories()
        if not factories:
            onboard_guide_ref = "workflow/run-file/references/project-config.md"
            try:
                onboard_guide = read_guide_file(onboard_guide_ref)
            except RunweldError:
                onboard_guide = None
            froot, _ = db.get_factories_root()
            return {
                "scope": "global",
                "factories_root": str(froot),
                "factories": [],
                "tasks": [],
                "actions": [
                    _act("run", "Initialize your first Runweld factory in the unified factories directory", command="runweld factory init personal"),
                    _act("run", "Or clone an existing factory repository from Git", command="runweld factory clone work <git-url>"),
                ],
                "guide_source": onboard_guide_ref,
                "guide": onboard_guide,
            }

        open_items = [
            (tref, st)
            for tref, st in list_project_tasks(factory_name=factory_name)
            if st["status"] == "active" or (st["status"] == "merged" and (st.get("finish") or {}).get("cleanup_pending"))
        ]
        ts_map = db.task_activity_timestamps([tref.pk for tref, _ in open_items])
        slots = slot_snapshot()
        open_tasks = []
        actions = []
        for tref, st in open_items:
            disp = classify_task_status(tref, st, slots=slots)
            ts = ts_map.get(tref.pk, {})
            created_at = ts.get("created_at") or str(st.get("created_at") or "")
            updated_at = ts.get("updated_at") or created_at
            last_activity_at = ts.get("last_activity_at") or updated_at
            open_tasks.append({
                "project": tref.project.key,
                "id": tref.task_id,
                "title": effective_task_title(st),
                "stage": st["stage"],
                "status": st["status"],
                "state": disp["state"],
                "reason": disp["reason"],
                "queue": disp["queue"],
                "goal": st["goal"],
                "created_at": created_at,
                "updated_at": updated_at,
                "last_activity_at": last_activity_at,
            })
            actions.append(_act("run", f"Resume `{tref.project.key}:{tref.task_id}` [{disp['state']}] (stage: {st['stage']}) — {st['goal']}", command=f"runweld next -p {tref.project.key} {tref.task_id}"))
        if not actions:
            actions.append(_act("ask", "Open a linked repository and start a task, or open the global UI", command="runweld ui", checkpoint="new-task"))
        return {"scope": "global", "factories": [f.name for f in factories], "tasks": open_tasks, "actions": actions,
                "resources": resource_counts(slots)}

    # 3. Linked project root: verify config & head commit, then list active tasks
    cfg = load_effective_project_config(pref, required=False)
    if cfg is None:
        return {
            "scope": "project",
            "project": pref.key,
            "stage": "onboard",
            "actions": [
                _act("run", f"Restore or create `{pref.config_path}`", command=f"runweld project onboard --factory {pref.factory.name} --slug {pref.slug}"),
            ],
        }

    if not has_head_commit(pref.checkout):
        return {
            "scope": "project",
            "project": pref.key,
            "actions": [_act("ask", "Create an initial Git commit before starting tasks", checkpoint="initial-commit")],
        }

    open_items = [
        (tref, st)
        for tref, st in list_project_tasks(pref)
        if st["status"] == "active" or (st["status"] == "merged" and (st.get("finish") or {}).get("cleanup_pending"))
    ]
    ts_map = db.task_activity_timestamps([tref.pk for tref, _ in open_items])
    slots = slot_snapshot()
    open_tasks = []
    actions = []
    for tref, st in open_items:
        disp = classify_task_status(tref, st, slots=slots)
        ts = ts_map.get(tref.pk, {})
        created_at = ts.get("created_at") or str(st.get("created_at") or "")
        updated_at = ts.get("updated_at") or created_at
        last_activity_at = ts.get("last_activity_at") or updated_at
        open_tasks.append({
            "id": tref.task_id,
            "title": effective_task_title(st),
            "stage": st["stage"],
            "status": st["status"],
            "state": disp["state"],
            "reason": disp["reason"],
            "queue": disp["queue"],
            "goal": st["goal"],
            "created_at": created_at,
            "updated_at": updated_at,
            "last_activity_at": last_activity_at,
        })
        actions.append(_act("run", f"Resume `{tref.task_id}` [{disp['state']}] (stage: {st['stage']}) — {st['goal']}", command=f"runweld next {tref.task_id}"))
    actions.append(_act("ask", "Start a new parallel task in its own worktree", command='runweld task start <id> --goal "<goal>" [--bug]', checkpoint="new-task"))
    return {
        "scope": "project",
        "project": pref.key,
        "checkout": str(pref.checkout),
        "tasks": open_tasks,
        "resources": resource_counts(slots),
        "actions": actions,
        "knowledge": load_project_knowledge(pref),
    }
