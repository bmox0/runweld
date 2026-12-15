"""Progressive-disclosure `runweld next` router."""

from __future__ import annotations

import json
from typing import Any

from runweld.cli.commands.build_review import (
    MAX_FIXES_PER_CYCLE,
    _open_fix,
    _open_round,
    _review_assignment,
    checks_satisfied,
    open_defects_and_failures,
    open_human_notes,
    round_human_notes,
)
from runweld.cli.commands.judge_finish import _current_land_backup, landing_record_matches
from runweld.engine.machine import has_open_questions, question_text
from runweld.engine.status import active_workers_for_task, classify_task_status, task_dashboard_url
from runweld.errors import RunweldError
from runweld.factory.config import load_effective_project_config, load_project_knowledge
from runweld.factory.models import TaskRef
from runweld.git_ops.verify import (
    has_head_commit,
    head_sha,
    project_root,
    tree_id,
)
from runweld.guides.loader import read_guide_file
from runweld.state import db
from runweld.state.store import (
    TASK_RUN_FILENAME,
    effective_task_run,
    infer_task_from_cwd,
    list_project_tasks,
    load_state,
    read_task_text,
    resolve_project_ref,
    resolve_task_ref,
    sha256_text,
    task_worktree_path,
)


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
    human_gate_revision: str | None = None,
    live_proc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tdir = task_ref.task_dir
    tid = st["id"]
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
        "human_gate_revision": human_gate_revision,
        "herdr_terminal": herdr_terminal,
        "active_workers": active_workers,
        "dashboard_url": dashboard_url,
    }


