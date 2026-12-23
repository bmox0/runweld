"""Pure baseline preflight planning, per-step fingerprinting, and selective invalidation (Layer 0)."""

from __future__ import annotations

from pathlib import Path
import re
import shlex
from typing import Any

from runweld.core.io import sha256_json, sha256_text

BASELINE_STATUSES = (
    "pending",
    "running",
    "passed",
    "passed_with_accepted_failures",
    "failed",
    "stale",
)
STEP_STATUSES = (
    "pending",
    "running",
    "passed",
    "failed",
    "not_applicable",
    "unavailable",
)
FAULT_CATEGORIES = (
    "config_error",
    "base_failure",
    "environment_error",
    "unavailable",
)
STEP_KINDS = (
    "setup",
    "check",
    "requirement",
    "runtime",
    "e2e",
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: str, *, max_len: int = 24) -> str:
    cleaned = _SLUG_RE.sub("-", text.lower()).strip("-")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-")
    return cleaned or "step"


def _command_step_id(prefix: str, cmd: str) -> str:
    digest = sha256_text(cmd.strip())[:8]
    return f"{prefix}:{_slug(cmd)}-{digest}"


def normalize_setup_inputs(run_cfg: dict[str, Any]) -> dict[str, Any]:
    raw_runtime = run_cfg.get("runtime")
    runtime: dict[str, Any] = raw_runtime if isinstance(raw_runtime, dict) else {}
    return {
        "setup": str(runtime.get("setup") or "").strip(),
        "port": bool(runtime.get("port", False)),
        "data_dir": bool(runtime.get("data_dir", False)),
        "env_files": list(runtime.get("env_files") or []),
    }


def step_scope_fingerprint(
    step_id: str,
    *,
    base_sha: str,
    env_digest: str,
    setup_inputs: dict[str, Any],
    step_inputs: dict[str, Any],
) -> str:
    """Return a deterministic SHA-256 fingerprint for one baseline step."""
    return sha256_json(
        {
            "step_id": step_id,
            "base_sha": str(base_sha or ""),
            "env_digest": str(env_digest or ""),
            "setup_inputs": setup_inputs,
            "step_inputs": step_inputs,
        }
    )[:24]


def _split_shell_segments(command: str) -> list[list[str]] | None:
    """Split a shell command into simple command word lists, or None on syntax error."""
    if not isinstance(command, str) or not command.strip() or "\0" in command:
        return None
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return None
    if not tokens:
        return None
    if tokens[-1].strip("\n") in {"&&", "||", "|"}:
        return None

    segments: list[list[str]] = [[]]
    skip_redir_target = False
    for token in tokens:
        stripped = token.strip("\n")
        if skip_redir_target:
            skip_redir_target = False
            if stripped in ("&&", "||", ";", "|", "&", ""):
                if segments[-1]:
                    segments.append([])
            elif all(ch in ";&|<>()\n" for ch in token):
                if "<" in token or ">" in token:
                    skip_redir_target = True
            continue
        if stripped in ("&&", "||", ";", "|", "&", ""):
            if segments[-1]:
                segments.append([])
        elif all(ch in ";&|<>()\n" for ch in token):
            # Redirection operators consume the following target token; grouping tokens do not.
            if "<" in token or ">" in token:
                skip_redir_target = True
            continue
        else:
            segments[-1].append(token)
    return [seg for seg in segments if seg]


