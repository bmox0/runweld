"""OpenSpec helpers (`spec`) and Stage 3 (`plan` — unified Iron Gate #1 approving spec + plan + run.toml; Layer 2)."""

from __future__ import annotations

from pathlib import Path
import re
import tempfile
from typing import Any

from runweld.core.io import atomic_write_text, read_direct_bytes, sha256_json, sha256_text
from runweld.core.schema import (
    DEFAULT_EXECUTOR_KEY,
    NAMED_AGENT_ROLES,
    require_nonempty,
    require_single_line,
    resolve_role_executor,
    utc_now,
)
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
    load_state,
    mutate_state,
    read_task_run_toml,
    resolve_project_ref,
    task_worktree_path,
)
from runweld.workflow.common import WorkflowResult, resolve_task
from runweld.workflow.guards import (
    record_history,
    require_registered,
    require_stage,
    transition,
)

PHASE_HEAD_RE = re.compile(r"^###\s+Phase\s+(\d+)\s*[:—-]\s*(.+)$")
DONE_ITEM_RE = re.compile(r"^\s*(\d+)\.\s+(.+)$")
LEGACY_GATE_RE = re.compile(r"^Gate\s*:\s*.*$", re.IGNORECASE)
SUMMARY_MAX_WORDS = 350
_SPEC_PLACEHOLDER_MARKERS = (
    "<!-- Write `none` if no product rules change",
    "+ example-area#rule-name",
)


def _is_placeholder_spec(text: str) -> bool:
    return all(marker in text for marker in _SPEC_PLACEHOLDER_MARKERS)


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
    if item.get("archive"):
        lines.append("Archive: " + ", ".join(item["archive"]))
    return WorkflowResult(data=item, lines=lines)


def spec_start(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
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
    require_registered(task_ref.project)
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
    require_registered(task_ref.project)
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


def parse_plan_markdown(text: str) -> dict[str, Any]:
    lines = text.splitlines()
    title = ""
    phases: list[dict[str, Any]] = []
    done_cases: list[dict[str, Any]] = []
    problems: list[str] = []

    in_fence = False
    section = ""
    cur_phase: dict[str, Any] | None = None

    for raw in lines:
        if raw.lstrip().startswith("```"):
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

    if problems:
        raise RunweldError(
            "bad-plan",
            "plan validation failed:\n  - " + "\n  - ".join(problems),
            "fix plan.md and rerun `runweld plan compile`",
        )
    return {"title": title, "phases": phases, "done_cases": done_cases}


def _fmt_exec(ec: dict[str, Any]) -> str:
    parts = [str(ec.get("provider") or ""), str(ec.get("model") or "")]
    if ec.get("effort"):
        parts.append(str(ec["effort"]))
    return " / ".join(p for p in parts if p) or "-"


def _format_executor_lines(run_cfg: dict[str, Any], *, prefix: str = "  ") -> list[str]:
    executors = (run_cfg or {}).get("executors") or {}
    lines: list[str] = []
    default_ec = executors.get(DEFAULT_EXECUTOR_KEY)
    if isinstance(default_ec, dict) and default_ec:
        lines.append(f"{prefix}default:   {_fmt_exec(default_ec)}")
    for role in NAMED_AGENT_ROLES:
        if role in executors and isinstance(executors[role], dict) and executors[role]:
            resolved = resolve_role_executor(run_cfg, role)
            lines.append(f"{prefix}{role + ':':<11}{_fmt_exec(resolved)}")
    if not lines:
        for role in NAMED_AGENT_ROLES:
            resolved = resolve_role_executor(run_cfg, role)
            if resolved:
                lines.append(f"{prefix}{role + ':':<11}{_fmt_exec(resolved)}")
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


def compute_live_plan_revision(task_dir: Path, state: dict[str, Any], *, direct: bool = False) -> str | None:
    """Compute the current approvable plan revision without mutating state, or None if not review-ready."""
    compiled = (state.get("plan") or {}).get("compiled_digest")
    if not compiled:
        return None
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
                return None
            plan_text = plan_file.read_text(encoding="utf-8")
            summary_text = summary_file.read_text(encoding="utf-8").strip()
            spec_text = spec_file.read_text(encoding="utf-8") if spec_file.is_file() else None
    except (OSError, UnicodeError):
        return None
    if sha256_text(plan_text) != compiled:
        return None
    if not summary_text or len(summary_text.split()) > SUMMARY_MAX_WORDS:
        return None
    if spec_text is None:
        spec_digest = "none"
    else:
        if not _is_placeholder_spec(spec_text) and spec_text.strip().lower() != "none":
            if parse_spec_draft(spec_text)["problems"]:
                return None
        spec_digest = sha256_text(spec_text)
    try:
        live_run, _run_path = read_task_run_toml(
            task_dir,
            fallback=state.get("run"),
            direct=direct,
            allow_legacy_fallback=bool((state.get("plan") or {}).get("approved")),
        )
    except (RunweldError, OSError, UnicodeError):
        return None
    return _compute_revision(spec_digest, plan_text, summary_text, run_cfg=live_run)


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
    require_registered(task_ref.project)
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
        record_history(st, "plan.start", str(plan_file))
    return WorkflowResult(
        data={"id": tid, "plan_file": str(plan_file), "summary_file": str(summary_file)},
        lines=[
            f"Plan draft ready at {plan_file}",
            f"Summary path: {summary_file}",
            f"Next: edit plan.md (and optional spec.md if product rules change), then run `runweld plan compile {tid}`.",
        ],
    )


def plan_compile(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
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
            merged_phases.append(ph)
        for n, old in prev_phases.items():
            if old["status"] != "waiting" and not any(p["n"] == n for p in merged_phases):
                raise RunweldError(
                    "phase-gone",
                    f"started/done Phase {n} was removed from plan.md",
                    "keep started phases in place when editing the plan",
                )

        st["plan"]["title"] = parsed["title"]
        st["plan"]["phases"] = merged_phases
        st["plan"]["done_cases"] = parsed["done_cases"]
        st["plan"]["compiled_digest"] = sha256_text(text)
        st["plan"]["status"] = "compiled"
        record_history(st, "plan.compile", f"phases={len(merged_phases)} spec_none={spec_info['none']}")

    spec_summary = "none" if spec_info["none"] else f"{spec_info['entry_count']} rule change(s)"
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
        },
        lines=[
            f"Compiled plan for `{tid}`: {parsed['title']}",
            f"  spec: {spec_summary} · phases: {len(merged_phases)} · done cases: {len(parsed['done_cases'])}",
            f"Next: write summary.md and run `runweld plan review {tid}`.",
        ],
    )