def _route_task(task_ref: TaskRef, st: dict[str, Any], *, direct: bool = False) -> dict[str, Any]:
    tdir = task_ref.task_dir
    tree = task_worktree_path(task_ref, st)
    tid = st["id"]
    goal = st.get("goal", "")
    stage = st["stage"]
    status = st["status"]
    actions: list[dict[str, Any]] = []
    guide_ref: str | None = None
    run_error: str | None = None
    review_head: str | None = None
    try:
        eff_run, _run_src, _run_drifted = effective_task_run(tdir, st, direct=direct)
    except RunweldError as exc:
        eff_run = st.get("run") or {}
        run_error = exc.message
    executors = eff_run.get("executors") or (st.get("run") or {}).get("executors") or {}
    prim_label = _fmt_exec(executors.get("primary"))
    sec_label = _fmt_exec(executors.get("secondary"))
    knowledge = load_project_knowledge(task_ref.project)

    live_proc: dict[str, Any] | None = None
    if status == "active":
        try:
            live_proc = db.has_live_task_process(task_ref.pk, worktree_path=str(tree))
        except Exception:
            live_proc = None

    plan_revision: str | None = None
    if status == "active" and stage == "plan":
        try:
            from runweld.cli.commands.spec_plan import compute_live_plan_revision

            plan_revision = compute_live_plan_revision(tdir, st, direct=direct)
        except Exception:
            plan_revision = None

    human_gate_revision: str | None = None
    if status == "active" and stage == "human-gate":
        hg_page = (st.get("human_gate") or {}).get("page")
        if isinstance(hg_page, dict):
            try:
                from runweld.cli.commands.judge_finish import compute_live_human_gate_page_revision

                human_gate_revision, _drifted = compute_live_human_gate_page_revision(tdir, hg_page, direct=direct)
            except Exception:
                human_gate_revision = None

    context = _build_durable_context(
        task_ref,
        st,
        direct=direct,
        plan_revision=plan_revision,
        human_gate_revision=human_gate_revision,
        live_proc=live_proc,
    )
    ts = db.task_activity_timestamps([task_ref.pk]).get(task_ref.pk, {})
    created_at = ts.get("created_at") or str(st.get("created_at") or "")
    updated_at = ts.get("updated_at") or created_at
    last_activity_at = ts.get("last_activity_at") or updated_at

    # Terminal / cleanup states
    if status == "merged":
        pending = (st.get("finish") or {}).get("cleanup_pending") or []
        if pending:
            actions.append(_act("run", f"Remove leftover ignored files ({', '.join(pending)}) and finish cleanup", command=f"runweld finish cleanup {tid}"))
        display = classify_task_status(task_ref, st, routed={"actions": actions}, live_process=False, direct=direct)
        return {
            "scope": "task",
            "project": task_ref.project.key,
            "id": tid,
            "goal": goal,
            "status": status,
            "state": display["state"],
            "display_status": display,
            "stage": stage,
            "created_at": created_at,
            "updated_at": updated_at,
            "last_activity_at": last_activity_at,
            "task_dir": str(tdir),
            "worktree": str(tree),
            "branch": st["branch"],
            "executors": {"primary": prim_label, "secondary": sec_label},
            "actions": actions,
            "guide": None,
            "knowledge": knowledge,
            "context": context,
        }
    if status in ("completed", "cancelled"):
        display = classify_task_status(task_ref, st, routed={"actions": []}, live_process=False, direct=direct)
        return {
            "scope": "task",
            "project": task_ref.project.key,
            "id": tid,
            "goal": goal,
            "status": status,
            "state": display["state"],
            "display_status": display,
            "stage": stage,
            "created_at": created_at,
            "updated_at": updated_at,
            "last_activity_at": last_activity_at,
            "task_dir": str(tdir),
            "worktree": str(tree),
            "branch": st["branch"],
            "executors": {"primary": prim_label, "secondary": sec_label},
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
                if not b_open and b.get("command") and b.get("artifact"):
                    actions.append(
                        _act(
                            "ask",
                            "Confirm root cause + red test patch with the human, then finish bug reproduction",
                            command=f'runweld clarify bug done {tid} --result "..." --command "..." --artifact <path> --by "<Human>" --words "<unchanged human words>"',
                            checkpoint="clarify-bug-confirm",
                        )
                    )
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
                actions.append(
                    _act(
                        "run",
                        "Or skip clarify only after explicit human confirmation",
                        command=f'runweld clarify skip {tid} --by "<Human>" --words "<unchanged human words>"',
                    )
                )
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
                if not c_open and (c.get("result") or c.get("qa")):
                    actions.append(
                        _act(
                            "ask",
                            "Confirm shared understanding with the human, then finish clarify",
                            command=f'runweld approve {tid} --by "<Human>" --words "<unchanged human words>"',
                            checkpoint="clarify-confirm",
                        )
                    )

    # Stage 2: prototype (optional, native-agent led, engine routed)
    elif stage == "prototype":
        p = st["discovery"]["prototype"]
        guide_ref = "workflow/prototype/GUIDE.md"
        if p["status"] == "pending":
            actions.append(
                _act(
                    "ask",
                    "Ask the human whether to build a prototype or skip straight to spec",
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
            if not p_open and p.get("artifact"):
                actions.append(
                    _act(
                        "ask",
                        "Have the human pick a variant, then finish prototype",
                        command=f'runweld approve {tid} --by "<Human>" --words "<unchanged human words>" --detach',
                        checkpoint="prototype-choice",
                    )
                )

    # Stage 3: spec (OpenSpec before plan — Human Checkpoint #1)
    elif stage == "spec":
        sp = st["spec"]
        guide_ref = "workflow/spec/GUIDE.md"
        spec_file = tdir / "spec.md"
        if sp.get("none") and not sp.get("checked_digest") and sp["status"] != "pending":
            reason = sp.get("none_reason") or "No lasting product rules change"
            actions.append(
                _act(
                    "ask",
                    f"Confirm no lasting product rules change ({reason}) to open `plan`",
                    command=f'runweld approve {tid} --none --reason "{reason}" --by "<Human>" --words "<approval>" --detach',
                    checkpoint="spec-approval",
                )
            )
        elif sp["status"] == "pending" or not spec_file.is_file():
            actions.append(_act("run", "Auto-draft & check `spec.md` via Runweld engine (recommended)", command=f"runweld run {tid} --detach"))
            actions.append(_act("run", "Or initialize standalone OpenSpec draft (`spec.md`) manually", command=f"runweld spec start {tid}"))
            actions.append(_act("work", "Inspect existing rules (`runweld spec list`) and author `spec.md` (*what & why*)", command="runweld spec guide", role="primary"))
        else:
            cur_digest = sha256_text(read_task_text(spec_file, direct=direct))
            if sp.get("checked_digest") != cur_digest:
                actions.append(_act("run", "Validate `spec.md` against `docs/spec/`", command=f"runweld spec check {tid}"))
            else:
                actions.append(
                    _act(
                        "ask",
                        f"Present `{spec_file}` (*what & why*) to the human for explicit spec approval",
                        command=f'runweld approve {tid} --by "<Human>" --words "<approval>" --detach',
                        checkpoint="spec-approval",
                    )
                )

    # Stage 4: plan (NO plan skip; approve immediately opens build — Human Checkpoint #2)
    elif stage == "plan":
        pl = st["plan"]
        guide_ref = "workflow/plan/GUIDE.md"
        plan_file = tdir / "plan.md"
        summary_file = tdir / "summary.md"
        if pl["status"] == "pending" or not plan_file.is_file():
            actions.append(_act("run", "Auto-draft & compile `plan.md` + `summary.md` via Runweld engine (recommended)", command=f"runweld run {tid} --detach"))
            actions.append(_act("run", "Or initialize implementation plan (`plan.md`) manually", command=f"runweld plan start {tid}"))
            actions.append(_act("work", "Author `plan.md` (*how* to implement the approved spec) and `summary.md` (<= 350 words)", command="runweld plan guide", role="primary"))
        else:
            cur_digest = sha256_text(read_task_text(plan_file, direct=direct))
            if run_error:
                actions.append(_act("work", f"Fix invalid `{tdir / TASK_RUN_FILENAME}`: {run_error}", command=f"runweld task config check {tid}", role="coordinator"))
            elif pl.get("compiled_digest") != cur_digest:
                actions.append(_act("run", "Validate and compile `plan.md` into task state", command=f"runweld plan compile {tid}"))
            elif not summary_file.is_file():
                actions.append(_act("run", "Auto-draft missing `summary.md` via Runweld engine", command=f"runweld run {tid} --detach"))
                actions.append(_act("work", f"Write structured plan summary (<= 350 words) to `{summary_file}`", role="primary"))
            else:
                rev_arg = plan_revision or "<REV>"
                actions.append(_act("run", f"Render plan & run.toml review (`{tdir / TASK_RUN_FILENAME}`) and revision hash", command=f"runweld plan review {tid}"))
                actions.append(
                    _act(
                        "ask",
                        f"Present plan summary & executors (primary={prim_label}, secondary={sec_label}) to the human; approval immediately opens `build`",
                        command=f'runweld approve {tid} --revision {rev_arg} --by "<Human>" --words "<approval>" --detach',
                        checkpoint="plan-approval",
                    )
                )

    # Stage 5: build (parallel phases OR open feedback round)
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
        if rnd:
            if not rnd.get("report"):
                if not (tdir / "briefs" / f"round-{rnd['n']}.md").is_file():
                    actions.append(_act("run", f"Generate brief for Round {rnd['n']} ({rnd['kind']})", command=f"runweld build round brief {tid}", role=f"secondary: {sec_label}"))
                actions.append(_act("work", f"Implement Round {rnd['n']} changes and report", command=f"runweld build round report {tid} --became \"...\" --commit <sha>", role=f"secondary: {sec_label}"))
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
                            actions.append(_act("run", f"Generate implementer brief for Phase {ph['n']}", command=f"runweld build phase brief {ph['n']} {tid}", role=f"secondary: {sec_label}"))
                        actions.append(_act("work", f"Implement Phase {ph['n']} and report commits", command=f"runweld build phase report {ph['n']} {tid} --became \"...\" --commit <sha>", role=f"secondary: {sec_label}"))
                elif ph["status"] == "waiting":
                    if all(w in done_nums for w in ph["waits"]):
                        actions.append(_act("run", f"Start ready Phase {ph['n']} ({ph['title']})", command=f"runweld build phase start {ph['n']} {tid}", role=f"secondary: {sec_label}"))
            if phases and len(done_nums) == len(phases):
                actions.append(_act("run", "All phases done — apply spec and open parallel review cycle", command=f"runweld review start {tid}"))

    # Stage 6: review (PARALLEL checks + reviewer + verify; bounded fix loop)
    elif stage == "review":
        guide_ref = "workflow/build/references/gate.md"
        cycle = st["review"]["cycles"][-1]
        cur_head = review_head = head_sha(tree)
        pq = st["judge"].get("pending_question")
        blocker = st.get("build_blocker")
        if isinstance(blocker, dict) and blocker:
            actions.append(_act(
                "ask",
                str(blocker.get("question") or "Review is blocked and requires human input"),
                command=f"runweld run {tid} --clear-blocker",
                checkpoint="build-blocker",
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
                actions.append(_act("run", f"Generate brief for Fix {fix['n']}", command=f"runweld review fix brief {tid}", role="secondary"))
                actions.append(_act("work", "Fix open items and report", command=f"runweld review fix report {tid} --became \"...\" --commit <sha>", role="secondary"))
            else:
                actions.append(_act("run", f"Close Fix {fix['n']}", command=f"runweld review fix done {tid}"))
        else:
            all_chk, missing_chk, failed_req = checks_satisfied(st, cycle, cur_head)
            exp_assign, exp_range = _review_assignment(st, cycle, cur_head, tree=tree)
            reviewed = any(r["assignment"] == exp_assign and r["range"] == exp_range for r in cycle.get("reviews", []))
            auto_cases = [c["n"] for c in st["plan"]["done_cases"] if not c["manual"]] if cycle["gate_level"] == "normal" else []
            rec_cases = {r["case"] for r in cycle.get("results", []) if r.get("head") == cur_head}
            missing_cases = [n for n in auto_cases if n not in rec_cases]

            for cmd_str in missing_chk:
                actions.append(
                    _act(
                        "work",
                        f"Run project check `{cmd_str}` and record outcome at {cur_head[:12]}",
                        command=f"runweld review checks record {tid} --cmd \"{cmd_str}\" --exit 0 --head {cur_head}",
                        role="coordinator",
                    )
                )
            if not reviewed:
                actions.append(_act("run", f"Generate reviewer brief ({exp_assign})", command=f"runweld review brief {tid}", role="primary" if cycle["id"] == 1 else "secondary"))
                actions.append(_act("work", f"Review `{exp_range}` and complete review", command=f"runweld review complete {tid} --assignment {exp_assign} --range {exp_range}", role="primary" if cycle["id"] == 1 else "secondary"))
            if missing_cases:
                actions.append(_act("run", f"Generate verify brief for Done case(s) {missing_cases}", command=f"runweld review verify brief {tid}", role="secondary"))
                actions.append(_act("work", f"Run E2E verify for case(s) {missing_cases} and record results", command=f"runweld review verify result {tid} --cycle {cycle['id']} --head {cur_head} --case {missing_cases[0]} --outcome passed --capture <path>", role="secondary"))

            if all_chk and reviewed and not missing_cases:
                open_items = open_defects_and_failures(st, cycle, cur_head)
                if open_items and len(cycle["fixes"]) < MAX_FIXES_PER_CYCLE:
                    actions.append(_act("run", f"Open Fix {len(cycle['fixes']) + 1} for {len(open_items)} open item(s)", command=f"runweld review fix start {tid}"))
                elif failed_req:
                    actions.append(_act("work", f"Mandatory check(s) failed ({', '.join(failed_req)}) — fix and re-record checks"))
                else:
                    if pq and not pq.get("answer"):
                        actions.append(_act("ask", f"Ask human pending judge question before next judge brief: {pq['text']}", command=f"runweld judge answer {tid} --text \"<answer>\" --run --detach", checkpoint="judge-question"))
                    else:
                        actions.append(_act("run", "All verification evidence ready — brief fresh primary Judge", command=f"runweld judge brief {tid}", role="primary"))

    # Stage 7: judge (verdict + hybrid land)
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
                actions.append(_act("run", "Generate fresh Judge brief", command=f"runweld judge brief {tid}", role="primary"))

    # Stage 8: human-gate (Human Checkpoint #3)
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

    # Stage 9: finish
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
    )
    return {
        "scope": "task",
        "project": task_ref.project.key,
        "id": tid,
        "goal": goal,
        "status": status,
        "state": display["state"],
        "display_status": display,
        "stage": stage,
        "bug": st["bug"],
        "created_at": created_at,
        "updated_at": updated_at,
        "last_activity_at": last_activity_at,
        "task_dir": str(tdir),
        "worktree": str(tree),
        "branch": st["branch"],
        "executors": {"primary": prim_label, "secondary": sec_label},
        "review_head": review_head,
        "build_blocker": st.get("build_blocker"),
        "actions": actions,
        "guide_source": guide_ref,
        "guide": guide_text,
        "knowledge": knowledge,
        "context": context,
    }


def cmd_next(args: Any) -> int:
    factory_arg = getattr(args, "factory", None)
    project_arg = getattr(args, "project", None)

    # 1. Explicit task ID or cwd inside a known task worktree
    if args.id or infer_task_from_cwd() is not None:
        if args.id or not project_arg:
            tref = resolve_task_ref(factory_name=factory_arg, project_slug=project_arg, task_id=args.id)
            st = load_state(tref)
            payload = _route_task(tref, st)
            return _print_next(payload, as_json=args.json, details=args.details)

    # 2. Explicit project or cwd inside a Git repo
    pref = resolve_project_ref(factory_name=factory_arg, project_slug=project_arg, required=bool(project_arg))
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
            payload = {
                "scope": "project",
                "project": str(repo),
                "stage": "onboard",
                "factories_root": str(froot),
                "actions": actions,
                "guide_source": onboard_guide_ref,
                "guide": onboard_guide,
            }
            return _print_next(payload, as_json=args.json, details=args.details)

        # Global scope outside any Git repository
        factories = db.list_factories()
        if not factories:
            onboard_guide_ref = "workflow/run-file/references/project-config.md"
            try:
                onboard_guide = read_guide_file(onboard_guide_ref)
            except RunweldError:
                onboard_guide = None
            froot, _ = db.get_factories_root()
            payload = {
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
            return _print_next(payload, as_json=args.json, details=args.details)

        open_items = [
            (tref, st)
            for tref, st in list_project_tasks(factory_name=factory_arg)
            if st["status"] == "active" or (st["status"] == "merged" and (st.get("finish") or {}).get("cleanup_pending"))
        ]
        ts_map = db.task_activity_timestamps([tref.pk for tref, _ in open_items])
        open_tasks = []
        actions = []
        for tref, st in open_items:
            disp = classify_task_status(tref, st)
            ts = ts_map.get(tref.pk, {})
            created_at = ts.get("created_at") or str(st.get("created_at") or "")
            updated_at = ts.get("updated_at") or created_at
            last_activity_at = ts.get("last_activity_at") or updated_at
            open_tasks.append({
                "project": tref.project.key,
                "id": tref.task_id,
                "stage": st["stage"],
                "status": st["status"],
                "state": disp["state"],
                "reason": disp["reason"],
                "goal": st["goal"],
                "created_at": created_at,
                "updated_at": updated_at,
                "last_activity_at": last_activity_at,
            })
            actions.append(_act("run", f"Resume `{tref.project.key}:{tref.task_id}` [{disp['state']}] (stage: {st['stage']}) — {st['goal']}", command=f"runweld next -p {tref.project.key} {tref.task_id}"))
        if not actions:
            actions.append(_act("ask", "Open a linked repository and start a task, or open the global UI", command="runweld ui", checkpoint="new-task"))
        payload = {"scope": "global", "factories": [f.name for f in factories], "tasks": open_tasks, "actions": actions}
        return _print_next(payload, as_json=args.json, details=args.details)

    # 3. Linked project root: verify config & head commit, then list active tasks
    cfg = load_effective_project_config(pref, required=False)
    if cfg is None:
        payload = {
            "scope": "project",
            "project": pref.key,
            "stage": "onboard",
            "actions": [
                _act("run", f"Restore or create `{pref.config_path}`", command=f"runweld project onboard --factory {pref.factory.name} --slug {pref.slug}"),
            ],
        }
        return _print_next(payload, as_json=args.json, details=args.details)

    if not has_head_commit(pref.checkout):
        payload = {
            "scope": "project",
            "project": pref.key,
            "actions": [_act("ask", "Create an initial Git commit before starting tasks", checkpoint="initial-commit")],
        }
        return _print_next(payload, as_json=args.json, details=args.details)

    open_items = [
        (tref, st)
        for tref, st in list_project_tasks(pref)
        if st["status"] == "active" or (st["status"] == "merged" and (st.get("finish") or {}).get("cleanup_pending"))
    ]
    ts_map = db.task_activity_timestamps([tref.pk for tref, _ in open_items])
    open_tasks = []
    actions = []
    for tref, st in open_items:
        disp = classify_task_status(tref, st)
        ts = ts_map.get(tref.pk, {})
        created_at = ts.get("created_at") or str(st.get("created_at") or "")
        updated_at = ts.get("updated_at") or created_at
        last_activity_at = ts.get("last_activity_at") or updated_at
        open_tasks.append({
            "id": tref.task_id,
            "stage": st["stage"],
            "status": st["status"],
            "state": disp["state"],
            "reason": disp["reason"],
            "goal": st["goal"],
            "created_at": created_at,
            "updated_at": updated_at,
            "last_activity_at": last_activity_at,
        })
        actions.append(_act("run", f"Resume `{tref.task_id}` [{disp['state']}] (stage: {st['stage']}) — {st['goal']}", command=f"runweld next {tref.task_id}"))
    actions.append(_act("ask", "Start a new parallel task in its own worktree", command='runweld task start <id> --goal "<goal>" [--bug]', checkpoint="new-task"))
    payload = {
        "scope": "project",
        "project": pref.key,
        "checkout": str(pref.checkout),
        "tasks": open_tasks,
        "actions": actions,
        "knowledge": load_project_knowledge(pref),
    }
    return _print_next(payload, as_json=args.json, details=args.details)


def _print_durable_context(ctx: dict[str, Any]) -> None:
    parts: list[str] = []
    if ctx.get("handoff_md"):
        parts.append(f"[handoff.md: {ctx.get('handoff_path')}]\n{str(ctx['handoff_md']).rstrip()}")
    discovery = ctx.get("discovery") if isinstance(ctx.get("discovery"), dict) else {}
    for key, label in (("clarify", "Clarify"), ("bug", "Bug"), ("prototype", "Prototype")):
        bucket = discovery.get(key)
        if not isinstance(bucket, dict):
            continue
        qa = [item for item in (bucket.get("qa") or []) if isinstance(item, dict) and (item.get("question") or item.get("answer"))]
        raw_open_qs = [q for q in (bucket.get("questions") or []) if isinstance(q, (str, dict)) and question_text(q).strip()]
        result = (bucket.get("result") or "").strip()
        cmd = (bucket.get("command") or "").strip()
        art = (bucket.get("artifact") or "").strip()
        if not (qa or raw_open_qs or result or cmd or art):
            continue
        lines = [f"[{label} ({bucket.get('status') or 'pending'})]"]
        if result:
            lines.append(f"  Result: {result}")
        if cmd:
            lines.append(f"  Command: {cmd}")
        if art:
            lines.append(f"  Artifact: {art}")
        for item in qa:
            if item.get("context"):
                lines.append(f"  Context: {item['context']}")
            lines.append(f"  Q: {item.get('question', '')}")
            if item.get("options"):
                lines.append(f"  Options: {' | '.join(str(o) for o in item['options'])}")
            if item.get("answer"):
                lines.append(f"  A: {item.get('answer', '')}")
        for q in raw_open_qs:
            if isinstance(q, dict):
                if q.get("context"):
                    lines.append(f"  Context: {q['context']}")
                lines.append(f"  Open Q: {question_text(q).strip()}")
                if q.get("options"):
                    lines.append(f"  Options: {' | '.join(str(o) for o in q['options'])}")
            else:
                lines.append(f"  Open Q: {question_text(q).strip()}")
        parts.append("\n".join(lines))
    decisions = [d for d in (ctx.get("decisions") or []) if isinstance(d, dict)]
    if decisions:
        d_lines = ["[Decisions]"]
        for d in decisions:
            if d.get("context"):
                d_lines.append(f"  - {d.get('id', '-')} context: {d['context']}")
            words_tag = f' (human: "{d["words"]}")' if d.get("words") else ""
            d_lines.append(f"  - {d.get('id', '-')}: {d.get('question', '')} -> {d.get('answer', '')}{words_tag}")
        parts.append("\n".join(d_lines))
    notes = [n for n in (ctx.get("notes") or []) if isinstance(n, dict)]
    if notes:
        n_lines = ["[Notes]"]
        for n in notes:
            n_lines.append(f"  - #{n.get('n', '?')} [{n.get('status', 'open')}/{n.get('cause', '')}]: {n.get('text', '')}")
        parts.append("\n".join(n_lines))
    if not parts:
        return
    print("\n--- Task context (durable) ---\n")
    print("\n\n".join(parts) + "\n")


def _print_next(payload: dict[str, Any], *, as_json: bool, details: bool) -> int:
    if as_json:
        out = dict(payload)
        if not details:
            out.pop("guide", None)
            if isinstance(out.get("knowledge"), dict):
                out["knowledge"] = {
                    k: v for k, v in out["knowledge"].items() if not k.endswith("_md")
                }
            if isinstance(out.get("context"), dict):
                out["context"] = {
                    k: v for k, v in out["context"].items() if k != "handoff_md"
                }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if payload["scope"] == "task":
        proj_tag = f" · Project: {payload['project']}" if payload.get("project") else ""
        disp = payload.get("display_status") if isinstance(payload.get("display_status"), dict) else {}
        state_tag = f" · State: {disp['label']}" if disp.get("label") else ""
        print(f"Task: {payload['id']} · Status: {payload['status']}{state_tag} · Stage: {payload['stage']}{proj_tag}")
        if payload.get("goal"):
            print(f"Goal: {payload['goal']}")
        if disp.get("reason"):
            print(f"Reason: {disp['reason']}")
        wt = payload.get("worktree")
        br = payload.get("branch")
        if wt and br:
            print(f"Worktree: {wt} (branch {br})")
        elif wt:
            print(f"Worktree: {wt}")
        elif br:
            print(f"Branch: {br}")
        ex = payload.get("executors")
        if isinstance(ex, dict):
            print(f"Executors: primary={ex.get('primary', '-')} · secondary={ex.get('secondary', '-')}")
        ctx = payload.get("context")
        if isinstance(ctx, dict):
            if ctx.get("herdr_terminal"):
                print(f"Herdr: {ctx['herdr_terminal']}")
            if ctx.get("dashboard_url"):
                print(f"Dashboard: {ctx['dashboard_url']}")
    elif payload["scope"] == "project":
        print(f"Project: {payload['project']}")
    elif payload["scope"] == "global":
        facs = ", ".join(payload.get("factories") or []) or "(none)"
        print(f"Runweld Global Factory (factories: {facs})")
    else:
        print("Outside Git repository")

    actions = payload.get("actions") or []
    if not actions:
        print("No remaining actions.")
    else:
        print("Next actions:")
        for a in actions:
            tag = f"[{a['kind']}]"
            extra = f" ({a['role']})" if a.get("role") else ""
            print(f"  {tag:<7} {a['summary']}{extra}")
            if a.get("command"):
                print(f"          $ {a['command']}")

    if details:
        ctx = payload.get("context")
        if isinstance(ctx, dict):
            _print_durable_context(ctx)
        kn = payload.get("knowledge")
        if isinstance(kn, dict) and any(kn.get(k) for k in ("agents_md", "knowledge_md", "lessons_md", "shared_lessons_md", "local_secrets_path")):
            print("\n--- Project knowledge (from factory) ---\n")
            if kn.get("agents_md"):
                print(f"[AGENTS.md: {kn['agents_path']}]\n{kn['agents_md']}\n")
            if kn.get("knowledge_md"):
                print(f"[knowledge.md: {kn['knowledge_path']}]\n{kn['knowledge_md']}\n")
            if kn.get("shared_lessons_md"):
                print(f"[Shared lessons: {kn['shared_lessons_path']}]\n{kn['shared_lessons_md']}\n")
            if kn.get("lessons_md"):
                print(f"[Project lessons: {kn['lessons_path']}]\n{kn['lessons_md']}\n")
            if kn.get("local_secrets_path"):
                keys = ", ".join(kn.get("local_secret_env_keys") or []) or "(none)"
                accts = ", ".join(kn.get("local_secret_account_keys") or []) or "(none)"
                print(f"[Local secrets (machine-only): {kn['local_secrets_path']} — env={keys}; accounts={accts}]\n")
        if payload.get("guide"):
            print("\n--- Current stage instructions ---\n")
            print(payload["guide"], end="")
    elif payload.get("guide_source"):
        print(f"\nTip: pass `--details` to print verbatim stage instructions ({payload['guide_source']}).")
    return 0
