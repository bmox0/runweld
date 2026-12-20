"""Schema constants, validation, and fresh task state factory."""

from __future__ import annotations

import datetime
import re
from typing import Any

from runweld.errors import RunweldError

SCHEMA_VERSION = 9

STAGES = (
    "clarify",
    "prototype",
    "plan",
    "build",
    "review",
    "judge",
    "human-gate",
    "finish",
)

FINISH_MODES = ("ff-only", "no-ff", "merge-request")
FINDING_KINDS = ("defect", "convention", "observation", "unjudged")
VERIFY_OUTCOMES = ("passed", "failed", "not-reached")
NOTE_CAUSES = (
    "bug",
    "off-plan",
    "proto-mismatch",
    "clarify-miss",
    "proto-miss",
    "feel-ui",
    "code-taste",
    "task",
)
DEFAULT_EXECUTOR_KEY = "default"
NAMED_AGENT_ROLES = (
    "scout",
    "planner",
    "prototyper",
    "implementer",
    "reviewer",
    "verifier",
    "judge",
    "lander",
    "reporter",
)
ALL_EXECUTOR_KEYS = (DEFAULT_EXECUTOR_KEY, *NAMED_AGENT_ROLES)
LEGACY_EXECUTOR_KEYS = ("primary", "secondary")
TASK_TIER_KEYS = ("primary", "secondary", "provider", "effort")
WORKSPACE_MODES = ("worktree", "branch")
TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_utc() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def validate_task_id(task_id: str) -> str:
    if not task_id or not TASK_ID_RE.match(task_id):
        raise RunweldError(
            "bad-task-id",
            f"invalid task id {task_id!r} (expected lowercase letters, digits, hyphens)",
            "use a slug like `report-search`",
        )
    return task_id


