"""Stage 6 (review) workflow logic: checks, code review, verification, and fix loops (Layer 2)."""

from __future__ import annotations

from pathlib import Path
import subprocess
from typing import Any

from runweld.core.io import atomic_write_text
from runweld.core.schema import (
    FINDING_KINDS,
    VERIFY_OUTCOMES,
    require_nonempty,
    resolve_role_executor,
    utc_now,
)
from runweld.errors import RunweldError
from runweld.factory.config import load_project_knowledge
from runweld.git_ops.verify import (
    changed_files_range,
    git,
    head_sha,
    is_ancestor,
    path_inside_roots,
    require_clean_tree,
    require_on_branch,
    resolve_commit,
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
) -> tuple[str, str]:
    """Return (assignment_id, commit_range) for the current review scope."""
    finished_fixes = [f for f in cycle["fixes"] if f["status"] == "done"]
    if finished_fixes:
        idx = len(finished_fixes)
        base = finished_fixes[-1]["before_head"]
        return f"cycle-{cycle['id']}-fix-{idx}", f"{base}..{head}"

    # On Cycle 2+, use an incremental commit range from the previous cycle's last completed review HEAD
    # whenever that HEAD is a strict ancestor of `head` (falls back to `base..head` if history was rewritten).
    if cycle["id"] > 1:
        prev_cycle = _previous_cycle(st, cycle)
        prev_reviews = (prev_cycle or {}).get("reviews") or []
        if prev_reviews:
            prev_head = prev_reviews[-1].get("head")
            if isinstance(prev_head, str) and prev_head.strip() and prev_head.strip() != head:
                prev_sha = prev_head.strip()
                git_tree = tree
                if git_tree is None:
                    raw_wt = st.get("worktree")
                    if isinstance(raw_wt, str) and raw_wt.strip():
                        cand = Path(raw_wt)
                        if cand.is_dir():
                            git_tree = cand
                if git_tree is not None and git_tree.is_dir() and is_ancestor(git_tree, prev_sha, head):
                    return f"cycle-{cycle['id']}-initial", f"{prev_sha}..{head}"

    return f"cycle-{cycle['id']}-initial", f"{st['base']}..{head}"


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


def require_cycle_evidence_ready(
    st: dict[str, Any],
    tree: Path,
    *,
    allow_e2e_exception: bool = False,
) -> tuple[dict[str, Any], str]:
    """Require checks, review, and (for normal gate) verify evidence to be complete on current HEAD."""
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
    exp_assign, exp_range = _review_assignment(st, cycle, cur_head, tree=tree)
    reviewed = any(r["assignment"] == exp_assign and r["range"] == exp_range for r in cycle.get("reviews", []))
    if not reviewed:
        raise RunweldError(
            "review-missing",
            f"review `{exp_assign}` ({exp_range}) is not completed",
            f"run `runweld review complete {st['id']} --assignment {exp_assign} --range {exp_range}`",
        )
    if cycle["gate_level"] == "normal" and not allow_e2e_exception:
        auto_cases = [c["n"] for c in st["plan"]["done_cases"] if not c["manual"]]
        recorded_cases = {r["case"] for r in cycle.get("results", []) if r.get("head") == cur_head}
        missing_cases = [n for n in auto_cases if n not in recorded_cases]
        if missing_cases:
            raise RunweldError(
                "verify-missing",
                f"missing verify result(s) for Done case(s) {missing_cases} at HEAD {cur_head[:12]}",
                f"record them via `runweld review verify result {st['id']} ...` or pass `--evidence-note` if justified",
            )
    return cycle, cur_head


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
# Stage 6: review {start|checks record|brief|finding|complete|verify|fix|guide}
# ---------------------------------------------------------------------------


def review_guide(_args: Any = None) -> WorkflowResult:
    text = load_stage_guide("review")
    raw = text[:-1] if text.endswith("\n") else text
    return WorkflowResult(data={"stage": "review", "guide": text}, raw_text=raw)


