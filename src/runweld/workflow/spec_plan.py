"""OpenSpec helpers (`spec`) and Stage 3 (`plan` — unified Iron Gate #1 approving spec + plan + run.toml; Layer 2)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
from typing import Any

from runweld.core.io import atomic_write_text, read_direct_bytes, sha256_json, sha256_text
from runweld.core.machine import has_open_questions
from runweld.core.phase_checks import phase_binding_problems
from runweld.core.schema import (
    NAMED_AGENT_ROLES,
    format_tier_assignment,
    require_nonempty,
    require_single_line,
    resolve_role_executor,
    utc_now,
)
from runweld.core.skills import run_skill_contract_problems
from runweld.core.verification import concrete_instructions, duplicate_done_problems, verification_problems
from runweld.errors import RunweldError
from runweld.git_ops.verify import (
    current_checkout_root,
    git,
    head_sha,
    norm_rel,
    paths_overlap,
    require_on_branch,
    resolve_commit,
)
from runweld.guides.loader import load_stage_guide
from runweld.spec.engine import (
    SPEC_DRAFT_TEMPLATE,
    apply_spec_draft,
    check_spec_draft,
    list_specs,
    parse_spec_draft,
    show_spec,
    verify_approved_spec_digest,
)
from runweld.state.store import (
    TASK_RUN_FILENAME,
    executor_selection,
    load_state,
    mutate_state,
    read_task_run_toml,
    require_task_workspace,
    resolve_project_ref,
    task_worktree_path,
)
from runweld.workflow.baseline import evaluate_task_baseline, format_baseline_lines
from runweld.workflow.common import WorkflowResult, resolve_task
from runweld.workflow.guards import (
    record_history,
    require_registered,
    require_stage,
    transition,
)
from runweld.workflow.workspace import task_setup_complete, task_setup_lock

PHASE_HEAD_RE = re.compile(r"^###\s+Phase\s+(\d+)\s*[:—-]\s*(.+)$")
DONE_ITEM_RE = re.compile(r"^\s*(\d+)\.\s+(.+)$")
LEGACY_GATE_RE = re.compile(r"^Gate\s*:\s*.*$", re.IGNORECASE)
SUMMARY_MAX_WORDS = 350
_SPEC_TEMPLATE_BODY = SPEC_DRAFT_TEMPLATE.split("\n", 1)[1].strip()


def _is_placeholder_spec(text: str) -> bool:
    """Return True ONLY if `text` is empty or the strictly untouched `SPEC_DRAFT_TEMPLATE`."""
    normalized = text.replace("\r\n", "\n").strip()
    if not normalized:
        return True
    if "\n" not in normalized:
        return False
    first_line, rest = normalized.split("\n", 1)
    return first_line.startswith("# ") and rest.strip() == _SPEC_TEMPLATE_BODY


def _validate_task_spec(tree: Path, spec_file: Path, base: str) -> dict[str, Any]:
    """Validate optional `<task>/spec.md` for unified Iron Gate #1 (`plan compile|review|approve`).

    - Missing `spec.md` -> `none = True`, `digest = "none"`.
    - Untouched template placeholder or bare `none` -> `none = True`, `digest = sha256_text(text)`.
    - Any other content -> `check_spec_draft(tree, spec_file, base)` MUST pass.
    """
    if not spec_file.is_file():
        return {"none": True, "digest": "none", "exists": False, "entry_count": 0}
    text = spec_file.read_text(encoding="utf-8")
    if _is_placeholder_spec(text) or text.strip().lower() == "none":
        return {"none": True, "digest": sha256_text(text), "exists": True, "entry_count": 0}
    checked = check_spec_draft(tree, spec_file, base)
    return {
        "none": bool(checked["none"]),
        "digest": checked["digest"],
        "exists": True,
        "entry_count": int(checked["entry_count"]),
    }


def _resolve_spec_checkout(args: Any) -> Path:
    factory_name = getattr(args, "factory", None)
    project_slug = getattr(args, "project", None)
    if factory_name or project_slug:
        proj = resolve_project_ref(
            factory_name=factory_name,
            project_slug=project_slug,
            required=True,
        )
        assert proj is not None
        return proj.checkout
    return current_checkout_root()


# ---------------------------------------------------------------------------
# OpenSpec helpers: spec {list|show|start|check|apply|guide}
# ---------------------------------------------------------------------------

def spec_guide(_args: Any = None) -> WorkflowResult:
    guide_text = load_stage_guide("spec")
    return WorkflowResult(
        data={"stage": "spec", "guide": guide_text},
        raw_text=guide_text.removesuffix("\n"),
    )


def spec_list(args: Any) -> WorkflowResult:
    checkout = _resolve_spec_checkout(args)
    items = list_specs(checkout)
    lines = [f"{i['id']:<32} {i['summary']}" for i in items] or ["No product rules in docs/spec/ yet."]
    return WorkflowResult(data=items, lines=lines)


def spec_show(args: Any) -> WorkflowResult:
    checkout = _resolve_spec_checkout(args)
    item = show_spec(checkout, args.rule_id)
    lines = [f"# {item['id']}"]
    if item.get("about"):
        lines.append(f"About: {item['about']}")
    lines.extend(item.get("body", []))
    if item.get("why"):
        lines.append(f"Why: {item['why']}")
    for d in item.get("done", []):
        lines.append(f"Done: {d}")
    if item.get("history"):
        lines.append("History:")
        for entry in item["history"]:
            lines.append(f"  {entry}")
    return WorkflowResult(data=item, lines=lines)


def spec_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    spec_file = tdir / "spec.md"
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify", "prototype", "plan", "spec")
        if not spec_file.exists():
            atomic_write_text(spec_file, SPEC_DRAFT_TEMPLATE.format(title=st["goal"]))
        st["spec"]["status"] = "active"
        record_history(st, "spec.start", str(spec_file))
    return WorkflowResult(
        data={"id": tid, "spec_file": str(spec_file), "status": "active"},
        lines=[
            f"Spec draft ready at {spec_file}",
            f"Edit it to define *what & why*, then run `runweld spec check {tid}` (or compile with `runweld plan compile {tid}`).",
        ],
    )


def spec_check(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    spec_file = tdir / "spec.md"
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify", "prototype", "plan", "spec")
        tree = task_worktree_path(task_ref, st)
        base_arg = getattr(args, "base", None)
        base = resolve_commit(tree, base_arg) if base_arg else st["base"]
        if not spec_file.is_file():
            checked = check_spec_draft(tree, spec_file, base)
        else:
            checked = _validate_task_spec(tree, spec_file, base)
        st["spec"]["checked_digest"] = checked["digest"]
        st["spec"]["none"] = checked["none"]
        if st["spec"]["status"] in ("pending", "active"):
            st["spec"]["status"] = "checked"
        record_history(st, "spec.check", f"entries={checked['entry_count']} none={checked['none']}")
    summary_txt = "none" if checked["none"] else f"{checked['entry_count']} rule change(s)"
    return WorkflowResult(
        data={"id": tid, "digest": checked["digest"], "none": checked["none"], "entry_count": checked["entry_count"]},
        lines=[
            f"Spec check passed for `{tid}` ({summary_txt}).",
            f"Digest: {checked['digest'][:12]}",
            f"Next: compile and review the plan via `runweld plan compile {tid}` and `runweld plan review {tid}`.",
        ],
    )


def spec_apply(args: Any) -> WorkflowResult:
    """Apply approved spec draft to docs/spec/ (review stage only)."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    spec_file = tdir / "spec.md"
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        if not st["spec"].get("approved"):
            raise RunweldError("spec-unapproved", "spec has not been approved", f"run `runweld plan approve {tid}` first")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        verify_approved_spec_digest(st, spec_file)
        res = (
            {"applied": False, "none": True, "files": []}
            if st["spec"].get("none")
            else apply_spec_draft(tree, spec_file, st["base"], st["folder"])
        )
        if res["applied"]:
            git("add", "docs/spec", cwd=tree)
            diff_cached = git("diff", "--cached", "--name-only", cwd=tree).stdout.strip()
            if diff_cached:
                git("commit", "-m", f"docs(spec): apply specification for {tid}", cwd=tree)
            st["spec"]["applied_commit"] = head_sha(tree)
        st["spec"]["status"] = "applied"
        record_history(st, "spec.apply", f"applied={res['applied']}")
    return WorkflowResult(
        data=res,
        lines=[
            f"Spec applied for `{tid}` ({'no rule changes' if res['none'] else ', '.join(res['files'])}).",
        ],
    )


