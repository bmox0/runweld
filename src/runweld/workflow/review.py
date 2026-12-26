"""Stage 5 (review) workflow logic: checks, code review, verification, and fix loops (Layer 2)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from typing import Any

from runweld.core.check_guard import (
    analyze_check_integrity,
    evaluate_check_deviations,
)
from runweld.core.check_receipts import (
    check_receipt_eligible_for_reuse,
    compute_check_equivalence_key,
    compute_env_digest,
    find_reusable_check_receipt,
    format_brief_check_receipts,
)
from runweld.core.defect_history import (
    BLOCKING_SEVERITIES,
    analyze_defect_history,
    finding_opens_fix,
    finding_requires_judge_decision,
    format_recurrence_brief_block,
    mandatory_failure_reason,
    normalize_finding_severity,
    parse_where_location,
)
from runweld.core.fault_classifier import (
    CHECK_CLASSIFICATIONS,
    REVIEW_CHECK_BLOCKER_REASONS,
    check_failure_blocks_review,
    check_failure_routes_to_fix,
    classify_check_failure,
)
from runweld.core.io import atomic_write_text, read_direct_bytes_bounded
from runweld.core.models import TaskRef
from runweld.core.schema import (
    FINDING_KINDS,
    require_nonempty,
    require_single_line,
    resolve_role_executor,
    utc_now,
)
from runweld.core.skills import format_task_skills_block
from runweld.core.structured import normalize_reviewer_coverage
from runweld.core.verification import case_outcome, normalize_steps, verification_problems
from runweld.errors import RunweldError
from runweld.factory.config import env_value_is_secret, load_project_knowledge, read_local_secrets, redact_secret_text
from runweld.git_ops.verify import (
    changed_files_range,
    diff_range,
    dirty_paths,
    git,
    head_sha,
    is_ancestor,
    require_clean_tree,
    require_on_branch,
    resolve_commit,
    tracked_dirty_paths,
    tracked_worktree_fingerprint,
)
from runweld.guides.loader import browser_tab_script, load_role_guide, load_stage_guide, package_repo_root
from runweld.prompts import render_prompt
from runweld.spec.engine import apply_spec_draft, parse_spec_draft, verify_approved_spec_digest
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

_CHECK_CORE_TOOLS: tuple[str, ...] = ("git", "bash", "python3", "node")
_CHECK_SKIP_PROGS = frozenset({
    "sh", "bash", "zsh", "dash", "test", "[", "cd", "true", "false", ":",
    "echo", "printf", "export", "set", "unset", "env", "exec", "command", "eval",
})
_CHECK_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")


def _probe_runtime_tool(tool: str, *, cwd: Path, env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Probe `(version_line, resolved_path)` for `tool` using `env['PATH']`."""
    path_str = env.get("PATH")
    resolved = shutil.which(tool, path=path_str)
    if not resolved:
        return None, None
    if tool == "go":
        argv = [resolved, "version"]
    elif tool == "java":
        argv = [resolved, "-version"]
    else:
        argv = [resolved, "--version"]
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=dict(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "present", resolved
    for line in (proc.stdout or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:120], resolved
    return "present", resolved


def _check_stack_tools(tree: Path) -> list[str]:
    tools: list[str] = []
    if not tree.is_dir():
        return tools
    if (tree / "package.json").is_file():
        tools.extend(["node", "npm"])
        if (tree / "pnpm-lock.yaml").is_file():
            tools.append("pnpm")
        if (tree / "yarn.lock").is_file():
            tools.append("yarn")
        if (tree / "bun.lock").is_file() or (tree / "bun.lockb").is_file():
            tools.append("bun")
    if (tree / "Cargo.toml").is_file():
        tools.extend(["cargo", "rustc"])
    if (tree / "go.mod").is_file():
        tools.append("go")
    if (tree / "uv.lock").is_file():
        tools.append("uv")
    if (tree / "poetry.lock").is_file():
        tools.append("poetry")
    if (tree / "Gemfile").is_file():
        tools.extend(["ruby", "bundle"])
    if (tree / "Package.swift").is_file():
        tools.append("swift")
    return tools


def _extract_cmd_executable(cmd: str) -> str | None:
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return None
    idx = 0
    while idx < len(tokens) and _CHECK_ENV_ASSIGN_RE.match(tokens[idx]):
        idx += 1
    if idx >= len(tokens):
        return None
    prog = tokens[idx]
    if "/" in prog or prog.startswith(".") or prog in _CHECK_SKIP_PROGS:
        return None
    return prog


def _normalize_path_for_digest(raw_path: str) -> str:
    """Strip Runweld's own bin dir from PATH so engine and CLI invocations hash identically."""
    try:
        rw_bin = str((package_repo_root() / "bin").resolve())
    except (OSError, RunweldError):
        rw_bin = ""
    if not raw_path:
        return ""
    parts = [p for p in raw_path.split(os.pathsep) if p and p != rw_bin]
    return os.pathsep.join(parts)


def _normalize_pythonpath_for_digest(raw_pythonpath: str) -> str:
    """Strip Runweld's own package/test directories from PYTHONPATH so engine and CLI hash identically."""
    if not raw_pythonpath:
        return ""
    try:
        root = package_repo_root().resolve()
        internal = {str(root), str(root / "src"), str(root / "test" / "helpers")}
    except (OSError, RunweldError):
        internal = set()
    kept: list[str] = []
    for entry in raw_pythonpath.split(os.pathsep):
        cleaned = entry.strip()
        if not cleaned:
            continue
        try:
            resolved = str(Path(cleaned).resolve())
        except OSError:
            resolved = cleaned
        if cleaned in internal or resolved in internal:
            continue
        kept.append(cleaned)
    return os.pathsep.join(kept)


def probe_check_environment(
    tree: Path,
    cmd: str,
    *,
    run_cfg: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    state: dict[str, Any] | None = None,
    local_env_keys: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Probe runtime/tool versions and compute a secret-free `env_digest` for check equivalence."""
    del run_cfg
    probe_env: dict[str, str] = dict(os.environ if env is None else env)
    if "PATH" not in probe_env and "PATH" in os.environ:
        probe_env["PATH"] = os.environ["PATH"]
    local_key_set = {str(k).strip() for k in (local_env_keys or ()) if str(k).strip()}

    candidates: list[str] = list(_CHECK_CORE_TOOLS)
    for t in _check_stack_tools(tree):
        if t not in candidates:
            candidates.append(t)
    cmd_prog = _extract_cmd_executable(cmd)
    if cmd_prog and cmd_prog not in candidates:
        candidates.append(cmd_prog)

    cwd = tree if tree.is_dir() else Path.cwd()
    tool_versions: dict[str, str] = {}
    tool_paths: dict[str, str] = {}
    for tool in candidates:
        ver, resolved = _probe_runtime_tool(tool, cwd=cwd, env=probe_env)
        if ver is not None:
            tool_versions[tool] = ver
        elif tool == cmd_prog:
            tool_versions[tool] = "missing"
        if resolved:
            tool_paths[tool] = resolved

    safe_env: dict[str, str] = {}
    for key, val in probe_env.items():
        if not isinstance(val, str):
            continue
        if env_value_is_secret(key, val, local=(key in local_key_set)):
            continue
        if key == "PATH":
            safe_env[key] = _normalize_path_for_digest(val)
        elif key == "PYTHONPATH":
            norm_pp = _normalize_pythonpath_for_digest(val)
            if norm_pp:
                safe_env[key] = norm_pp
        else:
            safe_env[key] = val

    if isinstance(state, dict):
        alloc = state.get("alloc") or {}
        runtime = (state.get("run") or {}).get("runtime") or {}
        if alloc.get("port") is not None and runtime.get("port") and "RUNWELD_PORT" not in safe_env:
            safe_env["RUNWELD_PORT"] = str(alloc["port"])
        if alloc.get("data_dir") and runtime.get("data_dir") and "RUNWELD_DATA_DIR" not in safe_env:
            safe_env["RUNWELD_DATA_DIR"] = str(alloc["data_dir"])

    env_digest = compute_env_digest(
        tool_versions=tool_versions,
        env=safe_env,
        env_keys=sorted(local_key_set),
        extra_tool_paths=tool_paths,
    )
    return {
        "env_digest": env_digest,
        "tool_versions": tool_versions,
    }


def _parse_optional_params(raw_params: Any) -> Any:
    if raw_params is None:
        return None
    if isinstance(raw_params, Mapping):
        return dict(raw_params)
    if isinstance(raw_params, str):
        text = raw_params.strip()
        if not text:
            return None
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except ValueError:
                return text
            if isinstance(parsed, dict):
                return parsed
        return text
    return str(raw_params)


def build_check_equivalence_context(
    task_ref: TaskRef,
    st: dict[str, Any],
    tree: Path,
    *,
    cmd: str,
    head: str,
    env: Mapping[str, str] | None = None,
    params: Any = None,
    fixture: str | None = None,
    clean_override: bool | None = None,
) -> dict[str, Any]:
    """Compute the full equivalence context (`clean`, `tracked_fingerprint`, `env_digest`, `equivalence_key`)."""
    try:
        local = read_local_secrets(task_ref.project)
    except (OSError, RunweldError, ValueError):
        local = {}
    local_env_keys = sorted(str(k) for k in (local.get("env") or {}).keys())
    is_clean = (not dirty_paths(tree)) if clean_override is None else bool(clean_override)
    tracked_fp = tracked_worktree_fingerprint(tree)
    env_probe = probe_check_environment(
        tree,
        cmd,
        run_cfg=st.get("run"),
        env=env,
        state=st,
        local_env_keys=local_env_keys,
    )
    norm_params = _parse_optional_params(params)
    norm_fixture = fixture.strip() if isinstance(fixture, str) and fixture.strip() else None
    eq_key = compute_check_equivalence_key(
        cmd=cmd,
        head=head,
        clean=is_clean,
        tracked_fingerprint=tracked_fp,
        env_digest=env_probe["env_digest"],
        params=norm_params,
        fixture=norm_fixture,
    )
    return {
        "cmd": cmd,
        "head": head,
        "clean": is_clean,
        "tracked_fingerprint": list(tracked_fp),
        "env_digest": env_probe["env_digest"],
        "equivalence_key": eq_key,
        "params": norm_params,
        "fixture": norm_fixture,
    }


def all_review_check_records(st: dict[str, Any]) -> list[dict[str, Any]]:
    """Return all recorded review check receipts across cycles (never baseline preflight)."""
    out: list[dict[str, Any]] = []
    for cyc in (st.get("review") or {}).get("cycles") or []:
        if isinstance(cyc, dict):
            for rec in cyc.get("checks") or []:
                if isinstance(rec, dict):
                    out.append(rec)
    return out


def lookup_reusable_check(
    task_ref: TaskRef,
    st: dict[str, Any],
    *,
    cmd: str,
    head: str | None = None,
    env: Mapping[str, str] | None = None,
    params: Any = None,
    fixture: str | None = None,
    force: bool = False,
    rerun_reason: str | None = None,
    eq_ctx: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """Look up an eligible passing check receipt for reuse.

    Returns `(matched_receipt_or_none, equivalence_context, reason)`.
    """
    tree = task_worktree_path(task_ref, st)
    cur_head = head_sha(tree) if head is None else head
    ctx = (
        eq_ctx
        if eq_ctx is not None
        else build_check_equivalence_context(
            task_ref, st, tree, cmd=cmd, head=cur_head, env=env, params=params, fixture=fixture,
        )
    )
    if force or (isinstance(rerun_reason, str) and rerun_reason.strip()):
        return None, ctx, "forced_rerun"
    if not ctx["clean"]:
        return None, ctx, "current_tree_dirty"
    records = all_review_check_records(st)
    matched = find_reusable_check_receipt(
        records,
        cmd=cmd,
        head=ctx["head"],
        clean=ctx["clean"],
        equivalence_key=ctx["equivalence_key"],
        base_sha=st.get("base"),
        force=force,
        rerun_reason=rerun_reason,
    )
    if matched is not None:
        return matched, ctx, "matched"
    for rec in reversed(records):
        if rec.get("cmd") == cmd:
            _, reason = check_receipt_eligible_for_reuse(
                rec,
                cmd=cmd,
                head=ctx["head"],
                clean=ctx["clean"],
                equivalence_key=ctx["equivalence_key"],
                base_sha=st.get("base"),
                force=force,
                rerun_reason=rerun_reason,
            )
            return None, ctx, reason
    return None, ctx, "no_matching_receipt"


def record_check_reuse(
    task_ref: TaskRef,
    *,
    cmd: str,
    role: str = "agent",
    head: str | None = None,
    cycle_id: int | None = None,
    env: Mapping[str, str] | None = None,
    params: Any = None,
    fixture: str | None = None,
    force: bool = False,
    rerun_reason: str | None = None,
    eq_ctx: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Atomically verify and record reuse of a passing check receipt for `role`, or return None."""
    norm_role = str(role or "agent").strip() or "agent"
    if force or (isinstance(rerun_reason, str) and rerun_reason.strip()):
        return None
    with mutate_state(task_ref) as st:
        require_stage(st, "review", "judge")
        cycles = (st.get("review") or {}).get("cycles") or []
        if not cycles:
            raise RunweldError("no-cycle", "review has not been started yet", f"run `runweld review start {st['id']}`")
        cycle = (
            next((c for c in reversed(cycles) if c.get("id") == cycle_id), None)
            if cycle_id is not None
            else cycles[-1]
        )
        if cycle is None:
            raise RunweldError("no-cycle", f"review cycle {cycle_id} not found")
        if _open_fix(cycle):
            return None
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        cur_head = head_sha(tree)
        if head is not None and head != cur_head:
            return None
        matched, ctx, _reason = lookup_reusable_check(
            task_ref,
            st,
            cmd=cmd,
            head=cur_head,
            env=env,
            params=params,
            fixture=fixture,
            force=force,
            rerun_reason=rerun_reason,
            eq_ctx=eq_ctx,
        )
        if matched is None:
            return None

        source_rec: dict[str, Any] | None = None
        for cyc in reversed(cycles):
            for rec in reversed(cyc.get("checks") or []):
                if (
                    isinstance(rec, dict)
                    and not rec.get("reused")
                    and rec.get("equivalence_key") == ctx["equivalence_key"]
                    and rec.get("cmd") == cmd
                    and rec.get("head") == cur_head
                    and rec.get("exit_code") == 0
                    and rec.get("clean") is True
                    and not rec.get("cleared_at")
                ):
                    source_rec = rec
                    break
            if source_rec is not None:
                break

        src_reused_by: list[str] = []
        same_cycle_already_recorded = False
        if source_rec is not None:
            in_current_cycle = any(rec is source_rec for rec in (cycle.get("checks") or []))
            existing = [str(r) for r in (source_rec.get("reused_by") or []) if r]
            if in_current_cycle and (
                source_rec.get("role") == norm_role or norm_role in existing
            ):
                same_cycle_already_recorded = True
            elif norm_role not in existing:
                existing.append(norm_role)
                source_rec["reused_by"] = existing
            src_reused_by = list(existing)
            src_attempt_id = source_rec.get("attempt_id")
            src_executed_at = source_rec.get("executed_at") or source_rec.get("at")
            src_log = source_rec.get("log")
        else:
            src_reused_by = [norm_role]
            src_attempt_id = matched.get("reused_from_attempt") if matched.get("reused") else matched.get("attempt_id")
            src_executed_at = matched.get("executed_at") or matched.get("at")
            src_log = matched.get("log")

        reuse_rec: dict[str, Any] = {
            "cmd": cmd,
            "exit_code": 0,
            "head": cur_head,
            "log": src_log,
            "at": utc_now(),
            "executed_at": src_executed_at,
            "attempt_id": None,
            "equivalence_key": ctx["equivalence_key"],
            "env_digest": ctx["env_digest"],
            "clean": True,
            "reused": True,
            "reused_from_attempt": src_attempt_id,
            "reused_by": [norm_role],
            "role": norm_role,
        }
        if ctx.get("params") is not None:
            reuse_rec["params"] = ctx["params"]
        if ctx.get("fixture") is not None:
            reuse_rec["fixture"] = ctx["fixture"]

        if not same_cycle_already_recorded:
            cycle["checks"].append(reuse_rec)
            cycle["head"] = cur_head
            record_history(st, "review.checks.reuse", f"{cmd} reused by {norm_role}")

    return {**reuse_rec, "source_reused_by": src_reused_by}


def verified_passing_check_lines(
    cycle: dict[str, Any],
    head: str,
    *,
    task_dir: Path | None = None,
) -> list[str]:
    """Return ultra-compact passing check receipt lines for Reviewer, Verifier, and Judge briefs."""
    return format_brief_check_receipts(cycle.get("checks") or [], head=head, task_dir=task_dir)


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


def pending_evidence_owed_on_head(
    st: dict[str, Any],
    cycle: dict[str, Any],
    head: str,
    *,
    owed: str | None = None,
) -> dict[str, Any] | None:
    """Return the latest `evidence-owed` judge verdict when it targets `cycle` and `head`."""
    verdicts = (st.get("judge") or {}).get("verdicts") or []
    last = verdicts[-1] if verdicts else None
    if (
        isinstance(last, dict)
        and last.get("kind") == "evidence-owed"
        and last.get("cycle") == cycle.get("id")
        and last.get("head") == head
        and (owed is None or last.get("owed") == owed)
    ):
        return last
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

    ev_owed = pending_evidence_owed_on_head(st, cycle, head, owed="reviewer")
    if ev_owed and ev_owed.get("reviewer_scope") == "full":
        return f"{assignment}-full", f"{task_base}..{head}", "full"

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
            if f.get("status", "open") == "open" and finding_requires_judge_decision(f):
                where = f"{f['where']} " if f.get("where") else ""
                sev = f.get("severity") or ("minor" if f.get("kind") == "unjudged" else "major")
                items.append(
                    f"  - Prior Cycle {prev_cycle['id']} finding `{f['id']}` ({f['kind']}, {sev}): {where}{f['text']}".strip()
                )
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


def is_empty_commit_range(commit_range: str) -> bool:
    """Return True when a commit range is empty (`X..X`)."""
    parts = str(commit_range or "").split("..", 1)
    return len(parts) == 2 and bool(parts[0].strip()) and parts[0].strip() == parts[1].strip()


def should_skip_empty_diff_review(cycle: dict[str, Any], head: str, commit_range: str) -> bool:
    """Return True when `commit_range` is empty (`X..X`) after check recovery on the same HEAD."""
    if not is_empty_commit_range(commit_range):
        return False
    return any(
        rec.get("head") == head and rec.get("cleared_at")
        for rec in (cycle.get("checks") or [])
    )


def review_coverage_satisfied(
    st: dict[str, Any],
    cycle: dict[str, Any],
    head: str,
    exp_assign: str,
    exp_range: str,
) -> bool:
    """Return True when the active review assignment is already satisfied on `head`."""
    reviews = review_evidence_records(st, cycle, head, "reviewer")
    return any(r["assignment"] == exp_assign and r["range"] == exp_range for r in reviews)


def latest_head_checks(cycle: dict[str, Any], head: str) -> dict[str, dict[str, Any]]:
    """Return the latest active (non-cleared) check record per command for exact HEAD."""
    recorded: dict[str, dict[str, Any]] = {}
    for rec in cycle.get("checks", []):
        if rec.get("head") == head and not rec.get("cleared_at"):
            recorded[rec["cmd"]] = rec
    return recorded


def blocking_check_failures(st: dict[str, Any], cycle: dict[str, Any], head: str) -> list[dict[str, Any]]:
    """Return failing check records on HEAD that must block Review instead of invoking Reviewer or Fix."""
    baseline = (st.get("plan") or {}).get("baseline")
    out: list[dict[str, Any]] = []
    for cmd, rec in latest_head_checks(cycle, head).items():
        if rec.get("exit_code", 0) != 0 and check_failure_blocks_review(
            rec.get("classification"), baseline=baseline, cmd=cmd
        ):
            out.append(rec)
    return out


def known_baseline_check_failures(st: dict[str, Any], cycle: dict[str, Any], head: str) -> list[dict[str, Any]]:
    """Return failing check records on HEAD matched to an already-accepted baseline failure."""
    del st
    return [
        rec
        for rec in latest_head_checks(cycle, head).values()
        if rec.get("exit_code", 0) != 0 and rec.get("classification") == "known_baseline_failure"
    ]


def unavailable_baseline_requirements(st: dict[str, Any]) -> dict[str, str]:
    """Return `{requirement_name: detail}` for baseline requirement steps recorded as unavailable."""
    bl = (st.get("plan") or {}).get("baseline")
    if not isinstance(bl, dict):
        return {}
    steps = bl.get("steps")
    if not isinstance(steps, dict):
        return {}
    out: dict[str, str] = {}
    for step_id, rec in steps.items():
        if not isinstance(rec, dict) or rec.get("kind") != "requirement" or rec.get("status") != "unavailable":
            continue
        req_name = str(rec.get("requirement") or "").strip()
        if not req_name:
            label = str(rec.get("label") or "")
            if label.startswith("Requirement: "):
                req_name = label.removeprefix("Requirement: ").strip()
            elif str(step_id).startswith("requirement:"):
                req_name = str(step_id).removeprefix("requirement:")
        if req_name:
            out[req_name] = str(rec.get("detail") or "Unavailable during baseline preflight")
    return out


def review_check_notes(st: dict[str, Any], cycle: dict[str, Any], head: str) -> list[str]:
    """Format separate check notes (accepted baseline failures and unknown uncertainty) for Reviewer/Judge."""
    lines: list[str] = []
    known = known_baseline_check_failures(st, cycle, head)
    if known:
        lines.append("- **Known accepted baseline failures (surfaced separately; not new regressions):**")
        for rec in known:
            match_id = rec.get("baseline_match") or "baseline"
            reason = rec.get("reason") or "matches accepted baseline failure"
            lines.append(
                f"  - `{rec['cmd']}` (exit {rec['exit_code']}, classification=`known_baseline_failure`, "
                f"baseline_match=`{match_id}`): {reason}"
            )
    uncertain = [
        rec
        for rec in latest_head_checks(cycle, head).values()
        if rec.get("exit_code", 0) != 0 and rec.get("classification") == "unknown"
    ]
    if uncertain:
        lines.append("- **Check failures with explicit classification uncertainty:**")
        for rec in uncertain:
            note = rec.get("uncertainty") or "failure signature is ambiguous"
            lines.append(
                f"  - `{rec['cmd']}` (exit {rec['exit_code']}, classification=`unknown`): {note}"
            )
    return lines


def inspect_check_integrity(
    st: dict[str, Any],
    task_dir: Path,
    tree: Path,
    *,
    head: str | None = None,
) -> dict[str, Any]:
    """Run deterministic diff analysis for unplanned check, guardrail, or baseline weakening."""
    base = str(st.get("base") or "").strip()
    cur_head = str(head or "").strip()
    if not cur_head and tree.is_dir():
        try:
            cur_head = head_sha(tree)
        except RunweldError:
            cur_head = ""
    if not base or not cur_head or base == cur_head or not tree.is_dir():
        return {
            "head": cur_head,
            "base": base,
            "product_changed": False,
            "findings": [],
            "unplanned": [],
            "blocking": [],
            "approved": [],
            "planned": [],
            "stale_deviations": [],
        }

    try:
        diff_text = diff_range(tree, base, cur_head)
        changed_paths = changed_files_range(tree, base, cur_head)
    except (RunweldError, OSError):
        diff_text = ""
        changed_paths = []

    plan_file = task_dir / "plan.md"
    try:
        plan_text = plan_file.read_text(encoding="utf-8") if plan_file.is_file() else ""
    except (OSError, UnicodeError):
        plan_text = ""

    spec_text = ""
    spec_file = task_dir / "spec.md"
    if not (st.get("spec") or {}).get("none") and spec_file.is_file():
        try:
            spec_text = spec_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            spec_text = ""

    analysis = analyze_check_integrity(
        diff_text,
        plan_text=plan_text,
        spec_text=spec_text,
        run_cfg=st.get("run"),
        changed_paths=changed_paths,
    )
    deviations = list((st.get("review") or {}).get("deviations") or [])
    evaluated = evaluate_check_deviations(analysis["findings"], deviations, head=cur_head)
    return {
        "head": cur_head,
        "base": base,
        "product_changed": analysis["product_changed"],
        "findings": analysis["findings"],
        "unplanned": analysis["unplanned_findings"],
        "blocking": evaluated["blocking"],
        "approved": evaluated["approved"],
        "planned": evaluated["planned"],
        "stale_deviations": evaluated["stale_deviations"],
    }


def check_integrity_brief_lines(
    st: dict[str, Any],
    task_dir: Path,
    tree: Path,
    *,
    head: str | None = None,
    report: dict[str, Any] | None = None,
) -> list[str]:
    """Render check/baseline integrity alerts for Reviewer/Judge briefs (returns [] when clean)."""
    rep = report if report is not None else inspect_check_integrity(st, task_dir, tree, head=head)
    blocking = list(rep.get("blocking") or [])
    approved = list(rep.get("approved") or [])
    if not blocking and not approved:
        return []
    tid = str(st.get("id") or "")
    lines: list[str] = []
    if blocking:
        lines.append("- **Check/baseline integrity alerts (unplanned; blocks `judge verdict pass` until fixed or owner-approved):**")
        for item in blocking:
            prod_tag = " [no product code changed]" if item.get("category") == "baseline_modified" and not item.get("product_changed") else ""
            lines.append(
                f"  - `{item['id']}` ({item['category']}) `{item['path']}`: "
                f"`{item['old_value']}` -> `{item['new_value']}` — {item['summary']}{prod_tag}"
            )
            lines.append(
                f'    Owner approval if intentional: `runweld review deviation approve {tid} --item {item["id"]} --by "<name>" --reason "..."`'
            )
    if approved:
        short_head = str(rep.get("head") or "")[:12]
        lines.append(f"- **Owner-approved check/baseline deviations (scoped to HEAD `{short_head}`):**")
        for item in approved:
            dev = item.get("deviation") or {}
            lines.append(
                f"  - `{item['id']}` ({item['category']}) `{item['path']}`: "
                f"`{item['old_value']}` -> `{item['new_value']}` — approved by {dev.get('by', 'owner')}: {dev.get('reason', '')}"
            )
    return lines


def expected_review_requirements(st: dict[str, Any], task_dir: Path) -> list[dict[str, Any]]:
    """Return deterministic planned requirements (`done:<n>` and `spec:<area>#<rule>`) for a Full review."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    plan = st.get("plan") or {}
    for case in plan.get("done_cases") or []:
        if not isinstance(case, dict) or not isinstance(case.get("n"), int):
            continue
        req_id = f"done:{case['n']}"
        if req_id in seen:
            continue
        seen.add(req_id)
        manual = bool(case.get("manual"))
        text = str(case.get("text") or "").strip()
        items.append(
            {
                "id": req_id,
                "kind": "done",
                "manual": manual,
                "label": f"Done #{case['n']}" + (" (manual)" if manual else ""),
                "text": text,
            }
        )

    spec_state = st.get("spec") or {}
    spec_file = task_dir / "spec.md"
    if not spec_state.get("none") and spec_file.is_file():
        try:
            parsed = parse_spec_draft(spec_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            parsed = None
        if parsed and not parsed.get("none"):
            for entry in parsed.get("entries") or []:
                area = str(entry.get("area") or "").strip()
                rule = str(entry.get("rule") or "").strip()
                if not area or not rule:
                    continue
                fid = f"{area}#{rule}"
                if fid == "example-area#rule-name":
                    continue
                req_id = f"spec:{fid}"
                if req_id in seen:
                    continue
                seen.add(req_id)
                op = str(entry.get("op") or "+")
                body = [line.strip() for line in (entry.get("body") or []) if isinstance(line, str) and line.strip()]
                summary = body[0] if body else str(entry.get("why") or "").strip()
                items.append(
                    {
                        "id": req_id,
                        "kind": "spec",
                        "op": op,
                        "label": f"Spec ({op}) {fid}",
                        "text": summary,
                    }
                )
    return items


def latest_review_coverage(st: dict[str, Any], cycle: dict[str, Any]) -> list[dict[str, Any]]:
    """Return merged reviewer coverage from the latest Full review forward through the active cycle."""
    cycles = (st.get("review") or {}).get("cycles") or []
    target_id = cycle.get("id")
    reviews: list[dict[str, Any]] = []
    for c in cycles:
        if not isinstance(c, dict):
            continue
        for r in c.get("reviews") or []:
            if isinstance(r, dict):
                reviews.append(r)
        if c.get("id") == target_id:
            break
    if not reviews:
        reviews = [r for r in (cycle.get("reviews") or []) if isinstance(r, dict)]

    start_idx = 0
    for idx, rev in enumerate(reviews):
        if rev.get("scope") == "full" and rev.get("coverage"):
            start_idx = idx

    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for rev in reviews[start_idx:]:
        assignment = str(rev.get("assignment") or "")
        for entry in rev.get("coverage") or []:
            if not isinstance(entry, dict):
                continue
            req = str(entry.get("req") or "").strip()
            status = str(entry.get("status") or "").strip()
            evidence = str(entry.get("evidence") or "").strip()
            if not req or not status:
                continue
            if req not in merged:
                order.append(req)
            merged[req] = {
                "req": req,
                "status": status,
                "evidence": evidence,
                "assignment": assignment,
            }
    return [merged[req] for req in order]


def reviewer_scope_block(
    st: dict[str, Any],
    cycle: dict[str, Any],
    task_dir: Path,
    *,
    scope: str,
    commit_range: str,
    reqs: list[dict[str, Any]] | None = None,
) -> str:
    """Render concise Full vs Delta review scope instructions and requirement/gap context."""
    if scope == "full":
        req_items = expected_review_requirements(st, task_dir) if reqs is None else reqs
        lines = [
            "## Full Review Scope",
            "",
            f"- Inspect the full build diff (`{commit_range}`) against `plan.md` (`## Done`) and `<task>/spec.md` delta (if any) in **one complete pass**.",
            "- Do **not** audit unrelated repository files or untouched `docs/spec/` files outside the diff.",
            "- Do **not** stop after the first finding: finish the pass and report all independent findings together, deduplicated, with `where`, impact, requirement `source`, and reproduction details (mark recurring defects with `again`).",
            "- If a planned item is absent from the diff, mark it `missing` in `coverage` and record a `defect` referencing that requirement ID.",
            "- Mark runtime/E2E/UI/manual checks `deferred_to_verifier` or `deferred_to_human` (never `verified`; do not duplicate E2E verification).",
        ]
        if req_items:
            lines.extend(["", "### Expected Requirements (`coverage[]`)", ""])
            for item in req_items:
                detail = f" — {item['text']}" if item.get("text") else ""
                lines.append(f"- `{item['id']}` ({item['label']}){detail}")
        return "\n".join(lines)

    # Delta scope: strictly inspect what changed in this fix/round plus addressed items & open gaps.
    lines = [
        "## Delta Review Scope",
        "",
        f"- Inspect **strictly** what changed in the delta diff (`{commit_range}`), verifying addressed findings/notes and any open gaps touched by this round.",
        "- Do **not** re-audit untouched parts of the build or emit full-plan `coverage[]`; `coverage` is optional and scoped only to items touched by this delta.",
        "- Report all independent findings found in the delta together (mark recurring defects with `again`).",
    ]
    focus_items: list[str] = []
    finished_fixes = [f for f in (cycle.get("fixes") or []) if f.get("status") == "done"]
    if finished_fixes:
        for item in finished_fixes[-1].get("items") or []:
            focus_items.append(f"- Addressed item `{item.get('id', '')}` ({item.get('kind', '')}): {item.get('summary', '')}")
    open_gaps = [
        e for e in latest_review_coverage(st, cycle)
        if e.get("status") in ("missing", "unverified")
    ]
    for gap in open_gaps:
        focus_items.append(f"- Open coverage gap `{gap['req']}` ({gap['status']}): {gap['evidence']}")
    if focus_items:
        lines.extend(["", "### Delta Focus (Addressed Items & Open Gaps)", "", *focus_items])
    return "\n".join(lines)


_COVERAGE_STATUS_NOTES = {
    "verified": "verified by reviewer",
    "missing": "MISSING from diff",
    "deferred_to_verifier": "deferred to verifier (NOT verified by reviewer)",
    "deferred_to_human": "deferred to human (NOT verified by reviewer)",
    "unverified": "unverified (NOT verified by reviewer)",
}


def judge_coverage_lines(st: dict[str, Any], cycle: dict[str, Any]) -> list[str]:
    """Render reviewer requirement coverage summary for the Judge brief."""
    entries = latest_review_coverage(st, cycle)
    if not entries:
        return []
    verified_count = sum(1 for e in entries if e["status"] == "verified")
    attention = [e for e in entries if e["status"] != "verified"]
    summary = f"Summary: {verified_count}/{len(entries)} verified by reviewer"
    if attention:
        counts: dict[str, int] = {}
        for e in attention:
            counts[e["status"]] = counts.get(e["status"], 0) + 1
        summary += "; non-verified: " + ", ".join(f"{n} {status}" for status, n in counts.items())
    lines = [summary]
    for e in entries:
        note = _COVERAGE_STATUS_NOTES.get(e["status"], e["status"])
        src = f" [{e['assignment']}]" if e.get("assignment") else ""
        lines.append(f"- `{e['req']}` — `{e['status']}` ({note}){src}: {e['evidence']}")
    return ["", "## Reviewer coverage", "", *lines]


def checks_satisfied(st: dict[str, Any], cycle: dict[str, Any], head: str) -> tuple[bool, list[str], list[str]]:
    """Return (all_recorded, missing_cmds, failed_required_cmds) for exact HEAD."""
    full_cmds = list((st["run"].get("checks") or {}).get("full") or [])
    req_list = list((st["run"].get("checks") or {}).get("required") or [])
    req_cmds = set(req_list)
    expected_cmds = list(dict.fromkeys([*full_cmds, *req_list]))
    recorded = latest_head_checks(cycle, head)
    missing = [c for c in expected_cmds if c not in recorded]
    failed_req = [
        c
        for c in expected_cmds
        if c in recorded
        and recorded[c]["exit_code"] != 0
        and c in req_cmds
        and recorded[c].get("classification") != "known_baseline_failure"
    ]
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


def _has_symlink_under(path: Path, root: Path) -> bool:
    """Return True if `path` or any component between `root` and `path` is a symlink."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        return path.is_symlink()
    cur = root
    if cur.is_symlink():
        return True
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def agreed_reference_paths(st: dict[str, Any], task_dir: Path | None = None) -> list[str]:
    """Return deduplicated, symlink-free paths to agreed prototype/reference artifacts."""
    seen: set[str] = set()
    out: list[str] = []

    def _add(candidate: Path, *, root: Path | None = None) -> None:
        if ".." in candidate.parts:
            return
        if root is not None:
            if _has_symlink_under(candidate, root):
                return
        elif candidate.is_symlink():
            return
        try:
            if not candidate.is_file():
                return
            resolved = str(candidate.resolve())
        except OSError:
            return
        if resolved in seen:
            return
        seen.add(resolved)
        out.append(str(candidate))

    proto = ((st.get("discovery") or {}).get("prototype") or {})
    if isinstance(proto, dict) and proto.get("status") != "skipped":
        raw_artifact = proto.get("artifact")
        if isinstance(raw_artifact, str) and raw_artifact.strip():
            art_path = Path(raw_artifact.strip())
            if not art_path.is_absolute():
                if task_dir is not None:
                    for base in (task_dir / "artifacts", task_dir):
                        cand = base / art_path
                        if cand.exists() or cand.is_symlink():
                            _add(cand, root=task_dir)
                            break
            else:
                root: Path | None = None
                if task_dir is not None:
                    if art_path.is_relative_to(task_dir):
                        root = task_dir
                    else:
                        resolved_task_dir = task_dir.resolve()
                        if art_path.is_relative_to(resolved_task_dir):
                            root = resolved_task_dir
                _add(art_path, root=root)

    if task_dir is not None:
        for base_dir in (task_dir / "artifacts" / "prototypes", task_dir / "prototype"):
            if _has_symlink_under(base_dir, task_dir) or not base_dir.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
                dp = Path(dirpath)
                dirnames[:] = sorted(
                    d for d in dirnames
                    if not d.startswith(".") and not (dp / d).is_symlink()
                )
                for fname in sorted(filenames):
                    if fname.startswith("."):
                        continue
                    _add(dp / fname, root=task_dir)

    return out


def verify_brief_lines(
    st: dict[str, Any],
    cases: list[dict[str, Any]],
    *,
    task_dir: Path | None = None,
) -> tuple[list[str], list[str]]:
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
    requirements = run.get("requirements") or {}
    unavail_reqs = unavailable_baseline_requirements(st)
    for req_name, recipe in requirements.items():
        req_line = f"- **Requirement `{req_name}`:** {recipe}"
        if req_name in unavail_reqs:
            req_line += (
                f" *(baseline noted unavailable: {unavail_reqs[req_name]}; "
                "record `not-reached` if still unavailable without affecting unrelated cases)*"
            )
        context.append(req_line)
    refs = agreed_reference_paths(st, task_dir)
    if refs:
        context.append("- **Agreed prototype/reference artifacts:**")
        for ref_path in refs:
            context.append(f"  - `{ref_path}`")
    lines = [f"### Case {case['n']}: {case['text']}" for case in cases]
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
        if r.get("head") == head and r.get("cycle") == cycle["id"] and not r.get("cleared_at")
    }
    if verification_problems(st["run"], st["plan"]["done_cases"]):
        return {}
    valid = {}
    for case, record in latest.items():
        if not record.get("id"):
            continue
        try:
            steps = normalize_steps(record.get("steps"), artifacts)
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


def judge_verify_lines(
    st: dict[str, Any],
    cycle: dict[str, Any],
    head: str,
    artifacts: Path,
    *,
    task_dir: Path | None = None,
) -> list[str]:
    tdir = task_dir if task_dir is not None else artifacts.parent
    refs = agreed_reference_paths(st, tdir)
    results = current_verify_results(st, cycle, head, artifacts)
    lines: list[str] = []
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
            comp_txt = ""
            comp = step.get("comparison")
            if isinstance(comp, dict):
                parts = [
                    f"verdict={comp['verdict']}",
                    f"ref=`{comp['reference']}`",
                    f"data_confirmed={str(comp['data_confirmed']).lower()}",
                    f"conditions_comparable={str(comp['conditions_comparable']).lower()}",
                ]
                if comp.get("conditions"):
                    parts.append(f"conditions={comp['conditions']}")
                if comp.get("differences"):
                    parts.append(f"differences={comp['differences']}")
                comp_txt = f" — comparison: {', '.join(parts)}"
            lines.append(f"  - `{step['step']}` — {step['outcome']}{detail}{capture}{mock}{comp_txt}")
    out: list[str] = []
    if refs:
        out.extend(["", "## Agreed prototype/reference artifacts", "", *(f"- `{p}`" for p in refs)])
    if lines:
        out.extend(["", "## Verification steps", "", *lines])
    return out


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


def open_defects_and_failures(
    st: dict[str, Any],
    cycle: dict[str, Any],
    head: str,
    *,
    for_fix: bool = False,
) -> list[dict[str, Any]]:
    """Return open items: fixable failed checks, open findings (filtered by severity/kind), failed verify cases."""
    items: list[dict[str, Any]] = []
    baseline = (st.get("plan") or {}).get("baseline")
    req_checks = {
        str(c).strip()
        for c in ((st.get("run") or {}).get("checks") or {}).get("required") or []
        if isinstance(c, str) and c.strip()
    }
    analysis = analyze_defect_history(st, cycle=cycle, head=head)
    open_meta = analysis["open_by_id"]

    # Failed checks on current HEAD eligible for Fix (excludes env, transient, known_baseline, unbaselined unknown)
    latest_checks = latest_head_checks(cycle, head)
    for idx, (cmd, rec) in enumerate(latest_checks.items(), start=1):
        if rec["exit_code"] == 0:
            continue
        cls = rec.get("classification")
        if not check_failure_routes_to_fix(cls, baseline=baseline, cmd=cmd):
            continue
        summary = f"`{cmd}` exited {rec['exit_code']}"
        item: dict[str, Any] = {
            "id": f"check-{idx}",
            "kind": "check",
            "severity": "major",
            "summary": summary,
        }
        if cls:
            item["classification"] = cls
        if cls == "unknown":
            uncertainty = str(rec.get("uncertainty") or "failure signature is ambiguous")
            item["uncertainty"] = uncertainty
            item["summary"] = f"{summary} [classification=unknown; uncertainty: {uncertainty}]"
        if rec.get("evidence"):
            item["evidence"] = rec["evidence"]
        items.append(item)

    # Open findings (respecting severity tiers and single-pass deduplication)
    for f in cycle.get("findings", []):
        if f.get("status", "open") != "open":
            continue
        fid = str(f.get("id") or "")
        meta = open_meta.get(fid)
        if meta and meta.get("is_duplicate"):
            continue
        eligible = (
            finding_opens_fix(f, required_checks=req_checks)
            if for_fix
            else finding_requires_judge_decision(f, required_checks=req_checks)
        )
        if not eligible:
            continue
        sev = meta["severity"] if meta else normalize_finding_severity(str(f.get("kind") or ""), f.get("severity"))
        f_item: dict[str, Any] = {
            "id": fid,
            "kind": f["kind"],
            "severity": sev,
            "summary": f"{f.get('where') or ''} {f['text']}".strip(),
        }
        if f.get("where"):
            f_item["where"] = f["where"]
        if f.get("source"):
            f_item["source"] = f["source"]
        if meta:
            f_item["occurrences"] = meta["occurrences"]
            f_item["failed_fixes"] = meta["failed_fixes"]
            if meta.get("duplicate_ids"):
                f_item["duplicate_ids"] = list(meta["duplicate_ids"])
            if meta.get("prior_attempts"):
                f_item["prior_attempts"] = list(meta["prior_attempts"])
            if meta.get("area_churn"):
                f_item["area_churn"] = list(meta["area_churn"])
        items.append(f_item)

    # Latest verify outcome per case
    latest_res: dict[int, dict[str, Any]] = {}
    for r in cycle.get("results", []):
        if r.get("head") == head and not r.get("cleared_at"):
            latest_res[r["case"]] = r
    for case_n, r in sorted(latest_res.items()):
        if r["outcome"] == "failed":
            items.append(
                {
                    "id": f"done-{case_n}",
                    "kind": "verify",
                    "severity": "major",
                    "summary": r.get("detail") or f"Done #{case_n} failed",
                }
            )
    return items


def review_routing_analysis(st: dict[str, Any], cycle: dict[str, Any], head: str) -> dict[str, Any]:
    """Return history-driven review routing analysis (recurrence, area churn, and fix eligibility)."""
    analysis = analyze_defect_history(st, cycle=cycle, head=head)
    fixable_items = open_defects_and_failures(st, cycle, head, for_fix=True)
    ev_owed = pending_evidence_owed_on_head(st, cycle, head)
    fixes_spent = len(cycle.get("fixes") or []) >= MAX_FIXES_PER_CYCLE
    stop_local_fix = bool(analysis["stop_local_fix"] or ev_owed is not None)
    return {
        **analysis,
        "fixable_items": fixable_items,
        "pending_evidence_owed": ev_owed is not None,
        "fixes_spent": fixes_spent,
        "stop_local_fix": stop_local_fix,
        "can_open_fix": bool(fixable_items) and not stop_local_fix and not fixes_spent,
    }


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
        cycle_head = head_sha(tree)
        integrity = inspect_check_integrity(st, tdir, tree, head=cycle_head)
        cycle: dict[str, Any] = {
            "id": cycle_id,
            "round": None,
            "head": cycle_head,
            "checks": [],
            "reviews": [],
            "findings": [],
            "results": [],
            "fixes": [],
            "at": utc_now(),
        }
        if integrity["findings"]:
            cycle["check_integrity"] = {
                "head": cycle_head,
                "product_changed": integrity["product_changed"],
                "blocking": integrity["blocking"],
                "approved": integrity["approved"],
                "planned": integrity["planned"],
                "checked_at": utc_now(),
            }
        st["review"]["cycles"].append(cycle)
        transition(st, "review", action="review.start", detail=f"cycle={cycle_id}")

    lines = [
        f"Opened review cycle {cycle_id} for `{tid}` (HEAD: {cycle['head'][:12]}).",
        f"Run checks, reviewer, and verify — see `runweld next {tid}`.",
    ]
    if integrity["blocking"]:
        lines.append(
            f"Check/baseline integrity alert: {len(integrity['blocking'])} unplanned weakening item(s) detected — "
            f"inspect with `runweld review deviation list {tid}`."
        )
    return WorkflowResult(data=cycle, lines=lines)


def _read_check_log_tail(log_path: str | None, *, max_bytes: int = 256 * 1024) -> str:
    if not log_path:
        return ""
    p = Path(log_path)
    try:
        raw = read_direct_bytes_bounded(p, max_bytes=max_bytes)
    except (OSError, ValueError):
        try:
            with p.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes))
                raw = fh.read(max_bytes)
        except OSError:
            return ""
    return raw.decode("utf-8", errors="replace")


