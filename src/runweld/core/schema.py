"""Schema constants, validation, and fresh task state factory."""

from __future__ import annotations

import datetime
import re
from typing import Any

from runweld.core.models import SLUG_RE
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
FINDING_SEVERITIES = ("critical", "major", "minor", "improvement")
DEFAULT_FINDING_SEVERITY: dict[str, str] = {
    "defect": "major",
    "convention": "major",
    "observation": "improvement",
    "unjudged": "minor",
}
REVIEWER_SCOPES = ("full", "delta")


def default_finding_severity(kind: str) -> str:
    """Return the default severity tier for a finding kind when omitted."""
    return DEFAULT_FINDING_SEVERITY.get(kind, "major")


REVIEW_COVERAGE_STATUSES = (
    "verified",
    "missing",
    "deferred_to_verifier",
    "deferred_to_human",
    "unverified",
)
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
TASK_TIER_KEYS = ("primary", "secondary")
EXECUTOR_FIELDS = ("provider", "model", "effort")
WORKSPACE_MODES = ("worktree", "branch")
TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
MAX_TASK_TITLE_CHARS = 100
_TITLE_PREFIX_RE = re.compile(r"^(?:#+\s+|[-*•]\s+|\d+[.)]\s+)")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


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


def validate_task_title(value: Any, *, field: str = "--title") -> str:
    """Validate a short single-line task title (1..100 characters, no newlines or NUL bytes)."""
    if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value or "\0" in value:
        raise RunweldError(
            "bad-title",
            f"{field} must be a non-empty single-line string of at most {MAX_TASK_TITLE_CHARS} characters",
            f"pass a single-line title of at most {MAX_TASK_TITLE_CHARS} characters",
        )
    cleaned = value.strip()
    if len(cleaned) > MAX_TASK_TITLE_CHARS:
        raise RunweldError(
            "bad-title",
            f"{field} must be at most {MAX_TASK_TITLE_CHARS} characters (got {len(cleaned)})",
            f"shorten the title to {MAX_TASK_TITLE_CHARS} characters or fewer",
        )
    return cleaned


def _bound_derived_title(text: str) -> str:
    if len(text) <= MAX_TASK_TITLE_CHARS:
        return text
    first_sentence = _SENTENCE_SPLIT_RE.split(text, maxsplit=1)[0].strip()
    if first_sentence and len(first_sentence) <= MAX_TASK_TITLE_CHARS:
        return first_sentence
    limit = MAX_TASK_TITLE_CHARS - 1
    head = text[:limit]
    cut = head.rfind(" ")
    if cut >= limit // 2:
        head = head[:cut]
    cleaned = head.rstrip(" ,;:-")
    if not cleaned:
        cleaned = text[:limit]
    return f"{cleaned}…"


def derive_task_title(goal: Any, *, fallback: str = "") -> str:
    """Deterministically derive a short single-line title (<= 100 chars) from a goal."""
    candidates = [goal, fallback, "Untitled task"]
    for raw in candidates:
        if not isinstance(raw, str):
            continue
        sanitized = raw.replace("\0", "")
        for raw_line in sanitized.splitlines():
            line = " ".join(raw_line.split()).strip()
            if not line:
                continue
            line = _TITLE_PREFIX_RE.sub("", line).strip()
            if not line:
                continue
            return _bound_derived_title(line)
    return "Untitled task"


def effective_task_title(st: dict[str, Any] | None) -> str:
    """Return the task's validated short title, deriving deterministically from `goal` for legacy tasks."""
    if not isinstance(st, dict):
        return "Untitled task"
    raw_title = st.get("title")
    if (
        isinstance(raw_title, str)
        and raw_title.strip()
        and "\n" not in raw_title
        and "\r" not in raw_title
        and "\0" not in raw_title
        and len(raw_title.strip()) <= MAX_TASK_TITLE_CHARS
    ):
        return raw_title.strip()
    fallback = str(st.get("id") or "Untitled task")
    return derive_task_title(raw_title if isinstance(raw_title, str) and raw_title.strip() else st.get("goal"), fallback=fallback)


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


