"""Schema constants, validation, and fresh task state factory."""

from __future__ import annotations

import datetime
import re
from typing import Any

from runweld.errors import RunweldError

SCHEMA_VERSION = 9

STAGES = (
    "grill",
    "prototype",
    "spec",
    "plan",
    "build",
    "review",
    "judge",
    "human-gate",
    "finish",
)

TASK_STATUSES = ("active", "completed", "cancelled", "merged")
ROUTE_VALUES = ("ask", "take", "skip")
FINISH_MODES = ("ff-only", "no-ff", "merge-request")
FINDING_KINDS = ("defect", "convention", "observation", "unjudged")
VERIFY_OUTCOMES = ("passed", "failed", "not-reached")
NOTE_CAUSES = (
    "bug",
    "off-plan",
    "proto-mismatch",
    "grill-miss",
    "proto-miss",
    "feel-ui",
    "code-taste",
    "task",
)
EXECUTOR_ROLES = ("primary", "secondary")
NAMED_AGENT_ROLES = ("planner", "implementer", "reviewer", "verifier", "judge", "lander", "manager")
ALL_EXECUTOR_KEYS = (*EXECUTOR_ROLES, *NAMED_AGENT_ROLES)
WORKSPACE_MODES = ("worktree", "branch")
HANDOFF_KINDS = ("native", "manual", "local")
ATTEMPT_STATUSES = ("running", "done", "failed", "stopped", "waiting_human")
MESSAGE_CHANNELS = ("chat", "manager")
MESSAGE_ROLES = ("user", "assistant", "system")
TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DATED_FOLDER_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-([a-z0-9][a-z0-9-]{0,62})$")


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
        if not isinstance(val, str) or not val.strip() or "\n" in val:
            problems.append(f"missing or invalid executors.{role}.{key}")
    if "effort" in cfg and cfg["effort"] is not None:
        eff = cfg["effort"]
        if not isinstance(eff, str) or not eff.strip() or "\n" in eff:
            problems.append(f"invalid executors.{role}.effort")
    return problems


def validate_executors(executors: dict[str, Any] | None) -> list[str]:
    problems: list[str] = []
    if not isinstance(executors, dict):
        return ["missing [executors] section"]
    for role in EXECUTOR_ROLES:
        problems.extend(_validate_single_executor(executors.get(role), role, required=True))
    for role, cfg in executors.items():
        if role in EXECUTOR_ROLES:
            continue
        if role not in NAMED_AGENT_ROLES:
            problems.append(f"unknown executor role {role!r}")
            continue
        if cfg is not None:
            problems.extend(_validate_single_executor(cfg, role, required=False))
    return problems


def resolve_role_executor(
    run_cfg: dict[str, Any],
    role: str,
    *,
    cycle_id: int = 1,
    is_initial_review: bool | None = None,
) -> dict[str, Any]:
    """Resolve effective {provider, model, effort?} for a named role or preset tier."""
    executors = (run_cfg or {}).get("executors") or {}
    if role in EXECUTOR_ROLES:
        base = executors.get(role) or {}
        return {k: v for k, v in base.items() if v is not None}

    if role in ("planner", "judge"):
        default_tier = "primary"
    elif role == "reviewer":
        initial = (cycle_id == 1) if is_initial_review is None else is_initial_review
        default_tier = "primary" if initial else "secondary"
    else:
        default_tier = "secondary"

    base = dict(executors.get(default_tier) or {})
    override = executors.get(role)
    if isinstance(override, dict):
        # If override switches provider without setting model, clear inherited model from the base tier.
        if override.get("provider") and override.get("provider") != base.get("provider") and not override.get("model"):
            base.pop("model", None)
            base.pop("effort", None)
        for key in ("provider", "model", "effort"):
            if key in override and override[key] is not None:
                base[key] = override[key]
    return {k: v for k, v in base.items() if v is not None}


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


def validate_route(route: dict[str, Any] | None) -> dict[str, str]:
    resolved = {"grill": "ask", "prototype": "ask"}
    if route is None:
        return resolved
    if not isinstance(route, dict):
        raise RunweldError("bad-route", "[route] must be a table", "fix [route] in config")
    for k, v in route.items():
        if k not in ("grill", "prototype"):
            raise RunweldError(
                "bad-route",
                f"unknown route stage {k!r} (only grill and prototype are optional)",
                "remove unsupported keys from [route]",
            )
        if v not in ROUTE_VALUES:
            raise RunweldError(
                "bad-route",
                f"invalid route value {v!r} for {k} (expected ask|take|skip)",
                f"set [route].{k} to ask, take, or skip",
            )
        resolved[k] = v
    return resolved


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
    route: dict[str, str],
    workspace: str = "worktree",
    original_branch: str | None = None,
) -> dict[str, Any]:
    """Create the initial state.json document for a brand-new task."""
    now = utc_now()
    # Determine initial stage:
    # - Bugs always start at grill (specifically `grill bug`)
    # - Features skip grill/prototype if route explicitly says "skip"
    if bug:
        stage = "grill"
    elif route["grill"] == "skip":
        stage = "spec" if route["prototype"] == "skip" else "prototype"
    else:
        stage = "grill"

    grill_status = "skipped" if (not bug and route["grill"] == "skip") else "pending"
    proto_status = "skipped" if (bug or route["prototype"] == "skip") else "pending"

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
        "route": dict(route),
        "run": run_config,
        "build_handoff": None,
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
            "grill": {
                "status": grill_status,
                "result": None,
                "questions": [],
                "reason": "skipped by route" if grill_status == "skipped" else None,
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
                "reason": ("bug task" if bug else "skipped by route") if proto_status == "skipped" else None,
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
            "gate_level": "normal",
            "phases": [],
            "done_cases": [],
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