def review_start(args: Any) -> WorkflowResult:
    """Transition build -> review: apply approved spec, compute gate level, open review cycle."""
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        if _open_round(st):
            raise RunweldError("round-open", "close the open round via `runweld build round done` before starting review")
        if not _all_phases_done(st) and not args.note:
            undone = [p["n"] for p in st["plan"]["phases"] if p["status"] != "done"]
            raise RunweldError(
                "phases-open",
                f"phase(s) {undone} are not done yet",
                "complete all phases or pass `--note \"...\"` if intentionally starting review early",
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

        # Auto-promote small gate -> normal if diff touches paths outside phase territories (excluding docs/spec/)
        gate_level = st["plan"]["gate_level"]
        promoted_paths: list[str] = []
        if gate_level == "small":
            all_territories = [p for ph in st["plan"]["phases"] for p in (*ph["territory"], *ph.get("grants", []))]
            for changed in changed_files_range(tree, st["base"], "HEAD"):
                if path_inside_roots(changed, ["docs/spec"]):
                    continue
                if not path_inside_roots(changed, all_territories):
                    promoted_paths.append(changed)
            if promoted_paths:
                gate_level = "normal"

        cycle_id = len(st["review"]["cycles"]) + 1
        cycle = {
            "id": cycle_id,
            "round": None,
            "gate_level": gate_level,
            "promoted_paths": promoted_paths,
            "head": head_sha(tree),
            "checks": [],
            "reviews": [],
            "findings": [],
            "results": [],
            "fixes": [],
            "at": utc_now(),
        }
        st["review"]["cycles"].append(cycle)
        transition(st, "review", action="review.start", detail=f"cycle={cycle_id} gate={gate_level}")

    lines = [
        f"Opened review cycle {cycle_id} for `{tid}` (gate: {gate_level}, HEAD: {cycle['head'][:12]}).",
        f"Run checks, reviewer, and verify in parallel — see `runweld next {tid}`.",
    ]
    if promoted_paths:
        lines.append(f"Auto-promoted gate small -> normal due to outside-territory paths: {', '.join(promoted_paths)}")
    return WorkflowResult(data=cycle, lines=lines)


def review_checks_record(args: Any) -> WorkflowResult:
    """Record a project check run performed by the agent, strictly bound to exact HEAD."""
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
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
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "review")
    cycle = _current_cycle(st)
    tree = task_worktree_path(task_ref, st)
    cur_head = head_sha(tree)
    assignment, commit_range = _review_assignment(st, cycle, cur_head, tree=tree)
    # First review defaults to primary executor; follow-up reviews default to secondary (unless reviewer role overridden)
    is_initial = cycle["id"] == 1 and not [f for f in cycle["fixes"] if f["status"] == "done"]
    tier = "primary" if is_initial else "secondary"
    ec = resolve_role_executor(st["run"], "reviewer", cycle_id=cycle["id"], is_initial_review=is_initial)
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = [*project_knowledge_lines(knowledge), *prior_cycle_review_notes(st, cycle)]
    brief_path = tdir / "briefs" / f"reviewer-{assignment}.md"
    content = render_prompt(
        "reviewer",
        task_id=tid,
        assignment=assignment,
        tier=tier,
        executor=fmt_exec(ec),
        worktree=str(tree),
        branch=st["branch"],
        commit_range=commit_range,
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
            "tier": tier,
            "executor": ec,
            "brief": str(brief_path),
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        lines=[f"Wrote reviewer brief ({tier}): {brief_path}"],
    )


def review_finding(args: Any) -> WorkflowResult:
    """Record a review finding bound to its assignment and commit range."""
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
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
        exp_assign, exp_range = _review_assignment(st, cycle, cur_head, tree=tree)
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
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        cycle = _current_cycle(st)
        if _open_fix(cycle):
            raise RunweldError("fix-open", "cannot complete review while a fix is open")
        tree = task_worktree_path(task_ref, st)
        cur_head = head_sha(tree)
        exp_assign, exp_range = _review_assignment(st, cycle, cur_head, tree=tree)
        if args.assignment != exp_assign or args.range != exp_range:
            raise RunweldError(
                "review-target-mismatch",
                f"got ({args.assignment}, {args.range}), expected ({exp_assign}, {exp_range})",
                "complete the exact active review assignment and range",
            )
        entry = {"assignment": exp_assign, "range": exp_range, "head": cur_head, "at": utc_now()}
        cycle["reviews"].append(entry)
        record_history(st, "review.complete", f"{exp_assign} ({exp_range})")
    return WorkflowResult(
        data=entry,
        lines=[f"Completed review `{exp_assign}` for `{tid}`."],
    )


