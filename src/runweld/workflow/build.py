"""Stage 4 (build) workflow logic: phases, territories, decisions, and feedback rounds (Layer 2)."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from shlex import quote
from typing import Any

from runweld.core.defect_history import analyze_defect_history, format_recurrence_brief_block, parse_where_location
from runweld.core.io import atomic_write_text
from runweld.core.models import TaskRef
from runweld.core.phase_checks import assigned_phase_checks, phase_report_problems
from runweld.core.schema import require_nonempty, resolve_role_executor, utc_now, validate_owner_comment
from runweld.core.skills import format_task_skills_block
from runweld.errors import RunweldError
from runweld.factory.config import factory_max_auto_rounds, load_project_knowledge
from runweld.git_ops.verify import (
    changed_files_in_commit,
    changed_files_range,
    commit_is_after_base,
    dirty_paths,
    git,
    head_sha,
    is_ancestor,
    norm_rel,
    path_inside_roots,
    paths_overlap,
    require_clean_tree,
    require_on_branch,
    resolve_commit,
)
from runweld.guides.loader import load_role_guide, load_stage_guide
from runweld.prompts import render_prompt
from runweld.state.store import load_state, mutate_state, task_worktree_path
from runweld.workflow.common import WorkflowResult, fmt_exec, resolve_task
from runweld.workflow.guards import (
    record_history,
    require_registered,
    require_stage,
    transition,
)
from runweld.workflow.workspace import run_task_setup, task_setup_lock

_TRIVIAL_CONFIRMATION_WORDS = frozenset(
    {"yes", "no", "ok", "okay", "y", "n", "да", "нет", "ок", "ага", "угу", "approved"}
)


def project_knowledge_lines(knowledge: dict[str, Any]) -> list[str]:
    """Render factory project knowledge paths (never secret values) as markdown bullet lines."""
    lines: list[str] = []
    if knowledge.get("agents_path"):
        lines.append(f"- **Project AGENTS.md:** `{knowledge['agents_path']}`")
    if knowledge.get("knowledge_path"):
        lines.append(f"- **Project knowledge:** `{knowledge['knowledge_path']}`")
    if knowledge.get("lessons_path"):
        lines.append(f"- **Project lessons:** `{knowledge['lessons_path']}`")
    if knowledge.get("shared_lessons_path"):
        lines.append(f"- **Shared factory lessons:** `{knowledge['shared_lessons_path']}`")
    if knowledge.get("local_secrets_path"):
        parts: list[str] = []
        if knowledge.get("local_secret_env_keys"):
            parts.append("env=" + ", ".join(knowledge["local_secret_env_keys"]))
        if knowledge.get("local_secret_account_keys"):
            parts.append("accounts=" + ", ".join(knowledge["local_secret_account_keys"]))
        suffix = f" ({'; '.join(parts)})" if parts else ""
        lines.append(f"- **Local secrets:** `{knowledge['local_secrets_path']}`{suffix}")
    return lines


def project_knowledge_summary(knowledge: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, secret-safe summary of factory knowledge paths and key names."""
    return {
        "agents_path": knowledge.get("agents_path"),
        "knowledge_path": knowledge.get("knowledge_path"),
        "lessons_path": knowledge.get("lessons_path"),
        "shared_lessons_path": knowledge.get("shared_lessons_path"),
        "local_secrets_path": knowledge.get("local_secrets_path"),
        "local_secret_env_keys": list(knowledge.get("local_secret_env_keys") or []),
        "local_secret_account_keys": list(knowledge.get("local_secret_account_keys") or []),
    }


def _phase_by_n(st: dict[str, Any], n: int) -> dict[str, Any]:
    for ph in st["plan"]["phases"]:
        if ph["n"] == n:
            return ph
    raise RunweldError("no-phase", f"phase {n} does not exist in plan", "check `runweld task status --details`")


def unreported_phase_changes(
    tree: Path, st: dict[str, Any], phase: dict[str, Any], before_head: str, output_head: str, reported: list[str],
) -> dict[str, list[str]]:
    allowed = phase["territory"] + (phase.get("grants") or [])
    siblings = [
        (p["status"], (p.get("report") or {}).get("commits") or [], p["territory"] + (p.get("grants") or []))
        for p in st["plan"]["phases"] if p["n"] != phase["n"]
    ]
    changes = {}
    for sha in git("rev-list", "--reverse", f"{before_head}..{output_head}", cwd=tree).stdout.splitlines():
        if sha in reported:
            continue
        paths = changed_files_in_commit(tree, sha)
        if not paths:
            continue
        if not any(path_inside_roots(path, allowed) for path in paths) and any(
            (status == "in progress" or sha in commits) and all(path_inside_roots(path, roots) for path in paths)
            for status, commits, roots in siblings
        ):
            continue
        changes[sha] = paths
    return changes


