"""Central State Machine and uniform guards (Runweld v9)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from runweld.errors import RunweldError
from runweld.factory.config import load_effective_project_config
from runweld.factory.models import ProjectRef, TaskRef
from runweld.state.schema import STAGES, utc_now
from runweld.state.store import task_worktree_path

_HERDR_HOST_MAP = {
    "antigravity": "agy",
    "agy": "agy",
    "codex": "codex",
    "claude": "claude",
    "claude-code": "claude",
    "gemini": "gemini",
    "opencode": "opencode",
}


def herdr_handoff_commands(
    task_id: str,
    worktree: Path | str,
    brief_path: Path | str,
    herdr_ws: str,
    primary_executor: dict[str, Any],
    *,
    pane: str = "<NEW_PANE>",
    agent_name: str | None = None,
) -> dict[str, str]:
    """Return the complete 4-step Herdr build-session launch commands."""
    provider = str(primary_executor.get("provider") or "").strip().lower()
    model = str(primary_executor.get("model") or "<PRIMARY_MODEL>").strip()
    host = _HERDR_HOST_MAP.get(provider, "<host>")
    agent = agent_name or f"build-{task_id}"
    return {
        "agent_name": agent,
        "tab_create": f'herdr tab create --workspace "{herdr_ws}" --cwd "{worktree}" --label "Build: {task_id}" --no-focus',
        "record": f"runweld task handoff {task_id} --kind herdr --workspace {herdr_ws} --pane {pane} --agent {agent}",
        "agent_start": f"herdr agent start {agent} --kind {host} --pane {pane} -- --model {model}",
        "agent_prompt": (
            f'herdr agent prompt {agent} '
            f'"Read {brief_path} and run \'runweld next {task_id} --details\'. '
            f'Execute build, review, and judge in this tab using the approved executors."'
        ),
    }


def require_build_handoff_in_herdr(task_ref: TaskRef, st: dict[str, Any]) -> None:
    """When running inside a Herdr workspace, enforce recorded build tab handoff and pane ownership."""
    ws = os.environ.get("HERDR_WORKSPACE_ID")
    if not ws:
        return
    tid = st["id"]
    tree = task_worktree_path(task_ref, st)
    handoff = st.get("build_handoff")
    if not handoff:
        raise RunweldError(
            "handoff-required",
            f"herdr workspace `{ws}` detected, but no build session handoff is recorded for `{tid}`",
            (
                f'open a new herdr tab (`herdr tab create --workspace "{ws}" --cwd "{tree}" --label "Build: {tid}" --no-focus`), '
                f"record it via `runweld task handoff {tid} --kind herdr --workspace {ws} --pane <NEW_PANE> --agent build-{tid}`, "
                f"and launch the build agent in that pane; or obtain explicit human approval for same-tab build via "
                f"`runweld task handoff {tid} --kind local --by <Human> --words <Approval> --note \"<reason>\"`"
            ),
        )
    kind = handoff.get("kind")
    if kind != "herdr":
        if not handoff.get("approved_by") or not handoff.get("approval_words"):
            raise RunweldError(
                "handoff-override-unapproved",
                f"build handoff kind `{kind}` lacks explicit human approval (`--by` and `--words`) required inside herdr workspace `{ws}`",
                (
                    f"open a fresh herdr tab and record it via `runweld task handoff {tid} --kind herdr --workspace {ws} --pane <NEW_PANE> --force`, "
                    f"or obtain explicit human approval via `runweld task handoff {tid} --kind {kind} --by <Human> --words <Approval> --note \"<reason>\" --force`"
                ),
            )
        return
    cur_pane = os.environ.get("HERDR_PANE_ID")
    if cur_pane and handoff.get("pane") and cur_pane != handoff["pane"]:
        raise RunweldError(
            "wrong-herdr-pane",
            f"current herdr pane `{cur_pane}` does not match the recorded build pane `{handoff['pane']}` for `{tid}`",
            f"run build/review/judge commands inside herdr pane `{handoff['pane']}` (or replace a dead tab via `runweld task handoff {tid} --kind herdr --workspace {ws} --pane <NEW_PANE> --force`)",
        )


def require_registered(project: ProjectRef) -> dict[str, Any]:
    """Validate that a linked project's factory & project config exist and are complete."""
    if not project.factory.root.is_dir():
        raise RunweldError(
            "missing-factory",
            f"factory directory {project.factory.root} does not exist",
            f"restore {project.factory.root} or update factory registration",
        )
    if not project.checkout.is_dir():
        raise RunweldError(
            "missing-checkout",
            f"project checkout {project.checkout} does not exist",
            f"restore {project.checkout} or re-link with `runweld project link`",
        )
    cfg = load_effective_project_config(project, required=True)
    assert cfg is not None
    return cfg


def require_active_task(state: dict[str, Any]) -> None:
    """Block ALL stage mutations on completed, cancelled, or merged tasks."""
    status = state.get("status")
    if status != "active":
        raise RunweldError(
            "task-closed",
            f"task `{state['id']}` is `{status}` and cannot be modified",
            "start a new task with `runweld task start <id> --goal \"...\"`",
        )


def require_stage(state: dict[str, Any], *allowed: str) -> None:
    """Single centralized stage guard called by every stage mutation handler."""
    require_active_task(state)
    current = state.get("stage")
    if current not in allowed:
        expected = " or ".join(allowed)
        raise RunweldError(
            "wrong-stage",
            f"this command requires stage `{expected}`, but task `{state['id']}` is at stage `{current}`",
            f"run `runweld next {state['id']}` to see what is due now",
        )


def transition(state: dict[str, Any], to_stage: str, *, action: str, detail: str = "") -> None:
    """Move a task cleanly to a validated next stage and append an audit entry."""
    if to_stage not in STAGES:
        raise ValueError(f"invalid stage: {to_stage}")
    prev = state.get("stage")
    state["stage"] = to_stage
    record_history(state, action, detail or f"{prev} -> {to_stage}")


def record_history(state: dict[str, Any], action: str, detail: str = "") -> None:
    state.setdefault("history", []).append(
        {
            "at": utc_now(),
            "action": action,
            "stage": state.get("stage"),
            "detail": detail,
        }
    )


def has_open_questions(bucket: dict[str, Any]) -> list[str]:
    return [q for q in bucket.get("questions", []) if isinstance(q, str) and q.strip()]