def require_single_line(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value or "\0" in value:
        raise RunweldError(
            "bad-value",
            f"{field} must be a non-empty single-line string",
            f"pass a non-empty single-line value for {field}",
        )
    return value.strip()


def require_nonempty(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise RunweldError(
            "bad-value",
            f"{field} must be non-empty",
            f"provide a non-empty value for {field}",
        )
    return value.strip()


def validate_owner_comment(value: str) -> None:
    require_nonempty(value, "--owner-comment")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise RunweldError("bad-value", "--owner-comment must contain valid UTF-8 text") from None


def _is_valid_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip()) and "\n" not in val and "\r" not in val and "\0" not in val


def _validate_single_executor(cfg: Any, role: str, *, required: bool) -> list[str]:
    problems: list[str] = []
    if not isinstance(cfg, dict):
        if required:
            problems.append(f"missing [executors.{role}]")
        else:
            problems.append(f"[executors.{role}] must be a table")
        return problems
    for key in ("provider", "model"):
        val = cfg.get(key)
        if val is None and not required:
            continue
        if not _is_valid_nonempty_str(val):
            problems.append(f"missing or invalid executors.{role}.{key}")
    if "effort" in cfg and cfg["effort"] is not None:
        if not _is_valid_nonempty_str(cfg["effort"]) and not (
            role != DEFAULT_EXECUTOR_KEY and cfg["effort"] is False
        ):
            problems.append(f"invalid executors.{role}.effort")
    return problems


def is_legacy_executors(executors: Any) -> bool:
    """Return True when an executors table uses historical primary/secondary keys without `default`."""
    return (
        isinstance(executors, dict)
        and DEFAULT_EXECUTOR_KEY not in executors
        and any(k in executors for k in LEGACY_EXECUTOR_KEYS)
    )


def _resolve_without_legacy(executors: dict[str, Any], role: str) -> dict[str, Any]:
    raw_default = executors.get(DEFAULT_EXECUTOR_KEY)
    base = dict(raw_default) if isinstance(raw_default, dict) else {}
    return _resolve_executor_override(base, executors.get(role))


def _resolve_executor_override(base: dict[str, Any], override: Any) -> dict[str, Any]:
    if isinstance(override, dict):
        if override.get("provider") and override.get("provider") != base.get("provider"):
            if not override.get("model"):
                base.pop("model", None)
            if "effort" not in override or override["effort"] is None:
                base.pop("effort", None)
        for key in ("provider", "model", "effort"):
            if key in override and override[key] is not None:
                base[key] = override[key]
        if override.get("effort") is False:
            base.pop("effort", None)
    return {k: v for k, v in base.items() if v is not None}


def validate_executors(executors: dict[str, Any] | None) -> list[str]:
    problems: list[str] = []
    if not isinstance(executors, dict):
        return ["missing [executors] section"]

    has_legacy = False
    for role, cfg in executors.items():
        if role in LEGACY_EXECUTOR_KEYS:
            has_legacy = True
            problems.append(
                f"legacy executor key {role!r} is no longer supported — "
                "migrate to [executors.default] and explicit [executors.<role>] tables"
            )
            continue
        if role == DEFAULT_EXECUTOR_KEY:
            if cfg is not None:
                problems.extend(_validate_single_executor(cfg, DEFAULT_EXECUTOR_KEY, required=True))
            continue
        if role not in NAMED_AGENT_ROLES:
            problems.append(
                f"unknown executor role {role!r} (valid keys: {', '.join(ALL_EXECUTOR_KEYS)})"
            )
            continue
        if cfg is not None:
            problems.extend(_validate_single_executor(cfg, role, required=False))

    if has_legacy:
        return problems

    default_cfg = executors.get(DEFAULT_EXECUTOR_KEY)
    has_default = isinstance(default_cfg, dict)
    default_prov = default_cfg.get("provider") if has_default else None

    missing_roles: list[str] = []
    for role in NAMED_AGENT_ROLES:
        override = executors.get(role)
        if override is not None and not isinstance(override, dict):
            continue
        if (
            has_default
            and isinstance(override, dict)
            and override.get("provider")
            and override.get("provider") != default_prov
            and not override.get("model")
        ):
            problems.append(
                f"executors.{role} overrides provider to {override['provider']!r} without setting model"
            )
            continue
        resolved = _resolve_without_legacy(executors, role)
        prov_ok = _is_valid_nonempty_str(resolved.get("provider"))
        model_ok = _is_valid_nonempty_str(resolved.get("model"))
        if not prov_ok or not model_ok:
            if not has_default:
                missing_roles.append(role)
                if isinstance(override, dict):
                    if not prov_ok and "provider" not in override:
                        problems.append(f"missing executors.{role}.provider")
                    if not model_ok and "model" not in override:
                        problems.append(f"missing executors.{role}.model")

    if not has_default and missing_roles:
        if len(missing_roles) == len(NAMED_AGENT_ROLES) and not any(
            isinstance(executors.get(r), dict) for r in NAMED_AGENT_ROLES
        ):
            problems.append(
                "missing [executors.default] (configure [executors.default] or explicit provider/model for every role)"
            )
        else:
            unconfigured = [r for r in missing_roles if not isinstance(executors.get(r), dict)]
            if unconfigured:
                problems.append(
                    f"missing [executors.default] or explicit executor table(s) for role(s): {', '.join(unconfigured)}"
                )
    return problems


def validate_run_executors(run_cfg: dict[str, Any]) -> list[str]:
    if "tiers" not in run_cfg:
        return validate_executors(run_cfg.get("executors"))

    tiers = run_cfg["tiers"]
    if not isinstance(tiers, dict):
        return ["[tiers] must be a table"]
    problems = [
        f"missing or invalid tiers.{key}"
        for key in TASK_TIER_KEYS
        if (key != "effort" or key in tiers) and not _is_valid_nonempty_str(tiers.get(key))
    ]
    problems.extend(f"unknown tiers key {key!r}" for key in tiers if key not in TASK_TIER_KEYS)
    if run_cfg.get("profile"):
        problems.append("[tiers] cannot be combined with a profile")
    exceptions = run_cfg.get("executors", {})
    if not isinstance(exceptions, dict):
        return [*problems, "[executors] must be a table"]
    if DEFAULT_EXECUTOR_KEY in exceptions:
        problems.append("[tiers] replaces [executors.default]")
    problems.extend(
        f"unknown executor field executors.{role}.{key} (valid fields: provider, model, effort)"
        for role, cfg in exceptions.items()
        if role in NAMED_AGENT_ROLES and isinstance(cfg, dict)
        for key in cfg
        if key not in ("provider", "model", "effort")
    )
    if problems:
        return problems

    # Both tiers have the same provider and complete model IDs, so one base can validate every exception.
    base = {"provider": tiers["provider"], "model": tiers["primary"]}
    return validate_executors({DEFAULT_EXECUTOR_KEY: base, **exceptions})


def resolve_executor_assignment(
    run_cfg: dict[str, Any], role: str, *, reviewer_scope: str = "full",
) -> dict[str, Any]:
    """Resolve executor settings with the tier and explicit override, if any."""
    if reviewer_scope not in ("full", "delta"):
        raise ValueError(f"unknown reviewer scope {reviewer_scope!r}")
    executors = (run_cfg or {}).get("executors") or {}
    tiers = (run_cfg or {}).get("tiers")
    tier = None
    raw_default = executors.get(DEFAULT_EXECUTOR_KEY)
    if tiers and role in NAMED_AGENT_ROLES:
        primary = role in ("planner", "judge") or (role == "reviewer" and reviewer_scope == "full")
        tier = "primary" if primary else "secondary"
        base = {"provider": tiers["provider"], "model": tiers[tier], "effort": tiers.get("effort")}
    elif isinstance(raw_default, dict) and raw_default:
        base = dict(raw_default)
    elif role != DEFAULT_EXECUTOR_KEY and is_legacy_executors(executors):
        legacy_tier = "primary" if role in ("planner", "judge") else "secondary"
        base = dict(executors.get(legacy_tier) or executors.get("primary") or executors.get("secondary") or {})
    else:
        base = {}

    override = executors.get(role) if role != DEFAULT_EXECUTOR_KEY else None
    return {
        **_resolve_executor_override(base, override),
        "role": role,
        "scope": reviewer_scope if tier and role == "reviewer" else None,
        "tier": tier,
        "override": bool(override),
    }


def resolve_role_executor(
    run_cfg: dict[str, Any], role: str, *, reviewer_scope: str = "full",
) -> dict[str, Any]:
    """Resolve executor settings for existing callers, with Full as the Reviewer default."""
    assignment = resolve_executor_assignment(run_cfg, role, reviewer_scope=reviewer_scope)
    return {key: val for key, val in assignment.items() if key not in ("role", "scope", "tier", "override")}


def task_tier_assignments(run_cfg: dict[str, Any]) -> list[dict[str, Any]]:
    if not run_cfg.get("tiers"):
        return []
    rows = []
    for role in NAMED_AGENT_ROLES:
        rows.append(resolve_executor_assignment(run_cfg, role))
        if role == "reviewer":
            rows.append(resolve_executor_assignment(run_cfg, role, reviewer_scope="delta"))
    return rows


def format_tier_assignment(assignment: dict[str, Any]) -> str:
    label = assignment["role"].capitalize()
    if assignment["scope"]:
        label += f" {assignment['scope'].capitalize()}"
    effort = f" ({assignment['effort']})" if assignment.get("effort") else ""
    override = " · override" if assignment["override"] else ""
    return f"{label} [{assignment['tier'].capitalize()}] — {assignment['model']}{effort}{override} · {assignment['provider']}"


def validate_workspace_mode(value: Any) -> str:
    if value is None:
        return "worktree"
    if not isinstance(value, str) or value not in WORKSPACE_MODES:
        raise RunweldError(
            "bad-workspace-mode",
            f"invalid workspace mode {value!r} (expected worktree|branch)",
            "set workspace to `worktree` or `branch`",
        )
    return value


def validate_env_files(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise RunweldError(
            "bad-env-files",
            "[runtime].env_files must be a list of relative file paths",
            "example: env_files = [\".env\", \".env.local\"]",
        )
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or "\n" in item or "\0" in item:
            raise RunweldError("bad-env-files", f"invalid env_files entry: {item!r}")
        rel = item.strip().replace("\\", "/")
        if rel.startswith("/") or ".." in rel.split("/"):
            raise RunweldError(
                "bad-env-files",
                f"env_files path must be relative inside the repository: {item!r}",
                "use paths like `.env` or `apps/web/.env.local`",
            )
        if rel not in cleaned:
            cleaned.append(rel)
    return cleaned


def initial_task_state(
    *,
    task_id: str,
    folder: str,
    goal: str,
    bug: bool,
    branch: str,
    base: str,
    worktree: str,
    run_config: dict[str, Any],
    workspace: str = "worktree",
    original_branch: str | None = None,
) -> dict[str, Any]:
    """Create the initial task state document stored in SQLite for a brand-new task."""
    now = utc_now()
    stage = "clarify"
    clarify_status = "pending"
    proto_status = "skipped" if bug else "pending"

    return {
        "schema_version": SCHEMA_VERSION,
        "id": task_id,
        "folder": folder,
        "goal": goal,
        "bug": bug,
        "branch": branch,
        "base": base,
        "worktree": worktree,
        "workspace": validate_workspace_mode(workspace),
        "original_branch": original_branch,
        "created_at": now,
        "stage": stage,
        "status": "active",
        "outcome": None,
        "run": run_config,
        "build_blocker": None,
        "planner_session": {
            "stage": None,
            "session_id": "",
            "handoff_cursor_msg_id": 0,
            "handoff_count": 0,
        },
        "alloc": {
            "port": None,
            "data_dir": None,
            "setup_done": False,
            "setup_files": [],
            "managed_files": [],
        },
        "discovery": {
            "clarify": {
                "status": clarify_status,
                "result": None,
                "questions": [],
                "reason": None,
            },
            "bug": {
                "status": "pending" if bug else "not-applicable",
                "result": None,
                "questions": [],
                "command": None,
                "artifact": None,
            },
            "prototype": {
                "status": proto_status,
                "result": None,
                "questions": [],
                "artifact": None,
                "reason": "bug task" if bug else None,
            },
        },
        "spec": {
            "status": "pending",
            "none": False,
            "none_reason": None,
            "checked_digest": None,
            "approved": None,
            "applied_commit": None,
        },
        "plan": {
            "status": "pending",
            "compiled_digest": None,
            "revision": None,
            "title": None,
            "phases": [],
            "done_cases": [],
            "questions": [],
            "qa": [],
            "ready_for_approval": None,
            "imported": None,
            "revisions": [],
            "approved": None,
        },
        "decisions": [],
        "notes": [],
        "rounds": [],
        "review": {
            "cycles": [],
        },
        "judge": {
            "verdicts": [],
            "pending_question": None,
            "judge_rounds_streak": 0,
            "auto_rounds_extra": 0,
            "land": {
                "backups": [],
                "verified": None,
                "stops": [],
            },
        },
        "human_gate": {
            "page": None,
            "acceptance": None,
        },
        "finish": {
            "request_url": None,
            "merged_at": None,
            "cleanup_pending": [],
        },
        "history": [
            {"at": now, "action": "task.start", "stage": stage, "detail": goal},
        ],
    }