def _all_phases_done(st: dict[str, Any]) -> bool:
    return bool(st["plan"]["phases"]) and all(ph["status"] == "done" for ph in st["plan"]["phases"])


def _current_cycle(st: dict[str, Any]) -> dict[str, Any]:
    cycles = st["review"]["cycles"]
    if not cycles:
        raise RunweldError("no-cycle", "review has not been started yet", f"run `runweld review start {st['id']}`")
    return cycles[-1]


def _open_round(st: dict[str, Any]) -> dict[str, Any] | None:
    rounds = st.get("rounds", [])
    if rounds and rounds[-1]["status"] == "open":
        return rounds[-1]
    return None


def open_human_notes(st: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for n in st["notes"] if n["status"] == "open" and n["author"] == "human" and n["cause"] != "task"]


def round_human_notes(st: dict[str, Any], rnd: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for n in st["notes"] if n["n"] in rnd["notes"] and n["author"] == "human" and n["status"] == "in-round"]


# ---------------------------------------------------------------------------
# Stage 4: build
# ---------------------------------------------------------------------------


def build_guide(_args: Any = None) -> WorkflowResult:
    text = load_stage_guide("build")
    raw = text[:-1] if text.endswith("\n") else text
    return WorkflowResult(data={"stage": "build", "guide": text}, raw_text=raw)


def build_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with task_setup_lock(task_ref):
        st_snap = load_state(task_ref)
        require_stage(st_snap, "build")
        if not st_snap["plan"].get("approved"):
            raise RunweldError("plan-unapproved", "plan must be approved before build", f"run `runweld plan approve {tid}`")
        tree = task_worktree_path(task_ref, st_snap)
        require_on_branch(tree, st_snap["branch"])
        # Run setup outside mutate_state to avoid nested SQLite BEGIN IMMEDIATE lock on port allocation
        # and to avoid holding the DB write lock across long-running setup commands.
        info = run_task_setup(task_ref, st_snap, preview=False)
        with mutate_state(task_ref) as st:
            require_stage(st, "build")
            if not st["plan"].get("approved"):
                raise RunweldError("plan-unapproved", "plan must be approved before build", f"run `runweld plan approve {tid}`")
            st["alloc"] = st_snap["alloc"]
            record_history(st, "build.start", f"port={info['port']}")
            imp = fmt_exec(resolve_role_executor(st["run"], "implementer"))
            rev = fmt_exec(resolve_role_executor(st["run"], "reviewer"))
            jdg = fmt_exec(resolve_role_executor(st["run"], "judge"))
            executors = st["run"]["executors"]
            ready_phases = [p["n"] for p in st["plan"]["phases"] if p["status"] == "waiting" and not p["waits"]]
    return WorkflowResult(
        data={"id": tid, "stage": "build", "worktree": str(tree), "executors": executors, "setup": info},
        lines=[
            f"Build ready for `{tid}` in {tree}",
            f"  implementer: {imp}",
            f"  reviewer:    {rev}",
            f"  judge:       {jdg}",
            f"Ready phases: {ready_phases}",
        ],
    )


def _require_phase_waits(st: dict[str, Any], phase: dict[str, Any]) -> None:
    for dep in phase["waits"]:
        status = _phase_by_n(st, dep)["status"]
        if status != "done":
            raise RunweldError(
                "phase-blocked",
                f"Phase {phase['n']} waits on Phase {dep} (currently `{status}`)",
                f"complete Phase {dep} first",
            )


def require_approved_phase_plan(st: dict[str, Any]) -> None:
    if st["plan"].get("approved") and st["plan"]["status"] == "compiled":
        raise RunweldError(
            "plan-revision-unapproved",
            "the compiled phase plan differs from the approved revision",
            "run `runweld plan review` and approve the revised plan",
        )