def plan_review(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "plan", "build", "spec")
    tree = task_worktree_path(task_ref, st)
    spec_file = tdir / "spec.md"
    spec_info = _validate_task_spec(tree, spec_file, st["base"])
    if st["stage"] == "build" and st["spec"].get("applied_commit"):
        verify_approved_spec_digest(st, spec_file)
    if not st["plan"].get("compiled_digest"):
        raise RunweldError("not-compiled", "plan has not been compiled yet", f"run `runweld plan compile {tid}` first")
    plan_text = (tdir / "plan.md").read_text(encoding="utf-8")
    if sha256_text(plan_text) != st["plan"]["compiled_digest"]:
        raise RunweldError("plan-stale", "plan.md changed after compile", f"rerun `runweld plan compile {tid}`")
    summary_text = _validate_summary(tdir / "summary.md")
    live_run, run_path = read_task_run_toml(tdir, fallback=st["run"])
    rev = _compute_revision(spec_info["digest"], plan_text, summary_text, run_cfg=live_run)
    fin = live_run["finish"]
    spec_label = "none" if spec_info["none"] else f"{spec_info['entry_count']} rule change(s) ({spec_info['digest'][:12]})"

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
        "roles": {role: resolve_role_executor(live_run, role) for role in NAMED_AGENT_ROLES},
        "checks": live_run["checks"],
        "finish": fin,
        "phases": len(st["plan"]["phases"]),
        "done_cases": len(st["plan"]["done_cases"]),
        "approve_command": f"runweld plan approve {tid} --revision {rev} --by \"<Human>\" --words \"<approval>\"",
    }
    return WorkflowResult(
        data=payload,
        lines=[
            f"Plan review for `{tid}` (revision `{rev}`)",
            f"  spec:      {spec_label}",
            f"  run file:  {run_path or (tdir / TASK_RUN_FILENAME)}",
            *_format_executor_lines(live_run, prefix="  "),
            f"  checks:    phase={live_run['checks'].get('phase', [])} · required={live_run['checks'].get('required', [])}",
            f"  finish:    {fin['how']} -> {fin['target']} (delete_backups={fin.get('delete_backups', True)}, delete_branch={fin.get('delete_branch', True)})",
            "---",
            summary_text,
            "---",
            f"Approve spec+plan and open Build: runweld plan approve {tid} --revision {rev} --by \"<Human>\" --words \"<approval>\"",
        ],
    )