# ---------------------------------------------------------------------------
# Stage 3: plan {start|compile|review|approve|base|guide} (Iron Gate #1 — NO skip!)
# ---------------------------------------------------------------------------

PLAN_TEMPLATE = """# {title}

## Phases

### Phase 1: Core implementation
Territory: src/
Waits: none

Describe what Phase 1 builds to satisfy the spec and goal.

## Done

1. End-to-end scenario proving the change works.
"""

_PLAN_TEMPLATE_BODY = PLAN_TEMPLATE.split("\n", 1)[1].strip()


def _is_placeholder_plan(text: str) -> bool:
    """Return True if `text` is empty or still contains the untouched plan template."""
    normalized = text.replace("\r\n", "\n").strip()
    if not normalized:
        return True
    if "\n" in normalized:
        first_line, rest = normalized.split("\n", 1)
        if first_line.startswith("# ") and rest.strip() == _PLAN_TEMPLATE_BODY:
            return True
    legacy_placeholder = "<!-- " in normalized and "Territory: src/example/" in normalized
    current_template = (
        "Describe what Phase 1 builds to satisfy the spec and goal." in normalized
        and "1. End-to-end scenario proving the change works." in normalized
    )
    return legacy_placeholder or current_template


def parse_plan_markdown(text: str) -> dict[str, Any]:
    if _is_placeholder_plan(text):
        raise RunweldError(
            "placeholder-plan",
            "plan.md still contains the untouched template",
            "replace plan.md with the real implementation plan before compiling",
        )
    lines = text.splitlines()
    title = ""
    phases: list[dict[str, Any]] = []
    phase_bodies: dict[int, list[str]] = {}
    done_cases: list[dict[str, Any]] = []
    problems: list[str] = []

    in_fence = False
    section = ""
    cur_phase: dict[str, Any] | None = None

    for raw in lines:
        fence = raw.lstrip().startswith("```")
        if (in_fence or fence) and cur_phase is not None:
            phase_bodies[cur_phase["n"]].append(raw)
        if fence:
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if raw.startswith("# ") and not title:
            title = raw[2:].strip()
            continue
        if LEGACY_GATE_RE.match(raw.strip()):
            # Gracefully ignore legacy `Gate: small|normal` lines without failing.
            continue
        if raw.startswith("## "):
            section = raw[3:].strip().lower()
            cur_phase = None
            continue
        if section == "phases":
            pm = PHASE_HEAD_RE.match(raw.strip())
            if pm:
                cur_phase = {
                    "n": int(pm.group(1)),
                    "title": pm.group(2).strip(),
                    "territory": [],
                    "waits": [],
                    "status": "waiting",
                    "grants": [],
                    "report": None,
                }
                phases.append(cur_phase)
                phase_bodies[cur_phase["n"]] = []
                continue
            if cur_phase is not None:
                s = raw.strip()
                if s.lower().startswith("territory:"):
                    vals = []
                    for x in s.split(":", 1)[1].split(","):
                        cleaned = x.strip().strip("`").strip()
                        if cleaned:
                            vals.append(norm_rel(cleaned))
                    cur_phase["territory"].extend(vals)
                elif s.lower().startswith("waits:"):
                    raw_w = s.split(":", 1)[1].strip().lower()
                    if raw_w and raw_w != "none":
                        for tok in re.split(r"[,\s]+", raw_w):
                            tok = tok.strip("`").lstrip("p")
                            if tok.isdigit():
                                cur_phase["waits"].append(int(tok))
                else:
                    phase_bodies[cur_phase["n"]].append(raw)
        elif section == "done":
            dm = DONE_ITEM_RE.match(raw)
            if dm:
                num = int(dm.group(1))
                desc = dm.group(2).strip()
                manual = "— you check" in desc.lower() or "-- you check" in desc.lower()
                done_cases.append({"n": num, "text": desc, "manual": manual})

    if not title:
        problems.append("missing `# Title` heading")
    if not phases:
        problems.append("missing `## Phases` with at least one `### Phase N: ...`")
    seen_nums: set[int] = set()
    for ph in phases:
        if ph["n"] in seen_nums:
            problems.append(f"duplicate phase number {ph['n']}")
        seen_nums.add(ph["n"])
        if not ph["territory"]:
            problems.append(f"Phase {ph['n']} missing `Territory:` paths")
    for ph in phases:
        for w in ph["waits"]:
            if w not in seen_nums or w == ph["n"]:
                problems.append(f"Phase {ph['n']} has invalid dependency `Waits: {w}`")

    # Build valid dependency graph and detect cycles (3-state DFS)
    waits_map: dict[int, list[int]] = {n: [] for n in seen_nums}
    for ph in phases:
        for w in ph["waits"]:
            if w in seen_nums and w != ph["n"] and w not in waits_map[ph["n"]]:
                waits_map[ph["n"]].append(w)

    color: dict[int, int] = {}
    stack: list[int] = []
    pos: dict[int, int] = {}
    reported_cycles: set[tuple[int, ...]] = set()

    def _dfs_cycle(u: int) -> None:
        color[u] = 1
        pos[u] = len(stack)
        stack.append(u)
        for v in waits_map.get(u, []):
            state = color.get(v, 0)
            if state == 1:
                cycle_nodes = tuple(stack[pos[v] :] + [v])
                if cycle_nodes not in reported_cycles:
                    reported_cycles.add(cycle_nodes)
                    chain = " -> ".join(f"P{n}" for n in cycle_nodes)
                    problems.append(f"dependency cycle detected: {chain}")
            elif state == 0:
                _dfs_cycle(v)
        stack.pop()
        del pos[u]
        color[u] = 2

    for ph in phases:
        if color.get(ph["n"], 0) == 0:
            _dfs_cycle(ph["n"])

    # Compute transitive dependencies (ancestors) per phase with bounded traversal
    ancestors: dict[int, set[int]] = {}
    for start in seen_nums:
        visited: set[int] = set()
        queue = list(waits_map.get(start, []))
        while queue:
            cur = queue.pop()
            if cur in visited:
                continue
            visited.add(cur)
            queue.extend(waits_map.get(cur, []))
        ancestors[start] = visited

    # Parallel phases (neither transitively waits on the other) must not have overlapping territories
    for i, a in enumerate(phases):
        for b in phases[i + 1 :]:
            if a["n"] in ancestors.get(b["n"], set()) or b["n"] in ancestors.get(a["n"], set()):
                continue
            for ta in a["territory"]:
                for tb in b["territory"]:
                    if paths_overlap(ta, tb):
                        problems.append(
                            f"parallel phases P{a['n']} ({ta}) and P{b['n']} ({tb}) have overlapping territories (add `Waits:` or split paths)"
                        )
    if not done_cases:
        problems.append("missing `## Done` with at least one numbered scenario")
    problems.extend(duplicate_done_problems(done_cases))

    if problems:
        raise RunweldError(
            "bad-plan",
            "plan validation failed:\n  - " + "\n  - ".join(problems),
            "fix plan.md and rerun `runweld plan compile`",
        )
    return {
        "title": title, "phases": phases, "done_cases": done_cases,
        "phase_bodies": {n: "\n".join(body).strip("\n") for n, body in phase_bodies.items()},
    }