def review_verify_brief(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "review")
    cycle = _current_cycle(st)
    tree = task_worktree_path(task_ref, st)
    cur_head = head_sha(tree)
    ec = resolve_role_executor(st["run"], "verifier")
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = project_knowledge_lines(knowledge)
    verify_note = getattr(args, "note", None)
    if isinstance(verify_note, str) and verify_note.strip():
        knowledge_lines.append(f"- **Incremental verify note:** {verify_note.strip()}")

    auto_cases = [c for c in st["plan"]["done_cases"] if not c["manual"]] if cycle["gate_level"] == "normal" else []
    if args.cases:
        wanted = {int(x) for x in args.cases.split(",") if x.strip()}
        valid_ids = {c["n"] for c in st["plan"]["done_cases"]}
        unknown = wanted - valid_ids
        if unknown:
            raise RunweldError("unknown-case", f"unknown Done case(s): {sorted(unknown)}")
        auto_cases = [c for c in st["plan"]["done_cases"] if c["n"] in wanted]

    brief_path = tdir / "briefs" / f"verify-cycle-{cycle['id']}.md"
    case_lines = [f"- Case #{c['n']}: {c['text']}" for c in auto_cases] or ["- (no automated Done cases; all marked manual)"]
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
            f"--case N --outcome passed|failed|not-reached --capture PATH`\n"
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
    """Record a verify case outcome bound to cycle, HEAD, and existing capture."""
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tdir = task_ref.task_dir
    project = task_ref.project.checkout
    if args.outcome not in VERIFY_OUTCOMES:
        raise RunweldError("bad-outcome", f"invalid outcome {args.outcome!r}")
    if args.outcome in ("passed", "failed") and not args.capture:
        raise RunweldError("missing-capture", f"outcome `{args.outcome}` requires `--capture PATH`")
    if args.outcome != "passed" and not args.detail:
        raise RunweldError("missing-detail", f"outcome `{args.outcome}` requires `--detail TEXT`")

    capture_path: str | None = None
    if args.capture:
        p = Path(args.capture)
        if not p.is_absolute():
            for base in (tdir / "artifacts", tdir, Path.cwd(), task_ref.worktree, project):
                cand = (base / p).resolve()
                if cand.is_file():
                    p = cand
                    break
        if not p.is_file():
            raise RunweldError("missing-capture-file", f"capture file {args.capture!r} does not exist", "save the screenshot/log file before recording the result")
        capture_path = str(p)

    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        cycle = _current_cycle(st)
        if _open_fix(cycle):
            raise RunweldError("fix-open", "cannot record verify results while a fix is open")
        valid_cases = {c["n"] for c in st["plan"]["done_cases"]}
        if args.case not in valid_cases:
            raise RunweldError("unknown-case", f"Done case #{args.case} does not exist")
        tree = task_worktree_path(task_ref, st)
        cur_head = head_sha(tree)
        if args.cycle != cycle["id"] or resolve_commit(tree, args.head) != cur_head:
            raise RunweldError(
                "verify-target-mismatch",
                f"got (cycle={args.cycle}, head={args.head[:12]}), expected (cycle={cycle['id']}, head={cur_head[:12]})",
                "record results against the current cycle and HEAD",
            )
        rec = {
            "case": args.case,
            "outcome": args.outcome,
            "capture": capture_path,
            "detail": args.detail,
            "width": args.width,
            "cycle": cycle["id"],
            "head": cur_head,
            "at": utc_now(),
        }
        cycle["results"].append(rec)
        record_history(st, "review.verify.result", f"case #{args.case} -> {args.outcome}")
    return WorkflowResult(
        data=rec,
        lines=[f"Recorded verify result for Done #{args.case}: {args.outcome}."],
    )


def review_verify_browser(args: Any) -> int:
    """Delegate browser verification subcommands to tab.mjs."""
    script = browser_tab_script()
    browser_args = list(args.browser_args or ["help"])
    proc = subprocess.run(["node", str(script), *browser_args], check=False)
    return proc.returncode


# ---------------------------------------------------------------------------
# Stage 6b: review fix {start|brief|report|done}
# ---------------------------------------------------------------------------


def review_fix_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        # Allow starting a code/check fix before running expensive E2E verification;
        # judge still strictly requires complete verify evidence before verdict.
        cycle, cur_head = require_cycle_evidence_ready(st, tree, allow_e2e_exception=True)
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
    require_registered(task_ref.project)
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
    require_registered(task_ref.project)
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
    require_registered(task_ref.project)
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
