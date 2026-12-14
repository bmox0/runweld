"""Stage 3 (spec — OpenSpec before plan) and Stage 4 (plan — NO plan skip; approve opens build)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
from typing import Any

from runweld.engine.machine import (
    record_history,
    require_registered,
    require_stage,
    transition,
)
from runweld.errors import RunweldError
from runweld.factory.models import TaskRef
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
    show_spec,
    verify_approved_spec_digest,
)
from runweld.state.schema import require_nonempty, require_single_line, utc_now
from runweld.state.store import (
    TASK_RUN_FILENAME,
    atomic_write_text,
    load_state,
    mutate_state,
    read_task_run_toml,
    resolve_project_ref,
    resolve_task_ref,
    sha256_json,
    sha256_text,
    task_worktree_path,
)

PHASE_HEAD_RE = re.compile(r"^###\s+Phase\s+(\d+)\s*[:—-]\s*(.+)$")
DONE_ITEM_RE = re.compile(r"^\s*(\d+)\.\s+(.+)$")
GATE_RE = re.compile(r"^Gate\s*:\s*(small|normal)\b", re.IGNORECASE)
SUMMARY_MAX_WORDS = 350


def _resolve_task(args: argparse.Namespace) -> TaskRef:
    return resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=getattr(args, "id", None),
    )


def _resolve_spec_checkout(args: argparse.Namespace) -> Path:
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


def _emit(payload: dict[str, Any] | list[Any], *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


# ---------------------------------------------------------------------------
# Stage 3: spec {list|show|start|check|approve|apply|guide}
# ---------------------------------------------------------------------------

def cmd_spec_guide(_args: Any) -> int:
    print(load_stage_guide("spec"), end="")
    return 0


def cmd_spec_list(args: Any) -> int:
    checkout = _resolve_spec_checkout(args)
    items = list_specs(checkout)
    lines = [f"{i['id']:<32} {i['summary']}" for i in items] or ["No product rules in docs/spec/ yet."]
    return _emit(items, as_json=args.json, lines=lines)


def cmd_spec_show(args: Any) -> int:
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
    return _emit(item, as_json=args.json, lines=lines)


def cmd_spec_start(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    spec_file = tdir / "spec.md"
    with mutate_state(task_ref) as st:
        require_stage(st, "spec")
        if not spec_file.exists():
            atomic_write_text(spec_file, SPEC_DRAFT_TEMPLATE.format(title=st["goal"]))
        st["spec"]["status"] = "active"
        record_history(st, "spec.start", str(spec_file))
    return _emit(
        {"id": tid, "spec_file": str(spec_file), "status": "active"},
        as_json=args.json,
        lines=[
            f"Spec draft ready at {spec_file}",
            f"Edit it to define *what & why*, then run `runweld spec check {tid}`.",
        ],
    )


def cmd_spec_check(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    spec_file = tdir / "spec.md"
    with mutate_state(task_ref) as st:
        require_stage(st, "spec", "plan")
        tree = task_worktree_path(task_ref, st)
        base = resolve_commit(tree, args.base) if args.base else st["base"]
        checked = check_spec_draft(tree, spec_file, base)
        st["spec"]["checked_digest"] = checked["digest"]
        st["spec"]["none"] = checked["none"]
        if st["spec"]["status"] in ("pending", "active"):
            st["spec"]["status"] = "checked"
        record_history(st, "spec.check", f"entries={checked['entry_count']} none={checked['none']}")
    summary_txt = "none" if checked["none"] else f"{checked['entry_count']} rule change(s)"
    return _emit(
        {"id": tid, "digest": checked["digest"], "none": checked["none"], "entry_count": checked["entry_count"]},
        as_json=args.json,
        lines=[
            f"Spec check passed for `{tid}` ({summary_txt}).",
            f"Digest: {checked['digest'][:12]}",
            f"Next: present spec to the human and run `runweld spec approve {tid} --by \"<Human>\" --words \"<approval>\"`.",
        ],
    )


def cmd_spec_approve(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    by = require_single_line(args.by, "--by")
    words = require_nonempty(args.words, "--words")
    spec_file = tdir / "spec.md"

    with mutate_state(task_ref) as st:
        require_stage(st, "spec", "plan")
        tree = task_worktree_path(task_ref, st)
        if args.none:
            reason = require_nonempty(args.reason or "", "--reason (required with --none)")
            if not spec_file.exists():
                atomic_write_text(spec_file, f"# {st['goal']}\n\n## Why\n{reason}\n\n## Spec\nnone\n")
            digest = sha256_text(spec_file.read_text(encoding="utf-8"))
            st["spec"]["none"] = True
            st["spec"]["none_reason"] = reason
            st["spec"]["checked_digest"] = digest
        else:
            checked = check_spec_draft(tree, spec_file, st["base"])
            digest = checked["digest"]
            expected_digest = getattr(args, "digest", None)
            if expected_digest and expected_digest != digest:
                raise RunweldError(
                    "spec-stale",
                    f"spec digest mismatch: got {expected_digest!r}, current is {digest!r} (spec.md changed)",
                    f"re-read `spec.md`, run `runweld spec check {tid}`, and approve the current version",
                )
            st["spec"]["none"] = checked["none"]
            st["spec"]["checked_digest"] = digest

        st["spec"]["status"] = "approved"
        st["spec"]["approved"] = {"digest": digest, "by": by, "words": words, "at": utc_now()}
        if st["stage"] == "plan":
            st["plan"]["compiled_digest"] = None
            st["plan"]["approved"] = None
            if st["plan"].get("status") == "compiled":
                st["plan"]["status"] = "active"
        transition(st, "plan", action="spec.approve", detail=f"approved by {by}")

    return _emit(
        {"id": tid, "stage": "plan", "spec": st["spec"]},
        as_json=args.json,
        lines=[
            f"Spec approved for `{tid}` by {by}.",
            f"Next stage: `plan` (`runweld plan start {tid}`).",
        ],
    )


def cmd_spec_apply(args: Any) -> int:
    """Apply approved spec draft to docs/spec/ (review stage only)."""
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    spec_file = tdir / "spec.md"
    with mutate_state(task_ref) as st:
        require_stage(st, "review")
        if not st["spec"].get("approved"):
            raise RunweldError("spec-unapproved", "spec has not been approved", "approve spec first")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        verify_approved_spec_digest(st, spec_file)
        res = apply_spec_draft(tree, spec_file, st["base"], st["folder"])
        if res["applied"]:
            git("add", "docs/spec", cwd=tree)
            diff_cached = git("diff", "--cached", "--name-only", cwd=tree).stdout.strip()
            if diff_cached:
                git("commit", "-m", f"docs(spec): apply specification for {tid}", cwd=tree)
            st["spec"]["applied_commit"] = head_sha(tree)
        st["spec"]["status"] = "applied"
        record_history(st, "spec.apply", f"applied={res['applied']}")
    return _emit(
        res,
        as_json=args.json,
        lines=[
            f"Spec applied for `{tid}` ({'no rule changes' if res['none'] else ', '.join(res['files'])}).",
        ],
    )


# ---------------------------------------------------------------------------
# Stage 4: plan {start|compile|review|approve|base|guide} (NO plan skip!)
# ---------------------------------------------------------------------------

PLAN_TEMPLATE = """# {title}