def _format_skills_summary(skills: list[dict[str, Any]]) -> str:
    if not skills:
        return "none"
    return ", ".join(f"{s['name']} ({s['scope']})" for s in skills)


def executor_change_lines(changes: list[dict[str, Any]]) -> list[str]:
    def setting(field: str, value: Any) -> str:
        if field == "skills" and isinstance(value, list):
            return _format_skills_summary(value)
        if isinstance(value, dict):
            return ", ".join(f"{key}={val}" for key, val in value.items())
        return "(unset)" if value is None else str(value)

    return [
        f"  {row['field']}: {setting(str(row['field']), row['before'])} → {setting(str(row['field']), row['after'])}"
        for row in changes
    ]


def executor_selection_lines(selection: dict[str, Any]) -> list[str]:
    lines = [f"  {format_tier_assignment(row)}" for row in selection["assignments"]]
    if selection["changes"]:
        lines.extend(["  Executor selection changed", *executor_change_lines(selection["changes"])])
    if not selection["assignments"]:
        lines.append("  Executor profile selection pending")
    return lines


def _compute_revision(spec_digest: str, plan_text: str, summary_text: str, *, run_cfg: dict[str, Any]) -> str:
    return sha256_json(
        {
            "spec_digest": spec_digest,
            "plan": sha256_text(plan_text),
            "summary": sha256_text(summary_text),
            "run": run_cfg,
        }
    )[:16]


def _has_unprocessed_import(pl: dict[str, Any] | None) -> bool:
    if not isinstance(pl, dict):
        return False
    imp = pl.get("imported")
    return isinstance(imp, dict) and not bool(imp.get("processed"))


def run_contract_problems(
    tree: Path, state: dict[str, Any], run_cfg: dict[str, Any], plan: dict[str, Any] | None,
) -> list[str]:
    project = state.get("project_requirements") or {}
    requirements = run_cfg.get("requirements", {})
    mandatory = project.get("required", [])
    checks = run_cfg.get("checks", {})
    problems = [
        f"[requirements].{name} needs concrete instructions for this task"
        for name, recipe in requirements.items()
        if not concrete_instructions(recipe)
    ]
    problems.extend(
        f"mandatory project check {cmd!r} is missing from [checks].required"
        for cmd in mandatory if cmd not in checks.get("required", [])
    )
    problems.extend(run_skill_contract_problems(run_cfg.get("skills") or []))
    if plan is None:
        return problems
    problems.extend(phase_binding_problems(tree, run_cfg, plan["phases"], state["run"].get("checks", {})))
    problems.extend(verification_problems(run_cfg, plan["done_cases"]))
    if state["plan"].get("approved"):
        approved_checks = state["run"].get("checks", {}).get("phases", {})
        for ph in plan["phases"]:
            phase_id = str(ph["n"])
            if ph["status"] != "waiting" and approved_checks.get(phase_id) != checks.get("phases", {}).get(phase_id):
                problems.append(f"Phase {phase_id} has already started with different approved checks")
    return problems


def _live_plan_revision(
    task_dir: Path, state: dict[str, Any], *, direct: bool = False,
) -> tuple[str | None, list[str], dict[str, Any] | None]:
    """Compute the technical revision, report gaps in its execution contract, and return live run config."""
    compiled = (state.get("plan") or {}).get("compiled_digest")
    if not compiled:
        return None, [], None
    spec_file = task_dir / "spec.md"
    plan_file = task_dir / "plan.md"
    summary_file = task_dir / "summary.md"
    try:
        if direct:
            plan_text = read_direct_bytes(plan_file).decode("utf-8")
            summary_text = read_direct_bytes(summary_file).decode("utf-8").strip()
            spec_text: str | None = read_direct_bytes(spec_file).decode("utf-8") if spec_file.exists() else None
        else:
            if not plan_file.is_file() or not summary_file.is_file():
                return None, [], None
            plan_text = plan_file.read_text(encoding="utf-8")
            summary_text = summary_file.read_text(encoding="utf-8").strip()
            spec_text = spec_file.read_text(encoding="utf-8") if spec_file.is_file() else None
    except (OSError, UnicodeError):
        return None, [], None
    if _is_placeholder_plan(plan_text) or sha256_text(plan_text) != compiled:
        return None, [], None
    if not summary_text or len(summary_text.split()) > SUMMARY_MAX_WORDS:
        return None, [], None
    if spec_text is None:
        spec_digest = "none"
    else:
        if not _is_placeholder_spec(spec_text) and spec_text.strip().lower() != "none":
            if parse_spec_draft(spec_text)["problems"]:
                return None, [], None
        spec_digest = sha256_text(spec_text)
    try:
        live_run, _run_path = read_task_run_toml(
            task_dir,
            fallback=state.get("run"),
            direct=direct,
            allow_pending=False,
        )
        require_task_workspace(state, live_run)
    except RunweldError as exc:
        return None, [exc.message], None
    except (OSError, UnicodeError):
        return None, [], None
    problems = [] if state["plan"].get("approved") else run_contract_problems(
        Path(state["worktree"]), state, live_run, state["plan"],
    )
    return _compute_revision(spec_digest, plan_text, summary_text, run_cfg=live_run), problems, live_run


