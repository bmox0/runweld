"""Stage 5 (build) and Stage 6 (review — parallel checks/reviewer/verify/fix)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
from typing import Any

from runweld.engine.machine import (
    record_history,
    require_registered,
    require_stage,
    transition,
)
from runweld.errors import RunweldError
from runweld.factory.config import factory_max_auto_rounds, load_project_knowledge
from runweld.factory.models import TaskRef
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
from runweld.git_ops.worktree import run_task_setup
from runweld.guides.loader import browser_tab_script, load_role_guide, load_stage_guide
from runweld.prompts import render_prompt
from runweld.spec.engine import apply_spec_draft, verify_approved_spec_digest
from runweld.state.schema import (
    FINDING_KINDS,
    VERIFY_OUTCOMES,
    require_nonempty,
    resolve_role_executor,
    utc_now,
)
from runweld.state.store import (
    atomic_write_text,
    load_state,
    mutate_state,
    resolve_task_ref,
    task_worktree_path,
)

MAX_FIXES_PER_CYCLE = 2
_TRIVIAL_CONFIRMATION_WORDS = frozenset(
    {"yes", "no", "ok", "okay", "y", "n", "да", "нет", "ок", "ага", "угу", "approved"}
)


def _resolve_task(args: argparse.Namespace) -> TaskRef:
    return resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=getattr(args, "id", None),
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


def _emit(payload: dict[str, Any] | list[Any], *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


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
# Stage 5: build
# ---------------------------------------------------------------------------

def _fmt_exec(ec: dict[str, Any]) -> str:
    parts = [ec["provider"], ec["model"]]
    if ec.get("effort"):
        parts.append(ec["effort"])
    return " / ".join(parts)


def cmd_build_guide(_args: Any) -> int:
    print(load_stage_guide("build"), end="")
    return 0


def cmd_build_start(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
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
        prim = _fmt_exec(st["run"]["executors"]["primary"])
        sec = _fmt_exec(st["run"]["executors"]["secondary"])
        executors = st["run"]["executors"]
        ready_phases = [p["n"] for p in st["plan"]["phases"] if p["status"] == "waiting" and not p["waits"]]
    return _emit(
        {"id": tid, "stage": "build", "worktree": str(tree), "executors": executors, "setup": info},
        as_json=args.json,
        lines=[
            f"Build ready for `{tid}` in {tree}",
            f"  primary:   {prim}",
            f"  secondary: {sec}",
            f"Ready phases: {ready_phases}",
        ],
    )


def cmd_build_phase_start(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    st_snap = load_state(task_ref)
    require_stage(st_snap, "build")
    if _open_round(st_snap):
        raise RunweldError("round-open", "cannot start a phase while a feedback round is open", "finish the open round first")
    tree = task_worktree_path(task_ref, st_snap)
    require_on_branch(tree, st_snap["branch"])
    ph_check = _phase_by_n(st_snap, args.n)
    if ph_check["status"] == "in progress":
        raise RunweldError("already-started", f"Phase {args.n} is already in progress")
    if ph_check["status"] == "done" and not args.note:
        raise RunweldError("phase-done", f"Phase {args.n} is already done", "pass `--note \"...\"` only if intentionally reopening it")
    for dep in ph_check["waits"]:
        dph = _phase_by_n(st_snap, dep)
        if dph["status"] != "done" and not args.note:
            raise RunweldError(
                "phase-blocked",
                f"Phase {args.n} waits on Phase {dep} (currently `{dph['status']}`)",
                f"complete Phase {dep} first",
            )
    setup_alloc: dict[str, Any] | None = None
    if not (st_snap.get("alloc") or {}).get("setup_done"):
        run_task_setup(task_ref, st_snap, preview=False)
        setup_alloc = st_snap["alloc"]

    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        if _open_round(st):
            raise RunweldError("round-open", "cannot start a phase while a feedback round is open", "finish the open round first")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        ph = _phase_by_n(st, args.n)
        if ph["status"] == "in progress":
            raise RunweldError("already-started", f"Phase {args.n} is already in progress")
        if ph["status"] == "done" and not args.note:
            raise RunweldError("phase-done", f"Phase {args.n} is already done", "pass `--note \"...\"` only if intentionally reopening it")
        for dep in ph["waits"]:
            dph = _phase_by_n(st, dep)
            if dph["status"] != "done" and not args.note:
                raise RunweldError(
                    "phase-blocked",
                    f"Phase {args.n} waits on Phase {dep} (currently `{dph['status']}`)",
                    f"complete Phase {dep} first",
                )
        if setup_alloc is not None and not (st.get("alloc") or {}).get("setup_done"):
            st["alloc"] = setup_alloc
        ph["status"] = "in progress"
        ph["before_head"] = head_sha(tree)
        record_history(st, "build.phase.start", f"P{args.n}" + (f" ({args.note})" if args.note else ""))
        sec = _fmt_exec(st["run"]["executors"]["secondary"])
    return _emit(
        ph,
        as_json=args.json,
        lines=[
            f"Started Phase {args.n} (`{ph['title']}`) for `{tid}`.",
            f"  executor (secondary): {sec}",
        ],
    )


def cmd_build_phase_brief(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "build")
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
    content = render_prompt(
        "implementer-phase",
        task_id=tid,
        phase_n=args.n,
        phase_title=ph["title"],
        executor=_fmt_exec(ec),
        worktree=str(tree),
        branch=st["branch"],
        territory=", ".join(ph["territory"]),
        grants=", ".join(ph["grants"]) or "none",
        spec_file=str(tdir / "spec.md"),
        plan_file=str(tdir / "plan.md"),
        knowledge_block="\n".join(knowledge_lines),
        phase_checks=", ".join((st["run"].get("checks") or {}).get("phase") or []) or "none",
        output_instructions=f'- **Report command:** `runweld build phase report {args.n} {tid} --became "..." --commit <sha>`',
        note_block=f"Note: {args.note}" if args.note else "",
        role_guide=load_role_guide("implementer").strip(),
    )
    atomic_write_text(brief_path, content)
    return _emit(
        {
            "id": tid,
            "phase": args.n,
            "brief": str(brief_path),
            "executor": ec,
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        as_json=args.json,
        lines=[f"Wrote implementer brief: {brief_path}"],
    )


def cmd_build_phase_report(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    became = require_nonempty(args.became, "--became")
    commits = list(args.commit or [])
    if not commits:
        raise RunweldError("no-commits", "phase report requires at least one `--commit SHA`")

    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        ph = _phase_by_n(st, args.n)
        if ph["status"] != "in progress":
            raise RunweldError("phase-not-active", f"Phase {args.n} is `{ph['status']}`", f"start Phase {args.n} first")

        configured_phase_checks = list((st["run"].get("checks") or {}).get("phase") or [])
        reported_checks: dict[str, str] = {}
        for cmd, outcome in args.check or []:
            if configured_phase_checks and cmd not in configured_phase_checks:
                raise RunweldError("unknown-phase-check", f"check {cmd!r} is not in checks.phase", f"configured: {configured_phase_checks}")
            if cmd in reported_checks:
                raise RunweldError("dup-phase-check", f"duplicate --check for {cmd!r}")
            low = outcome.strip().lower()
            if low != "passed" and not (low.startswith("failed:") and outcome.split(":", 1)[1].strip()):
                raise RunweldError("bad-phase-outcome", f"invalid outcome {outcome!r} (expected `passed` or `failed: <reason>`)")
            reported_checks[cmd] = outcome.strip()

        ph["report"] = {
            "became": became,
            "commits": commits,
            "checks": reported_checks,
            "interfaces": args.interfaces,
            "at": utc_now(),
        }
        record_history(st, "build.phase.report", f"P{args.n}: {len(commits)} commit(s)")
    return _emit(ph["report"], as_json=args.json, lines=[f"Recorded report for Phase {args.n} ({len(commits)} commit(s))."])


def cmd_build_phase_done(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "build")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        ph = _phase_by_n(st, args.n)
        if ph["status"] != "in progress":
            raise RunweldError("phase-not-active", f"Phase {args.n} is `{ph['status']}`")
        report = ph.get("report")
        if not report:
            raise RunweldError("no-report", f"Phase {args.n} has no report", f"run `runweld build phase report {args.n} {tid} ...` first")

        req_phase_checks = list((st["run"].get("checks") or {}).get("phase") or [])
        missing_chk = [c for c in req_phase_checks if c not in (report.get("checks") or {})]
        if missing_chk:
            raise RunweldError(
                "missing-phase-checks",
                f"Phase {args.n} report missing phase check outcome(s): {', '.join(missing_chk)}",
                f"rerun `runweld build phase report {args.n} {tid} ... --check \"<cmd>\" passed`",
            )

        allowed_roots = list(ph["territory"]) + list(ph.get("grants", []))
        reported = []
        for sha in report["commits"]:
            if not commit_is_after_base(tree, st["base"], sha):
                raise RunweldError(
                    "bad-commit",
                    f"commit {sha} is not on branch `{st['branch']}` after base {st['base'][:12]}",
                    "report only commits made for this phase on the task branch",
                )
            reported.append(resolve_commit(tree, sha))
        unreported = unreported_phase_changes(tree, st, ph, ph.get("before_head") or st["base"], "HEAD", reported)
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
    return _emit({"id": tid, "phase": args.n, "all_phases_done": all_done}, as_json=args.json, lines=lines)


def cmd_build_owner(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    st = load_state(task_ref)
    target = norm_rel(args.path)
    owners = [
        {"phase": ph["n"], "title": ph["title"], "status": ph["status"]}
        for ph in st["plan"]["phases"]
        if path_inside_roots(target, list(ph["territory"]) + list(ph.get("grants", [])))
    ]
    lines = [f"{target} -> " + (", ".join(f"P{o['phase']} ({o['status']})" for o in owners) or "unowned")]
    return _emit({"path": target, "owners": owners}, as_json=args.json, lines=lines)


def cmd_build_grant(args: Any) -> int:
    """Grant path to an in-progress phase during `build`."""
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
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
    return _emit(ph, as_json=args.json, lines=[f"Granted `{rel}` to Phase {args.n} for `{tid}`."])


def cmd_build_decision(args: Any) -> int:
    """Record a reversible coordinator decision during active build or review."""
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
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
    return _emit(entry, as_json=args.json, lines=[f"Recorded decision {entry['id']} for `{tid}`."])


# ---------------------------------------------------------------------------
# Stage 5b: build round {start|brief|report|done}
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


def start_feedback_round(
    task_ref: TaskRef, *, conflict: str | None = None, grant: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        # Allowed from judge (verdict round), human-gate (human notes), or finish (--conflict)
        require_stage(st, "judge", "human-gate", "finish")
        if _open_round(st):
            raise RunweldError("round-open", "a feedback round is already open")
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
            last_verdict = require_round_limit_verdict(st, blocker, before_head)
            pq = judge.get("pending_question")
            if pq and not pq.get("answer"):
                raise RunweldError("question-unanswered", "answer the pending judge question before granting a round")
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
        transition(st, "build", action="build.round.start", detail=f"R{rnd_n} ({kind})")
    return rnd


def cmd_build_round_start(args: Any) -> int:
    task_ref = _resolve_task(args)
    tid = task_ref.task_id
    rnd = start_feedback_round(task_ref, conflict=args.conflict)
    run_res: dict[str, Any] | None = None
    if getattr(args, "run", False):
        runner_bins: dict[str, str] = {}
        for item in getattr(args, "runner_bin", None) or []:
            if "=" not in item:
                raise RunweldError("bad-runner-bin", f"expected NAME=PATH, got {item!r}")
            k, v = item.split("=", 1)
            runner_bins[k.strip().lower()] = v.strip()
        from runweld.engine.supervisor import run_supervised

        run_res = run_supervised(task_ref, detach=getattr(args, "detach", False), runner_bins=runner_bins)
    payload = {**rnd, "run": run_res} if run_res is not None else rnd
    _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Started Round {rnd['n']} ({rnd['kind']}) for `{tid}` (`stage = build`)."
            + (f" Run: outcome={run_res.get('outcome')} · stage={run_res.get('stage')}" if isinstance(run_res, dict) else ""),
            *([str(run_res["error"])] if run_res and run_res.get("error") else []),
        ],
    )
    return int(run_res is not None and not run_res.get("ok"))


def cmd_build_round_brief(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "build")
    rnd = _open_round(st)
    if not rnd:
        raise RunweldError("no-open-round", "no open round to brief", f"run `runweld build round start {tid}` first")
    tree = task_worktree_path(task_ref, st)
    ec = resolve_role_executor(st["run"], "implementer")
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = project_knowledge_lines(knowledge)
    note_lines = [
        f"- Note #{n['n']} [{n['cause']}]: {n['text']}"
        for n in st["notes"]
        if n["n"] in rnd["notes"]
    ]
    brief_path = tdir / "briefs" / f"round-{rnd['n']}.md"
    content = render_prompt(
        "implementer-round",
        task_id=tid,
        round_n=rnd["n"],
        round_kind=rnd["kind"],
        executor=_fmt_exec(ec),
        worktree=str(tree),
        branch=st["branch"],
        knowledge_block="\n".join(knowledge_lines),
        conflict_block=f"- **Conflict:** {rnd['conflict']}" if rnd.get("conflict") else "",
        items_block="\n".join(note_lines or ["- Resolve the merge conflict and verify behavior."]),
        output_instructions=f'Report with: `runweld build round report {tid} --became "..." [--commit <sha>]`',
        role_guide=load_role_guide("implementer").strip(),
    )
    atomic_write_text(brief_path, content)
    return _emit(
        {
            "id": tid,
            "round": rnd["n"],
            "brief": str(brief_path),
            "executor": ec,
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        as_json=args.json,
        lines=[f"Wrote round brief: {brief_path}"],
    )


def cmd_build_round_report(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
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
    return _emit(rnd["report"], as_json=args.json, lines=[f"Recorded report for Round {rnd['n']}."])


def cmd_build_round_done(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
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
        rnd["status"] = "done"
        rnd["after_head"] = head_sha(tree)
        for n in st["notes"]:
            if n["n"] in rnd["notes"]:
                n["status"] = "resolved"
        # Open a new review cycle immediately so verification runs on the round
        cycle_id = len(st["review"]["cycles"]) + 1
        st["review"]["cycles"].append(
            {
                "id": cycle_id,
                "round": rnd["n"],
                "gate_level": st["plan"]["gate_level"],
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
    return _emit(
        {"id": tid, "round": rnd["n"], "stage": "review", "cycle": cycle_id},
        as_json=args.json,
        lines=[f"Closed Round {rnd['n']} and opened review cycle {cycle_id}. Next: `runweld next {tid}`."],
    )


# ---------------------------------------------------------------------------
# Stage 6: review {start|checks record|brief|finding|complete|verify|fix|guide}
# ---------------------------------------------------------------------------

def cmd_review_guide(_args: Any) -> int:
    print(load_stage_guide("review"), end="")
    return 0


def cmd_review_start(args: Any) -> int:
    """Transition build -> review: apply approved spec, compute gate level, open review cycle."""
    task_ref = _resolve_task(args)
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
    return _emit(cycle, as_json=args.json, lines=lines)


def cmd_review_checks_record(args: Any) -> int:
    """Record a project check run performed by the agent, strictly bound to exact HEAD."""
    task_ref = _resolve_task(args)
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
    return _emit(rec, as_json=args.json, lines=[f"Recorded check `{cmd_str}` (exit {rec['exit_code']}) at {cur_head[:12]}."])


def cmd_review_brief(args: Any) -> int:
    task_ref = _resolve_task(args)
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
        executor=_fmt_exec(ec),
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
    return _emit(
        {
            "id": tid,
            "assignment": assignment,
            "range": commit_range,
            "tier": tier,
            "executor": ec,
            "brief": str(brief_path),
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        as_json=args.json,
        lines=[f"Wrote reviewer brief ({tier}): {brief_path}"],
    )


def cmd_review_finding(args: Any) -> int:
    """Record a review finding bound to its assignment and commit range."""
    task_ref = _resolve_task(args)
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
    return _emit(finding, as_json=args.json, lines=[f"Recorded finding {fid} ({args.kind}) for `{tid}`."])


def cmd_review_complete(args: Any) -> int:
    task_ref = _resolve_task(args)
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
    return _emit(entry, as_json=args.json, lines=[f"Completed review `{exp_assign}` for `{tid}`."])


def cmd_review_verify_brief(args: Any) -> int:
    task_ref = _resolve_task(args)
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
        executor=_fmt_exec(ec),
        worktree=str(tree),
        head=cur_head,
        artifacts_dir=str(tdir / "artifacts"),
        knowledge_block="\n".join(knowledge_lines),
        output_instructions=(
            f"- **Record result:** `runweld review verify result {tid} --cycle {cycle['id']} --head {cur_head} "
            f"--case N --outcome passed|failed|not-reached --capture PATH`"
        ),
        cases_block="\n".join(case_lines),
    )
    atomic_write_text(brief_path, content)
    return _emit(
        {
            "id": tid,
            "cycle": cycle["id"],
            "head": cur_head,
            "cases": [c["n"] for c in auto_cases],
            "executor": ec,
            "brief": str(brief_path),
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        as_json=args.json,
        lines=[f"Wrote verify brief: {brief_path}"],
    )


def cmd_review_verify_result(args: Any) -> int:
    """Record a verify case outcome bound to cycle, HEAD, and existing capture."""
    task_ref = _resolve_task(args)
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
    return _emit(rec, as_json=args.json, lines=[f"Recorded verify result for Done #{args.case}: {args.outcome}."])


def cmd_review_verify_browser(args: Any) -> int:
    """Delegate browser verification subcommands to tab.mjs."""
    script = browser_tab_script()
    browser_args = list(args.browser_args or ["help"])
    proc = subprocess.run(["node", str(script), *browser_args], check=False)
    return proc.returncode


# ---------------------------------------------------------------------------
# Stage 6b: review fix {start|brief|report|done}
# ---------------------------------------------------------------------------

def cmd_review_fix_start(args: Any) -> int:
    task_ref = _resolve_task(args)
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
    return _emit(fix, as_json=args.json, lines=[f"Opened Fix {fix['n']} in cycle {cycle['id']} ({len(items)} item(s))."])


def cmd_review_fix_brief(args: Any) -> int:
    task_ref = _resolve_task(args)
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
        executor=_fmt_exec(ec),
        worktree=str(tree),
        branch=st["branch"],
        knowledge_block="\n".join(knowledge_lines),
        items_block="\n".join(f"- `{i['id']}` ({i['kind']}): {i['summary']}" for i in fix["items"]),
        output_instructions=f'Report with: `runweld review fix report {tid} --became "..." [--commit <sha>]`',
        role_guide=load_role_guide("implementer").strip(),
    )
    atomic_write_text(brief_path, content)
    return _emit(
        {
            "id": tid,
            "fix": fix["n"],
            "executor": ec,
            "brief": str(brief_path),
            "project_knowledge": project_knowledge_summary(knowledge),
        },
        as_json=args.json,
        lines=[f"Wrote fix brief: {brief_path}"],
    )


def cmd_review_fix_report(args: Any) -> int:
    task_ref = _resolve_task(args)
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
    return _emit(fix["report"], as_json=args.json, lines=[f"Recorded report for Fix {fix['n']}."])


def cmd_review_fix_done(args: Any) -> int:
    task_ref = _resolve_task(args)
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
    return _emit(
        {"id": tid, "fix": fix["n"], "head": cycle["head"]},
        as_json=args.json,
        lines=[f"Closed Fix {fix['n']} at {cycle['head'][:12]}. Re-run checks & targeted review/verify (`runweld next {tid}`)."],
    )