Gate: normal

## Phases

### Phase 1: Core implementation
Territory: src/
Waits: none

Describe what Phase 1 builds to satisfy the approved spec.

## Done

1. End-to-end scenario proving the change works.
"""


def parse_plan_markdown(text: str) -> dict[str, Any]:
    lines = text.splitlines()
    title = ""
    gate_level = "normal"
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
        gm = GATE_RE.match(raw.strip())
        if gm:
            gate_level = gm.group(1).lower()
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
    return {"title": title, "gate_level": gate_level, "phases": phases, "done_cases": done_cases}


def _fmt_exec(ec: dict[str, Any]) -> str:
    parts = [ec["provider"], ec["model"]]
    if ec.get("effort"):
        parts.append(ec["effort"])
    return " / ".join(parts)


def _compute_revision(state: dict[str, Any], plan_text: str, summary_text: str, *, run_cfg: dict[str, Any] | None = None) -> str:
    return sha256_json(
        {
            "spec_digest": (state["spec"].get("approved") or {}).get("digest"),
            "plan": sha256_text(plan_text),
            "summary": sha256_text(summary_text),
            "run": run_cfg if run_cfg is not None else state["run"],
        }
    )[:16]


def compute_live_plan_revision(task_dir: Path, state: dict[str, Any], *, direct: bool = False) -> str | None:
    """Compute the current approvable plan revision without mutating state, or None if not review-ready."""
    compiled = (state.get("plan") or {}).get("compiled_digest")
    if not compiled:
        return None
    plan_file = task_dir / "plan.md"
    summary_file = task_dir / "summary.md"
    try:
        if direct:
            from runweld.state.store import read_direct_bytes

            plan_text = read_direct_bytes(plan_file).decode("utf-8")
            summary_text = read_direct_bytes(summary_file).decode("utf-8").strip()
        else:
            if not plan_file.is_file() or not summary_file.is_file():
                return None
            plan_text = plan_file.read_text(encoding="utf-8")
            summary_text = summary_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if sha256_text(plan_text) != compiled:
        return None
    if not summary_text or len(summary_text.split()) > SUMMARY_MAX_WORDS:
        return None
    try:
        live_run, _run_path = read_task_run_toml(task_dir, fallback=state.get("run"), direct=direct)
    except (RunweldError, OSError, UnicodeError):
        return None
    return _compute_revision(state, plan_text, summary_text, run_cfg=live_run)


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


def cmd_plan_guide(_args: Any) -> int:
    print(load_stage_guide("plan"), end="")
    return 0


def cmd_plan_start(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    plan_file = tdir / "plan.md"
    summary_file = tdir / "summary.md"
    with mutate_state(task_ref) as st:
        require_stage(st, "plan")
        if not st["spec"].get("approved"):
            raise RunweldError("spec-unapproved", "spec must be approved before planning", f"run `runweld spec approve {tid}`")
        if not plan_file.exists():
            atomic_write_text(plan_file, PLAN_TEMPLATE.format(title=st["goal"]))
        st["plan"]["status"] = "active"
        record_history(st, "plan.start", str(plan_file))
    return _emit(
        {"id": tid, "plan_file": str(plan_file), "summary_file": str(summary_file)},
        as_json=args.json,
        lines=[
            f"Plan draft ready at {plan_file}",
            f"Summary path: {summary_file}",
            f"Next: edit plan.md, then run `runweld plan compile {tid}`.",
        ],
    )


def cmd_plan_compile(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    plan_file = tdir / "plan.md"
    if not plan_file.is_file():
        raise RunweldError("no-plan", f"{plan_file} does not exist", f"run `runweld plan start {tid}` first")
    text = plan_file.read_text(encoding="utf-8")
    parsed = parse_plan_markdown(text)

    with mutate_state(task_ref) as st:
        # Allowed in `plan` (or during `build` for controlled plan revision, NEVER `merged`!)
        require_stage(st, "plan", "build")
        if not st["spec"].get("approved"):
            raise RunweldError("spec-unapproved", "spec must be approved before compiling plan", f"run `runweld spec approve {tid}`")
        verify_approved_spec_digest(st, tdir / "spec.md")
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
        st["plan"]["gate_level"] = parsed["gate_level"]
        st["plan"]["phases"] = merged_phases
        st["plan"]["done_cases"] = parsed["done_cases"]
        st["plan"]["compiled_digest"] = sha256_text(text)
        st["plan"]["status"] = "compiled"
        record_history(st, "plan.compile", f"phases={len(merged_phases)} gate={parsed['gate_level']}")

    return _emit(
        {
            "id": tid,
            "title": parsed["title"],
            "gate_level": parsed["gate_level"],
            "phases": len(merged_phases),
            "done_cases": len(parsed["done_cases"]),
            "digest": st["plan"]["compiled_digest"],
        },
        as_json=args.json,
        lines=[
            f"Compiled plan for `{tid}`: {parsed['title']}",
            f"  gate: {parsed['gate_level']} · phases: {len(merged_phases)} · done cases: {len(parsed['done_cases'])}",
            f"Next: write summary.md and run `runweld plan review {tid}`.",
        ],
    )


def cmd_plan_review(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "plan", "build")
    verify_approved_spec_digest(st, tdir / "spec.md")
    if not st["plan"].get("compiled_digest"):
        raise RunweldError("not-compiled", "plan has not been compiled yet", f"run `runweld plan compile {tid}` first")
    plan_text = (tdir / "plan.md").read_text(encoding="utf-8")
    if sha256_text(plan_text) != st["plan"]["compiled_digest"]:
        raise RunweldError("plan-stale", "plan.md changed after compile", f"rerun `runweld plan compile {tid}`")
    summary_text = _validate_summary(tdir / "summary.md")
    live_run, run_path = read_task_run_toml(tdir, fallback=st["run"])
    rev = _compute_revision(st, plan_text, summary_text, run_cfg=live_run)
    prim = _fmt_exec(live_run["executors"]["primary"])
    sec = _fmt_exec(live_run["executors"]["secondary"])
    fin = live_run["finish"]

    payload = {
        "id": tid,
        "revision": rev,
        "spec_file": str(tdir / "spec.md"),
        "plan_file": str(tdir / "plan.md"),
        "summary_file": str(tdir / "summary.md"),
        "run_file": str(run_path or (tdir / TASK_RUN_FILENAME)),
        "summary": summary_text,
        "executors": live_run["executors"],
        "checks": live_run["checks"],
        "finish": fin,
        "gate_level": st["plan"]["gate_level"],
        "phases": len(st["plan"]["phases"]),
        "done_cases": len(st["plan"]["done_cases"]),
        "approve_command": f"runweld plan approve {tid} --revision {rev} --by \"<Human>\" --words \"<approval>\"",
    }
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Plan review for `{tid}` (revision `{rev}`)",
            f"  run file:  {run_path or (tdir / TASK_RUN_FILENAME)}",
            f"  primary:   {prim}",
            f"  secondary: {sec}",
            f"  checks:    phase={live_run['checks'].get('phase', [])} · required={live_run['checks'].get('required', [])}",
            f"  finish:    {fin['how']} -> {fin['target']} (delete_backups={fin.get('delete_backups', True)}, delete_branch={fin.get('delete_branch', True)})",
            "---",
            summary_text,
            "---",
            f"Approve and open Build: runweld plan approve {tid} --revision {rev} --by \"<Human>\" --words \"<approval>\"",
        ],
    )


def cmd_plan_approve(args: Any) -> int:
    """Record explicit human approval of the plan AND immediately open `build` (1 human stop!)."""
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    by = require_single_line(args.by, "--by")
    words = require_nonempty(args.words, "--words")
    if args.acceptor and not args.authority:
        raise RunweldError("no-authority", "--acceptor requires --authority", "provide --authority explaining the delegation")

    with mutate_state(task_ref) as st:
        require_stage(st, "plan", "build")
        if not st["spec"].get("approved"):
            raise RunweldError("spec-unapproved", "spec must be approved before plan approval", f"run `runweld spec approve {tid}`")
        verify_approved_spec_digest(st, tdir / "spec.md")
        if not st["plan"].get("compiled_digest"):
            raise RunweldError("not-compiled", "plan must be compiled before approval", f"run `runweld plan compile {tid}`")
        plan_text = (tdir / "plan.md").read_text(encoding="utf-8")
        if sha256_text(plan_text) != st["plan"]["compiled_digest"]:
            raise RunweldError("plan-stale", "plan.md changed since compile", f"rerun `runweld plan compile {tid}` and `runweld plan review {tid}`")
        summary_text = _validate_summary(tdir / "summary.md")
        live_run, _run_path = read_task_run_toml(tdir, fallback=st["run"])
        expected_rev = _compute_revision(st, plan_text, summary_text, run_cfg=live_run)
        if args.revision != expected_rev:
            raise RunweldError(
                "review-stale",
                f"revision mismatch: got {args.revision!r}, current is {expected_rev!r} (plan, summary, or run.toml changed)",
                f"rerun `runweld plan review {tid}` and approve the current revision",
            )

        # Freeze validated run.toml snapshot into SQLite state on approval
        st["run"] = live_run
        st["plan"]["revision"] = expected_rev
        st["plan"]["status"] = "approved"
        st["plan"]["approved"] = {
            "revision": expected_rev,
            "run_digest": sha256_json(live_run)[:16],
            "by": by,
            "words": words,
            "acceptor": require_single_line(args.acceptor, "--acceptor") if args.acceptor else by,
            "authority": require_nonempty(args.authority, "--authority") if args.authority else None,
            "at": utc_now(),
        }
        transition(st, "build", action="plan.approve", detail=f"rev={expected_rev} by {by}")
        prim = _fmt_exec(live_run["executors"]["primary"])
        sec = _fmt_exec(live_run["executors"]["secondary"])

    lines = [
        f"Plan & run.toml approved and frozen for `{tid}` (revision `{expected_rev}`) by {by}.",
        f"  primary:   {prim} (default for planning, initial cycle-1 review and judgment)",
        f"  secondary: {sec} (default for implementation, fixes, rechecks, later reviews, verification and landing)",
        f"Build is now open (`stage = build`).",
        f"Next: run `runweld run {tid}` (autonomous execution requires running local hc) or `runweld next {tid}`.",
    ]

    return _emit(
        {
            "id": tid,
            "stage": "build",
            "revision": expected_rev,
            "executors": live_run["executors"],
            "approved": st["plan"]["approved"],
        },
        as_json=args.json,
        lines=lines,
    )


def cmd_plan_base(args: Any) -> int:
    task_ref = _resolve_task(args)
    require_registered(task_ref.project)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        # Strictly disallowed once finished/merged/closed!
        require_stage(st, "plan", "build", "review")
        tree = task_worktree_path(task_ref, st)
        new_base = resolve_commit(tree, args.ref)
        old_base = st["base"]
        st["base"] = new_base
        record_history(st, "plan.base", f"{old_base[:12]} -> {new_base[:12]}" + (f" ({args.note})" if args.note else ""))
    return _emit(
        {"id": tid, "old_base": old_base, "base": new_base},
        as_json=args.json,
        lines=[f"Updated base for `{tid}`: {old_base[:12]} -> {new_base[:12]}."],
    )
