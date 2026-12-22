"""Pure baseline preflight planning, per-step fingerprinting, and selective invalidation (Layer 0)."""

from __future__ import annotations

from pathlib import Path
import re
import shlex
import shutil
from typing import Any

from runweld.core.check_scope import PACKAGE_MANAGERS, audit_command, repo_path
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
    "phase_check",
    "requirement",
    "verification",
    "e2e",
)

_SHELL_BUILTINS = frozenset({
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
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_PYTHON_RE = re.compile(r"^python(?:3(?:\.\d+)?)?$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_FILE_EXT_RE = re.compile(r"\.[a-zA-Z0-9]{1,8}$")
_DYNAMIC_RE = re.compile(r"[$`*?~{}]")
_SUBCMD_TOOLS = {
    "ruff": {"check", "format"},
    "biome": {"check", "lint", "format"},
    "go": {"test", "vet", "build"},
    "cargo": {"test", "check", "clippy", "fmt", "build"},
    "vitest": {"run"},
    "jest": {"run"},
    "pytest": set(),
    "uv": {"run"},
    "poetry": {"run"},
}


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


def _strip_env_assignments(words: list[str]) -> list[str]:
    idx = 0
    while idx < len(words) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[idx]):
        idx += 1
    return words[idx:]


def _runner_exists(root: Path, cwd: Path, program: str) -> bool:
    if not program:
        return False
    if program in _SHELL_BUILTINS:
        return True
    if "/" in program:
        resolved = repo_path(root, cwd, program)
        if resolved is not None:
            return resolved.is_file()
        p = Path(program)
        return p.is_absolute() and p.is_file()
    return shutil.which(program) is not None


def _extract_candidate_targets(
    root: Path,
    cwd: Path,
    words: list[str],
    territory: list[str],
) -> tuple[str | None, list[str]]:
    """Inspect a simple command segment for missing runner and repo-relative path targets."""
    words = _strip_env_assignments(words)
    if not words:
        return None, []
    program, *args = words
    if program == "cd":
        return None, []
    if program in {"env", "exec", "command"} and args:
        return _extract_candidate_targets(root, cwd, args, territory)
    if not _runner_exists(root, cwd, program):
        return program, []

    # Unwrap wrapper runners (python3 -m <mod>, uv/poetry run, npx/bunx, shell script)
    rest = list(args)
    if _PYTHON_RE.fullmatch(program) and rest[:1] == ["-m"] and len(rest) >= 2:
        rest = rest[2:]
    elif program in {"uv", "poetry"} and rest[:1] == ["run"]:
        rest = rest[1:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if rest:
            return _extract_candidate_targets(root, cwd, rest, territory)
    elif program in PACKAGE_MANAGERS and rest[:1] == ["exec"]:
        rest = rest[1:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if rest:
            return _extract_candidate_targets(root, cwd, rest, territory)
    elif program in {"npx", "bunx"} and rest:
        if rest[:1] == ["--no-install"]:
            rest = rest[1:]
        if rest:
            # npx/bunx may invoke local node_modules/.bin tools; check args after tool name
            rest = rest[1:]
    elif program in _SHELLS and rest and not rest[0].startswith("-"):
        script = rest[0]
        if not _runner_exists(root, cwd, script) and "/" in script:
            return script, []
        rest = rest[1:]
    elif program in _SUBCMD_TOOLS and rest and rest[0] in _SUBCMD_TOOLS[program]:
        rest = rest[1:]

    territory_set = set(territory)
    targets: list[str] = []
    skip_next = False
    for token in rest:
        if skip_next:
            skip_next = False
            continue
        if token in {"-c", "-e", "-m", "-p", "--project", "--filter", "-C", "--cwd", "--prefix", "--dir"}:
            skip_next = True
            continue
        if token.startswith("-") or _DYNAMIC_RE.search(token):
            continue
        candidate = token.split("::", 1)[0].removesuffix("/...")
        looks_like_path = "/" in candidate or candidate in territory_set or bool(_FILE_EXT_RE.search(candidate))
        if not looks_like_path:
            continue
        resolved = repo_path(root, cwd, candidate)
        if resolved is not None and resolved != root:
            targets.append(resolved.relative_to(root).as_posix())
    return None, targets


def inspect_phase_check_command(
    tree: Path,
    command: str,
    territory: list[str] | None = None,
) -> dict[str, Any]:
    """Classify a `[checks.phases]` command on `base` without executing it.

    Returns:
      - `invalid_syntax`: True if shell quoting/syntax is malformed.
      - `missing_runner`: missing executable/script name if the runner does not exist.
      - `targets`: statically detected repository-relative targets.
      - `missing_targets`: targets that do not yet exist on `tree`.
      - `applicable`: False only when syntax is valid, runner exists, and at least one planned target is missing on `base`.
      - `not_applicable_reason`: human-readable explanation when `applicable` is False.
    """
    root = tree.resolve()
    segments = _split_shell_segments(command)
    if segments is None:
        return {
            "invalid_syntax": True,
            "missing_runner": None,
            "targets": [],
            "missing_targets": [],
            "applicable": True,
            "not_applicable_reason": None,
        }

    audit = audit_command(root, command)
    targets: list[str] = list(audit.get("targets") or [])
    cwd = root
    terr = list(territory or [])

    for seg in segments:
        words = _strip_env_assignments(seg)
        if not words:
            continue
        if words[0] == "cd" and len(words) == 2:
            nxt = repo_path(root, cwd, words[1])
            if nxt is not None and nxt.is_dir():
                cwd = nxt
            continue
        missing_runner, seg_targets = _extract_candidate_targets(root, cwd, words, terr)
        if missing_runner is not None:
            return {
                "invalid_syntax": False,
                "missing_runner": missing_runner,
                "targets": sorted(set(targets)),
                "missing_targets": [],
                "applicable": True,
                "not_applicable_reason": None,
            }
        targets.extend(seg_targets)

    unique_targets = sorted(set(targets))
    missing_targets = [rel for rel in unique_targets if not (root / rel).exists()]
    if missing_targets:
        return {
            "invalid_syntax": False,
            "missing_runner": None,
            "targets": unique_targets,
            "missing_targets": missing_targets,
            "applicable": False,
            "not_applicable_reason": f"Planned target(s) do not exist on base yet: {', '.join(missing_targets)}",
        }

    return {
        "invalid_syntax": False,
        "missing_runner": None,
        "targets": unique_targets,
        "missing_targets": [],
        "applicable": True,
        "not_applicable_reason": None,
    }


def build_baseline_plan(
    tree: Path,
    run_cfg: dict[str, Any],
    phases: list[dict[str, Any]],
    done_cases: list[dict[str, Any]],
    project_required: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build the deterministic ordered list of expected baseline preflight steps."""
    steps: list[dict[str, Any]] = []
    setup_inputs = normalize_setup_inputs(run_cfg)
    raw_runtime = run_cfg.get("runtime")
    runtime: dict[str, Any] = raw_runtime if isinstance(raw_runtime, dict) else {}
    raw_checks = run_cfg.get("checks")
    checks: dict[str, Any] = raw_checks if isinstance(raw_checks, dict) else {}
    raw_requirements = run_cfg.get("requirements")
    requirements: dict[str, Any] = raw_requirements if isinstance(raw_requirements, dict) else {}
    raw_verification = run_cfg.get("verification")
    verification: dict[str, Any] = raw_verification if isinstance(raw_verification, dict) else {}

    # 1. Task setup step (when setup command, port, or data_dir is configured)
    if setup_inputs["setup"] or setup_inputs["port"] or setup_inputs["data_dir"]:
        steps.append(
            {
                "id": "setup",
                "kind": "setup",
                "label": "Workspace setup",
                "executor": "setup",
                "command": setup_inputs["setup"] or None,
                "phase": None,
                "requirement": None,
                "case": None,
                "applicable": True,
                "not_applicable_reason": None,
                "missing_targets": [],
                "missing_runner": None,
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
                "phase": None,
                "requirement": None,
                "case": None,
                "applicable": True,
                "not_applicable_reason": None,
                "missing_targets": [],
                "missing_runner": None,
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

    # 3. Phase-local checks from [checks.phases]
    raw_phase_checks = checks.get("phases")
    phase_checks_map: dict[str, Any] = raw_phase_checks if isinstance(raw_phase_checks, dict) else {}
    phases_by_n = {int(ph["n"]): ph for ph in phases if isinstance(ph, dict) and "n" in ph}
    for n in sorted(phases_by_n):
        ph = phases_by_n[n]
        territory = list(ph.get("territory") or [])
        cmds = phase_checks_map.get(str(n)) or []
        for raw_cmd in cmds:
            if not isinstance(raw_cmd, str) or not raw_cmd.strip():
                continue
            cmd = raw_cmd.strip()
            info = inspect_phase_check_command(tree, cmd, territory=territory)
            steps.append(
                {
                    "id": _command_step_id(f"phase-{n}", cmd),
                    "kind": "phase_check",
                    "label": f"Phase {n}: {cmd}",
                    "executor": "check_slot",
                    "command": cmd,
                    "phase": n,
                    "requirement": None,
                    "case": None,
                    "applicable": info["applicable"],
                    "not_applicable_reason": info["not_applicable_reason"],
                    "missing_targets": info["missing_targets"],
                    "missing_runner": info["missing_runner"],
                    "invalid_syntax": info["invalid_syntax"],
                    "required": True,
                    "setup_inputs": setup_inputs,
                    "step_inputs": {
                        "kind": "phase_check",
                        "phase": n,
                        "command": cmd,
                        "applicable": info["applicable"],
                        "missing_targets": info["missing_targets"],
                        "missing_runner": info["missing_runner"],
                    },
                }
            )

    # 4. Task [requirements] (verified by fresh baseline verifier)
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
                "phase": None,
                "requirement": name,
                "case": None,
                "applicable": True,
                "not_applicable_reason": None,
                "missing_targets": [],
                "missing_runner": None,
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

    # 5. Automated Done [verification] readiness (verified by fresh baseline verifier)
    automated_cases = sorted(
        (int(c["n"]) for c in done_cases if isinstance(c, dict) and not c.get("manual") and "n" in c),
    )
    for case_n in automated_cases:
        scenario = verification.get(str(case_n))
        if not isinstance(scenario, dict):
            continue
        steps.append(
            {
                "id": f"verification:{case_n}",
                "kind": "verification",
                "label": f"Verification readiness: Done #{case_n}",
                "executor": "verifier",
                "command": None,
                "phase": None,
                "requirement": None,
                "case": case_n,
                "applicable": True,
                "not_applicable_reason": None,
                "missing_targets": [],
                "missing_runner": None,
                "invalid_syntax": False,
                "required": True,
                "setup_inputs": setup_inputs,
                "step_inputs": {
                    "kind": "verification",
                    "case": case_n,
                    "scenario": scenario,
                },
            }
        )

    # 6. Existing project E2E reachability (when [runtime].e2e is configured)
    e2e_cmd = str(runtime.get("e2e") or "").strip()
    if e2e_cmd:
        steps.append(
            {
                "id": "e2e",
                "kind": "e2e",
                "label": "Project E2E readiness",
                "executor": "verifier",
                "command": e2e_cmd,
                "phase": None,
                "requirement": None,
                "case": None,
                "applicable": True,
                "not_applicable_reason": None,
                "missing_targets": [],
                "missing_runner": None,
                "invalid_syntax": False,
                "required": True,
                "setup_inputs": setup_inputs,
                "step_inputs": {
                    "kind": "e2e",
                    "e2e": e2e_cmd,
                    "dev": str(runtime.get("dev") or "").strip(),
                    "url": str(runtime.get("url") or "").strip(),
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
                "phase": exp["phase"],
                "requirement": exp["requirement"],
                "case": exp["case"],
                "applicable": exp["applicable"],
                "not_applicable_reason": na_reason,
                "missing_targets": list(exp["missing_targets"]),
                "missing_runner": exp["missing_runner"],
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