def build_phase_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    st_snap = load_state(task_ref)
    require_stage(st_snap, "build")
    require_approved_phase_plan(st_snap)
    if _open_round(st_snap):
        raise RunweldError("round-open", "cannot start a phase while a feedback round is open", "finish the open round first")
    tree = task_worktree_path(task_ref, st_snap)
    require_on_branch(tree, st_snap["branch"])
    ph_check = _phase_by_n(st_snap, args.n)
    if ph_check["status"] == "in progress":
        raise RunweldError("already-started", f"Phase {args.n} is already in progress")
    if ph_check["status"] == "done" and not args.note:
        raise RunweldError("phase-done", f"Phase {args.n} is already done", "pass `--note \"...\"` only if intentionally reopening it")
    _require_phase_waits(st_snap, ph_check)
    needs_setup = not st_snap["alloc"].get("setup_done")
    with task_setup_lock(task_ref) if needs_setup else nullcontext():
        setup_alloc: dict[str, Any] | None = None
        if needs_setup:
            st_snap = load_state(task_ref)
            require_stage(st_snap, "build")
            run_task_setup(task_ref, st_snap, preview=False)
            setup_alloc = st_snap["alloc"]

        with mutate_state(task_ref) as st:
            require_stage(st, "build")
            require_approved_phase_plan(st)
            if _open_round(st):
                raise RunweldError("round-open", "cannot start a phase while a feedback round is open", "finish the open round first")
            tree = task_worktree_path(task_ref, st)
            require_on_branch(tree, st["branch"])
            ph = _phase_by_n(st, args.n)
            if ph["status"] == "in progress":
                raise RunweldError("already-started", f"Phase {args.n} is already in progress")
            if ph["status"] == "done" and not args.note:
                raise RunweldError("phase-done", f"Phase {args.n} is already done", "pass `--note \"...\"` only if intentionally reopening it")
            _require_phase_waits(st, ph)
            if not st["alloc"].get("setup_done"):
                if setup_alloc is None:
                    raise RunweldError("setup-raced", "Plan approval changed setup while starting the phase", "retry phase start")
                st["alloc"] = setup_alloc
            ph["status"] = "in progress"
            ph["before_head"] = head_sha(tree)
            ph["report"] = None
            record_history(st, "build.phase.start", f"P{args.n}" + (f" ({args.note})" if args.note else ""))
            imp = fmt_exec(resolve_role_executor(st["run"], "implementer"))
    return WorkflowResult(
        data=ph,
        lines=[
            f"Started Phase {args.n} (`{ph['title']}`) for `{tid}`.",
            f"  executor (implementer): {imp}",
        ],
    )