def build_baseline_plan(
    tree: Path,
    run_cfg: dict[str, Any],
    phases: list[dict[str, Any]] | None = None,
    done_cases: list[dict[str, Any]] | None = None,
    project_required: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build the deterministic ordered list of expected baseline preflight steps."""
    _ = (tree, phases)
    all_done_manual = bool(done_cases) and all(
        isinstance(c, dict) and bool(c.get("manual")) for c in done_cases
    )
    steps: list[dict[str, Any]] = []
    setup_inputs = normalize_setup_inputs(run_cfg)
    raw_runtime = run_cfg.get("runtime")
    runtime: dict[str, Any] = raw_runtime if isinstance(raw_runtime, dict) else {}
    raw_checks = run_cfg.get("checks")
    checks: dict[str, Any] = raw_checks if isinstance(raw_checks, dict) else {}
    raw_requirements = run_cfg.get("requirements")
    requirements: dict[str, Any] = raw_requirements if isinstance(raw_requirements, dict) else {}

    # 1. Task setup step (when setup command, port, or data_dir is configured)
    if setup_inputs["setup"] or setup_inputs["port"] or setup_inputs["data_dir"]:
        steps.append(
            {
                "id": "setup",
                "kind": "setup",
                "label": "Workspace setup",
                "executor": "setup",
                "command": setup_inputs["setup"] or None,
                "requirement": None,
                "applicable": True,
                "not_applicable_reason": None,
                "invalid_syntax": False,
                "required": True,
                "setup_inputs": setup_inputs,
                "step_inputs": {"kind": "setup", **setup_inputs},
            }
        )

    # 2. Deduplicated union of [checks].full and [checks].required (plus pinned project_required)
    full_cmds = [str(c).strip() for c in (checks.get("full") or []) if isinstance(c, str) and c.strip()]
    req_cmds = [str(c).strip() for c in (checks.get("required") or []) if isinstance(c, str) and c.strip()]
    proj_req_cmds = [str(c).strip() for c in (project_required or []) if isinstance(c, str) and c.strip()]
    required_set = set(req_cmds) | set(proj_req_cmds)
    union_cmds = list(dict.fromkeys([*full_cmds, *req_cmds, *proj_req_cmds]))

    for cmd in union_cmds:
        steps.append(
            {
                "id": _command_step_id("check", cmd),
                "kind": "check",
                "label": cmd,
                "executor": "check_slot",
                "command": cmd,
                "requirement": None,
                "applicable": True,
                "not_applicable_reason": None,
                "invalid_syntax": _split_shell_segments(cmd) is None,
                "required": cmd in required_set,
                "setup_inputs": setup_inputs,
                "step_inputs": {
                    "kind": "check",
                    "command": cmd,
                    "required": cmd in required_set,
                },
            }
        )

    if all_done_manual:
        return steps

    # 3. Task [requirements] (verified by fresh baseline verifier)
    for name in sorted(requirements):
        recipe = str(requirements[name] or "").strip()
        if not recipe:
            continue
        steps.append(
            {
                "id": f"requirement:{_slug(name, max_len=40)}",
                "kind": "requirement",
                "label": f"Requirement: {name}",
                "executor": "verifier",
                "command": None,
                "requirement": name,
                "applicable": True,
                "not_applicable_reason": None,
                "invalid_syntax": False,
                "required": True,
                "setup_inputs": setup_inputs,
                "step_inputs": {
                    "kind": "requirement",
                    "name": name,
                    "recipe": recipe,
                },
            }
        )

    # 4. Runtime readiness (when [runtime].dev or [runtime].url is configured)
    dev_cmd = str(runtime.get("dev") or "").strip()
    url_val = str(runtime.get("url") or "").strip()
    if dev_cmd or url_val:
        steps.append(
            {
                "id": "runtime",
                "kind": "runtime",
                "label": "Runtime readiness",
                "executor": "verifier",
                "command": dev_cmd or None,
                "requirement": None,
                "applicable": True,
                "not_applicable_reason": None,
                "invalid_syntax": False,
                "required": True,
                "setup_inputs": setup_inputs,
                "step_inputs": {
                    "kind": "runtime",
                    "dev": dev_cmd,
                    "url": url_val,
                },
            }
        )

    # 5. Existing project E2E reachability (when [runtime].e2e is configured)
    e2e_cmd = str(runtime.get("e2e") or "").strip()
    if e2e_cmd:
        steps.append(
            {
                "id": "e2e",
                "kind": "e2e",
                "label": "Project E2E readiness",
                "executor": "verifier",
                "command": e2e_cmd,
                "requirement": None,
                "applicable": True,
                "not_applicable_reason": None,
                "invalid_syntax": False,
                "required": True,
                "setup_inputs": setup_inputs,
                "step_inputs": {
                    "kind": "e2e",
                    "e2e": e2e_cmd,
                    "dev": dev_cmd,
                    "url": url_val,
                },
            }
        )

    return steps


def evaluate_baseline(
    baseline: dict[str, Any] | None,
    expected_steps: list[dict[str, Any]],
    *,
    base_sha: str,
    env_fingerprint: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate persisted baseline records against expected steps, current base SHA, and environment."""
    bl: dict[str, Any] = baseline if isinstance(baseline, dict) else {}
    raw_steps = bl.get("steps")
    recorded_steps: dict[str, Any] = raw_steps if isinstance(raw_steps, dict) else {}
    raw_accepted = bl.get("accepted_failures")
    accepted_map: dict[str, Any] = raw_accepted if isinstance(raw_accepted, dict) else {}
    raw_env = bl.get("env")
    env_info: dict[str, Any] = (
        env_fingerprint
        if isinstance(env_fingerprint, dict)
        else (raw_env if isinstance(raw_env, dict) else {})
    )
    env_digest = str(env_info.get("digest") or "")

    evaluated_steps: list[dict[str, Any]] = []
    active_accepted: list[dict[str, Any]] = []
    stale_accepted: list[dict[str, Any]] = []

    expected_ids = {exp["id"] for exp in expected_steps}

    for exp in expected_steps:
        step_id = exp["id"]
        fp = step_scope_fingerprint(
            step_id,
            base_sha=base_sha,
            env_digest=env_digest,
            setup_inputs=exp["setup_inputs"],
            step_inputs=exp["step_inputs"],
        )
        rec = recorded_steps.get(step_id) if isinstance(recorded_steps.get(step_id), dict) else None
        acc = accepted_map.get(step_id) if isinstance(accepted_map.get(step_id), dict) else None

        fresh = bool(
            rec is not None
            and rec.get("scope_fingerprint") == fp
            and rec.get("base_sha") == base_sha
            and rec.get("status") in STEP_STATUSES
        )

        accepted = False
        stale_acc = False
        acceptance_entry: dict[str, Any] | None = None

        if acc is not None:
            if fresh and rec is not None and rec.get("status") in ("failed", "unavailable") and acc.get("scope_fingerprint") == fp and acc.get("base_sha") == base_sha:
                accepted = True
                acceptance_entry = dict(acc)
                active_accepted.append(acceptance_entry)
            else:
                stale_acc = True
                stale_accepted.append({**acc, "stale": True})

        if fresh:
            assert rec is not None
            status = str(rec["status"])
            is_stale = False
            is_pending = status == "pending"
            is_running = status == "running"
            blocking_failure = status in ("failed", "unavailable") and not accepted
            reusable = status in ("passed", "not_applicable") or accepted
            needs_run = status in ("pending", "failed", "unavailable") and not accepted
            fault_category = rec.get("fault_category")
            exit_code = rec.get("exit_code")
            detail = rec.get("detail")
            log_path = rec.get("log_path")
            recorded_at = rec.get("recorded_at")
            na_reason = rec.get("not_applicable_reason") or exp.get("not_applicable_reason")
        elif rec is not None or stale_acc:
            status = "pending"
            is_stale = True
            is_pending = False
            is_running = False
            blocking_failure = False
            reusable = False
            needs_run = True
            fault_category = rec.get("fault_category") if rec else None
            exit_code = rec.get("exit_code") if rec else None
            detail = rec.get("detail") if rec else None
            log_path = rec.get("log_path") if rec else None
            recorded_at = rec.get("recorded_at") if rec else None
            na_reason = exp.get("not_applicable_reason")
        else:
            status = "pending"
            is_stale = False
            is_pending = True
            is_running = False
            blocking_failure = False
            reusable = False
            needs_run = True
            fault_category = None
            exit_code = None
            detail = None
            log_path = None
            recorded_at = None
            na_reason = exp.get("not_applicable_reason")

        evaluated_steps.append(
            {
                "id": step_id,
                "kind": exp["kind"],
                "label": exp["label"],
                "executor": exp["executor"],
                "command": exp["command"],
                "requirement": exp["requirement"],
                "applicable": exp["applicable"],
                "not_applicable_reason": na_reason,
                "invalid_syntax": exp["invalid_syntax"],
                "required": exp["required"],
                "scope_fingerprint": fp,
                "status": status,
                "fresh": fresh,
                "stale": is_stale,
                "pending": is_pending,
                "running": is_running,
                "reusable": reusable,
                "needs_run": needs_run,
                "blocking_failure": blocking_failure,
                "accepted": accepted,
                "acceptance": acceptance_entry,
                "stale_acceptance": stale_acc,
                "fault_category": fault_category,
                "exit_code": exit_code,
                "detail": detail,
                "log_path": log_path,
                "recorded_at": recorded_at,
            }
        )

    # Also track any accepted failures for steps that were removed from run.toml as stale
    for step_id, acc in accepted_map.items():
        if step_id not in expected_ids and isinstance(acc, dict):
            stale_accepted.append({**acc, "stale": True})

    # Compute aggregate baseline status
    has_running = bl.get("status") == "running" or any(s["running"] for s in evaluated_steps)
    has_blocking_failure = any(s["blocking_failure"] for s in evaluated_steps)
    has_stale = any(s["stale"] for s in evaluated_steps)
    has_pending = any(s["pending"] for s in evaluated_steps)
    had_prior_run = bool(recorded_steps or bl.get("base_sha") or bl.get("updated_at"))

    if not expected_steps:
        if (
            bl.get("base_sha") == base_sha
            and (bl.get("env") or {}).get("digest") == env_digest
            and bl.get("status") in ("passed", "passed_with_accepted_failures")
        ):
            aggregate = "passed"
            blocks_approval = False
        elif had_prior_run:
            aggregate = "stale"
            blocks_approval = True
        else:
            aggregate = "pending"
            blocks_approval = True
    elif has_running:
        aggregate = "running"
        blocks_approval = True
    elif has_blocking_failure:
        aggregate = "failed"
        blocks_approval = True
    elif has_stale or (has_pending and had_prior_run):
        aggregate = "stale"
        blocks_approval = True
    elif has_pending:
        aggregate = "pending"
        blocks_approval = True
    elif active_accepted:
        aggregate = "passed_with_accepted_failures"
        blocks_approval = False
    else:
        aggregate = "passed"
        blocks_approval = False

    summary = {
        "total": len(evaluated_steps),
        "passed": sum(1 for s in evaluated_steps if s["fresh"] and s["status"] == "passed"),
        "not_applicable": sum(1 for s in evaluated_steps if s["fresh"] and s["status"] == "not_applicable"),
        "failed": sum(1 for s in evaluated_steps if s["fresh"] and s["status"] == "failed"),
        "unavailable": sum(1 for s in evaluated_steps if s["fresh"] and s["status"] == "unavailable"),
        "accepted": len(active_accepted),
        "pending": sum(1 for s in evaluated_steps if s["pending"]),
        "stale": sum(1 for s in evaluated_steps if s["stale"]),
        "running": sum(1 for s in evaluated_steps if s["running"]),
    }

    return {
        "status": aggregate,
        "blocks_approval": blocks_approval,
        "base_sha": base_sha,
        "recorded_base_sha": bl.get("base_sha"),
        "env": {
            "digest": env_digest,
            "tools": dict(env_info.get("tools") or {}),
            "lockfiles": dict(env_info.get("lockfiles") or {}),
            "probed_tools": bool(env_info.get("probed_tools", False)),
        },
        "steps": evaluated_steps,
        "accepted_failures": active_accepted,
        "stale_accepted_failures": stale_accepted,
        "steps_to_run": [s["id"] for s in evaluated_steps if s["needs_run"]],
        "reusable_steps": [s["id"] for s in evaluated_steps if s["reusable"]],
        "failed_steps": [s["id"] for s in evaluated_steps if s["blocking_failure"]],
        "stale_steps": [s["id"] for s in evaluated_steps if s["stale"]],
        "pending_steps": [s["id"] for s in evaluated_steps if s["pending"]],
        "updated_at": bl.get("updated_at"),
        "repair_attempts": int(bl.get("repair_attempts") or 0),
        "last_error": bl.get("last_error"),
        "summary": summary,
    }
