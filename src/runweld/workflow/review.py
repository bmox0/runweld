"""Stage 5 (review) workflow logic: checks, code review, verification, and fix loops (Layer 2)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from typing import Any

from runweld.core.io import atomic_write_text
from runweld.core.models import TaskRef
from runweld.core.schema import (
    FINDING_KINDS,
    require_nonempty,
    resolve_role_executor,
    utc_now,
)
from runweld.core.verification import case_outcome, normalize_steps, scenario_steps, verification_problems
from runweld.errors import RunweldError
from runweld.factory.config import env_value_is_secret, load_project_knowledge, read_local_secrets
from runweld.git_ops.verify import (
    git,
    head_sha,
    is_ancestor,
    require_clean_tree,
    require_on_branch,
    resolve_commit,
    tracked_dirty_paths,
)
from runweld.guides.loader import browser_tab_script, load_role_guide, load_stage_guide
from runweld.prompts import render_prompt
from runweld.spec.engine import apply_spec_draft, verify_approved_spec_digest
from runweld.state.store import load_state, mutate_state, task_worktree_path
from runweld.workflow.build import (
    _all_phases_done,
    _current_cycle,
    _open_round,
    project_knowledge_lines,
    project_knowledge_summary,
    require_approved_phase_plan,
)
from runweld.workflow.common import WorkflowResult, fmt_exec, resolve_task
from runweld.workflow.guards import (
    record_history,
    require_registered,
    require_stage,
    transition,
)

MAX_FIXES_PER_CYCLE = 2


def _open_fix(cycle: dict[str, Any]) -> dict[str, Any] | None:
    fixes = cycle.get("fixes", [])
    if fixes and fixes[-1]["status"] == "open":
        return fixes[-1]
    return None


def _previous_cycle(st: dict[str, Any], cycle: dict[str, Any]) -> dict[str, Any] | None:
    cycles = (st.get("review") or {}).get("cycles") or []
    for idx, c in enumerate(cycles):
        if c.get("id") == cycle.get("id") and idx > 0:
            return cycles[idx - 1]
    if len(cycles) >= 2 and cycles[-1].get("id") == cycle.get("id"):
        return cycles[-2]
    return None


def _review_assignment(
    st: dict[str, Any],
    cycle: dict[str, Any],
    head: str,
    *,
    tree: Path | None = None,
) -> tuple[str, str, str]:
    """Return the assignment ID, exact commit range, and reviewer scope."""
    finished_fixes = [f for f in cycle["fixes"] if f["status"] == "done"]
    task_base = st["base"]
    assignment = f"cycle-{cycle['id']}-initial"
    baseline = None
    if finished_fixes:
        assignment = f"cycle-{cycle['id']}-fix-{len(finished_fixes)}"
        baseline = finished_fixes[-1].get("before_head")
    elif cycle["id"] > 1:
        prev_cycle = _previous_cycle(st, cycle)
        prev_reviews = (prev_cycle or {}).get("reviews") or []
        if prev_reviews:
            baseline = prev_reviews[-1].get("head")

    if tree is None:
        raw_wt = st.get("worktree")
        if isinstance(raw_wt, str) and raw_wt.strip():
            tree = Path(raw_wt)
    if isinstance(baseline, str) and baseline.strip() and tree is not None and tree.is_dir():
        baseline = baseline.strip()
        try:
            baseline = resolve_commit(tree, baseline)
        except RunweldError:
            baseline = task_base
        if baseline not in (task_base, head) and is_ancestor(tree, baseline, head):
            return assignment, f"{baseline}..{head}", "delta"
    return assignment, f"{task_base}..{head}", "full"


def prior_cycle_review_notes(st: dict[str, Any], cycle: dict[str, Any]) -> list[str]:
    """Return markdown lines summarizing prior-cycle open findings and round notes to verify closed on Cycle 2+."""
    if cycle.get("id", 1) <= 1:
        return []
    items: list[str] = []
    prev_cycle = _previous_cycle(st, cycle)
    if prev_cycle is not None:
        for f in prev_cycle.get("findings") or []:
            if f.get("kind") in ("defect", "convention") and f.get("status", "open") == "open":
                where = f"{f['where']} " if f.get("where") else ""
                items.append(f"  - Prior Cycle {prev_cycle['id']} finding `{f['id']}` ({f['kind']}): {where}{f['text']}".strip())
    rnd_n = cycle.get("round")
    if rnd_n is not None:
        rnd = next((r for r in (st.get("rounds") or []) if r.get("n") == rnd_n), None)
        if isinstance(rnd, dict):
            if rnd.get("conflict"):
                items.append(f"  - R{rnd_n} merge conflict: {rnd['conflict']}")
            taken = set(rnd.get("notes") or [])
            for n in st.get("notes") or []:
                if n.get("n") in taken:
                    items.append(f"  - R{rnd_n} note #{n['n']} [{n.get('cause', '')}]: {n.get('text', '')}")
    if not items:
        return []
    return [
        f"- **Prior cycle / feedback items to verify closed (Cycle {cycle['id']}):**",
        *items,
    ]


def checks_satisfied(st: dict[str, Any], cycle: dict[str, Any], head: str) -> tuple[bool, list[str], list[str]]:
    """Return (all_recorded, missing_cmds, failed_required_cmds) for exact HEAD."""
    full_cmds = list((st["run"].get("checks") or {}).get("full") or [])
    req_list = list((st["run"].get("checks") or {}).get("required") or [])
    req_cmds = set(req_list)
    expected_cmds = list(dict.fromkeys([*full_cmds, *req_list]))
    recorded = {
        rec["cmd"]: rec
        for rec in cycle.get("checks", [])
        if rec.get("head") == head
    }
    missing = [c for c in expected_cmds if c not in recorded]
    failed_req = [c for c in expected_cmds if c in recorded and recorded[c]["exit_code"] != 0 and c in req_cmds]
    return len(missing) == 0, missing, failed_req


def verify_secret_values(task_ref: TaskRef) -> tuple[str, ...]:
    local = read_local_secrets(task_ref.project)
    env = local.get("env") or {}
    values = {
        value for key, value in {**os.environ, **env}.items()
        if isinstance(value, str) and env_value_is_secret(key, value, local=key in env)
    }
    values.update(value for value in (local.get("accounts") or {}).values() if isinstance(value, str) and value)
    return tuple(values)


def verify_brief_lines(st: dict[str, Any], cases: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    run = st["run"]
    problems = verification_problems(run, st["plan"]["done_cases"])
    if problems:
        raise RunweldError("bad-verification", "\n".join(problems))
    runtime = run.get("runtime") or {}
    context = [
        f"- **{label}:** {runtime[key]}"
        for key, label in (("dev", "Dev command"), ("url", "App URL"), ("e2e", "E2E verification"))
        if runtime.get(key)
    ]
    lines = []
    for case in cases:
        scenario = run["verification"][str(case["n"])]
        lines.append(f"### Done #{case['n']} — {case['text']}")
        lines.extend(f"- `{step}` — {instruction}" for step, instruction in scenario_steps(scenario).items())
        lines.extend(f"- **Required {need}** — {run['requirements'][need]}" for need in scenario["needs"])
        lines.append("- **Permitted mocks** — " + (", ".join(scenario["mocks"]) or "none"))
    return context, lines or ["- No automated Done cases."]


def verification_history(st: dict[str, Any], case: int) -> list[dict[str, Any]]:
    return [
        result for cycle in st["review"]["cycles"] for result in cycle["results"]
        if result["case"] == case
    ]


def earlier_capture_paths(history: list[dict[str, Any]]) -> frozenset[str]:
    return frozenset(
        step["capture"] for result in history for step in result.get("steps", [])
        if step.get("capture")
    )


def current_verify_results(
    st: dict[str, Any],
    cycle: dict[str, Any],
    head: str,
    artifacts: Path,
    *,
    records: list[dict[str, Any]] | None = None,
) -> dict[int, dict[str, Any]]:
    """Select the latest result for each case with intact evidence on the requested revision."""
    if records is None:
        records = cycle["results"]
    latest = {
        r["case"]: r for r in records
        if r.get("head") == head and r.get("cycle") == cycle["id"]
    }
    if verification_problems(st["run"], st["plan"]["done_cases"]):
        return {}
    scenarios = st["run"].get("verification") or {}
    valid = {}
    for case, record in latest.items():
        scenario = scenarios.get(str(case))
        if not scenario or not record.get("id"):
            continue
        try:
            steps = normalize_steps(record.get("steps"), scenario, artifacts)
        except RunweldError:
            continue
        if steps == record["steps"] and case_outcome(steps) == record.get("outcome"):
            valid[case] = record
    return valid


def review_evidence_records(
    st: dict[str, Any], cycle: dict[str, Any], head: str, kind: str,
) -> list[dict[str, Any]]:
    key = "reviews" if kind == "reviewer" else "results"
    records = cycle[key]
    last = next(iter(reversed(st["judge"]["verdicts"])), {})
    if last.get("kind") == "evidence-owed" and last.get("cycle") == cycle["id"] and last.get("head") == head and last.get("owed") == kind:
        prior = last.get(f"prior_{key}")
        if isinstance(prior, int):
            return records[prior:]
        return [r for r in records if str(r.get("at") or "") > last["at"]]
    return records


def missing_verify_cases(
    st: dict[str, Any], cycle: dict[str, Any], head: str, artifacts: Path,
    results: dict[int, dict[str, Any]],
) -> set[int]:
    auto_cases = {c["n"] for c in st["plan"]["done_cases"] if not c["manual"]}
    missing = auto_cases - results.keys()
    requested = review_evidence_records(st, cycle, head, "verify")
    if requested is not cycle["results"]:
        last = st["judge"]["verdicts"][-1]
        fresh = current_verify_results(st, cycle, head, artifacts, records=requested)
        missing.update(set(last.get("cases") or auto_cases) - fresh.keys())
    return missing


def require_passing_verification(
    st: dict[str, Any], cycle: dict[str, Any], head: str, artifacts: Path,
) -> None:
    results = current_verify_results(st, cycle, head, artifacts)
    incomplete = [
        str(case["n"]) for case in st["plan"]["done_cases"]
        if not case["manual"] and results.get(case["n"], {}).get("outcome") != "passed"
    ]
    if incomplete:
        raise RunweldError(
            "verify-incomplete", f"Done case(s) {', '.join(incomplete)} lack passing step evidence at HEAD {head[:12]}",
            "rerun the complete scenario and record fresh evidence for each case",
        )


def judge_verify_lines(st: dict[str, Any], cycle: dict[str, Any], head: str, artifacts: Path) -> list[str]:
    results = current_verify_results(st, cycle, head, artifacts)
    lines = []
    for case in st["plan"]["done_cases"]:
        if case["manual"]:
            continue
        result = results.get(case["n"])
        if result is None:
            lines.append(f"- Done #{case['n']} — missing current step evidence")
            continue
        retry = f" (retry of `{result['retry_of']}`)" if result.get("retry_of") else ""
        lines.append(f"- Done #{case['n']} — {result['outcome']} (`{result['id']}`){retry}")
        for step in result["steps"]:
            detail = f" — {step['detail']}" if step["detail"] else ""
            capture = f" — `{step['capture']}`" if step["capture"] else ""
            mock = f" — mock: {step['mock']}" if step["mock"] else ""
            lines.append(f"  - `{step['step']}` — {step['outcome']}{detail}{capture}{mock}")
    return ["", "## Verification steps", "", *lines] if lines else []


def require_cycle_evidence_ready(
    st: dict[str, Any],
    tree: Path,
    artifacts: Path,
    *,
    allow_e2e_exception: bool = False,
) -> tuple[dict[str, Any], str]:
    """Require checks, review, and (for automated Done cases) verify evidence to be complete on current HEAD."""
    require_approved_phase_plan(st)
    cycle = _current_cycle(st)
    if _open_fix(cycle):
        raise RunweldError(
            "fix-open",
            "close the open fix first",
            f"run `runweld review fix done {st['id']}`",
        )
    cur_head = head_sha(tree)
    all_chk, missing_chk, _failed_req = checks_satisfied(st, cycle, cur_head)
    if not all_chk:
        raise RunweldError(
            "checks-missing",
            f"missing check record(s) at HEAD {cur_head[:12]}: {', '.join(missing_chk)}",
            "run each check and record it with `runweld review checks record`",
        )
    exp_assign, exp_range, _ = _review_assignment(st, cycle, cur_head, tree=tree)
    reviews = review_evidence_records(st, cycle, cur_head, "reviewer")
    reviewed = any(r["assignment"] == exp_assign and r["range"] == exp_range for r in reviews)
    if not reviewed:
        raise RunweldError(
            "review-missing",
            f"review `{exp_assign}` ({exp_range}) is not completed",
            f"run `runweld review complete {st['id']} --assignment {exp_assign} --range {exp_range}`",
        )
    if not allow_e2e_exception:
        recorded = current_verify_results(st, cycle, cur_head, artifacts)
        missing_cases = missing_verify_cases(st, cycle, cur_head, artifacts, recorded)
        if missing_cases:
            raise RunweldError(
                "verify-missing",
                f"missing verify result(s) for Done case(s) {sorted(missing_cases)} at HEAD {cur_head[:12]}",
                f"record them via `runweld review verify result {st['id']} ...` before requesting a verdict",
            )
    return cycle, cur_head


def require_verifier_ready(st: dict[str, Any], tree: Path, artifacts: Path) -> tuple[dict[str, Any], str]:
    cycle, head = require_cycle_evidence_ready(st, tree, artifacts, allow_e2e_exception=True)
    _, _, failed = checks_satisfied(st, cycle, head)
    if failed:
        raise RunweldError("mandatory-check-failed", f"rerun failed mandatory check(s): {', '.join(failed)}")
    return cycle, head


def open_defects_and_failures(st: dict[str, Any], cycle: dict[str, Any], head: str) -> list[dict[str, Any]]:
    """Return the unified open fix list: failed checks, open defects/conventions, failed verify cases."""
    items: list[dict[str, Any]] = []
    # Failed full checks on current HEAD
    latest_checks: dict[str, dict[str, Any]] = {}
    for rec in cycle.get("checks", []):
        if rec.get("head") == head:
            latest_checks[rec["cmd"]] = rec
    for idx, (cmd, rec) in enumerate(latest_checks.items(), start=1):
        if rec["exit_code"] != 0:
            items.append({"id": f"check-{idx}", "kind": "check", "summary": f"`{cmd}` exited {rec['exit_code']}"})
    # Open defects and convention violations not closed by a later fix
    for f in cycle.get("findings", []):
        if f["kind"] in ("defect", "convention") and f.get("status", "open") == "open":
            items.append({"id": f["id"], "kind": f["kind"], "summary": f"{f.get('where') or ''} {f['text']}".strip()})
    # Latest verify outcome per case
    latest_res: dict[int, dict[str, Any]] = {}
    for r in cycle.get("results", []):
        if r.get("head") == head:
            latest_res[r["case"]] = r
    for case_n, r in sorted(latest_res.items()):
        if r["outcome"] == "failed":
            items.append({"id": f"done-{case_n}", "kind": "verify", "summary": r.get("detail") or f"Done #{case_n} failed"})
    return items


# ---------------------------------------------------------------------------
# Stage 5: review {start|checks record|brief|finding|complete|verify|fix|guide}
# ---------------------------------------------------------------------------


def review_guide(_args: Any = None) -> WorkflowResult:
    text = load_stage_guide("review")
    raw = text[:-1] if text.endswith("\n") else text
    return WorkflowResult(data={"stage": "review", "guide": text}, raw_text=raw)


def review_start(args: Any) -> WorkflowResult:
    """Transition build -> review: apply approved spec and open review cycle."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        require_approved_phase_plan(st)
        if _open_round(st):
            raise RunweldError("round-open", "close the open round via `runweld build round done` before starting review")
        if not _all_phases_done(st):
            undone = [p["n"] for p in st["plan"]["phases"] if p["status"] != "done"]
            raise RunweldError(
                "phases-open",
                f"phase(s) {undone} are not done yet",
                "complete all phases before starting Review",
            )
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        require_clean_tree(tree)

        # Verify approved spec.md has not drifted, then apply OpenSpec delta to docs/spec/ and commit alone
        verify_approved_spec_digest(st, tdir / "spec.md")
        spec_res = {"applied": False} if st["spec"].get("none") else apply_spec_draft(tree, tdir / "spec.md", st["base"], st["folder"])
        if spec_res["applied"]:
            git("add", "docs/spec", cwd=tree)
            if git("diff", "--cached", "--name-only", cwd=tree).stdout.strip():
                git("commit", "-m", f"docs(spec): apply specification for {tid}", cwd=tree)
            st["spec"]["applied_commit"] = head_sha(tree)
            st["spec"]["status"] = "applied"

        cycle_id = len(st["review"]["cycles"]) + 1
        cycle = {
            "id": cycle_id,
            "round": None,
            "head": head_sha(tree),
            "checks": [],
            "reviews": [],
            "findings": [],
            "results": [],
            "fixes": [],
            "at": utc_now(),
        }
        st["review"]["cycles"].append(cycle)
        transition(st, "review", action="review.start", detail=f"cycle={cycle_id}")

    lines = [
        f"Opened review cycle {cycle_id} for `{tid}` (HEAD: {cycle['head'][:12]}).",
        f"Run checks, reviewer, and verify — see `runweld next {tid}`.",
    ]
    return WorkflowResult(data=cycle, lines=lines)