def build_phase_brief(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "build")
    require_approved_phase_plan(st)
    ph = _phase_by_n(st, args.n)
    if ph["status"] != "in progress":
        raise RunweldError(
            "phase-not-active",
            f"Phase {args.n} is `{ph['status']}`, expected `in progress`",
            f"run `runweld build phase start {args.n} {tid}` first",
        )
    tree = task_worktree_path(task_ref, st)
    ec = resolve_role_executor(st["run"], "implementer")
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = project_knowledge_lines(knowledge)
    brief_path = tdir / "briefs" / f"phase-{args.n}.md"
    assigned = assigned_phase_checks(st["run"], args.n)
    candidates = list((st["run"].get("checks") or {}).get("phase") or [])
    if assigned:
        phase_checks_text = ", ".join(assigned)
        report_args = " ".join(f"--check {quote(cmd)} passed" for cmd in assigned)
    elif candidates:
        phase_checks_text = f"choose local check(s) covering territory (candidates: {', '.join(candidates)})"
        report_args = '--check "<local-check-command>" passed'
    else:
        phase_checks_text = "choose relevant local check(s) covering your territory"
        report_args = '--check "<local-check-command>" passed'
    content = render_prompt(
        "implementer-phase",
        task_id=tid,
        phase_n=args.n,
        phase_title=ph["title"],
        executor=fmt_exec(ec),
        worktree=str(tree),
        branch=st["branch"],
        territory=", ".join(ph["territory"]),
        grants=", ".join(ph["grants"]) or "none",
        spec_file=str(tdir / "spec.md"),
        plan_file=str(tdir / "plan.md"),
        knowledge_block="\n".join(knowledge_lines),
        skills_block=format_task_skills_block(st["run"].get("skills") or [], role="implementer"),
        phase_checks=phase_checks_text,
        output_instructions=f'- **Report command:** `runweld build phase report {args.n} {tid} --became "..." --commit <sha> {report_args}`',
        note_block=f"Note: {args.note}" if args.note else "",
        role_guide=load_role_guide("implementer").strip(),
    )
    atomic_write_text(brief_path, content)
    return WorkflowResult(
        data={
            "id": tid,
            "phase": args.n,
            "brief": str(brief_path),
            "executor": ec,
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        lines=[f"Wrote implementer brief: {brief_path}"],
    )


def build_phase_report(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    became = require_nonempty(args.became, "--became")
    commits = list(args.commit or [])
    if not commits:
        raise RunweldError("no-commits", "phase report requires at least one `--commit SHA`")

    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        require_approved_phase_plan(st)
        ph = _phase_by_n(st, args.n)
        if ph["status"] != "in progress":
            raise RunweldError("phase-not-active", f"Phase {args.n} is `{ph['status']}`", f"start Phase {args.n} first")

        raw_checks = list(args.check or [])
        if not raw_checks:
            raise RunweldError(
                "missing-phase-checks",
                f"Phase {args.n} report requires at least one `--check \"<cmd>\" passed`",
            )
        reported_checks: dict[str, str] = {}
        for cmd, outcome in raw_checks:
            if cmd in reported_checks:
                raise RunweldError("dup-phase-check", f"duplicate --check for {cmd!r}")
            low = outcome.strip().lower()
            if low != "passed" and not (low.startswith("failed:") and outcome.split(":", 1)[1].strip()):
                raise RunweldError("bad-phase-outcome", f"invalid outcome {outcome!r} (expected `passed` or `failed: <reason>`)")
            reported_checks[cmd] = outcome.strip()

        tree = task_worktree_path(task_ref, st)
        check_problems = phase_report_problems(
            args.n,
            [],
            {cmd: "passed" for cmd in reported_checks},
            root=tree,
            phases=st["plan"]["phases"],
            phase=ph,
        )
        if check_problems:
            raise RunweldError("bad-phase-check", "\n".join(check_problems))

        ph["report"] = {
            "became": became,
            "commits": commits,
            "checks": reported_checks,
            "interfaces": args.interfaces,
            "at": utc_now(),
        }
        ph.setdefault("check_history", []).append({
            "checks": reported_checks,
            "head": head_sha(tree),
            "at": ph["report"]["at"],
        })
        record_history(st, "build.phase.report", f"P{args.n}: {len(commits)} commit(s)")
    return WorkflowResult(
        data=ph["report"],
        lines=[f"Recorded report for Phase {args.n} ({len(commits)} commit(s))."],
    )


def build_phase_done(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        require_approved_phase_plan(st)
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        ph = _phase_by_n(st, args.n)
        if ph["status"] != "in progress":
            raise RunweldError("phase-not-active", f"Phase {args.n} is `{ph['status']}`")
        _require_phase_waits(st, ph)
        report = ph.get("report")
        if not report:
            raise RunweldError("no-report", f"Phase {args.n} has no report", f"run `runweld build phase report {args.n} {tid} ...` first")

        assigned = assigned_phase_checks(st["run"], args.n)
        problems = phase_report_problems(
            args.n,
            assigned,
            report.get("checks") or {},
            root=tree,
            phases=st["plan"]["phases"],
            phase=ph,
        )
        if problems:
            raise RunweldError(
                "invalid-phase-checks",
                "\n".join(problems),
                f"rerun `runweld build phase report {args.n} {tid} ... --check \"<cmd>\" passed`",
            )

        allowed_roots = list(ph["territory"]) + list(ph.get("grants", []))
        close_head = head_sha(tree)
        check_history = ph.get("check_history") or []
        report_head = check_history[-1].get("head") if check_history else None
        report_hint = f"rerun the phase checks and record a fresh `runweld build phase report {args.n} {tid} ...`"
        if not report_head or not is_ancestor(tree, report_head, close_head):
            raise RunweldError("stale-phase-report", f"Phase {args.n} report is not on the current branch history", report_hint)
        late = unreported_phase_changes(tree, st, ph, report_head, close_head, [])
        if late:
            sha, paths = next(iter(late.items()))
            raise RunweldError(
                "stale-phase-report",
                f"Phase {args.n} commit {sha[:12]} touched {', '.join(paths)} after the report at {report_head[:12]}",
                report_hint,
            )
        reported = []
        for sha in report["commits"]:
            if not commit_is_after_base(tree, st["base"], sha):
                raise RunweldError(
                    "bad-commit",
                    f"commit {sha} is not on branch `{st['branch']}` after base {st['base'][:12]}",
                    "report only commits made for this phase on the task branch",
                )
            reported.append(resolve_commit(tree, sha))
        unreported = unreported_phase_changes(tree, st, ph, ph.get("before_head") or st["base"], close_head, reported)
        for sha in [*reported, *unreported]:
            paths = unreported[sha] if sha in unreported else changed_files_in_commit(tree, sha)
            for changed in paths:
                if not path_inside_roots(changed, allowed_roots):
                    raise RunweldError(
                        "outside-territory",
                        f"commit {sha[:12]} touched `{changed}`, outside Phase {args.n} territory ({allowed_roots})",
                        f"grant access via `runweld build grant {args.n} {changed} {tid}` or move the change to its owning phase",
                    )

        dirty = [p for p in dirty_paths(tree) if path_inside_roots(p, allowed_roots)]
        if dirty:
            raise RunweldError(
                "dirty-territory",
                f"uncommitted files in Phase {args.n} territory: {', '.join(dirty[:5])}",
                "commit or discard changes inside the phase territory before marking done",
            )

        report["commits"].extend(unreported)
        ph["status"] = "done"
        record_history(st, "build.phase.done", f"P{args.n}")
        all_done = _all_phases_done(st)

    lines = [f"Completed Phase {args.n} for `{tid}`."]
    if all_done:
        lines.append(f"All phases done! Next: `runweld review start {tid}`.")
    return WorkflowResult(
        data={"id": tid, "phase": args.n, "all_phases_done": all_done},
        lines=lines,
    )


def build_owner(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    st = load_state(task_ref)
    target = norm_rel(args.path)
    owners = [
        {"phase": ph["n"], "title": ph["title"], "status": ph["status"]}
        for ph in st["plan"]["phases"]
        if path_inside_roots(target, list(ph["territory"]) + list(ph.get("grants", [])))
    ]
    lines = [f"{target} -> " + (", ".join(f"P{o['phase']} ({o['status']})" for o in owners) or "unowned")]
    return WorkflowResult(data={"path": target, "owners": owners}, lines=lines)


def build_grant(args: Any) -> WorkflowResult:
    """Grant path to an in-progress phase during `build`."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    rel = norm_rel(args.path)
    if rel.startswith("..") or Path(args.path).is_absolute():
        raise RunweldError("outside-tree", f"grant path {args.path!r} must be relative inside the worktree")
    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        ph = _phase_by_n(st, args.n)
        if ph["status"] != "in progress":
            raise RunweldError(
                "phase-not-active",
                f"cannot grant `{rel}` to Phase {args.n} (status `{ph['status']}`, expected `in progress`)",
                f"start Phase {args.n} first",
            )
        for other in st["plan"]["phases"]:
            if other["n"] != args.n and other["status"] == "in progress":
                other_roots = list(other["territory"]) + list(other.get("grants", []))
                if any(paths_overlap(rel, root) for root in other_roots):
                    raise RunweldError(
                        "territory-conflict",
                        f"`{rel}` is currently owned by active Phase {other['n']}",
                        f"wait until Phase {other['n']} finishes before granting `{rel}`",
                    )
        if rel not in ph["grants"]:
            ph["grants"].append(rel)
        blk = st.get("build_blocker")
        if isinstance(blk, dict) and blk.get("reason") == "needs_grant" and blk.get("phase") in (None, args.n):
            req_paths = [norm_rel(p) for p in (blk.get("paths") or []) if isinstance(p, str) and p.strip()]
            granted_roots = list(ph["territory"]) + list(ph.get("grants") or [])
            if not req_paths or all(path_inside_roots(p, granted_roots) for p in req_paths):
                st["build_blocker"] = None
        record_history(st, "build.grant", f"P{args.n} += {rel}")
    return WorkflowResult(data=ph, lines=[f"Granted `{rel}` to Phase {args.n} for `{tid}`."])


def build_decision(args: Any) -> WorkflowResult:
    """Record a reversible coordinator decision during active build or review."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "build", "review")
        if args.phase is not None:
            _phase_by_n(st, args.phase)
        question = require_nonempty(args.question, "--question")
        source = require_nonempty(args.source, "--from")
        answer = require_nonempty(args.answer, "--answer")
        why = require_nonempty(args.why, "--why")
        cost = require_nonempty(args.cost, "--cost")
        context = require_nonempty(args.context, "--context") if getattr(args, "context", None) else None
        words = require_nonempty(args.words, "--words") if getattr(args, "words", None) else None
        if answer.strip().lower() in _TRIVIAL_CONFIRMATION_WORDS and not context and len(why.strip()) < 15:
            raise RunweldError(
                "underspecified-decision",
                "bare confirmation answer without context cannot be understood outside chat",
                'pass `--context "..."` describing the problem/files and state the actual settled decision in `--answer` (put verbatim human reply in `--words`)',
            )
        entry: dict[str, Any] = {
            "id": f"DEC-{len(st['decisions']) + 1}",
            "phase": args.phase,
            "question": question,
            "source": source,
            "answer": answer,
            "why": why,
            "cost": cost,
            "by": args.by,
            "at": utc_now(),
        }
        if context is not None:
            entry["context"] = context
        if words is not None:
            entry["words"] = words
        st["decisions"].append(entry)
        record_history(st, "build.decision", f"{entry['id']}: {entry['question']}")
    return WorkflowResult(data=entry, lines=[f"Recorded decision {entry['id']} for `{tid}`."])


# ---------------------------------------------------------------------------
# Stage 4b: build round {start|brief|report|done}
# ---------------------------------------------------------------------------


def judge_round_count(st: dict[str, Any]) -> int:
    return sum(rnd["kind"] == "judge" for rnd in st["rounds"])


def require_round_limit_verdict(st: dict[str, Any], blocker: dict[str, Any], head: str) -> dict[str, Any]:
    verdicts = st["judge"]["verdicts"]
    index = len(verdicts) - 1
    last = verdicts[index] if verdicts else None
    if "verdict_index" in blocker:
        matches_verdict = blocker["verdict_index"] == index
    else:
        # An older blocker binds to the verdict immediately preceding it in history.
        detail = f"{blocker.get('subkey')}: max_auto_rounds"
        latest = next((
            ev["action"] for ev in reversed(st["history"])
            if ev["action"].startswith("judge.verdict.")
            or (ev["action"] == "judge.blocked" and ev["detail"].startswith(detail))
        ), None)
        matches_verdict = latest == "judge.blocked"
    if (
        st["stage"] != "judge"
        or blocker.get("stage") != "judge"
        or blocker.get("reason") != "max_auto_rounds"
        or not last
        or last["kind"] != "round"
        or last.get("stopped")
        or not matches_verdict
        or last["cycle"] != _current_cycle(st)["id"]
        or blocker.get("subkey") != f"judge-c{last['cycle']}"
        or last["head"] != head
    ):
        raise RunweldError(
            "round-limit-stale", "the round limit applies to a different judged revision, cycle, or verdict",
            "restore the checked revision before deciding on the round",
        )
    return last


def _require_grant_verdict(st: dict[str, Any], blocker: dict[str, Any], head: str) -> dict[str, Any]:
    verdict = require_round_limit_verdict(st, blocker, head)
    pq = st["judge"].get("pending_question")
    if pq and not pq.get("answer"):
        raise RunweldError("question-unanswered", "answer the pending judge question before granting a round")
    return verdict


def _round_decision(st: dict[str, Any], blocker: dict[str, Any], head: str) -> dict[str, Any]:
    return {"blocker": blocker, "verdict_index": len(st["judge"]["verdicts"]) - 1,
            "cycle": _current_cycle(st)["id"], "head": head}


def pending_round_decision(task_ref: TaskRef, st: dict[str, Any]) -> dict[str, Any]:
    blocker = st.get("build_blocker") or {}
    if blocker.get("reason") != "max_auto_rounds":
        raise RunweldError("round-limit-missing", "there is no pending Judge round limit to grant")
    require_stage(st, "judge")
    if _open_round(st):
        raise RunweldError("round-open", "a feedback round is already open")
    tree = task_worktree_path(task_ref, st)
    require_on_branch(tree, st["branch"])
    head = head_sha(tree)
    _require_grant_verdict(st, blocker, head)
    return _round_decision(st, blocker, head)


def start_feedback_round(
    task_ref: TaskRef, *, conflict: str | None = None, grant: dict[str, Any] | None = None,
    owner_comment: str | None = None, decision: dict[str, Any] | None = None, request_id: str | None = None,
) -> dict[str, Any]:
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        if decision is not None:
            if not request_id or owner_comment is None:
                raise RunweldError("invalid-request", "a bound owner comment requires its authorized request ID")
            for rnd in st["rounds"]:
                if rnd.get("grant_request_id") == request_id:
                    return rnd
            grant = decision["blocker"]
        # Allowed from judge (verdict round), human-gate (human notes), or finish/review (--conflict)
        if conflict:
            require_stage(st, "review", "judge", "human-gate", "finish")
        else:
            require_stage(st, "judge", "human-gate", "finish")
        if _open_round(st):
            raise RunweldError("round-open", "a feedback round is already open")
        if owner_comment is not None:
            if grant is None or conflict:
                raise RunweldError("owner-comment-requires-grant", "an owner comment requires a grant for a Judge round")
            validate_owner_comment(owner_comment)
        blocker = st.get("build_blocker") or {}
        if grant is None and blocker.get("reason") == "max_auto_rounds":
            raise RunweldError("round-limit", "the automatic round limit requires a decision", f"see `runweld next {tid}`")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        before_head = head_sha(tree)

        human_notes = open_human_notes(st)
        judge = st["judge"]
        last_verdict = judge["verdicts"][-1] if judge["verdicts"] else None
        if grant is not None:
            if blocker != grant:
                raise RunweldError("round-limit-stale", "the round-limit decision changed before the grant")
            last_verdict = _require_grant_verdict(st, blocker, before_head)
            if decision is not None and _round_decision(st, blocker, before_head) != decision:
                raise RunweldError("round-limit-stale", "the round-limit decision changed before the grant")
        judge_wants_round = st["stage"] == "judge" and last_verdict is not None and last_verdict["kind"] == "round" and not last_verdict.get("stopped")

        if conflict:
            kind = "conflict"
            taken_notes: list[int] = []
        elif judge_wants_round:
            if last_verdict["head"] != before_head or last_verdict["cycle"] != _current_cycle(st)["id"]:
                raise RunweldError("verdict-head-mismatch", "the judge requested a round on a different revision or cycle")
            if grant is None and judge_round_count(st) >= factory_max_auto_rounds(task_ref.project.factory):
                raise RunweldError("round-limit", "the automatic round limit requires a decision", f"run `runweld run {tid}` to present the decision")
            kind = "judge"
            taken_notes = [
                n["n"] for n in st["notes"]
                if n["n"] in last_verdict["notes"] and n["status"] == "open" and n["author"] == "judge"
            ]
        elif human_notes:
            kind = "human"
            taken_notes = [n["n"] for n in human_notes]
            judge["judge_rounds_streak"] = 0
        else:
            raise RunweldError(
                "nothing-for-round",
                "no open notes, judge round verdict, or --conflict reason to start a round",
                "add feedback via `runweld human-gate note add` or pass `--conflict \"...\"`",
            )

        rnd_n = len(st["rounds"]) + 1
        for n in st["notes"]:
            if n["n"] in taken_notes:
                n["status"] = "in-round"
                n["round"] = rnd_n

        rnd = {
            "n": rnd_n,
            "kind": kind,
            "conflict": conflict,
            "notes": taken_notes,
            "status": "open",
            "before_head": before_head,
            "report": None,
            "at": utc_now(),
        }
        if owner_comment is not None:
            rnd["owner_comment"] = owner_comment
        if decision is not None:
            rnd["grant_request_id"] = request_id
        st["rounds"].append(rnd)
        # Invalidate previous land/page/acceptance because branch will change
        st["judge"]["land"]["recorded"] = None
        st["judge"]["land"]["verified"] = None
        st["human_gate"]["page"] = None
        st["human_gate"]["acceptance"] = None
        if grant is not None:
            judge["auto_rounds_extra"] = int(judge.get("auto_rounds_extra") or 0) + 1
            st["build_blocker"] = None
            record_history(st, "build.unblocked", f"human authorized judge round {rnd_n} on {before_head[:12]}")
        elif conflict and blocker.get("reason") == "branch_diverged":
            st["build_blocker"] = None
            record_history(st, "build.unblocked", f"opened conflict sync round {rnd_n} on {before_head[:12]}")
        transition(st, "build", action="build.round.start", detail=f"R{rnd_n} ({kind})")
    return rnd


def build_round_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    tid = task_ref.task_id
    rnd = start_feedback_round(task_ref, conflict=args.conflict)
    return WorkflowResult(
        data=rnd,
        lines=[f"Started Round {rnd['n']} ({rnd['kind']}) for `{tid}` (`stage = build`)."],
    )


def render_round_brief(
    task_ref: TaskRef, st: dict[str, Any], rnd: dict[str, Any], *,
    executor: str, knowledge_block: str, output_instructions: str,
) -> str:
    note_lines = [
        f"- Note #{n['n']} [{n['cause']}]: {n['text']}"
        for n in st["notes"]
        if n["n"] in rnd["notes"]
    ]
    owner_comment = rnd.get("owner_comment")
    analysis = analyze_defect_history(st)
    history_block = format_recurrence_brief_block(analysis)
    return render_prompt(
        "implementer-round",
        task_id=task_ref.task_id,
        round_n=rnd["n"],
        round_kind=rnd["kind"],
        executor=executor,
        worktree=str(task_worktree_path(task_ref, st)),
        branch=st["branch"],
        knowledge_block=knowledge_block,
        skills_block=format_task_skills_block(st["run"].get("skills") or [], role="implementer"),
        conflict_block=f"- **Conflict:** {rnd['conflict']}" if rnd.get("conflict") else "",
        items_block="\n".join(note_lines or ["- Resolve the merge conflict and verify behavior."]),
        history_block=history_block,
        verbatim_block=f"## Owner comment\n\n{owner_comment}" if owner_comment is not None else None,
        output_instructions=output_instructions,
        role_guide=load_role_guide("implementer").strip(),
    )


def build_round_brief(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    st = load_state(task_ref)
    require_stage(st, "build")
    rnd = _open_round(st)
    if not rnd:
        raise RunweldError("no-open-round", "no open round to brief", f"run `runweld build round start {tid}` first")
    ec = resolve_role_executor(st["run"], "implementer")
    knowledge = load_project_knowledge(task_ref.project)
    brief_path = task_ref.task_dir / "briefs" / f"round-{rnd['n']}.md"
    content = render_round_brief(
        task_ref, st, rnd,
        executor=fmt_exec(ec),
        knowledge_block="\n".join(project_knowledge_lines(knowledge)),
        output_instructions=f'Report with: `runweld build round report {tid} --became "..." [--commit <sha>]`',
    )
    atomic_write_text(brief_path, content)
    return WorkflowResult(
        data={
            "id": tid,
            "round": rnd["n"],
            "brief": str(brief_path),
            "executor": ec,
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        lines=[f"Wrote round brief: {brief_path}"],
    )


def build_round_report(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    became = require_nonempty(args.became, "--became")
    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        rnd = _open_round(st)
        if not rnd:
            raise RunweldError("no-open-round", "no open round to report")
        rnd["report"] = {
            "became": became,
            "commits": list(args.commit or []),
            "at": utc_now(),
        }
        record_history(st, "build.round.report", f"R{rnd['n']}")
    return WorkflowResult(data=rnd["report"], lines=[f"Recorded report for Round {rnd['n']}."])


def build_round_done(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        rnd = _open_round(st)
        if not rnd:
            raise RunweldError("no-open-round", "no open round to finish")
        if not rnd.get("report"):
            raise RunweldError("no-report", f"Round {rnd['n']} has no report", f"run `runweld build round report {tid} --became ...`")
        missing_src = [n["n"] for n in round_human_notes(st, rnd) if not n.get("source")]
        if missing_src:
            raise RunweldError(
                "missing-note-source",
                f"human note(s) {missing_src} need `--source <P#|missed>` before closing round",
                f"run `runweld human-gate note edit {missing_src[0]} {tid} --source P1`",
            )
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        require_clean_tree(tree)
        for sha in rnd["report"]["commits"]:
            if not is_ancestor(tree, resolve_commit(tree, sha), "HEAD"):
                raise RunweldError("bad-commit", f"reported commit {sha} is not an ancestor of HEAD")
        after_head = head_sha(tree)
        rnd["status"] = "done"
        rnd["after_head"] = after_head
        before_head = str(rnd.get("before_head") or "").strip()
        if before_head and before_head != after_head:
            touched: set[str] = set()
            try:
                for changed in changed_files_range(tree, before_head, after_head):
                    rel_c, _ = parse_where_location(changed)
                    if rel_c:
                        touched.add(rel_c)
            except RunweldError:
                pass
            if touched:
                rnd["touched_files"] = sorted(touched)
        for n in st["notes"]:
            if n["n"] in rnd["notes"]:
                n["status"] = "resolved"
        # Open a new review cycle immediately so verification runs on the round
        cycle_id = len(st["review"]["cycles"]) + 1
        st["review"]["cycles"].append(
            {
                "id": cycle_id,
                "round": rnd["n"],
                "head": head_sha(tree),
                "checks": [],
                "reviews": [],
                "findings": [],
                "results": [],
                "fixes": [],
                "at": utc_now(),
            }
        )
        transition(st, "review", action="build.round.done", detail=f"R{rnd['n']} -> review cycle {cycle_id}")
    return WorkflowResult(
        data={"id": tid, "round": rnd["n"], "stage": "review", "cycle": cycle_id},
        lines=[f"Closed Round {rnd['n']} and opened review cycle {cycle_id}. Next: `runweld next {tid}`."],
    )
