"""Stage 3 baseline preflight workflow: environment probing, redacted logs, status/record/accept (Layer 2)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from typing import Any

from runweld.core.baseline import (
    FAULT_CATEGORIES,
    STEP_STATUSES,
    build_baseline_plan,
    evaluate_baseline,
    step_scope_fingerprint,
)
from runweld.core.fault_classifier import normalize_error_signature
from runweld.core.io import atomic_write_text, read_direct_bytes, read_direct_bytes_bounded, sha256_json
from runweld.core.models import TaskRef
from runweld.core.schema import require_nonempty, require_single_line, utc_now
from runweld.errors import RunweldError
from runweld.factory.config import redact_secret_text
from runweld.git_ops.verify import head_sha, tracked_dirty_paths
from runweld.state.store import load_state, mutate_state, read_task_run_toml, task_worktree_path
from runweld.workflow.common import WorkflowResult, resolve_task
from runweld.workflow.guards import record_history, require_registered, require_stage

LOCKFILE_NAMES = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "poetry.lock",
    "uv.lock",
    "Pipfile.lock",
    "requirements.txt",
    "Cargo.lock",
    "go.sum",
    "Gemfile.lock",
    "composer.lock",
    "Package.resolved",
    "Podfile.lock",
)

_CORE_TOOLS = ("git", "bash", "python3")
_SKIP_PROBE_TOOLS = frozenset({
    "sh",
    "bash",
    "zsh",
    "dash",
    "test",
    "[",
    "cd",
    "true",
    "false",
    ":",
    "echo",
    "printf",
    "export",
    "set",
    "unset",
    "env",
    "exec",
    "command",
    "eval",
})
_LOG_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")


def _probe_tool_version(tool: str, *, cwd: Path) -> str | None:
    if not shutil.which(tool):
        return None
    if tool == "go":
        argv = [tool, "version"]
    elif tool == "java":
        argv = [tool, "-version"]
    else:
        argv = [tool, "--version"]
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "present"
    for line in (proc.stdout or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:120]
    return "present"


def _extract_command_executables(run_cfg: dict[str, Any]) -> list[str]:
    commands: list[str] = []
    runtime = run_cfg.get("runtime") if isinstance(run_cfg.get("runtime"), dict) else {}
    for key in ("setup", "e2e"):
        val = runtime.get(key)
        if isinstance(val, str) and val.strip():
            commands.append(val.strip())
    checks = run_cfg.get("checks") if isinstance(run_cfg.get("checks"), dict) else {}
    for key in ("full", "required"):
        for item in checks.get(key) or []:
            if isinstance(item, str) and item.strip():
                commands.append(item.strip())
    phases_map = checks.get("phases") if isinstance(checks.get("phases"), dict) else {}
    for cmds in phases_map.values():
        if isinstance(cmds, list):
            for item in cmds:
                if isinstance(item, str) and item.strip():
                    commands.append(item.strip())

    executables: list[str] = []
    for cmd in commands:
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            continue
        idx = 0
        while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
            idx += 1
        if idx >= len(tokens):
            continue
        prog = tokens[idx]
        if "/" in prog or prog.startswith(".") or prog in _SKIP_PROBE_TOOLS:
            continue
        if prog not in executables:
            executables.append(prog)
    return executables


def _hash_lockfiles(tree: Path) -> dict[str, str]:
    lockfiles: dict[str, str] = {}
    if not tree.is_dir():
        return lockfiles
    for name in LOCKFILE_NAMES:
        path = tree / name
        try:
            data = read_direct_bytes(path)
        except OSError:
            continue
        lockfiles[name] = hashlib.sha256(data).hexdigest()[:16]
    return lockfiles


def _stack_tools(tree: Path) -> list[str]:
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


def probe_baseline_environment(
    tree: Path,
    run_cfg: dict[str, Any],
    *,
    probe_tools: bool = True,
    persisted_tools: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Probe relevant tool versions and lockfile digests for baseline fingerprinting.

    When `probe_tools=False` (used during read-only UI snapshot polling), zero subprocesses
    are spawned; persisted tool versions are paired with live symlink-safe lockfile hashes.
    """
    lockfiles = _hash_lockfiles(tree)
    tools: dict[str, str] = {}

    if probe_tools:
        referenced = set(_extract_command_executables(run_cfg))
        candidates = list(dict.fromkeys([*_CORE_TOOLS, *_stack_tools(tree), *sorted(referenced)]))
        cwd = tree if tree.is_dir() else Path.cwd()
        for tool in candidates:
            version = _probe_tool_version(tool, cwd=cwd)
            if version is not None:
                tools[tool] = version
            elif tool in referenced:
                tools[tool] = "missing"
    elif isinstance(persisted_tools, dict):
        tools = {str(k): str(v) for k, v in persisted_tools.items()}

    digest = sha256_json({"tools": tools, "lockfiles": lockfiles})[:16]
    return {
        "digest": digest,
        "tools": tools,
        "lockfiles": lockfiles,
        "lockfiles_digest": sha256_json(lockfiles)[:16],
        "probed_tools": bool(probe_tools),
    }