def review_checks_record(args: Any) -> WorkflowResult:
    """Record a project check run performed by the agent, strictly bound to exact HEAD."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    cmd_str = require_nonempty(args.cmd, "--cmd")
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        cycle = _current_cycle(st)
        if _open_fix(cycle):
            raise RunweldError("fix-open", "cannot record cycle checks while a fix is still open", f"close the fix via `runweld review fix done {tid}` first")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        cur_head = head_sha(tree)
        req_head = resolve_commit(tree, args.head) if args.head else cur_head
        if req_head != cur_head:
            raise RunweldError(
                "stale-head",
                f"--head {req_head[:12]} does not match current HEAD {cur_head[:12]}",
                "rerun the check on the current HEAD and record it again",
            )
        configured = set((st["run"].get("checks") or {}).get("full") or []) | set((st["run"].get("checks") or {}).get("required") or [])
        if configured and cmd_str not in configured:
            raise RunweldError("unknown-check", f"command {cmd_str!r} is not configured in checks.full/required", f"configured: {sorted(configured)}")
        if cmd_str in set((st["run"].get("checks") or {}).get("required") or []):
            require_clean_tree(tree)
        if args.log and not Path(args.log).is_file():
            raise RunweldError("missing-log", f"check log file {args.log!r} does not exist")

        rec = {
            "cmd": cmd_str,
            "exit_code": int(args.exit_code),
            "head": cur_head,
            "log": args.log,
            "at": utc_now(),
        }
        cycle["checks"].append(rec)
        cycle["head"] = cur_head
        record_history(st, "review.checks.record", f"{cmd_str} -> exit {rec['exit_code']}")
    return WorkflowResult(
        data=rec,
        lines=[f"Recorded check `{cmd_str}` (exit {rec['exit_code']}) at {cur_head[:12]}."],
    )


def review_brief(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "review")
    cycle = _current_cycle(st)
    tree = task_worktree_path(task_ref, st)
    cur_head = head_sha(tree)
    assignment, commit_range, scope = _review_assignment(st, cycle, cur_head, tree=tree)
    ec = resolve_role_executor(st["run"], "reviewer", reviewer_scope=scope)
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = [*project_knowledge_lines(knowledge), *prior_cycle_review_notes(st, cycle)]
    brief_path = tdir / "briefs" / f"reviewer-{assignment}.md"
    content = render_prompt(
        "reviewer",
        task_id=tid,
        assignment=assignment,
        executor=fmt_exec(ec),
        worktree=str(tree),
        branch=st["branch"],
        commit_range=commit_range,
        range_scope=f" ({scope.title()})",
        spec_file=str(tdir / "spec.md"),
        plan_file=str(tdir / "plan.md"),
        knowledge_block="\n".join(knowledge_lines),
        output_instructions=(
            f'- **Record finding:** `runweld review finding {tid} --assignment {assignment} --range {commit_range} '
            f'--kind defect|convention|observation --where FILE:LINE --text "..."`\n'
            f"- **Complete review:** `runweld review complete {tid} --assignment {assignment} --range {commit_range}`"
        ),
        role_guide=load_role_guide("reviewer").strip(),
    )
    atomic_write_text(brief_path, content)
    return WorkflowResult(
        data={
            "id": tid,
            "assignment": assignment,
            "range": commit_range,
            "scope": scope,
            "executor": ec,
            "brief": str(brief_path),
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        lines=[f"Wrote reviewer brief (reviewer): {brief_path}"],
    )


def review_finding(args: Any) -> WorkflowResult:
    """Record a review finding bound to its assignment and commit range."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    if args.kind not in FINDING_KINDS:
        raise RunweldError("bad-kind", f"invalid finding kind {args.kind!r}")
    if args.kind == "defect" and not args.where:
        raise RunweldError("missing-where", "defects require `--where FILE:LINE`")
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        cycle = _current_cycle(st)
        if _open_fix(cycle):
            raise RunweldError("fix-open", "cannot record findings while a fix is open")
        tree = task_worktree_path(task_ref, st)
        cur_head = head_sha(tree)
        exp_assign, exp_range, _ = _review_assignment(st, cycle, cur_head, tree=tree)
        if args.assignment != exp_assign or args.range != exp_range:
            raise RunweldError(
                "review-target-mismatch",
                f"got ({args.assignment}, {args.range}), expected ({exp_assign}, {exp_range})",
                "re-generate the current reviewer brief and use its exact --assignment and --range",
            )
        prefix = {"defect": "D", "convention": "C", "observation": "O", "unjudged": "U"}[args.kind]
        count = sum(1 for f in cycle["findings"] if f["kind"] == args.kind) + 1
        fid = f"{prefix}{count}"
        finding = {
            "id": fid,
            "kind": args.kind,
            "where": args.where,
            "source": args.source,
            "text": require_nonempty(args.text, "--text"),
            "again": args.again,
            "assignment": args.assignment,
            "range": args.range,
            "status": "open",
            "at": utc_now(),
        }
        cycle["findings"].append(finding)
        record_history(st, "review.finding", f"{fid} ({args.kind})")
    return WorkflowResult(
        data=finding,
        lines=[f"Recorded finding {fid} ({args.kind}) for `{tid}`."],
    )