def plan_readiness(
    task_dir: Path,
    state: dict[str, Any],
    *,
    direct: bool = False,
    probe_env: bool | None = None,
) -> dict[str, Any]:
    """Classify the plan into conceptual readiness states: `draft`, `valid`, `ready_for_approval`, `approved`."""
    pl = state.get("plan") if isinstance(state.get("plan"), dict) else {}
    approved = bool(pl.get("approved"))
    open_qs = has_open_questions(pl)
    imported_pending = _has_unprocessed_import(pl)
    raw_rev, problems, live_run = _live_plan_revision(task_dir, state, direct=direct)

    compiled_valid = False
    compiled = pl.get("compiled_digest")
    plan_file = task_dir / "plan.md"
    if compiled:
        try:
            plan_text = read_direct_bytes(plan_file).decode("utf-8") if direct else (
                plan_file.read_text(encoding="utf-8") if plan_file.is_file() else ""
            )
            compiled_valid = bool(plan_text) and not _is_placeholder_plan(plan_text) and sha256_text(plan_text) == compiled
        except (OSError, UnicodeError):
            compiled_valid = False

    do_probe = (not direct) if probe_env is None else bool(probe_env)
    eval_run = live_run
    if eval_run is None:
        try:
            eval_run, _ = read_task_run_toml(task_dir, fallback=state.get("run"), direct=direct, allow_pending=True)
        except (RunweldError, OSError, UnicodeError):
            eval_run = state.get("run") if isinstance(state.get("run"), dict) else {}
    baseline_eval = evaluate_task_baseline(state, eval_run or {}, probe_tools=do_probe)

    explicit_hold = (pl.get("ready_for_approval") is False) and not approved
    baseline_blocked = bool(baseline_eval["blocks_approval"]) and not approved
    ready_for_approval = (
        not approved
        and raw_rev is not None
        and not open_qs
        and not imported_pending
        and not explicit_hold
        and not problems
        and not baseline_blocked
    )
    if approved:
        readiness_state = "approved"
    elif ready_for_approval:
        readiness_state = "ready_for_approval"
    elif compiled_valid:
        readiness_state = "valid"
    else:
        readiness_state = "draft"

    return {
        "state": readiness_state,
        "approved": approved,
        "compiled_valid": compiled_valid,
        "technically_valid": raw_rev is not None,
        "ready_for_approval": ready_for_approval,
        "open_questions": open_qs,
        "imported_pending": imported_pending,
        "revision": raw_rev if (approved or ready_for_approval) else None,
        "raw_revision": raw_rev,
        "contract_problems": problems,
        "baseline": baseline_eval,
    }


def compute_live_plan_revision(
    task_dir: Path,
    state: dict[str, Any],
    *,
    direct: bool = False,
    require_ready: bool = True,
) -> str | None:
    """Compute the current approvable plan revision without mutating state, or None if not review-ready."""
    info = plan_readiness(task_dir, state, direct=direct)
    if require_ready:
        return info["revision"]
    return info["raw_revision"]


def _require_plan_ready_for_gate(st: dict[str, Any], tid: str, *, check_hold: bool = True) -> None:
    """Ensure the plan has no open Planner questions, unprocessed external import, or readiness hold."""
    if st["stage"] == "build" and st["plan"].get("approved"):
        return
    pl = st.get("plan") or {}
    open_qs = has_open_questions(pl)
    if open_qs:
        raise RunweldError(
            "plan-open-questions",
            f"plan has unanswered Planner question(s): {'; '.join(open_qs)}",
            f'answer them via `runweld run {tid} --message "<reply>"` before reviewing or approving the plan',
        )
    if _has_unprocessed_import(pl):
        raise RunweldError(
            "plan-import-pending",
            "imported external plan must be reviewed and prepared by Planner before Iron Gate #1",
            f"run `runweld run {tid} --prep` so Planner adapts/validates the plan and writes summary.md",
        )
    if check_hold and pl.get("ready_for_approval") is False:
        raise RunweldError(
            "plan-not-ready",
            "plan is still in preparation and has not been marked ready for approval",
            f'continue preparation via `runweld run {tid} --prep` (or `--message "<reply>"`) or recompile after finalizing',
        )


