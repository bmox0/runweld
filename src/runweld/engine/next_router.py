"""Progressive-disclosure `runweld next` router (Runweld v9 Global Factory)."""

from __future__ import annotations

import json
import os
from typing import Any

from runweld.cli.commands.build_review import (
    MAX_FIXES_PER_CYCLE,
    _open_fix,
    _open_round,
    _review_assignment,
    checks_satisfied,
    open_defects_and_failures,
)
from runweld.engine.machine import herdr_handoff_commands
from runweld.errors import RunweldError
from runweld.factory.config import load_effective_project_config, load_project_knowledge
from runweld.factory.models import TaskRef
from runweld.git_ops.verify import (
    has_head_commit,
    head_sha,
    project_root,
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


def _route_task(task_ref: TaskRef, st: dict[str, Any], *, direct: bool = False) -> dict[str, Any]:
    tdir = task_ref.task_dir
    tree = task_worktree_path(task_ref, st)
    tid = st["id"]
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

    # Terminal / cleanup states
    if status == "merged":
        pending = (st.get("finish") or {}).get("cleanup_pending") or []
        if pending:
            actions.append(_act("run", f"Remove leftover ignored files ({', '.join(pending)}) and finish cleanup", command=f"runweld finish cleanup {tid}"))
        return {
            "scope": "task",
            "project": task_ref.project.key,
            "id": tid,
            "status": status,
            "stage": stage,
            "task_dir": str(tdir),
            "worktree": str(tree),
            "branch": st["branch"],
            "executors": {"primary": prim_label, "secondary": sec_label},
            "actions": actions,
            "guide": None,
            "knowledge": knowledge,
        }
    if status in ("completed", "cancelled"):
        return {
            "scope": "task",
            "project": task_ref.project.key,
            "id": tid,
            "status": status,
            "stage": stage,
            "task_dir": str(tdir),
            "worktree": str(tree),
            "branch": st["branch"],
            "executors": {"primary": prim_label, "secondary": sec_label},
            "actions": [],
            "guide": None,
            "knowledge": knowledge,
        }

    # Stage 1: grill (feature or bug)
    if stage == "grill":
        if st["bug"]:
            b = st["discovery"]["bug"]
            guide_ref = "workflow/bug/GUIDE.md"
            if b["status"] == "pending":
                actions.append(_act("work", "Read the bug reproduction guide", command="runweld grill bug guide", role="coordinator"))
                actions.append(_act("run", "Start bug reproduction on base commit", command=f"runweld grill bug start {tid}"))
            else:
                if b["questions"]:
                    actions.append(_act("ask", f"Resolve open bug question(s): {'; '.join(b['questions'])}", checkpoint="grill-bug"))
                actions.append(_act("run", "Save investigation notes or open questions", command=f"runweld grill bug save {tid} --result \"...\""))
                actions.append(_act("run", "Confirm root cause + red test patch", command=f"runweld grill bug done {tid} --result \"...\" --command \"...\" --artifact <path>"))
        else:
            g = st["discovery"]["grill"]
            guide_ref = "workflow/grill/GUIDE.md" if g["status"] == "pending" else "workflow/grill/references/INTERVIEW.md"
            if g["status"] == "pending":
                actions.append(_act("work", "Read the grill interview guide", command="runweld grill guide", role="coordinator"))
                actions.append(_act("run", "Start grill interview with the human", command=f"runweld grill start {tid}"))
                if st["route"]["grill"] != "take":
                    actions.append(_act("run", "Or skip grill if requirements are already crystal clear", command=f"runweld grill skip {tid} --reason \"...\""))
            else:
                if g["questions"]:
                    actions.append(_act("ask", f"Ask human open question(s): {'; '.join(g['questions'])}", checkpoint="grill-questions"))
                actions.append(_act("run", "Save settled answers or clear answered questions", command=f"runweld grill save {tid} --result \"...\" [--clear-questions]"))
                if not g["questions"]:
                    actions.append(_act("ask", "Confirm shared understanding with the human, then finish grill", command=f"runweld grill done {tid} --result \"...\"", checkpoint="grill-confirm"))

    # Stage 2: prototype
    elif stage == "prototype":
        p = st["discovery"]["prototype"]
        guide_ref = "workflow/prototype/GUIDE.md"
        if p["status"] == "pending":
            actions.append(_act("work", "Offer the prototype options from the guide", command="runweld prototype guide", role="coordinator"))
            actions.append(_act("run", "Start prototyping", command=f"runweld prototype start {tid}"))
            if st["route"]["prototype"] != "take":
                actions.append(_act("run", "Or skip prototype if design risk is low", command=f"runweld prototype skip {tid} --reason \"...\""))
        else:
            if p["questions"]:
                actions.append(_act("ask", f"Resolve prototype question(s): {'; '.join(p['questions'])}", checkpoint="prototype-questions"))
            actions.append(_act("run", "Save prototype progress/artifact", command=f"runweld prototype save {tid} --result \"...\" --artifact <path>"))
            if not p["questions"]:
                actions.append(_act("ask", "Have the human pick a variant, then finish prototype", command=f"runweld prototype done {tid} --result \"...\" --artifact <path>", checkpoint="prototype-choice"))

    # Stage 3: spec (OpenSpec before plan — Human Checkpoint #1)
    elif stage == "spec":
        sp = st["spec"]
        guide_ref = "workflow/spec/GUIDE.md"
        spec_file = tdir / "spec.md"
        if sp["status"] == "pending" or not spec_file.is_file():
            actions.append(_act("run", "Initialize standalone OpenSpec draft (`spec.md`)", command=f"runweld spec start {tid}"))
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
                        command=f"runweld spec approve {tid} --by \"<Human>\" --words \"<approval>\"",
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
            actions.append(_act("run", "Initialize implementation plan (`plan.md`)", command=f"runweld plan start {tid}"))
            actions.append(_act("work", "Author `plan.md` (*how* to implement the approved spec) and `summary.md` (<= 350 words)", command="runweld plan guide", role="primary"))
        else:
            cur_digest = sha256_text(read_task_text(plan_file, direct=direct))
            if run_error:
                actions.append(_act("work", f"Fix invalid `{tdir / TASK_RUN_FILENAME}`: {run_error}", command=f"runweld admin run check {tid}", role="coordinator"))
            elif pl.get("compiled_digest") != cur_digest:
                actions.append(_act("run", "Validate and compile `plan.md` into task state", command=f"runweld plan compile {tid}"))
            elif not summary_file.is_file():
                actions.append(_act("work", f"Write structured plan summary (<= 350 words) to `{summary_file}`", role="primary"))
            else:
                actions.append(_act("run", f"Render plan & run.toml review (`{tdir / TASK_RUN_FILENAME}`) and revision hash", command=f"runweld plan review {tid}"))
                actions.append(
                    _act(
                        "ask",
                        f"Present plan summary & executors (primary={prim_label}, secondary={sec_label}) to the human; approval immediately opens `build`",
                        command=f"runweld plan approve {tid} --revision <REV> --by \"<Human>\" --words \"<approval>\"",
                        checkpoint="plan-approval",
                    )
                )

    # Stage 5: build (parallel phases OR open feedback round)
    elif stage == "build":
        guide_ref = "workflow/build/GUIDE.md"
        rnd = _open_round(st)
        handoff = st.get("build_handoff")
        herdr_ws = os.environ.get("HERDR_WORKSPACE_ID")
        herdr_pane = os.environ.get("HERDR_PANE_ID")
        needs_herdr_handoff = bool(
            herdr_ws
            and (
                not handoff
                or (
                    handoff.get("kind") != "herdr"
                    and not (handoff.get("approved_by") and handoff.get("approval_words"))
                )
            )
        )
        if handoff and handoff.get("kind") == "herdr" and herdr_pane and handoff.get("pane") and herdr_pane != handoff["pane"]:
            target_agent = handoff.get("agent") or handoff["pane"]
            actions.append(
                _act(
                    "wait",
                    f"Build is handed off to herdr pane `{handoff['pane']}` (primary={prim_label}, secondary={sec_label}) — do NOT run build/review/judge here; watch that tab until `human-gate`",
                    command=f"herdr agent get {target_agent}",
                    role="coordinator",
                )
            )
        elif needs_herdr_handoff:
            cmds = herdr_handoff_commands(
                tid,
                tree,
                tdir / "briefs" / "build-handoff.md",
                herdr_ws or "$HERDR_WORKSPACE_ID",
                executors.get("primary") or {},
            )
            record_cmd = cmds["record"] + (" --force" if handoff else "")
            actions.append(
                _act(
                    "work",
                    f"Open a fresh herdr tab for build using approved executors (primary={prim_label}, secondary={sec_label}) — never run build/review/judge in this orchestrator tab",
                    command=cmds["tab_create"],
                    role="coordinator",
                )
            )
            actions.append(
                _act(
                    "run",
                    "Record the new herdr build tab handoff (any non-herdr override inside herdr requires explicit human `--by`, `--words`, and `--note`)",
                    command=record_cmd,
                    role="coordinator",
                )
            )
            actions.append(
                _act(
                    "work",
                    f"Start the build coordinator agent in the new herdr pane with approved primary executor ({prim_label})",
                    command=cmds["agent_start"],
                    role="coordinator",
                )
            )
            actions.append(
                _act(
                    "work",
                    "Prompt the build coordinator to read the handoff brief and run build/review/judge in that tab",
                    command=cmds["agent_prompt"],
                    role="coordinator",
                )
            )
        elif rnd:
            if not rnd.get("report"):
                if not (tdir / "briefs" / f"round-{rnd['n']}.md").is_file():
                    actions.append(_act("run", f"Generate brief for Round {rnd['n']} ({rnd['kind']})", command=f"runweld build round brief {tid}", role=f"secondary: {sec_label}"))
                actions.append(_act("work", f"Implement Round {rnd['n']} changes and report", command=f"runweld build round report {tid} --became \"...\" --commit <sha>", role=f"secondary: {sec_label}"))
            else:
                missing_src = [
                    n["n"]
                    for n in st["notes"]
                    if n["n"] in rnd["notes"] and n["author"] == "human" and not n.get("source")
                ]
                if missing_src:
                    for num in missing_src:
                        actions.append(_act("run", f"Tag root-cause source on human note #{num}", command=f"runweld human-gate note edit {num} {tid} --source <P#|missed>"))
                else:
                    actions.append(_act("run", f"Close Round {rnd['n']} and open verification cycle", command=f"runweld build round done {tid}"))
        else:
            phases = st["plan"]["phases"]
            done_nums = {p["n"] for p in phases if p["status"] == "done"}
            if not handoff and phases and all(p["status"] == "waiting" for p in phases):
                actions.append(_act("run", f"Optional: inspect/record separate build session handoff (primary={prim_label}, secondary={sec_label})", command=f"runweld task handoff {tid}"))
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
            if not actions and phases and len(done_nums) == len(phases):
                actions.append(_act("run", "All phases done — apply spec and open parallel review cycle", command=f"runweld review start {tid}"))

    # Stage 6: review (PARALLEL checks + reviewer + verify; bounded fix loop)
    elif stage == "review":
        guide_ref = "workflow/build/references/gate.md"
        cycle = st["review"]["cycles"][-1]
        cur_head = review_head = head_sha(tree)
        handoff = st.get("build_handoff")
        herdr_pane = os.environ.get("HERDR_PANE_ID")
        pq = st["judge"].get("pending_question")
        if (
            handoff
            and handoff.get("kind") == "herdr"
            and herdr_pane
            and handoff.get("pane")
            and herdr_pane != handoff["pane"]
            and not (pq and not pq.get("answer"))
        ):
            target_agent = handoff.get("agent") or handoff["pane"]
            actions.append(
                _act(
                    "wait",
                    f"Review is running in herdr build pane `{handoff['pane']}` — do NOT run review/judge commands here; watch that tab until `human-gate`",
                    command=f"herdr agent get {target_agent}",
                    role="coordinator",
                )
            )
        else:
            fix = _open_fix(cycle)
            if fix:
                if not fix.get("report"):
                    actions.append(_act("run", f"Generate brief for Fix {fix['n']}", command=f"runweld review fix brief {tid}", role="secondary"))
                    actions.append(_act("work", "Fix open items and report", command=f"runweld review fix report {tid} --became \"...\" --commit <sha>", role="secondary"))
                else:
                    actions.append(_act("run", f"Close Fix {fix['n']}", command=f"runweld review fix done {tid}"))
            else:
                all_chk, missing_chk, failed_req = checks_satisfied(st, cycle, cur_head)
                exp_assign, exp_range = _review_assignment(st, cycle, cur_head)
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
                            actions.append(_act("ask", f"Ask human pending judge question before next judge brief: {pq['text']}", command=f"runweld judge answer {tid} --text \"<answer>\"", checkpoint="judge-question"))
                        else:
                            actions.append(_act("run", "All verification evidence ready — brief fresh primary Judge", command=f"runweld judge brief {tid}", role="primary"))

    # Stage 7: judge (verdict + hybrid land)
    elif stage == "judge":
        guide_ref = "workflow/build/references/judge.md"
        pq = st["judge"].get("pending_question")
        verdicts = st["judge"].get("verdicts", [])
        last = verdicts[-1] if verdicts else None
        handoff = st.get("build_handoff")
        herdr_pane = os.environ.get("HERDR_PANE_ID")
        if pq and not pq.get("answer"):
            actions.append(_act("ask", f"Ask human judge question: {pq['text']}", command=f"runweld judge answer {tid} --text \"<answer>\"", checkpoint="judge-question"))
        elif handoff and handoff.get("kind") == "herdr" and herdr_pane and handoff.get("pane") and herdr_pane != handoff["pane"]:
            target_agent = handoff.get("agent") or handoff["pane"]
            actions.append(
                _act(
                    "wait",
                    f"Judge & land are running in herdr build pane `{handoff['pane']}` — do NOT run judge commands here; watch that tab until `human-gate`",
                    command=f"herdr agent get {target_agent}",
                    role="coordinator",
                )
            )
        elif last and last["kind"] == "round" and not last.get("stopped"):
            actions.append(_act("run", "Judge ordered a round — start round", command=f"runweld build round start {tid}"))
        elif last and (last["kind"] == "pass" or last.get("stopped")):
            backups = st["judge"]["land"]["backups"]
            has_current_backup = any(
                (b.get("verdict_head") or b.get("head")) == last["head"]
                and (b.get("cycle") in (None, last["cycle"]))
                for b in backups
            )
            if not has_current_backup:
                actions.append(_act("run", "Create land backup branch & record checked tree_id", command=f"runweld judge land backup {tid}"))
            else:
                actions.append(_act("work", "Shape/squash commits cleanly per the land guide (`runweld judge guide`), then verify tree_id", command=f"runweld judge land verify {tid}", role="coordinator"))
        else:
            actions.append(_act("run", "Generate fresh Judge brief", command=f"runweld judge brief {tid}", role="primary"))

    # Stage 8: human-gate (Human Checkpoint #3)
    elif stage == "human-gate":
        guide_ref = "workflow/build/references/rounds.md"
        page = st["human_gate"].get("page")
        open_notes = [n for n in st["notes"] if n["status"] == "open" and n["cause"] != "task"]
        if not page:
            actions.append(_act("run", "Publish human-gate review guide", command=f"runweld human-gate page write {tid} --guide-file <path>"))
        elif open_notes:
            actions.append(_act("ask", f"{len(open_notes)} human feedback note(s) open — authorize a feedback round", command=f"runweld build round start {tid}", checkpoint="round-authorization"))
        else:
            actions.append(_act("ask", "Present human-gate review guide to the human for acceptance (or record feedback notes)", command=f"runweld human-gate accept {tid} --by \"<Human>\" --words \"<acceptance>\"", checkpoint="human-acceptance"))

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
            end_before = "## The end" if guide_ref == "workflow/grill/GUIDE.md" else None
            guide_text = read_guide_file(guide_ref, end_before=end_before)
        except RunweldError:
            guide_text = None

    return {
        "scope": "task",
        "project": task_ref.project.key,
        "id": tid,
        "status": status,
        "stage": stage,
        "bug": st["bug"],
        "task_dir": str(tdir),
        "worktree": str(tree),
        "branch": st["branch"],
        "executors": {"primary": prim_label, "secondary": sec_label},
        "review_head": review_head,
        "build_handoff": st.get("build_handoff"),
        "actions": actions,
        "guide_source": guide_ref,
        "guide": guide_text,
        "knowledge": knowledge,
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
                actions.append(_act("run", "Initialize a factory repository first", command="runweld factory init <name> <path>"))
            else:
                actions.append(_act("run", "Inspect onboarding requirements for this repository", command="runweld project onboard --check"))
                actions.append(_act("ask", "Onboard or link this repository into a factory (zero files written to repo)", command="runweld project onboard", checkpoint="onboard"))
            onboard_guide_ref = "workflow/run-file/references/project-config.md"
            try:
                onboard_guide = read_guide_file(onboard_guide_ref)
            except RunweldError:
                onboard_guide = None
            payload = {
                "scope": "project",
                "project": str(repo),
                "stage": "onboard",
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
            payload = {
                "scope": "global",
                "factories": [],
                "tasks": [],
                "actions": [_act("run", "Initialize your first Runweld factory repository", command="runweld factory init personal ~/repos/personal-factory")],
                "guide_source": onboard_guide_ref,
                "guide": onboard_guide,
            }
            return _print_next(payload, as_json=args.json, details=args.details)

        open_tasks = []
        actions = []
        for tref, st in list_project_tasks(factory_name=factory_arg):
            if st["status"] == "active" or (st["status"] == "merged" and (st.get("finish") or {}).get("cleanup_pending")):
                open_tasks.append({"project": tref.project.key, "id": tref.task_id, "stage": st["stage"], "status": st["status"], "goal": st["goal"]})
                actions.append(_act("run", f"Resume `{tref.project.key}:{tref.task_id}` (stage: {st['stage']}) — {st['goal']}", command=f"runweld next -p {tref.project.key} {tref.task_id}"))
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

    open_tasks = []
    actions = []
    for tref, st in list_project_tasks(pref):
        if st["status"] == "active" or (st["status"] == "merged" and (st.get("finish") or {}).get("cleanup_pending")):
            open_tasks.append({"id": tref.task_id, "stage": st["stage"], "status": st["status"], "goal": st["goal"]})
            actions.append(_act("run", f"Resume `{tref.task_id}` (stage: {st['stage']}) — {st['goal']}", command=f"runweld next {tref.task_id}"))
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


def _print_next(payload: dict[str, Any], *, as_json: bool, details: bool) -> int:
    if as_json:
        out = dict(payload)
        if not details:
            out.pop("guide", None)
            if isinstance(out.get("knowledge"), dict):
                out["knowledge"] = {
                    k: v for k, v in out["knowledge"].items() if not k.endswith("_md")
                }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if payload["scope"] == "task":
        proj_tag = f" · Project: {payload['project']}" if payload.get("project") else ""
        print(f"Task: {payload['id']} · Status: {payload['status']} · Stage: {payload['stage']}{proj_tag}")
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
        kn = payload.get("knowledge")
        if isinstance(kn, dict) and any(kn.get(k) for k in ("agents_md", "lessons_md", "shared_lessons_md", "local_secrets_path")):
            print("\n--- Project knowledge (from factory) ---\n")
            if kn.get("agents_md"):
                print(f"[AGENTS.md: {kn['agents_path']}]\n{kn['agents_md']}\n")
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