def _validate_single_executor(cfg: Any, section: str, *, required: bool) -> list[str]:
    if not isinstance(cfg, dict):
        return [f"[{section}] must be a table"]
    problems = [f"unknown executor field {section}.{key}" for key in cfg if key not in EXECUTOR_FIELDS]
    for key in ("provider", "model"):
        if (required or key in cfg) and not _is_valid_nonempty_str(cfg.get(key)):
            problems.append(f"missing or invalid {section}.{key}")
    if "effort" in cfg and not _is_valid_nonempty_str(cfg["effort"]):
        if required or cfg["effort"] is not False:
            problems.append(f"invalid {section}.effort")
    return problems


def validate_executor_pair(tiers: Any, *, section: str = "tiers") -> list[str]:
    if not isinstance(tiers, dict):
        return [f"[{section}] must be a table"]
    problems = [f"unknown executor group {section}.{key}" for key in tiers if key not in TASK_TIER_KEYS]
    for tier in TASK_TIER_KEYS:
        if tier not in tiers:
            problems.append(f"missing [{section}.{tier}]")
        else:
            problems.extend(_validate_single_executor(tiers[tier], f"{section}.{tier}", required=True))
    return problems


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


def validate_executors(executors: Any) -> list[str]:
    """Validate the structure of named role exceptions."""
    if not isinstance(executors, dict):
        return ["[executors] must be a table"]
    problems: list[str] = []
    for role, cfg in executors.items():
        if role not in NAMED_AGENT_ROLES:
            problems.append(f"unknown executor role {role!r} (valid keys: {', '.join(NAMED_AGENT_ROLES)})")
        else:
            problems.extend(_validate_single_executor(cfg, f"executors.{role}", required=False))
    return problems


def _tier_for_role(role: str, reviewer_scope: str = "full") -> str:
    primary = role in ("planner", "judge") or (role == "reviewer" and reviewer_scope == "full")
    return "primary" if primary else "secondary"


def validate_run_executors(run_cfg: dict[str, Any], *, allow_pending: bool = False) -> list[str]:
    exceptions = run_cfg.get("executors", {})
    problems = validate_executors(exceptions)
    problems.extend(f"unexpected {key!r} in task configuration" for key in ("profiles", "default_profile") if key in run_cfg)
    if "profile" in run_cfg:
        profile = run_cfg["profile"]
        if not isinstance(profile, str) or not SLUG_RE.fullmatch(profile):
            problems.append("invalid profile (expected lowercase slug string)")
    if "tiers" not in run_cfg:
        if not allow_pending or "profile" in run_cfg:
            problems.append("missing executor selection ([tiers.primary] and [tiers.secondary])")
        return problems

    tiers = run_cfg["tiers"]
    problems.extend(validate_executor_pair(tiers))
    if problems:
        return problems

    for role, exception in exceptions.items():
        provider = exception.get("provider")
        if not provider or "model" in exception:
            continue
        inherited = TASK_TIER_KEYS if role == "reviewer" else (_tier_for_role(role),)
        if any(tiers[tier]["provider"] != provider for tier in inherited):
            problems.append(f"executors.{role} overrides provider to {provider!r} without setting model")
    return problems


def resolve_executor_assignment(
    run_cfg: dict[str, Any], role: str, *, reviewer_scope: str = "full",
) -> dict[str, Any]:
    """Resolve executor settings with the tier and explicit override, if any."""
    if reviewer_scope not in ("full", "delta"):
        raise ValueError(f"unknown reviewer scope {reviewer_scope!r}")
    tiers = (run_cfg or {}).get("tiers")
    tier = _tier_for_role(role, reviewer_scope) if isinstance(tiers, dict) and tiers and role in NAMED_AGENT_ROLES else None
    override = (run_cfg.get("executors") or {}).get(role) if tier else None
    base = dict(tiers[tier]) if (tier and isinstance(tiers, dict)) else {}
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
    title: str | None = None,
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
    resolved_title = (
        validate_task_title(title, field="--title")
        if title is not None
        else derive_task_title(goal, fallback=task_id)
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "id": task_id,
        "folder": folder,
        "title": resolved_title,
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
            "baseline": None,
            "revisions": [],
            "approved": None,
        },
        "decisions": [],
        "notes": [],
        "rounds": [],
        "review": {
            "cycles": [],
            "deviations": [],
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