def write_baseline_log(task_ref: TaskRef, slug: str, content: str) -> Path:
    """Write a secret-free redacted baseline log file under `<task>/logs/baseline-<slug>.log`."""
    safe_slug = _LOG_SLUG_RE.sub("-", str(slug or "").strip()).strip("-.")[:80] or "step"
    logs_dir = task_ref.task_dir / "logs"
    if logs_dir.is_symlink():
        raise RunweldError(
            "bad-baseline-log",
            f"refusing to write baseline log through symlink directory: {logs_dir}",
            "remove the symlinked task logs directory and retry",
        )
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"baseline-{safe_slug}.log"
    if log_path.is_symlink():
        raise RunweldError(
            "bad-baseline-log",
            f"refusing to write baseline log through symlink: {log_path}",
            "remove the symlink under the task logs directory and retry",
        )
    redacted = redact_secret_text(task_ref.project, content)
    if redacted and not redacted.endswith("\n"):
        redacted += "\n"
    atomic_write_text(log_path, redacted, mode=0o644)
    return log_path


def evaluate_task_baseline(
    state: dict[str, Any],
    live_run: dict[str, Any],
    *,
    probe_tools: bool = True,
    env_fingerprint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a task's current baseline preflight state against live `run.toml` and `base`."""
    pl = state.get("plan") if isinstance(state.get("plan"), dict) else {}
    tree = Path(state["worktree"])
    phases = list(pl.get("phases") or [])
    done_cases = list(pl.get("done_cases") or [])
    project_required = list((state.get("project_requirements") or {}).get("required") or [])
    expected = build_baseline_plan(tree, live_run, phases, done_cases, project_required)
    baseline = pl.get("baseline") if isinstance(pl.get("baseline"), dict) else None
    if env_fingerprint is None:
        persisted_tools = (baseline.get("env") or {}).get("tools") if isinstance(baseline, dict) else None
        env_fingerprint = probe_baseline_environment(
            tree,
            live_run,
            probe_tools=probe_tools,
            persisted_tools=persisted_tools,
        )
    return evaluate_baseline(
        baseline,
        expected,
        base_sha=str(state.get("base") or ""),
        env_fingerprint=env_fingerprint,
    )


def format_baseline_lines(tid: str, evaluation: dict[str, Any]) -> list[str]:
    """Format concise human-readable baseline preflight status lines."""
    status = evaluation["status"]
    base_short = (evaluation.get("base_sha") or "")[:12] or "(unset)"
    env = evaluation.get("env") or {}
    env_digest = env.get("digest") or "-"
    tools = env.get("tools") or {}
    tool_summary = ", ".join(f"{k}={v}" for k, v in sorted(tools.items())[:5]) or "(none)"

    lines = [
        f"Baseline preflight for `{tid}`: {status} (base {base_short}, env {env_digest})",
        f"  tools: {tool_summary}",
    ]
    for step in evaluation.get("steps") or []:
        st_label = step["status"]
        if step.get("stale"):
            st_label = "stale"
        elif step.get("accepted"):
            st_label = f"{st_label} (accepted)"
        extras: list[str] = []
        if step.get("fault_category"):
            extras.append(f"fault={step['fault_category']}")
        if step.get("not_applicable_reason") and step["status"] == "not_applicable":
            extras.append(step["not_applicable_reason"])
        elif step.get("detail"):
            extras.append(str(step["detail"]).splitlines()[0][:100])
        if step.get("log_path"):
            extras.append(f"log={step['log_path']}")
        suffix = f" — {'; '.join(extras)}" if extras else ""
        lines.append(f"  [{st_label}] {step['id']} ({step['kind']}){suffix}")

    accepted = evaluation.get("accepted_failures") or []
    if accepted:
        lines.append("  Accepted Known Failures:")
        for item in accepted:
            lines.append(
                f"    - {item['step']} ({item.get('step_status', 'failed')}): "
                f"{item.get('reason', '')} — accepted by {item.get('by', '')}"
            )

    if evaluation.get("blocks_approval"):
        lines.append(f"  Run baseline preflight: `runweld plan baseline run {tid}`")
        for sid in evaluation.get("failed_steps") or []:
            lines.append(
                f'  Or accept known failure: `runweld plan baseline accept {tid} --step {sid} '
                '--reason "<why>" --by "<Human>" --words "<acceptance>"`'
            )
    return lines


def baseline_status(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "plan", "build", "review", "spec")
    live_run, _ = read_task_run_toml(tdir, fallback=st["run"], allow_pending=True)
    evaluation = evaluate_task_baseline(st, live_run, probe_tools=True)
    return WorkflowResult(
        data={"id": tid, "baseline": evaluation},
        lines=format_baseline_lines(tid, evaluation),
    )


def baseline_run(args: Any) -> WorkflowResult:
    """Layer 2 placeholder overridden by CLI/engine (`cli/parser.py` -> `runtime_ops`)."""
    task_ref = resolve_task(args)
    raise RunweldError(
        "baseline-run-cli-only",
        f"`plan baseline run` for `{task_ref.task_id}` requires the autonomous engine entrypoint",
        f"run `runweld plan baseline run {task_ref.task_id}` via the CLI",
    )


def _validate_existing_log_path(task_ref: TaskRef, raw_log: str) -> str:
    logs_root = (task_ref.task_dir / "logs").resolve()
    p = Path(raw_log)
    if not p.is_absolute():
        p = task_ref.task_dir / p
    if p.is_symlink():
        raise RunweldError(
            "bad-baseline-log",
            f"baseline log must not be a symlink: {raw_log!r}",
            "write baseline logs as regular files under `<task>/logs/`",
        )
    resolved = p.resolve()
    try:
        resolved.relative_to(logs_root)
    except ValueError:
        raise RunweldError(
            "bad-baseline-log",
            f"baseline log must live inside `{logs_root}`: {raw_log!r}",
            "save baseline logs under `<task>/logs/baseline-*.log`",
        ) from None
    if not resolved.is_file():
        raise RunweldError(
            "bad-baseline-log",
            f"baseline log does not exist: {raw_log!r}",
            "write the log file before recording it or pass `--log-text`",
        )
    return str(resolved)


def baseline_record(args: Any) -> WorkflowResult:
    """Record one baseline preflight step result bound to clean `base` and live environment."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir

    step_id = require_single_line(args.step, "--step")
    status = str(args.status or "").strip()
    if status not in STEP_STATUSES or status == "pending":
        raise RunweldError(
            "bad-baseline-status",
            f"invalid baseline step status {status!r}",
            "pass one of: passed, failed, not_applicable, unavailable, running",
        )
    fault = getattr(args, "fault", None)
    if fault is not None:
        if fault not in FAULT_CATEGORIES:
            raise RunweldError(
                "bad-baseline-fault",
                f"invalid fault category {fault!r}",
                f"pass one of: {', '.join(FAULT_CATEGORIES)}",
            )
        if status in ("passed", "not_applicable", "running"):
            raise RunweldError(
                "bad-baseline-fault",
                f"--fault cannot be set when --status is {status!r}",
                "omit --fault for passing, running, or not_applicable steps",
            )
    elif status == "unavailable":
        fault = "unavailable"

    raw_env_json = getattr(args, "env_json", None)
    parsed_env: dict[str, Any] | None = None
    if raw_env_json is not None:
        try:
            loaded = json.loads(raw_env_json)
        except ValueError as exc:
            raise RunweldError("bad-env-json", f"invalid --env-json: {exc}") from None
        if not isinstance(loaded, dict) or not isinstance(loaded.get("digest"), str):
            raise RunweldError("bad-env-json", "--env-json must be a JSON object with a string 'digest'")
        parsed_env = loaded

    raw_detail = getattr(args, "detail", None)
    detail = redact_secret_text(task_ref.project, raw_detail.strip()) if isinstance(raw_detail, str) and raw_detail.strip() else None
    raw_log = getattr(args, "log", None)
    raw_log_text = getattr(args, "log_text", None)
    exit_code = getattr(args, "exit_code", None)
    repair_attempts = getattr(args, "repair_attempts", None)
    base_override = getattr(args, "base", None)

    log_path_str: str | None = None
    if raw_log_text is not None:
        log_path_str = str(write_baseline_log(task_ref, step_id, str(raw_log_text)))
    elif raw_log is not None:
        log_path_str = _validate_existing_log_path(task_ref, str(raw_log))

    with mutate_state(task_ref) as st:
        require_stage(st, "plan", "spec", "build")
        tree = task_worktree_path(task_ref, st)
        base_sha = str(st["base"])
        if base_override and base_override.strip() != base_sha:
            raise RunweldError(
                "baseline-base-mismatch",
                f"recorded base {base_override.strip()!r} does not match task base {base_sha!r}",
                f"run baseline preflight on task base {base_sha[:12]}",
            )
        if st["stage"] != "build":
            cur_head = head_sha(tree)
            if cur_head != base_sha:
                raise RunweldError(
                    "baseline-dirty-base",
                    f"baseline preflight requires HEAD ({cur_head[:12]}) to match task base ({base_sha[:12]})",
                    f"reset or check out clean base {base_sha[:12]} before running baseline preflight",
                )
            dirty = tracked_dirty_paths(tree)
            if dirty:
                raise RunweldError(
                    "baseline-dirty-base",
                    f"baseline preflight requires a clean tracked worktree (dirty: {', '.join(dirty[:5])})",
                    "discard or stash tracked worktree modifications before running baseline preflight",
                )

        live_run, _ = read_task_run_toml(tdir, fallback=st["run"], allow_pending=True)
        phases = list(st["plan"].get("phases") or [])
        done_cases = list(st["plan"].get("done_cases") or [])
        project_required = list((st.get("project_requirements") or {}).get("required") or [])
        expected = build_baseline_plan(tree, live_run, phases, done_cases, project_required)
        exp = next((item for item in expected if item["id"] == step_id), None)
        if exp is None:
            valid_ids = ", ".join(item["id"] for item in expected) or "(none)"
            raise RunweldError(
                "unknown-baseline-step",
                f"unknown baseline step {step_id!r}",
                f"expected one of: {valid_ids}",
            )

        env_fp = parsed_env if parsed_env is not None else probe_baseline_environment(tree, live_run, probe_tools=True)
        fp = step_scope_fingerprint(
            step_id,
            base_sha=base_sha,
            env_digest=str(env_fp.get("digest") or ""),
            setup_inputs=exp["setup_inputs"],
            step_inputs=exp["step_inputs"],
        )

        now = utc_now()
        bl = st["plan"].get("baseline")
        if not isinstance(bl, dict):
            bl = {
                "status": "pending",
                "base_sha": base_sha,
                "env": env_fp,
                "steps": {},
                "accepted_failures": {},
                "repair_attempts": 0,
                "last_error": None,
                "updated_at": now,
            }
            st["plan"]["baseline"] = bl
        bl.setdefault("steps", {})
        bl.setdefault("accepted_failures", {})
        bl["base_sha"] = base_sha
        bl["env"] = {
            "digest": str(env_fp.get("digest") or ""),
            "tools": dict(env_fp.get("tools") or {}),
            "lockfiles": dict(env_fp.get("lockfiles") or {}),
            "probed_tools": bool(env_fp.get("probed_tools", True)),
        }
        if repair_attempts is not None:
            bl["repair_attempts"] = max(0, int(repair_attempts))

        error_signature: str | None = None
        if status in ("failed", "unavailable"):
            sig_source = ""
            if raw_log_text is not None:
                sig_source = redact_secret_text(task_ref.project, str(raw_log_text))
            elif log_path_str:
                try:
                    raw_bytes = read_direct_bytes_bounded(Path(log_path_str), max_bytes=65536)
                    sig_source = redact_secret_text(task_ref.project, raw_bytes.decode("utf-8", errors="replace"))
                except (OSError, ValueError):
                    sig_source = ""
            if not sig_source and detail:
                sig_source = detail
            error_signature = normalize_error_signature(sig_source) or None

        bl["steps"][step_id] = {
            "id": step_id,
            "kind": exp["kind"],
            "label": exp["label"],
            "command": exp["command"],
            "status": status,
            "fault_category": fault,
            "exit_code": exit_code,
            "detail": detail,
            "error_signature": error_signature,
            "log_path": log_path_str,
            "not_applicable_reason": exp["not_applicable_reason"] if status == "not_applicable" else None,
            "base_sha": base_sha,
            "scope_fingerprint": fp,
            "recorded_at": now,
        }
        if status in ("passed", "not_applicable"):
            bl["last_error"] = None
            bl["accepted_failures"].pop(step_id, None)
        elif status in ("failed", "unavailable"):
            bl["last_error"] = detail or f"Baseline step {step_id} {status}"

        keep_running = bool(getattr(args, "keep_running", False))
        eval_input = (
            {**bl, "status": "pending"}
            if (not keep_running and status != "running" and bl.get("status") == "running")
            else bl
        )
        evaluation = evaluate_baseline(eval_input, expected, base_sha=base_sha, env_fingerprint=env_fp)
        bl["status"] = evaluation["status"]
        bl["updated_at"] = now
        record_history(st, "plan.baseline.record", f"{step_id}={status}")

    return WorkflowResult(
        data={"id": tid, "step": step_id, "status": status, "baseline": evaluation},
        lines=[
            f"Recorded baseline step `{step_id}` = `{status}` for `{tid}` (aggregate: `{evaluation['status']}`).",
            *([f"  log: {log_path_str}"] if log_path_str else []),
        ],
    )


def baseline_accept(args: Any) -> WorkflowResult:
    """Explicitly accept a failing baseline step as a known failure bound to its exact fingerprint."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir

    step_id = require_single_line(args.step, "--step")
    reason = redact_secret_text(task_ref.project, require_nonempty(args.reason, "--reason"))
    by = require_single_line(args.by, "--by")
    words = redact_secret_text(task_ref.project, require_nonempty(args.words, "--words"))

    with mutate_state(task_ref) as st:
        require_stage(st, "plan", "spec", "build")
        tree = task_worktree_path(task_ref, st)
        live_run, _ = read_task_run_toml(tdir, fallback=st["run"], allow_pending=True)
        phases = list(st["plan"].get("phases") or [])
        done_cases = list(st["plan"].get("done_cases") or [])
        project_required = list((st.get("project_requirements") or {}).get("required") or [])
        expected = build_baseline_plan(tree, live_run, phases, done_cases, project_required)
        env_fp = probe_baseline_environment(tree, live_run, probe_tools=True)
        base_sha = str(st["base"])

        bl = st["plan"].get("baseline")
        if not isinstance(bl, dict):
            raise RunweldError(
                "baseline-not-run",
                f"baseline preflight has not been run yet for `{tid}`",
                f"run `runweld plan baseline run {tid}` before accepting a known failure",
            )

        evaluation = evaluate_baseline(bl, expected, base_sha=base_sha, env_fingerprint=env_fp)
        step_eval = next((s for s in evaluation["steps"] if s["id"] == step_id), None)
        if step_eval is None:
            valid_ids = ", ".join(s["id"] for s in evaluation["steps"]) or "(none)"
            raise RunweldError(
                "unknown-baseline-step",
                f"unknown baseline step {step_id!r}",
                f"expected one of: {valid_ids}",
            )
        if not step_eval["fresh"] or step_eval["status"] not in ("failed", "unavailable"):
            raise RunweldError(
                "baseline-step-not-failing",
                f"baseline step `{step_id}` is not a current failing/unavailable step (state: "
                f"{'stale' if step_eval['stale'] else step_eval['status']})",
                f"run `runweld plan baseline run {tid}` so the failure is recorded on the current base and environment",
            )

        now = utc_now()
        bl.setdefault("accepted_failures", {})
        bl["accepted_failures"][step_id] = {
            "step": step_id,
            "step_status": step_eval["status"],
            "fault_category": step_eval.get("fault_category"),
            "scope_fingerprint": step_eval["scope_fingerprint"],
            "base_sha": base_sha,
            "reason": reason,
            "by": by,
            "words": words,
            "at": now,
        }
        eval_input = {**bl, "status": "pending"} if bl.get("status") == "running" else bl
        updated_eval = evaluate_baseline(eval_input, expected, base_sha=base_sha, env_fingerprint=env_fp)
        bl["status"] = updated_eval["status"]
        bl["updated_at"] = now
        record_history(st, "plan.baseline.accept", f"step={step_id} by={by}")

    return WorkflowResult(
        data={"id": tid, "step": step_id, "baseline": updated_eval},
        lines=[
            f"Accepted known baseline failure for `{step_id}` on `{tid}` by {by} "
            f"(aggregate: `{updated_eval['status']}`; step status remains `{step_eval['status']}`).",
        ],
    )