def plan_approve(args: Any) -> WorkflowResult:
    """Iron Gate #1: atomically validate & approve spec.md + plan.md + run.toml and immediately open `build`."""
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    by = require_single_line(args.by, "--by")
    words = require_nonempty(args.words, "--words")
    acceptor = getattr(args, "acceptor", None)
    authority = getattr(args, "authority", None)
    if acceptor and not authority:
        raise RunweldError("no-authority", "--acceptor requires --authority", "provide --authority explaining the delegation")

    with mutate_state(task_ref) as st:
        require_stage(st, "plan", "build", "spec")
        tree = task_worktree_path(task_ref, st)
        spec_file = tdir / "spec.md"
        spec_info = _validate_task_spec(tree, spec_file, st["base"])
        if st["stage"] == "build" and st["spec"].get("applied_commit"):
            verify_approved_spec_digest(st, spec_file)
        if not st["plan"].get("compiled_digest"):
            raise RunweldError("not-compiled", "plan must be compiled before approval", f"run `runweld plan compile {tid}`")
        plan_text = (tdir / "plan.md").read_text(encoding="utf-8")
        if sha256_text(plan_text) != st["plan"]["compiled_digest"]:
            raise RunweldError("plan-stale", "plan.md changed since compile", f"rerun `runweld plan compile {tid}` and `runweld plan review {tid}`")
        summary_text = _validate_summary(tdir / "summary.md")
        live_run, _run_path = read_task_run_toml(tdir, fallback=st["run"])
        expected_rev = _compute_revision(spec_info["digest"], plan_text, summary_text, run_cfg=live_run)
        if args.revision != expected_rev:
            raise RunweldError(
                "review-stale",
                f"revision mismatch: got {args.revision!r}, current is {expected_rev!r} (spec, plan, summary, or run.toml changed)",
                f"rerun `runweld plan review {tid}` and approve the current revision",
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
        st["run"] = live_run
        st["plan"]["revision"] = expected_rev
        st["plan"]["status"] = "approved"
        st["plan"]["approved"] = {
            "revision": expected_rev,
            "run_digest": sha256_json(live_run)[:16],
            "by": by,
            "words": words,
            "acceptor": require_single_line(acceptor, "--acceptor") if acceptor else by,
            "authority": require_nonempty(authority, "--authority") if authority else None,
            "at": now,
        }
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
        exec_lines = _format_executor_lines(live_run, prefix="  ")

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


def _synthesize_plan_summary(parsed: dict[str, Any], *, spec_info: dict[str, Any]) -> str:
    phases = parsed["phases"]
    done_cases = parsed["done_cases"]
    auto_cnt = sum(1 for c in done_cases if not c.get("manual"))
    manual_cnt = len(done_cases) - auto_cnt
    spec_line = "none" if spec_info.get("none") else f"{spec_info.get('entry_count', 0)} product rule change(s)"
    lines = [
        f"# {parsed['title']}",
        "",
        (
            f"Imported plan with {len(phases)} phase(s) and {len(done_cases)} Done scenario(s) "
            f"({auto_cnt} automated, {manual_cnt} manual). Spec changes: {spec_line}."
        ),
        "",
        "## Phases",
    ]
    for ph in phases:
        waits = ", ".join(f"P{w}" for w in ph["waits"]) if ph["waits"] else "none"
        terr = ", ".join(ph["territory"][:3]) + (" ..." if len(ph["territory"]) > 3 else "")
        lines.append(f"- **Phase {ph['n']}:** {ph['title']} (`{terr}`; waits: {waits})")
    text = "\n".join(lines).strip()
    tokens = text.split()
    if len(tokens) > SUMMARY_MAX_WORDS:
        text = " ".join(tokens[: SUMMARY_MAX_WORDS - 1]) + "…"
    return text + "\n"


def _require_bug_evidence_for_import(st: dict[str, Any], tid: str) -> None:
    if not st.get("bug") or st.get("stage") != "clarify":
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
    """Validate and import an external plan.md (and optional spec.md / summary.md) directly to Iron Gate #1."""
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir

    # Validate state, bug guard, source files, spec, plan DAG, summary, and run.toml BEFORE mutating anything!
    st0 = load_state(task_ref)
    require_stage(st0, "clarify", "prototype", "plan", "spec")
    _require_bug_evidence_for_import(st0, tid)
    tree = task_worktree_path(task_ref, st0)

    plan_src_path, plan_text = _read_external_file(args.plan, "--plan")
    parsed = parse_plan_markdown(plan_text)

    raw_spec = getattr(args, "spec", None)
    if raw_spec is not None:
        spec_src_path, spec_text = _read_external_file(raw_spec, "--spec")
        spec_info = _validate_task_spec(tree, spec_src_path, st0["base"])
    else:
        spec_text = f"# {parsed['title']}\n\n## Why\nImported external plan.\n\n## Spec\nnone\n"
        spec_info = {"none": True, "digest": sha256_text(spec_text), "exists": True, "entry_count": 0}

    raw_summary = getattr(args, "summary", None)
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
    else:
        summary_text = _synthesize_plan_summary(parsed, spec_info=spec_info).strip()

    live_run, run_path = read_task_run_toml(tdir, fallback=st0["run"])

    # All pre-lock validations passed — re-validate under lock BEFORE writing any task file!
    with mutate_state(task_ref) as st:
        require_stage(st, "clarify", "prototype", "plan", "spec")
        _require_bug_evidence_for_import(st, tid)

        tree_live = task_worktree_path(task_ref, st)
        live_run, run_path = read_task_run_toml(tdir, fallback=st["run"])
        if raw_spec is not None:
            with tempfile.TemporaryDirectory(prefix="runweld-import-spec-") as tmp_spec_dir:
                tmp_spec = Path(tmp_spec_dir) / "spec.md"
                tmp_spec.write_text(spec_text, encoding="utf-8")
                spec_info = _validate_task_spec(tree_live, tmp_spec, st["base"])
        else:
            spec_info = {"none": True, "digest": sha256_text(spec_text), "exists": True, "entry_count": 0}

        atomic_write_text(tdir / "plan.md", plan_text)
        atomic_write_text(tdir / "summary.md", summary_text + "\n")
        atomic_write_text(tdir / "spec.md", spec_text)

        if not st["bug"]:
            cl = st["discovery"]["clarify"]
            if cl["status"] in ("pending", "active"):
                cl["status"] = "skipped"
                cl["reason"] = "imported external plan"
                cl["skipped_by"] = "external-plan"
                cl["skipped_words"] = "imported external plan"
                cl["questions"] = []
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
            transition(st, "plan", action="plan.import", detail=f"imported from {plan_src_path.name}")
        else:
            record_history(st, "plan.import", f"imported from {plan_src_path.name}")

        st["spec"]["checked_digest"] = spec_info["digest"]
        st["spec"]["none"] = spec_info["none"]
        st["spec"]["status"] = "checked"
        st["spec"]["approved"] = None
        if spec_info["none"]:
            if not st["spec"].get("none_reason"):
                st["spec"]["none_reason"] = "No lasting product rules change (imported external plan)"
        else:
            st["spec"]["none_reason"] = None

        st["plan"]["title"] = parsed["title"]
        st["plan"]["phases"] = parsed["phases"]
        st["plan"]["done_cases"] = parsed["done_cases"]
        st["plan"]["compiled_digest"] = sha256_text(plan_text)
        st["plan"]["status"] = "compiled"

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

    rev = _compute_revision(spec_info["digest"], plan_text, summary_text, run_cfg=live_run)
    spec_label = "none" if spec_info["none"] else f"{spec_info['entry_count']} rule change(s)"
    approve_cmd = f'runweld plan approve {tid} --revision {rev} --by "<Human>" --words "<approval>"'
    return WorkflowResult(
        data={
            "id": tid,
            "stage": "plan",
            "revision": rev,
            "title": parsed["title"],
            "phases": len(parsed["phases"]),
            "done_cases": len(parsed["done_cases"]),
            "spec_none": spec_info["none"],
            "spec_digest": spec_info["digest"],
            "plan_file": str(tdir / "plan.md"),
            "spec_file": str(tdir / "spec.md"),
            "summary_file": str(tdir / "summary.md"),
            "run_file": str(run_path or (tdir / TASK_RUN_FILENAME)),
            "approve_command": approve_cmd,
        },
        lines=[
            f"Imported external plan for `{tid}`: {parsed['title']} (revision `{rev}`)",
            f"  spec: {spec_label} · phases: {len(parsed['phases'])} · done cases: {len(parsed['done_cases'])}",
            f"Parked at Iron Gate #1 (`stage = plan`). Approve with: {approve_cmd}",
        ],
    )


def plan_base(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref.project)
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
