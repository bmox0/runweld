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
HANDOFF_KINDS = ("herdr", "native", "manual", "local")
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


def validate_executors(executors: dict[str, Any] | None) -> list[str]:
    problems: list[str] = []
    if not isinstance(executors, dict):
        return ["missing [executors] section"]
    for role in EXECUTOR_ROLES:
        cfg = executors.get(role)
        if not isinstance(cfg, dict):
            problems.append(f"missing [executors.{role}]")
            continue
        for key in ("provider", "model"):
            val = cfg.get(key)
            if not isinstance(val, str) or not val.strip() or "\n" in val:
                problems.append(f"missing or invalid executors.{role}.{key}")
        if "effort" in cfg and cfg["effort"] is not None:
            eff = cfg["effort"]
            if not isinstance(eff, str) or not eff.strip() or "\n" in eff:
                problems.append(f"invalid executors.{role}.effort")
    return problems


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
        "created_at": now,
        "stage": stage,
        "status": "active",
        "outcome": None,
        "route": dict(route),
        "run": run_config,
        "build_handoff": None,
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