def _write_approved_revision_snapshot(
    tdir: Path,
    *,
    revision: str,
    spec_file: Path,
    spec_info: dict[str, Any],
    plan_text: str,
    summary_text: str,
    live_run: dict[str, Any],
    approved: dict[str, Any],
    spec_state: dict[str, Any],
    saved_at: str,
    baseline_eval: dict[str, Any] | None = None,
) -> Path:
    """Persist an immutable historical snapshot of approved Iron Gate #1 materials under `<task>/revisions/<rev>/`."""
    rev_dir = tdir / "revisions" / revision
    rev_dir.mkdir(parents=True, exist_ok=True)
    spec_saved: str | None = None
    if spec_file.is_file():
        atomic_write_text(rev_dir / "spec.md", spec_file.read_text(encoding="utf-8"))
        spec_saved = "spec.md"
    atomic_write_text(rev_dir / "plan.md", plan_text)
    atomic_write_text(rev_dir / "summary.md", summary_text + "\n")
    run_toml_path = tdir / TASK_RUN_FILENAME
    run_saved: str | None = None
    if run_toml_path.is_file():
        atomic_write_text(rev_dir / TASK_RUN_FILENAME, run_toml_path.read_text(encoding="utf-8"))
        run_saved = TASK_RUN_FILENAME
    planner_exec = resolve_role_executor(live_run, "planner")
    baseline_meta: dict[str, Any] | None = None
    if isinstance(baseline_eval, dict):
        baseline_meta = {
            "status": baseline_eval.get("status"),
            "base_sha": baseline_eval.get("base_sha"),
            "env": baseline_eval.get("env"),
            "summary": baseline_eval.get("summary"),
            "accepted_failures": baseline_eval.get("accepted_failures") or [],
            "steps": [
                {
                    "id": s["id"],
                    "kind": s["kind"],
                    "status": s["status"],
                    "fault_category": s.get("fault_category"),
                    "log_path": s.get("log_path"),
                    "scope_fingerprint": s["scope_fingerprint"],
                    "accepted": bool(s.get("accepted")),
                }
                for s in baseline_eval.get("steps") or []
            ],
        }
    meta = {
        "revision": revision,
        "saved_at": saved_at,
        "approved": approved,
        "planner_executor": planner_exec,
        "spec": {
            "none": bool(spec_info.get("none")),
            "digest": spec_info.get("digest"),
            "entry_count": int(spec_info.get("entry_count") or 0),
            "none_reason": spec_state.get("none_reason"),
        },
        "baseline": baseline_meta,
        "run": live_run,
        "files": {
            "spec": spec_saved,
            "plan": "plan.md",
            "summary": "summary.md",
            "run_toml": run_saved,
        },
    }
    atomic_write_text(rev_dir / "metadata.json", json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    return rev_dir


def _validate_summary(summary_file: Path) -> str:
    if not summary_file.is_file():
        raise RunweldError(
            "no-summary",
            f"plan summary {summary_file} does not exist",
            f"write a concise summary (<= {SUMMARY_MAX_WORDS} words) to `{summary_file}` before `runweld plan review`",
        )
    text = summary_file.read_text(encoding="utf-8").strip()
    if not text:
        raise RunweldError("empty-summary", f"{summary_file} is empty", "write the plan summary")
    words = len(text.split())
    if words > SUMMARY_MAX_WORDS:
        raise RunweldError(
            "summary-too-long",
            f"plan summary has {words} words (limit {SUMMARY_MAX_WORDS})",
            f"trim `{summary_file}` to {SUMMARY_MAX_WORDS} words or fewer",
        )
    return text


def plan_guide(_args: Any = None) -> WorkflowResult:
    guide_text = load_stage_guide("plan")
    return WorkflowResult(
        data={"stage": "plan", "guide": guide_text},
        raw_text=guide_text.removesuffix("\n"),
    )


def plan_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    plan_file = tdir / "plan.md"
    summary_file = tdir / "summary.md"
    with mutate_state(task_ref) as st:
        require_stage(st, "plan", "spec")
        if st["stage"] == "spec":
            transition(st, "plan", action="plan.migrate", detail="migrated legacy spec stage to unified plan stage")
        if not plan_file.exists():
            atomic_write_text(plan_file, PLAN_TEMPLATE.format(title=st["goal"]))
        st["plan"]["status"] = "active"
        st["plan"].setdefault("questions", [])
        st["plan"].setdefault("qa", [])
        record_history(st, "plan.start", str(plan_file))
    return WorkflowResult(
        data={"id": tid, "plan_file": str(plan_file), "summary_file": str(summary_file)},
        lines=[
            f"Plan draft ready at {plan_file}",
            f"Summary path: {summary_file}",
            f"Next: edit plan.md (and optional spec.md if product rules change), then run `runweld plan compile {tid}`.",
        ],
    )


def _preserve_started_phases(tdir: Path, plan: dict[str, Any], parsed: dict[str, Any]) -> None:
    started = {p["n"] for p in plan["phases"] if p["status"] != "waiting"}
    if not started:
        return
    approved = plan["approved"]
    snapshot = tdir / "revisions" / approved["revision"] / "plan.md"
    if not snapshot.is_file() or sha256_text(approved_text := snapshot.read_text(encoding="utf-8")) != approved["plan_digest"]:
        raise RunweldError("approved-plan-unavailable", "restore the approved plan snapshot before revising started phases")
    original = parse_plan_markdown(approved_text)
    approved_phases = {p["n"]: p for p in original["phases"]}
    revised_phases = {p["n"]: p for p in parsed["phases"]}
    for n in sorted(started):
        if n not in revised_phases:
            raise RunweldError("phase-gone", f"started/done Phase {n} was removed from plan.md", "keep started phases in place when editing the plan")
        if revised_phases[n] != approved_phases.get(n) or parsed["phase_bodies"][n] != original["phase_bodies"].get(n):
            raise RunweldError(
                "started-phase-changed", f"Phase {n} has already started with a different approved title, body, Territory, or Waits",
                "keep started phases as approved and put new work in an unstarted phase",
            )


def plan_compile(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    plan_file = tdir / "plan.md"
    spec_file = tdir / "spec.md"
    if not plan_file.is_file():
        raise RunweldError("no-plan", f"{plan_file} does not exist", f"run `runweld plan start {tid}` first")
    text = plan_file.read_text(encoding="utf-8")
    parsed = parse_plan_markdown(text)

    with mutate_state(task_ref) as st:
        # Allowed in `plan` (or legacy `spec`, or during `build` for controlled plan revision, NEVER `merged`!)
        require_stage(st, "plan", "build", "spec")
        _preserve_started_phases(tdir, st["plan"], parsed)
        if st["stage"] == "spec":
            transition(st, "plan", action="plan.migrate", detail="migrated legacy spec stage to unified plan stage")
        tree = task_worktree_path(task_ref, st)
        spec_info = _validate_task_spec(tree, spec_file, st["base"])
        if st["stage"] == "build" and st["spec"].get("applied_commit"):
            verify_approved_spec_digest(st, spec_file)
        st["spec"]["checked_digest"] = spec_info["digest"]
        st["spec"]["none"] = spec_info["none"]
        if st["spec"].get("status") in ("pending", "active", None):
            st["spec"]["status"] = "checked"

        # Preserve existing phase statuses/grants/reports when recompiling
        prev_phases = {p["n"]: p for p in st["plan"].get("phases", [])}
        merged_phases = []
        for ph in parsed["phases"]:
            old = prev_phases.get(ph["n"])
            if old:
                ph["status"] = old["status"]
                ph["grants"] = old.get("grants", [])
                ph["report"] = old.get("report")
                if old.get("check_history"):
                    ph["check_history"] = old["check_history"]
                if old.get("before_head"):
                    ph["before_head"] = old["before_head"]
            merged_phases.append(ph)
        st["plan"]["title"] = parsed["title"]
        st["plan"]["phases"] = merged_phases
        st["plan"]["done_cases"] = parsed["done_cases"]
        digest = sha256_text(text)
        st["plan"]["compiled_digest"] = digest
        st["plan"]["status"] = (
            "approved" if (st["plan"].get("approved") or {}).get("plan_digest") == digest else "compiled"
        )
        st["plan"].setdefault("questions", [])
        st["plan"].setdefault("qa", [])
        if has_open_questions(st["plan"]) or _has_unprocessed_import(st["plan"]):
            st["plan"]["ready_for_approval"] = False
        else:
            st["plan"]["ready_for_approval"] = True
        record_history(st, "plan.compile", f"phases={len(merged_phases)} spec_none={spec_info['none']}")

    spec_summary = "none" if spec_info["none"] else f"{spec_info['entry_count']} rule change(s)"
    readiness = plan_readiness(tdir, st)
    return WorkflowResult(
        data={
            "id": tid,
            "title": parsed["title"],
            "phases": len(merged_phases),
            "done_cases": len(parsed["done_cases"]),
            "digest": st["plan"]["compiled_digest"],
            "spec_none": spec_info["none"],
            "spec_digest": spec_info["digest"],
            "spec_entries": spec_info["entry_count"],
            "ready_for_approval": readiness["ready_for_approval"],
            "contract_problems": readiness["contract_problems"],
        },
        lines=[
            f"Compiled plan for `{tid}`: {parsed['title']}",
            f"  spec: {spec_summary} · phases: {len(merged_phases)} · done cases: {len(parsed['done_cases'])}",
            f"Next: write summary.md and run `runweld plan review {tid}`.",
        ],
    )


def plan_review(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "plan", "build", "spec")
    tree = task_worktree_path(task_ref, st)
    spec_file = tdir / "spec.md"
    spec_info = _validate_task_spec(tree, spec_file, st["base"])
    if st["stage"] == "build" and st["spec"].get("applied_commit"):
        verify_approved_spec_digest(st, spec_file)
    _require_plan_ready_for_gate(st, tid, check_hold=False)
    if not st["plan"].get("compiled_digest"):
        raise RunweldError("not-compiled", "plan has not been compiled yet", f"run `runweld plan compile {tid}` first")
    plan_text = (tdir / "plan.md").read_text(encoding="utf-8")
    if _is_placeholder_plan(plan_text) or sha256_text(plan_text) != st["plan"]["compiled_digest"]:
        raise RunweldError("plan-stale", "plan.md changed after compile", f"rerun `runweld plan compile {tid}`")
    _require_plan_ready_for_gate(st, tid, check_hold=True)
    summary_text = _validate_summary(tdir / "summary.md")
    live_run, run_path = read_task_run_toml(tdir, fallback=st["run"])
    require_task_workspace(st, live_run)
    rev = _compute_revision(spec_info["digest"], plan_text, summary_text, run_cfg=live_run)
    problems = run_contract_problems(tree, st, live_run, st["plan"])
    baseline_eval = evaluate_task_baseline(st, live_run, probe_tools=True)
    baseline_blocks = bool(baseline_eval["blocks_approval"]) and st["stage"] != "build"
    fin = live_run["finish"]
    spec_label = "none" if spec_info["none"] else f"{spec_info['entry_count']} rule change(s) ({spec_info['digest'][:12]})"
    selection = executor_selection(st, live_run)
    assignments = selection["assignments"]
    approve_command = f'runweld plan approve {tid} --revision {rev} --by "<Human>" --words "<approval>"'
    project_requirements = st.get("project_requirements") or {}
    changes = []
    capabilities = project_requirements.get("capabilities", {})
    for section in ("checks", "requirements", "runtime", "finish"):
        before, after = st["run"].get(section, {}), live_run.get(section, {})
        if section == "requirements":
            before = {name: capabilities[name] for name in after if name in capabilities}
        changes.extend(
            {"field": f"{section}.{name}", "before": before.get(name), "after": after.get(name)}
            for name in sorted(before.keys() | after.keys()) if before.get(name) != after.get(name)
        )
    before_skills = list(st["run"].get("skills") or [])
    after_skills = list(live_run.get("skills") or [])
    if before_skills != after_skills:
        changes.append({"field": "skills", "before": before_skills, "after": after_skills})
    checks = live_run["checks"]
    requirements = live_run.get("requirements", {})
    phase_bindings = [
        {
            "phase": ph["n"],
            "title": ph["title"],
            "territory": ph["territory"],
            "waits": ph["waits"],
            "commands": checks.get("phases", {}).get(str(ph["n"]), []),
            "rationale": checks.get("rationale", {}).get(str(ph["n"])),
        }
        for ph in st["plan"]["phases"]
    ]
    execution = ["Execution settings", *executor_selection_lines(selection)]
    for phase in phase_bindings:
        wait_text = ", ".join(str(n) for n in phase["waits"]) or "none"
        execution.append(f"  Phase {phase['phase']} · {phase['title']} (waits: {wait_text})")
        if phase["commands"]:
            execution.extend(f"    {cmd}" for cmd in phase["commands"])
        else:
            execution.append("    (implementer-chosen local checks)")
        if phase["rationale"]:
            execution.append(f"    Scope: {phase['rationale']}")
    execution.extend(f"  Requirement {name}: {recipe}" for name, recipe in requirements.items())
    for case in st["plan"]["done_cases"]:
        case_n = case["n"]
        suffix = " (manual)" if case["manual"] else ""
        execution.append(f"  Done {case_n} · {case['text']}{suffix}")
    execution.append(f"  Mandatory project checks: {project_requirements.get('required', [])}")
    execution.extend([
        f"  Phase check candidates: {checks['phase']}",
        f"  Full review checks: {checks['full']}",
        f"  Required review checks: {checks['required']}",
        f"  Runtime: {live_run['runtime']}",
        f"  Finish: {fin['how']} -> {fin['target']} (delete_backups={fin.get('delete_backups', True)}, delete_branch={fin.get('delete_branch', True)})",
        f"  Skills: {_format_skills_summary(after_skills)}",
    ])
    if changes:
        execution.extend(["Draft settings changes", *executor_change_lines(changes)])
    execution.extend(format_baseline_lines(tid, baseline_eval))
    if problems:
        execution.extend(["Resolve before approval", *(f"  - {problem}" for problem in problems)])

    can_approve = bool(assignments and not problems and not baseline_blocks)
    payload = {
        "id": tid,
        "revision": rev,
        "spec_file": str(tdir / "spec.md"),
        "spec_none": spec_info["none"],
        "spec_digest": spec_info["digest"],
        "spec_entries": spec_info["entry_count"],
        "plan_file": str(tdir / "plan.md"),
        "summary_file": str(tdir / "summary.md"),
        "run_file": str(run_path or (tdir / TASK_RUN_FILENAME)),
        "summary": summary_text,
        "executors": live_run["executors"],
        "executor_selection": selection,
        "roles": {role: resolve_role_executor(live_run, role) for role in NAMED_AGENT_ROLES},
        **({"tiers": live_run["tiers"], "assignments": assignments} if assignments else {}),
        "checks": checks,
        "phase_bindings": phase_bindings,
        "project_requirements": project_requirements,
        "requirements": requirements,
        "settings_changes": changes,
        "contract_problems": problems,
        "baseline": baseline_eval,
        "execution_summary": "\n".join(execution),
        "runtime": live_run["runtime"],
        "finish": fin,
        "skills": after_skills,
        "phases": len(st["plan"]["phases"]),
        "done_cases": len(st["plan"]["done_cases"]),
        **({"approve_command": approve_command} if can_approve else {}),
    }
    return WorkflowResult(
        data=payload,
        lines=[
            f"Plan review for `{tid}` (revision `{rev}`)",
            f"  spec:      {spec_label}",
            f"  run file:  {run_path or (tdir / TASK_RUN_FILENAME)}",
            "---",
            summary_text,
            "---",
            *execution,
            *([f"Choose executors via `runweld next {tid}` before approving the plan."] if not assignments else []),
            *(
                [f"Satisfy baseline preflight (`{baseline_eval['status']}`) via `runweld plan baseline run {tid}` before approving."]
                if assignments and not problems and baseline_blocks
                else []
            ),
            *([f"Approve spec+plan and open Build: {approve_command}"] if can_approve else []),
        ],
    )


def plan_approve(args: Any) -> WorkflowResult:
    """Iron Gate #1: atomically validate & approve spec.md + plan.md + run.toml and immediately open `build`."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    by = require_single_line(args.by, "--by")
    words = require_nonempty(args.words, "--words")
    acceptor = getattr(args, "acceptor", None)
    authority = getattr(args, "authority", None)
    if acceptor and not authority:
        raise RunweldError("no-authority", "--acceptor requires --authority", "provide --authority explaining the delegation")

    with task_setup_lock(task_ref), mutate_state(task_ref) as st:
        require_stage(st, "plan", "build", "spec")
        tree = task_worktree_path(task_ref, st)
        spec_file = tdir / "spec.md"
        spec_info = _validate_task_spec(tree, spec_file, st["base"])
        if st["stage"] == "build" and st["spec"].get("applied_commit"):
            verify_approved_spec_digest(st, spec_file)
        _require_plan_ready_for_gate(st, tid, check_hold=False)
        if not st["plan"].get("compiled_digest"):
            raise RunweldError("not-compiled", "plan must be compiled before approval", f"run `runweld plan compile {tid}`")
        plan_text = (tdir / "plan.md").read_text(encoding="utf-8")
        if _is_placeholder_plan(plan_text) or sha256_text(plan_text) != st["plan"]["compiled_digest"]:
            raise RunweldError("plan-stale", "plan.md changed since compile", f"rerun `runweld plan compile {tid}` and `runweld plan review {tid}`")
        _require_plan_ready_for_gate(st, tid, check_hold=True)
        summary_text = _validate_summary(tdir / "summary.md")
        live_run, _run_path = read_task_run_toml(tdir, fallback=st["run"], allow_pending=False)
        require_task_workspace(st, live_run)
        expected_rev = _compute_revision(spec_info["digest"], plan_text, summary_text, run_cfg=live_run)
        if args.revision != expected_rev:
            raise RunweldError(
                "review-stale",
                f"revision mismatch: got {args.revision!r}, current is {expected_rev!r} (spec, plan, summary, or run.toml changed)",
                f"rerun `runweld plan review {tid}` and approve the current revision",
            )
        problems = run_contract_problems(tree, st, live_run, st["plan"])
        if problems:
            raise RunweldError(
                "incomplete-run-contract",
                "resolve the run settings before approval:\n  - " + "\n  - ".join(problems),
                f"update run.toml and rerun `runweld plan review {tid}`",
            )
        baseline_eval = evaluate_task_baseline(st, live_run, probe_tools=True)
        if st["stage"] != "build" and baseline_eval["blocks_approval"]:
            blocking_ids = (
                baseline_eval["failed_steps"]
                or baseline_eval["stale_steps"]
                or baseline_eval["pending_steps"]
            )
            detail_steps = f" ({', '.join(blocking_ids[:5])})" if blocking_ids else ""
            fix_cmd = f"run `runweld plan baseline run {tid}`"
            if baseline_eval["failed_steps"]:
                first_fail = baseline_eval["failed_steps"][0]
                fix_cmd += (
                    f' or accept the known failure via `runweld plan baseline accept {tid} '
                    f'--step {first_fail} --reason "<why>" --by "<Human>" --words "<acceptance>"`'
                )
            raise RunweldError(
                "baseline-required",
                f"baseline preflight is `{baseline_eval['status']}` on base {st['base'][:12]}{detail_steps} "
                "and must pass (or have failing steps explicitly accepted) before Iron Gate #1 approval",
                fix_cmd,
            )

        now = utc_now()
        # Atomically approve spec alongside plan at Iron Gate #1
        st["spec"]["none"] = spec_info["none"]
        if spec_info["none"] and not st["spec"].get("none_reason"):
            st["spec"]["none_reason"] = "No lasting product rules change"
        st["spec"]["checked_digest"] = spec_info["digest"]
        st["spec"]["status"] = "approved"
        st["spec"]["approved"] = {
            "digest": spec_info["digest"],
            "by": by,
            "words": words,
            "at": now,
        }

        # Freeze validated run.toml snapshot into SQLite state on approval
        approved_record = {
            "revision": expected_rev,
            "plan_digest": st["plan"]["compiled_digest"],
            "run_digest": sha256_json(live_run)[:16],
            "baseline_status": baseline_eval["status"],
            "by": by,
            "words": words,
            "acceptor": require_single_line(acceptor, "--acceptor") if acceptor else by,
            "authority": require_nonempty(authority, "--authority") if authority else None,
            "at": now,
        }
        rev_dir = _write_approved_revision_snapshot(
            tdir,
            revision=expected_rev,
            spec_file=spec_file,
            spec_info=spec_info,
            plan_text=plan_text,
            summary_text=summary_text,
            live_run=live_run,
            approved=approved_record,
            spec_state=st["spec"],
            saved_at=now,
            baseline_eval=baseline_eval,
        )
        st["alloc"]["setup_done"] = task_setup_complete(st, live_run)
        if not live_run["runtime"]["port"]:
            st["alloc"]["port"] = None
        st["run"] = live_run
        st["plan"]["revision"] = expected_rev
        st["plan"]["status"] = "approved"
        st["plan"]["questions"] = []
        st["plan"]["ready_for_approval"] = True
        st["plan"]["approved"] = approved_record
        revs = st["plan"].get("revisions")
        if not isinstance(revs, list):
            revs = []
            st["plan"]["revisions"] = revs
        revs.append(
            {
                "revision": expected_rev,
                "at": now,
                "by": by,
                "planner_executor": resolve_role_executor(live_run, "planner"),
                "path": str(rev_dir),
            }
        )
        ps = st.get("planner_session") if isinstance(st.get("planner_session"), dict) else {}
        st["planner_session"] = {
            "stage": "build",
            "session_id": "",
            "handoff_cursor_msg_id": int(ps.get("handoff_cursor_msg_id") or 0),
            "handoff_count": int(ps.get("handoff_count") or 0),
            "reset_count": int(ps.get("reset_count") or 0) + 1,
            "last_message_request_id": "",
            "last_completed_request_id": "",
        }
        transition(st, "build", action="plan.approve", detail=f"rev={expected_rev} by {by}")
        exec_lines = executor_selection_lines(executor_selection(st, live_run))

    lines = [
        f"Spec, plan & run.toml approved and frozen for `{tid}` (revision `{expected_rev}`) by {by}.",
        *exec_lines,
        "Build is now open (`stage = build`).",
        f"Next: run `runweld run {tid}` (autonomous execution requires running local hc) or `runweld next {tid}`.",
    ]

    return WorkflowResult(
        data={
            "id": tid,
            "stage": "build",
            "revision": expected_rev,
            "snapshot_dir": str(rev_dir),
            "executors": live_run["executors"],
            "spec": st["spec"],
            "approved": st["plan"]["approved"],
        },
        lines=lines,
    )


def _read_external_file(raw_path: str, flag: str) -> tuple[Path, str]:
    clean = require_single_line(raw_path, flag)
    p = Path(clean).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    resolved = p.resolve()
    if not resolved.is_file():
        raise RunweldError(
            "missing-file",
            f"{flag} file {raw_path!r} does not exist or is not a regular file",
            f"pass an existing file path to {flag}",
        )
    try:
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RunweldError(
            "unreadable-file",
            f"could not read {flag} file {raw_path!r}: {exc}",
            f"check file permissions and UTF-8 encoding for {raw_path!r}",
        ) from exc
    return resolved, text


def _require_import_discovery(st: dict[str, Any], tid: str) -> None:
    stage = st["stage"]
    if stage in ("clarify", "prototype"):
        bucket = "bug" if stage == "clarify" and st["bug"] else stage
        if has_open_questions(st["discovery"][bucket]):
            raise RunweldError(
                "open-questions", f"cannot import a plan while {bucket} questions remain unanswered",
                f"answer the open questions for `{tid}` before importing",
            )
    if not st["bug"] or stage != "clarify":
        return
    bug = (st.get("discovery") or {}).get("bug") or {}
    cmd = str(bug.get("command") or "").strip()
    art = str(bug.get("artifact") or "").strip()
    if not cmd or not art or not Path(art).is_file():
        raise RunweldError(
            "missing-bug-evidence",
            "bug tasks in `clarify` require verified reproduction command and existing red-test artifact before `plan import`",
            f"reproduce the bug and record it with `runweld clarify bug done {tid} --result ... --command ... --artifact ... --by ... --words ...` first",
        )


def plan_import(args: Any) -> WorkflowResult:
    """Stage an external plan (and optional spec / summary) for Planner review, adaptation, and summarization."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir

    # Validate stage, bug guard, source files, optional spec/summary, and run.toml BEFORE mutating anything!
    st0 = load_state(task_ref)
    require_stage(st0, "clarify", "prototype", "plan", "spec")
    _require_import_discovery(st0, tid)
    tree = task_worktree_path(task_ref, st0)

    plan_src_path, plan_text = _read_external_file(args.plan, "--plan")
    require_nonempty(plan_text, "--plan")
    try:
        parsed_plan: dict[str, Any] | None = parse_plan_markdown(plan_text)
        format_compliant = True
    except RunweldError:
        parsed_plan = None
        format_compliant = False

    raw_spec = getattr(args, "spec", None)
    spec_text: str | None = None
    spec_info: dict[str, Any] | None = None
    if raw_spec is not None:
        spec_src_path, spec_text = _read_external_file(raw_spec, "--spec")
        spec_info = _validate_task_spec(tree, spec_src_path, st0["base"])

    raw_summary = getattr(args, "summary", None)
    summary_text: str | None = None
    if raw_summary is not None:
        summary_src_path, summary_raw_text = _read_external_file(raw_summary, "--summary")
        summary_text = summary_raw_text.strip()
        if not summary_text:
            raise RunweldError("empty-summary", f"{summary_src_path} is empty", "write the plan summary")
        words = len(summary_text.split())
        if words > SUMMARY_MAX_WORDS:
            raise RunweldError(
                "summary-too-long",
                f"plan summary has {words} words (limit {SUMMARY_MAX_WORDS})",
                f"trim `{summary_src_path}` to {SUMMARY_MAX_WORDS} words or fewer",
            )

    live_run, _ = read_task_run_toml(tdir, fallback=st0["run"])
    require_task_workspace(st0, live_run)

    imported_dir = tdir / "imported"
    imported_plan_path = imported_dir / "plan.md"
    imported_spec_path = imported_dir / "spec.md"
    imported_summary_path = imported_dir / "summary.md"

    # All pre-lock validations passed — re-validate under lock BEFORE writing any task file!
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify", "prototype", "plan", "spec")
        _require_import_discovery(st, tid)

        tree_live = task_worktree_path(task_ref, st)
        live_run, run_path = read_task_run_toml(tdir, fallback=st["run"])
        require_task_workspace(st, live_run)
        problems = run_contract_problems(tree_live, st, live_run, parsed_plan) if parsed_plan else []
        if raw_spec is not None and spec_text is not None:
            with tempfile.TemporaryDirectory(prefix="runweld-import-spec-") as tmp_spec_dir:
                tmp_spec = Path(tmp_spec_dir) / "spec.md"
                tmp_spec.write_text(spec_text, encoding="utf-8")
                spec_info = _validate_task_spec(tree_live, tmp_spec, st["base"])

        imported_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(imported_plan_path, plan_text)
        if format_compliant:
            atomic_write_text(tdir / "plan.md", plan_text)

        if raw_spec is not None and spec_text is not None and spec_info is not None:
            atomic_write_text(imported_spec_path, spec_text)
            atomic_write_text(tdir / "spec.md", spec_text)
            st["spec"]["checked_digest"] = spec_info["digest"]
            st["spec"]["none"] = spec_info["none"]
            st["spec"]["status"] = "checked"
            st["spec"]["approved"] = None
            if spec_info["none"]:
                if not st["spec"].get("none_reason"):
                    st["spec"]["none_reason"] = "No lasting product rules change (imported external plan)"
            else:
                st["spec"]["none_reason"] = None
        else:
            # Preserve any existing `<task>/spec.md` untouched (never silently clobber with `none`!).
            st["spec"]["approved"] = None
            if st["spec"].get("status") == "approved":
                st["spec"]["status"] = "checked"
            existing_spec = tdir / "spec.md"
            if existing_spec.is_file():
                try:
                    existing_info = _validate_task_spec(tree_live, existing_spec, st["base"])
                except RunweldError:
                    existing_info = {"none": False, "digest": None, "exists": True, "entry_count": 0}
                st["spec"]["checked_digest"] = existing_info["digest"]
                st["spec"]["none"] = existing_info["none"]
                spec_info = existing_info
            else:
                spec_info = {"none": True, "digest": "none", "exists": False, "entry_count": 0}

        if raw_summary is not None and summary_text is not None:
            atomic_write_text(imported_summary_path, summary_text + "\n")
            atomic_write_text(tdir / "summary.md", summary_text + "\n")

        if not st["bug"]:
            pr = st["discovery"]["prototype"]
            if pr["status"] in ("pending", "active"):
                pr["status"] = "skipped"
                pr["reason"] = "imported external plan"
                pr["skipped_by"] = "external-plan"
                pr["skipped_words"] = "imported external plan"
                pr["questions"] = []
        elif st["stage"] == "clarify":
            bug = st["discovery"]["bug"]
            bug["questions"] = []
            if bug["status"] in ("pending", "active"):
                bug["status"] = "done"
                if not bug.get("result"):
                    bug["result"] = "Bug reproduced before external plan import"

        if st["stage"] != "plan":
            transition(st, "plan", action="plan.import", detail=f"staged external plan {plan_src_path.name}")
        else:
            record_history(st, "plan.import", f"staged external plan {plan_src_path.name}")

        st["plan"]["title"] = parsed_plan["title"] if parsed_plan else st["plan"].get("title")
        st["plan"]["phases"] = parsed_plan["phases"] if parsed_plan else []
        st["plan"]["done_cases"] = parsed_plan["done_cases"] if parsed_plan else []
        st["plan"]["compiled_digest"] = None
        st["plan"]["revision"] = None
        st["plan"]["approved"] = None
        st["plan"]["questions"] = []
        st["plan"]["ready_for_approval"] = False
        st["plan"]["status"] = "active"
        st["plan"]["imported"] = {
            "source_name": plan_src_path.name,
            "plan_file": str(imported_plan_path),
            "spec_file": str(imported_spec_path) if raw_spec is not None else None,
            "summary_file": str(imported_summary_path) if raw_summary is not None else None,
            "format_compliant": format_compliant,
            "at": utc_now(),
            "processed": False,
        }

        ps = st.get("planner_session") if isinstance(st.get("planner_session"), dict) else {}
        st["planner_session"] = {
            "stage": "plan",
            "session_id": "",
            "handoff_cursor_msg_id": int(ps.get("handoff_cursor_msg_id") or 0),
            "handoff_count": int(ps.get("handoff_count") or 0),
            "reset_count": int(ps.get("reset_count") or 0) + 1,
            "last_message_request_id": "",
            "last_completed_request_id": "",
        }

    fmt_label = "already Runweld-formatted (Planner will verify & summarize)" if format_compliant else "external format (Planner will adapt to Runweld standard)"
    next_cmd = f"runweld run {tid} --prep"
    return WorkflowResult(
        data={
            "id": tid,
            "stage": "plan",
            "ready_for_approval": False,
            "processed": False,
            "format_compliant": format_compliant,
            "title": parsed_plan["title"] if parsed_plan else None,
            "phases": len(parsed_plan["phases"]) if parsed_plan else 0,
            "done_cases": len(parsed_plan["done_cases"]) if parsed_plan else 0,
            "contract_problems": problems,
            "spec_none": bool(spec_info["none"]) if spec_info else True,
            "spec_digest": spec_info["digest"] if spec_info else "none",
            "imported_plan_file": str(imported_plan_path),
            "plan_file": str(tdir / "plan.md"),
            "spec_file": str(tdir / "spec.md"),
            "summary_file": str(tdir / "summary.md"),
            "run_file": str(run_path or (tdir / TASK_RUN_FILENAME)),
            "next_command": next_cmd,
        },
        lines=[
            f"Staged external plan `{plan_src_path.name}` for `{tid}` ({fmt_label}).",
            f"  imported source: {imported_plan_path}",
            *(f"  - {problem}" for problem in problems),
            f"Next: run `{next_cmd}` so Planner reviews, adapts (if needed), validates spec/run.toml, and drafts summary.md for Iron Gate #1.",
        ],
    )


def plan_base(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    note = getattr(args, "note", None)
    with mutate_state(task_ref) as st:
        # Strictly disallowed once finished/merged/closed!
        require_stage(st, "plan", "build", "review", "spec")
        tree = task_worktree_path(task_ref, st)
        new_base = resolve_commit(tree, args.ref)
        old_base = st["base"]
        st["base"] = new_base
        record_history(st, "plan.base", f"{old_base[:12]} -> {new_base[:12]}" + (f" ({note})" if note else ""))
    return WorkflowResult(
        data={"id": tid, "old_base": old_base, "base": new_base},
        lines=[f"Updated base for `{tid}`: {old_base[:12]} -> {new_base[:12]}."],
    )