def review_complete(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        cycle = _current_cycle(st)
        if _open_fix(cycle):
            raise RunweldError("fix-open", "cannot complete review while a fix is open")
        tree = task_worktree_path(task_ref, st)
        cur_head = head_sha(tree)
        exp_assign, exp_range, scope = _review_assignment(st, cycle, cur_head, tree=tree)
        if args.assignment != exp_assign or args.range != exp_range:
            raise RunweldError(
                "review-target-mismatch",
                f"got ({args.assignment}, {args.range}), expected ({exp_assign}, {exp_range})",
                "complete the exact active review assignment and range",
            )
        entry = {
            "assignment": exp_assign, "range": exp_range, "head": cur_head, "at": utc_now(),
            "scope": scope, "executor": resolve_role_executor(st["run"], "reviewer", reviewer_scope=scope),
        }
        cycle["reviews"].append(entry)
        record_history(st, "review.complete", f"{exp_assign} ({exp_range})")
    return WorkflowResult(
        data=entry,
        lines=[f"Completed review `{exp_assign}` for `{tid}`."],
    )


def review_verify_brief(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "review")
    cycle = _current_cycle(st)
    tree = task_worktree_path(task_ref, st)
    _, cur_head = require_verifier_ready(st, tree, tdir / "artifacts")
    ec = resolve_role_executor(st["run"], "verifier")
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = project_knowledge_lines(knowledge)
    verify_note = getattr(args, "note", None)
    if isinstance(verify_note, str) and verify_note.strip():
        knowledge_lines.append(f"- **Incremental verify note:** {verify_note.strip()}")

    auto_cases = [c for c in st["plan"]["done_cases"] if not c["manual"]]
    if args.cases:
        try:
            wanted = {int(x) for x in args.cases.split(",") if x.strip()}
        except ValueError:
            raise RunweldError("unknown-case", "--cases must contain comma-separated Done numbers") from None
        valid_ids = {c["n"] for c in auto_cases}
        unknown = wanted - valid_ids
        if unknown:
            raise RunweldError("unknown-case", f"unknown Done case(s): {sorted(unknown)}")
        auto_cases = [c for c in auto_cases if c["n"] in wanted]

    brief_path = tdir / "briefs" / f"verify-cycle-{cycle['id']}.md"
    context, case_lines = verify_brief_lines(st, auto_cases)
    knowledge_lines.extend(context)
    content = render_prompt(
        "verifier",
        task_id=tid,
        cycle_id=cycle["id"],
        executor=fmt_exec(ec),
        worktree=str(tree),
        head=cur_head,
        artifacts_dir=str(tdir / "artifacts"),
        knowledge_block="\n".join(knowledge_lines),
        output_instructions=(
            f"- **Record result:** `runweld review verify result {tid} --cycle {cycle['id']} --head {cur_head} "
            f"--case N --steps-json '[{{\"step\":\"setup\",\"outcome\":\"passed\",\"capture\":\"seed.log\"}}, ...]'`\n"
            "- Report all required steps in order. Save fresh captures under task artifacts for passed and failed steps. "
            "Include detail for failed and not-reached steps, and name the approved mock if used. "
            "Use a fresh capture path for each step and each retry. Continue independent steps and cleanup.\n"
            f"- **Standalone final images:** save any additional final-version PNG/JPEG/WebP screenshots (<= 3 MiB, no symlinks) "
            f"under `{tdir / 'artifacts' / 'final' / cur_head}/` (repo-relative convention: `artifacts/final/{cur_head}/`)."
        ),
        cases_block="\n".join(case_lines),
    )
    atomic_write_text(brief_path, content)
    return WorkflowResult(
        data={
            "id": tid,
            "cycle": cycle["id"],
            "head": cur_head,
            "cases": [c["n"] for c in auto_cases],
            "executor": ec,
            "brief": str(brief_path),
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        lines=[f"Wrote verify brief: {brief_path}"],
    )


def review_verify_result(args: Any) -> WorkflowResult:
    """Record the complete scenario with captures bound to the current cycle and HEAD."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tdir = task_ref.task_dir
    try:
        raw_steps = json.loads(args.steps_json)
    except json.JSONDecodeError as exc:
        raise RunweldError("bad-steps", f"--steps-json must be valid JSON: {exc.msg}") from exc

    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        artifacts = tdir / "artifacts"
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        if tracked_dirty_paths(tree):
            raise RunweldError("dirty-tree", "restore tracked files before recording verification evidence")
        cycle, cur_head = require_verifier_ready(st, tree, artifacts)
        if args.cycle != cycle["id"] or args.head != cur_head:
            raise RunweldError(
                "verify-target-mismatch",
                f"got (cycle={args.cycle}, head={args.head[:12]}), expected (cycle={cycle['id']}, head={cur_head[:12]})",
                "record results against the current cycle and exact HEAD",
            )
        cases = st["plan"]["done_cases"]
        if args.case not in {c["n"] for c in cases if not c["manual"]}:
            raise RunweldError("unknown-case", f"Done #{args.case} is not an automated case")
        problems = verification_problems(st["run"], cases)
        if problems:
            raise RunweldError("bad-verification", "\n".join(problems))
        prior = verification_history(st, args.case)
        steps = normalize_steps(
            raw_steps, st["run"]["verification"][str(args.case)], artifacts,
            secrets=verify_secret_values(task_ref), prior_captures=earlier_capture_paths(prior),
        )
        outcome = case_outcome(steps)
        if args.outcome is not None and args.outcome != outcome:
            raise RunweldError("bad-steps", "reported case outcome contradicts its step evidence")
        if args.width is not None and args.width <= 0:
            raise RunweldError("bad-steps", "width must be a positive integer")

        target = next((s for s in steps if s["outcome"] == outcome and outcome != "passed"), None)
        if target is None:
            target = next(s for s in steps if s["step"] == "expected")
        rec = {
            "id": f"cycle-{cycle['id']}-case-{args.case}-attempt-{len(prior) + 1}",
            "retry_of": prior[-1].get("id") if prior else None,
            "case": args.case,
            "outcome": outcome,
            "capture": target["capture"],
            "detail": target["detail"],
            "width": args.width,
            "cycle": cycle["id"],
            "head": cur_head,
            "steps": steps,
            "at": utc_now(),
        }
        cycle["results"].append(rec)
        record_history(st, "review.verify.result", f"case #{args.case} -> {outcome}")
    return WorkflowResult(
        data=rec,
        lines=[f"Recorded verify result for Done #{args.case}: {outcome}."],
    )


def review_verify_browser(args: Any) -> int:
    """Delegate browser verification subcommands to tab.mjs."""
    script = browser_tab_script()
    browser_args = list(args.browser_args or ["help"])
    proc = subprocess.run(["node", str(script), *browser_args], check=False)
    return proc.returncode


# ---------------------------------------------------------------------------
# Stage 5b: review fix {start|brief|report|done}
# ---------------------------------------------------------------------------


def review_fix_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        # Allow starting a code/check fix before running expensive E2E verification;
        # judge still strictly requires complete verify evidence before verdict.
        cycle, cur_head = require_cycle_evidence_ready(st, tree, task_ref.task_dir / "artifacts", allow_e2e_exception=True)
        if len(cycle["fixes"]) >= MAX_FIXES_PER_CYCLE:
            raise RunweldError(
                "fixes-spent",
                f"cycle {cycle['id']} has reached the limit of {MAX_FIXES_PER_CYCLE} fixes",
                f"hand off to judge via `runweld judge brief {tid}`",
            )
        items = open_defects_and_failures(st, cycle, cur_head)
        if not items:
            raise RunweldError("nothing-open", "there are no open defects, convention violations, failed checks, or failed verify cases to fix")
        fix = {
            "n": len(cycle["fixes"]) + 1,
            "items": items,
            "status": "open",
            "before_head": cur_head,
            "report": None,
            "at": utc_now(),
        }
        cycle["fixes"].append(fix)
        record_history(st, "review.fix.start", f"cycle {cycle['id']} fix {fix['n']} ({len(items)} item(s))")
    return WorkflowResult(
        data=fix,
        lines=[f"Opened Fix {fix['n']} in cycle {cycle['id']} ({len(items)} item(s))."],
    )


def review_fix_brief(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "review")
    cycle = _current_cycle(st)
    fix = _open_fix(cycle)
    if not fix:
        raise RunweldError("no-open-fix", "no open fix to brief")
    tree = task_worktree_path(task_ref, st)
    ec = resolve_role_executor(st["run"], "implementer")
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = project_knowledge_lines(knowledge)
    brief_path = tdir / "briefs" / f"fix-c{cycle['id']}-{fix['n']}.md"
    content = render_prompt(
        "implementer-fix",
        task_id=tid,
        cycle_id=cycle["id"],
        fix_n=fix["n"],
        executor=fmt_exec(ec),
        worktree=str(tree),
        branch=st["branch"],
        knowledge_block="\n".join(knowledge_lines),
        items_block="\n".join(f"- `{i['id']}` ({i['kind']}): {i['summary']}" for i in fix["items"]),
        output_instructions=f'Report with: `runweld review fix report {tid} --became "..." [--commit <sha>]`',
        role_guide=load_role_guide("implementer").strip(),
    )
    atomic_write_text(brief_path, content)
    return WorkflowResult(
        data={
            "id": tid,
            "fix": fix["n"],
            "executor": ec,
            "brief": str(brief_path),
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        lines=[f"Wrote fix brief: {brief_path}"],
    )


def review_fix_report(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    became = require_nonempty(args.became, "--became")
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        cycle = _current_cycle(st)
        fix = _open_fix(cycle)
        if not fix:
            raise RunweldError("no-open-fix", "no open fix to report")
        fix["report"] = {"became": became, "commits": list(args.commit or []), "at": utc_now()}
        record_history(st, "review.fix.report", f"fix {fix['n']}")
    return WorkflowResult(data=fix["report"], lines=[f"Recorded report for Fix {fix['n']}."])


def review_fix_done(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        cycle = _current_cycle(st)
        fix = _open_fix(cycle)
        if not fix:
            raise RunweldError("no-open-fix", "no open fix to close")
        if not fix.get("report"):
            raise RunweldError("no-report", "record a fix report before closing the fix", f"run `runweld review fix report {tid} --became ...`")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        require_clean_tree(tree)
        for sha in fix["report"]["commits"]:
            if not is_ancestor(tree, resolve_commit(tree, sha), "HEAD"):
                raise RunweldError("bad-commit", f"commit {sha} is not an ancestor of HEAD")
        fix["status"] = "done"
        fix["after_head"] = head_sha(tree)
        # Mark addressed defects closed (re-review can reopen via --again)
        taken_ids = {i["id"] for i in fix["items"]}
        for f in cycle["findings"]:
            if f["id"] in taken_ids:
                f["status"] = "fixed"
        cycle["head"] = head_sha(tree)
        blocker = st.get("build_blocker") or {}
        if blocker.get("stage") == "review" and blocker.get("subkey") == f"fix-c{cycle['id']}-{fix['n']}":
            st["build_blocker"] = None
        record_history(st, "review.fix.done", f"fix {fix['n']} at {cycle['head'][:12]}")
    return WorkflowResult(
        data={"id": tid, "fix": fix["n"], "head": cycle["head"]},
        lines=[f"Closed Fix {fix['n']} at {cycle['head'][:12]}. Re-run checks & targeted review/verify (`runweld next {tid}`)."],
    )
