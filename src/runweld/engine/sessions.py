"""Choose compatible provider sessions from a task's attempt history."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from runweld.core.io import atomic_write_json, read_task_text, sha256_json
from runweld.core.models import TaskRef
from runweld.engine.results import attempt_assignment
from runweld.runners.base import RunRequest
from runweld.state import db


_PLANNER_PREP_STAGES = frozenset({"clarify", "prototype", "plan", "spec"})


def _scope_key(stage: str, assignment: str, role: str = "implementer") -> str:
    if role == "planner" and stage in _PLANNER_PREP_STAGES:
        return "planner"
    if role == "implementer":
        if stage == "build":
            if re.fullmatch(r"phase-[1-9][0-9]*", assignment):
                return assignment
            if re.fullmatch(r"round-[1-9][0-9]*", assignment):
                return "fixer"
        if stage == "review" and re.fullmatch(r"fix-c[1-9][0-9]*-[1-9][0-9]*", assignment):
            return "fixer"
    return ""


def session_record(
    st: dict[str, Any], req: RunRequest, *, stage: str, subkey: str, role: str, binary: str,
    assignment: str | None = None,
) -> tuple[dict[str, Any], str, int]:
    repair = re.fullmatch(r"(.+)-repair-([1-9][0-9]*)", subkey) if assignment != subkey else None
    assignment = assignment or (repair[1] if repair else subkey)
    scope = _scope_key(stage, assignment, role) if role in ("implementer", "planner") and not req.read_only else ""
    phase = {}
    if scope.startswith("phase-"):
        phase = next((p for p in (st.get("plan") or {}).get("phases", []) if f"phase-{p['n']}" == scope), {})
        if not phase:
            scope = ""
    perm_payload: dict[str, Any] = {
        "binary": str(Path(binary).resolve()),
        "cwd": str(req.cwd.resolve()),
        "branch": st.get("branch"),
        "base": st.get("base"),
        "read_only": req.read_only,
        "full_access": req.full_access,
        "add_dirs": sorted(req.add_dirs),
        "territory": sorted(phase.get("territory") or []),
        "system_prompt": req.system_prompt,
    }
    if scope == "planner":
        ps = st.get("planner_session") if isinstance(st.get("planner_session"), dict) else {}
        plan_approved = (st.get("plan") or {}).get("approved")
        perm_payload["planner_epoch"] = {
            "handoff_count": int(ps.get("handoff_count") or 0),
            "reset_count": int(ps.get("reset_count") or 0),
            "plan_approved_at": plan_approved.get("at") if isinstance(plan_approved, dict) else None,
        }
    permissions = sha256_json(perm_payload)
    record = {"scope": scope, "permissions": permissions, "grants": sorted(phase.get("grants") or [])}
    return record, assignment, int(repair[2]) if repair else 0


def _record_path(task_ref: TaskRef, attempt_id: int) -> Path:
    return task_ref.task_dir / "logs" / f"attempt-{attempt_id}.session.json"


def save_session_record(task_ref: TaskRef, attempt_id: int, record: dict[str, Any]) -> None:
    atomic_write_json(_record_path(task_ref, attempt_id), record)


def _may_resume(attempt: dict[str, Any], *, repair: int) -> bool:
    if attempt["status"] in {"done", "waiting_human"}:
        return True
    if not repair or attempt["status"] != "failed":
        return False
    try:
        rejected = json.loads(attempt["result_json"])
    except ValueError:
        return False
    return (
        isinstance(rejected, dict) and isinstance(rejected.get("text"), str)
        and isinstance(rejected.get("repair_errors"), list) and bool(rejected["repair_errors"])
    )


def prior_session(
    task_ref: TaskRef,
    req: RunRequest,
    record: dict[str, Any],
    *,
    provider: str,
    stage: str,
    role: str,
    assignment: str,
    repair: int,
    repair_session: str | None,
    cycle_id: int = 1,
) -> str | None:
    if not req.prompt.strip():
        return None
    scope = record["scope"]
    if repair:
        brief_name = assignment if (scope and role != "planner") else ""
        if role == "planner":
            if (task_ref.task_dir / "briefs" / f"brief-{assignment}.md").is_file():
                brief_name = f"brief-{assignment}"
            elif (task_ref.task_dir / "briefs" / f"{assignment}.md").is_file():
                brief_name = assignment
        elif role in {"scout", "prototyper"}:
            if (task_ref.task_dir / "briefs" / f"brief-{assignment}.md").is_file():
                brief_name = f"brief-{assignment}"
        elif role == "reviewer":
            brief_name = f"reviewer-{assignment.removeprefix('review-')}"
        elif role in {"judge", "verifier", "lander"}:
            prefix = {"judge": "judge", "verifier": "verify", "lander": "land"}[role]
            brief_name = f"{prefix}-cycle-{cycle_id}"
        if brief_name:
            try:
                brief = read_task_text(task_ref.task_dir / "briefs" / f"{brief_name}.md", direct=True)
            except (OSError, UnicodeError):
                return None
            if not brief.strip():
                return None
            req.prompt = f"{brief.rstrip()}\n\n{req.prompt}"
        if not scope and (not repair_session or provider == "codex"):
            return None
    elif not scope:
        return None

    previous_key = f"{assignment}-repair-{repair - 1}" if repair > 1 else assignment
    for attempt in reversed(db.list_attempts(task_ref.pk)):
        if attempt["role"] != role:
            continue
        base_subkey = (
            attempt_assignment(attempt)["subkey"] if role == "scout" and attempt["assignment_json"]
            else attempt["subkey"].rsplit("-repair-", 1)[0]
        )
        if repair:
            if attempt["stage"] != stage or base_subkey != assignment:
                continue
            if attempt["subkey"] != previous_key:
                return None
        elif _scope_key(attempt["stage"], base_subkey, attempt["role"]) != scope:
            continue

        # A newer attempt in this scope supersedes older context even if it failed.
        session_id = attempt["session_id"]
        if (
            not _may_resume(attempt, repair=repair) or not session_id
            or (attempt["provider"], attempt["model"], attempt["effort"]) != (provider, req.model or "", req.effort or "")
            or (repair and repair_session and repair_session != session_id)
        ):
            return None
        try:
            previous = json.loads(read_task_text(_record_path(task_ref, attempt["id"]), direct=True))
        except (OSError, ValueError):
            return None
        if (
            isinstance(previous, dict)
            and previous.get("scope") == scope
            and previous.get("permissions") == record["permissions"]
            and isinstance(previous.get("grants"), list)
            and all(grant in record["grants"] for grant in previous["grants"])
        ):
            return session_id
        return None
    return None