def review_checks_record(args: Any) -> WorkflowResult:
    """Record a project check run performed by the agent, strictly bound to exact HEAD."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    cmd_str = require_nonempty(args.cmd, "--cmd")
    exit_code = int(args.exit_code)
    explicit_cls = getattr(args, "classification", None)
    if explicit_cls is not None:
        if explicit_cls not in CHECK_CLASSIFICATIONS:
            raise RunweldError(
                "bad-check-classification",
                f"invalid check classification {explicit_cls!r}",
                f"pass one of: {', '.join(CHECK_CLASSIFICATIONS)}",
            )
        if exit_code == 0:
            raise RunweldError(
                "bad-check-classification",
                "--classification cannot be set when --exit is 0",
                "omit --classification for passing checks",
            )
    retry_count = getattr(args, "retry_count", None)
    if retry_count is not None and int(retry_count) < 0:
        raise RunweldError("bad-value", "--retry-count must be non-negative")

    with mutate_state(task_ref) as st:
        require_stage(st, "review", "judge")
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

        raw_eq_key = getattr(args, "equivalence_key", None)
        raw_env_digest = getattr(args, "env_digest", None)
        raw_clean_flag = getattr(args, "clean_flag", None)
        raw_attempt_id = getattr(args, "attempt_id", None)
        raw_role = getattr(args, "role", None)
        raw_params = _parse_optional_params(getattr(args, "params", None))
        raw_fixture = getattr(args, "fixture", None)
        norm_fixture = raw_fixture.strip() if isinstance(raw_fixture, str) and raw_fixture.strip() else None
        forced_flag = bool(getattr(args, "force", False))
        raw_rerun_reason = getattr(args, "rerun_reason", None)
        norm_rerun_reason = (
            redact_secret_text(task_ref.project, raw_rerun_reason.strip())
            if isinstance(raw_rerun_reason, str) and raw_rerun_reason.strip()
            else None
        )

        if (
            isinstance(raw_eq_key, str)
            and raw_eq_key.strip()
            and isinstance(raw_env_digest, str)
            and raw_env_digest.strip()
        ):
            eq_key = raw_eq_key.strip()
            env_digest = raw_env_digest.strip()
            is_clean = (not dirty_paths(tree)) if raw_clean_flag is None else bool(raw_clean_flag)
        else:
            eq_ctx = build_check_equivalence_context(
                task_ref,
                st,
                tree,
                cmd=cmd_str,
                head=cur_head,
                params=raw_params,
                fixture=norm_fixture,
                clean_override=raw_clean_flag,
            )
            eq_key = eq_ctx["equivalence_key"]
            env_digest = eq_ctx["env_digest"]
            is_clean = bool(eq_ctx["clean"])

        now = utc_now()
        rec: dict[str, Any] = {
            "cmd": cmd_str,
            "exit_code": exit_code,
            "head": cur_head,
            "log": args.log,
            "at": now,
            "executed_at": now,
            "attempt_id": int(raw_attempt_id) if raw_attempt_id is not None else None,
            "equivalence_key": eq_key,
            "env_digest": env_digest,
            "clean": is_clean,
            "reused": False,
            "reused_from_attempt": None,
            "reused_by": [],
        }
        if isinstance(raw_role, str) and raw_role.strip():
            rec["role"] = raw_role.strip()
        if raw_params is not None:
            rec["params"] = raw_params
        if norm_fixture is not None:
            rec["fixture"] = norm_fixture
        if forced_flag:
            rec["forced"] = True
        if norm_rerun_reason is not None:
            rec["rerun_reason"] = norm_rerun_reason
        if retry_count is not None:
            rec["retry_count"] = int(retry_count)

        if exit_code != 0:
            raw_log_text = _read_check_log_tail(args.log) if args.log else ""
            raw_ev = getattr(args, "evidence", None)
            combined = raw_log_text or (str(raw_ev) if isinstance(raw_ev, str) else "")
            redacted_out = redact_secret_text(task_ref.project, combined)
            cls_meta = classify_check_failure(
                cmd=cmd_str,
                exit_code=exit_code,
                output=redacted_out,
                log_path=args.log,
                baseline=(st.get("plan") or {}).get("baseline"),
            )
            if explicit_cls is not None:
                cls_meta["classification"] = explicit_cls
                if explicit_cls != "unknown" and getattr(args, "uncertainty", None) is None:
                    cls_meta["uncertainty"] = None
            raw_reason = getattr(args, "reason", None)
            if isinstance(raw_reason, str) and raw_reason.strip():
                cls_meta["reason"] = redact_secret_text(task_ref.project, raw_reason.strip())
            if isinstance(raw_ev, str) and raw_ev.strip():
                cls_meta["evidence"] = {
                    "excerpt": redact_secret_text(task_ref.project, raw_ev.strip()),
                    "log_path": args.log,
                }
            raw_bl_match = getattr(args, "baseline_match", None)
            if isinstance(raw_bl_match, str) and raw_bl_match.strip():
                cls_meta["baseline_match"] = raw_bl_match.strip()
            raw_unc = getattr(args, "uncertainty", None)
            if isinstance(raw_unc, str) and raw_unc.strip():
                cls_meta["uncertainty"] = redact_secret_text(task_ref.project, raw_unc.strip())
            raw_next = getattr(args, "next_step", None)
            if isinstance(raw_next, str) and raw_next.strip():
                cls_meta["next_step"] = redact_secret_text(task_ref.project, raw_next.strip())
            rec.update(cls_meta)

        cycle["checks"].append(rec)
        cycle["head"] = cur_head

        if exit_code == 0:
            blocker = st.get("build_blocker")
            if (
                isinstance(blocker, dict)
                and blocker.get("stage") == "review"
                and blocker.get("reason") in REVIEW_CHECK_BLOCKER_REASONS
                and not blocking_check_failures(st, cycle, cur_head)
            ):
                st["build_blocker"] = None

        cls_tag = f" [{rec['classification']}]" if rec.get("classification") else ""
        record_history(st, "review.checks.record", f"{cmd_str} -> exit {rec['exit_code']}{cls_tag}")

    lines = [f"Recorded check `{cmd_str}` (exit {rec['exit_code']}) at {cur_head[:12]}."]
    if rec.get("classification"):
        lines.append(f"  classification: {rec['classification']} — {rec.get('reason') or ''}".rstrip())
        if rec.get("uncertainty"):
            lines.append(f"  uncertainty: {rec['uncertainty']}")
        if rec.get("next_step"):
            lines.append(f"  next: {rec['next_step']}")
    return WorkflowResult(
        data=rec,
        lines=lines,
    )


def review_checks_reuse(args: Any) -> WorkflowResult:
    """Look up and record reuse of a verified passing check receipt when inputs/environment match."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    cmd_str = require_nonempty(args.cmd, "--cmd")
    role = str(getattr(args, "role", None) or "agent").strip() or "agent"
    force = bool(getattr(args, "force", False))
    rerun_reason = getattr(args, "rerun_reason", None)
    params = _parse_optional_params(getattr(args, "params", None))
    fixture = getattr(args, "fixture", None)

    st = load_state(task_ref)
    require_stage(st, "review", "judge")
    tree = task_worktree_path(task_ref, st)
    require_on_branch(tree, st["branch"])
    cur_head = head_sha(tree)
    req_head = resolve_commit(tree, args.head) if getattr(args, "head", None) else cur_head
    if req_head != cur_head:
        raise RunweldError(
            "stale-head",
            f"--head {req_head[:12]} does not match current HEAD {cur_head[:12]}",
            "rerun the check on the current HEAD",
        )

    matched, ctx, reason = lookup_reusable_check(
        task_ref,
        st,
        cmd=cmd_str,
        head=cur_head,
        params=params,
        fixture=fixture,
        force=force,
        rerun_reason=rerun_reason,
    )
    if matched is None:
        payload: dict[str, Any] = {
            "cmd": cmd_str,
            "head": cur_head,
            "role": role,
            "reused": False,
            "reason": reason,
            "equivalence_key": ctx["equivalence_key"],
            "env_digest": ctx["env_digest"],
            "clean": ctx["clean"],
        }
        return WorkflowResult(
            data=payload,
            lines=[f"No reusable passing receipt for `{cmd_str}` at {cur_head[:12]} ({reason}); fresh execution required."],
        )

    reused = record_check_reuse(
        task_ref,
        cmd=cmd_str,
        role=role,
        head=cur_head,
        params=params,
        fixture=fixture,
        force=force,
        rerun_reason=rerun_reason,
        eq_ctx=ctx,
    )
    if reused is None:
        payload = {
            "cmd": cmd_str,
            "head": cur_head,
            "role": role,
            "reused": False,
            "reason": "no_matching_receipt",
            "equivalence_key": ctx["equivalence_key"],
            "env_digest": ctx["env_digest"],
            "clean": ctx["clean"],
        }
        return WorkflowResult(
            data=payload,
            lines=[f"No reusable passing receipt for `{cmd_str}` at {cur_head[:12]}; fresh execution required."],
        )

    src_att = reused.get("reused_from_attempt")
    from_txt = f" (attempt #{src_att})" if src_att is not None else ""
    return WorkflowResult(
        data=reused,
        lines=[f"Reused passing check `{cmd_str}` for `{tid}` as `{role}` at {cur_head[:12]}{from_txt}."],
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
    knowledge_lines = [
        *project_knowledge_lines(knowledge),
        *prior_cycle_review_notes(st, cycle),
        *review_check_notes(st, cycle, cur_head),
        *check_integrity_brief_lines(st, tdir, tree, head=cur_head),
        *verified_passing_check_lines(cycle, cur_head, task_dir=tdir),
    ]
    expected_reqs = expected_review_requirements(st, tdir) if scope == "full" else []
    expected_req_ids = [item["id"] for item in expected_reqs]
    scope_block = reviewer_scope_block(
        st,
        cycle,
        tdir,
        scope=scope,
        commit_range=commit_range,
        reqs=expected_reqs,
    )
    complete_cmd = f"runweld review complete {tid} --assignment {assignment} --range {commit_range}"
    if scope == "full" and expected_req_ids:
        complete_cmd += (
            ' --coverage-json \'[{"req":"' + expected_req_ids[0] + '","status":"verified","evidence":"..."}]\''
        )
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
        skills_block=format_task_skills_block(st["run"].get("skills") or [], role="reviewer"),
        scope_block=scope_block,
        output_instructions=(
            f'- **Record finding:** `runweld review finding {tid} --assignment {assignment} --range {commit_range} '
            f'--kind defect|convention|observation|unjudged --severity critical|major|minor|improvement --where FILE:LINE --text "..."`\n'
            f"- **Complete review:** `{complete_cmd}`"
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
            "expected_reqs": expected_req_ids,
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
    try:
        severity = normalize_finding_severity(args.kind, getattr(args, "severity", None))
    except ValueError as exc:
        raise RunweldError("bad-severity", str(exc)) from None
    text = require_nonempty(args.text, "--text")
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
        req_checks = list(((st.get("run") or {}).get("checks") or {}).get("required") or [])
        candidate = {
            "kind": args.kind,
            "severity": severity,
            "where": args.where,
            "source": args.source,
            "text": text,
        }
        if severity not in BLOCKING_SEVERITIES:
            mand_reason = mandatory_failure_reason(candidate, required_checks=req_checks)
            if mand_reason:
                raise RunweldError(
                    "invalid-severity-downgrade",
                    f"finding severity cannot be downgraded to {severity!r} because it {mand_reason}",
                    "use `--severity major` or `--severity critical` for mandatory failures",
                )
        prefix = {"defect": "D", "convention": "C", "observation": "O", "unjudged": "U"}[args.kind]
        count = sum(1 for f in cycle["findings"] if f["kind"] == args.kind) + 1
        fid = f"{prefix}{count}"
        finding = {
            "id": fid,
            "kind": args.kind,
            "severity": severity,
            "where": args.where,
            "source": args.source,
            "text": text,
            "again": args.again,
            "assignment": args.assignment,
            "range": args.range,
            "status": "open",
            "at": utc_now(),
        }
        cycle["findings"].append(finding)
        record_history(st, "review.finding", f"{fid} ({args.kind}/{severity})")
    return WorkflowResult(
        data=finding,
        lines=[f"Recorded finding {fid} ({args.kind}, {severity}) for `{tid}`."],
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
        raw_coverage_json = getattr(args, "coverage_json", None)
        coverage: list[dict[str, str]] = []
        if raw_coverage_json is not None:
            try:
                parsed_cov = json.loads(raw_coverage_json)
            except json.JSONDecodeError as exc:
                raise RunweldError(
                    "bad-coverage",
                    f"--coverage-json must be valid JSON: {exc.msg}",
                    "pass a JSON list of {req, status, evidence} objects",
                ) from exc
            if not isinstance(parsed_cov, list):
                raise RunweldError(
                    "bad-coverage",
                    "--coverage-json must be a JSON list of {req, status, evidence} objects",
                    "pass a JSON list of {req, status, evidence} objects",
                )
            exp_reqs = (
                [item["id"] for item in expected_review_requirements(st, task_ref.task_dir)]
                if scope == "full"
                else []
            )
            assignment_findings = [
                f for f in cycle.get("findings") or []
                if f.get("assignment") == exp_assign and f.get("range") == exp_range
            ]
            cov_errors: list[str] = []
            coverage = normalize_reviewer_coverage(
                parsed_cov,
                expected_reqs=exp_reqs,
                scope=scope,
                findings=assignment_findings,
                errors=cov_errors,
            )
            if cov_errors:
                raise RunweldError(
                    "bad-coverage",
                    f"invalid --coverage-json: {'; '.join(cov_errors)}",
                    "fix the coverage entries in --coverage-json",
                )
        entry = {
            "assignment": exp_assign,
            "range": exp_range,
            "head": cur_head,
            "at": utc_now(),
            "scope": scope,
            "executor": resolve_role_executor(st["run"], "reviewer", reviewer_scope=scope),
            "coverage": coverage,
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
    context, case_lines = verify_brief_lines(st, auto_cases, task_dir=tdir)
    knowledge_lines.extend(context)
    knowledge_lines.extend(verified_passing_check_lines(cycle, cur_head, task_dir=tdir))
    content = render_prompt(
        "verifier",
        task_id=tid,
        cycle_id=cycle["id"],
        executor=fmt_exec(ec),
        worktree=str(tree),
        head=cur_head,
        artifacts_dir=str(tdir / "artifacts"),
        knowledge_block="\n".join(knowledge_lines),
        skills_block=format_task_skills_block(st["run"].get("skills") or [], role="verifier"),
        output_instructions=(
            f"- **Record result:** `runweld review verify result {tid} --cycle {cycle['id']} --head {cur_head} "
            f"--case N --steps-json '[{{\"step\":\"setup\",\"outcome\":\"passed\",\"capture\":\"seed.log\"}}, ...]'`\n"
            "- Run and report clear ordered verification steps with fresh captures under task artifacts for passed and failed steps. "
            "Include detail for failed and not-reached steps, and disclose any mock/substitution used in mock. "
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
            raw_steps,
            artifacts,
            secrets=verify_secret_values(task_ref),
            prior_captures=earlier_capture_paths(prior),
        )
        outcome = case_outcome(steps)
        if args.outcome is not None and args.outcome != outcome:
            raise RunweldError("bad-steps", "reported case outcome contradicts its step evidence")
        if args.width is not None and args.width <= 0:
            raise RunweldError("bad-steps", "width must be a positive integer")

        target = next((s for s in steps if s["outcome"] == outcome and outcome != "passed"), None)
        if target is None:
            img_exts = (".png", ".jpg", ".jpeg", ".webp", ".gif")
            target = (
                next(
                    (s for s in reversed(steps) if (s.get("capture") or "").lower().endswith(img_exts)),
                    None,
                )
                or next((s for s in steps if s["step"] in ("expected", "verify")), None)
                or next((s for s in reversed(steps) if s["step"] != "cleanup"), steps[-1])
            )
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


def format_fix_items_block(items: list[dict[str, Any]]) -> str:
    """Format open items for an implementer Fix brief including severity and recurrence tags."""
    lines: list[str] = []
    for item in items:
        sev = item.get("severity")
        occ = int(item.get("occurrences") or 1)
        tags = [str(item.get("kind") or "")]
        if sev:
            tags.append(str(sev))
        if occ >= 2:
            tags.append(f"occurrence #{occ}")
        lines.append(f"- `{item['id']}` ({', '.join(tags)}): {item['summary']}")
    return "\n".join(lines)


def render_fix_brief(
    task_ref: TaskRef,
    st: dict[str, Any],
    cycle: dict[str, Any],
    fix: dict[str, Any],
    *,
    executor: str,
    knowledge_block: str,
    output_instructions: str,
) -> str:
    """Render a Fix brief (shared by CLI and autonomous engine), including recurrence history when present."""
    analysis = analyze_defect_history(st, cycle=cycle)
    history_block = format_recurrence_brief_block(analysis)
    return render_prompt(
        "implementer-fix",
        task_id=task_ref.task_id,
        cycle_id=cycle["id"],
        fix_n=fix["n"],
        executor=executor,
        worktree=str(task_worktree_path(task_ref, st)),
        branch=st["branch"],
        knowledge_block=knowledge_block,
        skills_block=format_task_skills_block(st["run"].get("skills") or [], role="implementer"),
        items_block=format_fix_items_block(fix["items"]),
        history_block=history_block,
        output_instructions=output_instructions,
        role_guide=load_role_guide("implementer").strip(),
    )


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
        blocked_checks = blocking_check_failures(st, cycle, cur_head)
        if blocked_checks:
            details = "; ".join(
                f"`{c['cmd']}` ({c.get('classification')}: {c.get('reason') or 'blocked'})"
                for c in blocked_checks
            )
            raise RunweldError(
                "check-blocked",
                f"cannot open a Fix while check(s) are blocked on non-code failures: {details}",
                "resolve the environment/transient/unknown check blocker and rerun checks first",
            )
        if pending_evidence_owed_on_head(st, cycle, cur_head):
            raise RunweldError(
                "evidence-owed-pending",
                "cannot open a Fix while awaiting Judge evaluation of owed evidence",
                f"hand off to judge via `runweld judge brief {tid}`",
            )
        routing = review_routing_analysis(st, cycle, cur_head)
        if routing["stop_local_fix"]:
            reasons = "; ".join(routing["escalation_reasons"]) or "defect recurrence or same-area churn"
            raise RunweldError(
                "anti-churn-escalate",
                f"stopping blind local Fix loop ({reasons})",
                f"hand off to judge with full defect & area history via `runweld judge brief {tid}`",
            )
        if len(cycle["fixes"]) >= MAX_FIXES_PER_CYCLE:
            raise RunweldError(
                "fixes-spent",
                f"cycle {cycle['id']} has reached the limit of {MAX_FIXES_PER_CYCLE} fixes",
                f"hand off to judge via `runweld judge brief {tid}`",
            )
        items = routing["fixable_items"]
        if not items:
            raise RunweldError("nothing-open", "there are no open defects, convention violations, failed checks, or failed verify cases to fix")
        fix: dict[str, Any] = {
            "n": len(cycle["fixes"]) + 1,
            "items": items,
            "status": "open",
            "before_head": cur_head,
            "report": None,
            "at": utc_now(),
        }
        if routing["recurrence_history"]:
            fix["recurrence_history"] = routing["recurrence_history"]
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
    ec = resolve_role_executor(st["run"], "implementer")
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = project_knowledge_lines(knowledge)
    brief_path = tdir / "briefs" / f"fix-c{cycle['id']}-{fix['n']}.md"
    content = render_fix_brief(
        task_ref,
        st,
        cycle,
        fix,
        executor=fmt_exec(ec),
        knowledge_block="\n".join(knowledge_lines),
        output_instructions=f'Report with: `runweld review fix report {tid} --became "..." [--commit <sha>]`',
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
        after_head = head_sha(tree)
        fix["status"] = "done"
        fix["after_head"] = after_head
        # Mark addressed defects (plus any collapsed same-pass duplicates) closed
        taken_ids: set[str] = set()
        touched_files: set[str] = set()
        for item in fix["items"]:
            taken_ids.add(item["id"])
            for dup_id in item.get("duplicate_ids") or []:
                taken_ids.add(str(dup_id))
            rel_w, _ = parse_where_location(item.get("where"))
            if rel_w:
                touched_files.add(rel_w)
        for f in cycle["findings"]:
            if f["id"] in taken_ids:
                f["status"] = "fixed"
                rel_f, _ = parse_where_location(f.get("where"))
                if rel_f:
                    touched_files.add(rel_f)
        before_head = str(fix.get("before_head") or "").strip()
        if before_head and before_head != after_head:
            try:
                for changed in changed_files_range(tree, before_head, after_head):
                    rel_c, _ = parse_where_location(changed)
                    if rel_c:
                        touched_files.add(rel_c)
            except RunweldError:
                pass
        if touched_files:
            fix["touched_files"] = sorted(touched_files)
        cycle["head"] = after_head
        blocker = st.get("build_blocker") or {}
        if blocker.get("stage") == "review" and blocker.get("subkey") == f"fix-c{cycle['id']}-{fix['n']}":
            st["build_blocker"] = None
        record_history(st, "review.fix.done", f"fix {fix['n']} at {cycle['head'][:12]}")
    return WorkflowResult(
        data={"id": tid, "fix": fix["n"], "head": cycle["head"]},
        lines=[f"Closed Fix {fix['n']} at {cycle['head'][:12]}. Re-run checks & targeted review/verify (`runweld next {tid}`)."],
    )


# ---------------------------------------------------------------------------
# Stage 5c: review deviation {list|approve}
# ---------------------------------------------------------------------------


def review_deviation_list(args: Any) -> WorkflowResult:
    """Inspect current check/baseline integrity findings and owner-approved deviations for exact HEAD."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "build", "review", "judge", "human-gate")
    tree = task_worktree_path(task_ref, st)
    require_on_branch(tree, st["branch"])
    cur_head = head_sha(tree)
    report = inspect_check_integrity(st, tdir, tree, head=cur_head)

    lines: list[str] = []
    if not report["blocking"] and not report["approved"]:
        lines.append(f"Check/baseline integrity is clean for `{tid}` at {cur_head[:12]}.")
    else:
        if report["blocking"]:
            lines.append(
                f"Blocking unplanned check/baseline deviations for `{tid}` at {cur_head[:12]} ({len(report['blocking'])}):"
            )
            for item in report["blocking"]:
                prod_note = " [no product code changed]" if item["category"] == "baseline_modified" and not item["product_changed"] else ""
                lines.append(
                    f"  - `{item['id']}` [{item['category']}] `{item['path']}`: "
                    f"`{item['old_value']}` -> `{item['new_value']}` ({item['summary']}){prod_note}"
                )
        if report["approved"]:
            lines.append(f"Approved task-scoped deviations at {cur_head[:12]} ({len(report['approved'])}):")
            for item in report["approved"]:
                dev = item.get("deviation") or {}
                lines.append(
                    f"  - `{item['id']}` [{item['category']}] `{item['path']}`: "
                    f"`{item['old_value']}` -> `{item['new_value']}` — by {dev.get('by')}: {dev.get('reason')}"
                )
    return WorkflowResult(
        data={
            "id": tid,
            "head": cur_head,
            "product_changed": report["product_changed"],
            "blocking": report["blocking"],
            "approved": report["approved"],
            "planned": report["planned"],
            "deviations": list((st.get("review") or {}).get("deviations") or []),
        },
        lines=lines,
    )


def review_deviation_approve(args: Any) -> WorkflowResult:
    """Explicitly approve one unplanned check/baseline deviation scoped strictly to this task and exact HEAD."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    item_id = require_single_line(args.item, "--item")
    by = require_single_line(args.by, "--by")
    reason = require_nonempty(args.reason, "--reason")

    with mutate_state(task_ref) as st:
        require_stage(st, "review", "judge")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        cur_head = head_sha(tree)
        report = inspect_check_integrity(st, tdir, tree, head=cur_head)

        already = next(
            (item for item in report["approved"] if item["id"] == item_id),
            None,
        )
        if already is not None:
            raise RunweldError(
                "already-approved",
                f"deviation `{item_id}` is already approved for HEAD {cur_head[:12]}",
            )

        target = next(
            (item for item in report["blocking"] if item["id"] == item_id),
            None,
        )
        if target is None:
            active_ids = [item["id"] for item in report["blocking"]]
            hint = (
                f"active blocking item(s) at {cur_head[:12]}: {', '.join(active_ids)}"
                if active_ids
                else f"no blocking check/baseline deviations exist at {cur_head[:12]}"
            )
            raise RunweldError(
                "unknown-deviation-item",
                f"no blocking check/baseline deviation `{item_id}` found at HEAD {cur_head[:12]}",
                hint,
            )

        record = {
            "item_id": target["id"],
            "category": target["category"],
            "path": target["path"],
            "summary": target["summary"],
            "old_value": target["old_value"],
            "new_value": target["new_value"],
            "product_changed": target["product_changed"],
            "reason": reason,
            "by": by,
            "at": utc_now(),
            "head": cur_head,
        }
        deviations = st["review"].setdefault("deviations", [])
        deviations.append(record)

        remaining = [item for item in report["blocking"] if item["id"] != item_id]
        blocker = st.get("build_blocker")
        if (
            isinstance(blocker, dict)
            and blocker.get("reason") == "check_integrity"
            and not remaining
        ):
            st["build_blocker"] = None

        record_history(
            st,
            "review.deviation.approve",
            f"{item_id} ({target['path']}: {target['old_value']} -> {target['new_value']}) by {by}",
        )

    lines = [
        f"Approved check/baseline deviation `{item_id}` for `{tid}` at HEAD {cur_head[:12]} (by {by}).",
        f"  {target['path']}: `{target['old_value']}` -> `{target['new_value']}` — {reason}",
    ]
    if remaining:
        lines.append(f"  {len(remaining)} blocking deviation(s) still remain: {', '.join(i['id'] for i in remaining)}")
    else:
        lines.append(f"  All check/baseline deviations on {cur_head[:12]} are resolved.")
    return WorkflowResult(
        data={
            "id": tid,
            "deviation": record,
            "remaining_blocking": [i["id"] for i in remaining],
        },
        lines=lines,
    )
