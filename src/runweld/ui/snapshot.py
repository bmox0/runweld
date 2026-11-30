"""Strictly read-only state and artifact snapshot builder for `runweld ui`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from runweld import __version__
from runweld.engine.next_router import _route_task
from runweld.errors import RunweldError
from runweld.git_ops.verify import current_branch
from runweld.state.schema import STAGES
from runweld.state.store import effective_task_run, list_task_dirs, load_state, sha256_json

ARTIFACT_FILES = (
    ("run_toml", "run.toml"),
    ("spec_md", "spec.md"),
    ("plan_md", "plan.md"),
    ("summary_md", "summary.md"),
    ("guide_md", "guide.md"),
    ("notes_md", "notes.md"),
    ("judge_md", "judge.md"),
)


def _read_optional_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _skipped_stages(st: dict[str, Any]) -> list[str]:
    skipped: list[str] = []
    disc = st.get("discovery") or {}
    if not st.get("bug") and (disc.get("grill") or {}).get("status") == "skipped":
        skipped.append("grill")
    if (disc.get("prototype") or {}).get("status") == "skipped":
        skipped.append("prototype")
    return skipped


def _format_executor(ec: dict[str, Any] | None) -> str:
    if not isinstance(ec, dict):
        return "—"
    parts = [str(ec.get("model") or ec.get("provider") or "—")]
    if ec.get("effort"):
        parts.append(str(ec["effort"]))
    return " · ".join(parts)


def _summarize_task(project: Path, task_id: str, task_dir: Path) -> dict[str, Any]:
    st = load_state(task_dir)
    try:
        routed = _route_task(project, task_dir, st)
        next_actions = routed.get("actions") or []
    except (RunweldError, OSError) as exc:
        code = exc.code if isinstance(exc, RunweldError) else "io-error"
        msg = exc.message if isinstance(exc, RunweldError) else str(exc)
        next_actions = [{"kind": "wait", "summary": f"{code}: {msg}"}]

    ask_actions = [a for a in next_actions if a.get("kind") == "ask"]
    needs_human = st.get("status") == "active" and len(ask_actions) > 0
    first_ask = ask_actions[0] if ask_actions else None

    artifacts = {key: _read_optional_text(task_dir / fname) for key, fname in ARTIFACT_FILES}

    cycles = (st.get("review") or {}).get("cycles") or []
    latest_cycle = cycles[-1] if cycles else None
    verdicts = (st.get("judge") or {}).get("verdicts") or []
    latest_verdict = verdicts[-1] if verdicts else None
    try:
        eff_run, _run_src, _run_drifted = effective_task_run(task_dir, st)
        executors = eff_run.get("executors") or {}
    except RunweldError:
        executors = (st.get("run") or {}).get("executors") or {}

    return {
        "id": task_id,
        "folder": st.get("folder"),
        "goal": st.get("goal", ""),
        "bug": bool(st.get("bug", False)),
        "status": st.get("status", "active"),
        "stage": st.get("stage", "grill"),
        "created_at": st.get("created_at"),
        "branch": st.get("branch", ""),
        "base": (st.get("base") or "")[:12],
        "worktree": str(project / st["worktree"]) if st.get("worktree") else "",
        "port": (st.get("alloc") or {}).get("port"),
        "executors": {
            "primary": _format_executor(executors.get("primary")),
            "secondary": _format_executor(executors.get("secondary")),
        },
        "build_handoff": st.get("build_handoff"),
        "needs_human": needs_human,
        "checkpoint": first_ask.get("checkpoint") if first_ask else None,
        "checkpoint_label": (first_ask.get("checkpoint") or st.get("stage")) if first_ask else None,
        "human_prompt": first_ask.get("summary") if first_ask else None,
        "next_command": first_ask.get("command") if first_ask else (next_actions[0].get("command") if next_actions else None),
        "next_actions": next_actions,
        "skipped_stages": _skipped_stages(st),
        "rounds_count": len(st.get("rounds") or []),
        "outcome": st.get("outcome"),
        "discovery": st.get("discovery") or {},
        "spec": st.get("spec") or {},
        "plan": {
            "status": (st.get("plan") or {}).get("status"),
            "title": (st.get("plan") or {}).get("title"),
            "gate_level": (st.get("plan") or {}).get("gate_level"),
            "revision": (st.get("plan") or {}).get("revision"),
            "phases": (st.get("plan") or {}).get("phases") or [],
            "done_cases": (st.get("plan") or {}).get("done_cases") or [],
            "approved": (st.get("plan") or {}).get("approved"),
        },
        "decisions": st.get("decisions") or [],
        "notes": st.get("notes") or [],
        "review": {
            "cycles_count": len(cycles),
            "latest_cycle": latest_cycle,
        },
        "judge": {
            "verdicts_count": len(verdicts),
            "latest_verdict": latest_verdict,
            "pending_question": (st.get("judge") or {}).get("pending_question"),
            "land": (st.get("judge") or {}).get("land") or {},
        },
        "human_gate": st.get("human_gate") or {},
        "finish": st.get("finish") or {},
        "history": list(reversed(st.get("history") or [])),
        "artifacts": artifacts,
    }


def build_state_snapshot(project: Path) -> tuple[dict[str, Any], str]:
    """Build a strictly read-only JSON snapshot of all tasks in `project` plus its ETag hash."""
    tasks: list[dict[str, Any]] = []
    for tid, tdir in list_task_dirs(project):
        try:
            tasks.append(_summarize_task(project, tid, tdir))
        except RunweldError:
            continue

    # Sort: Waiting on Human first, then Active/Running, then Archive (alphabetical by id inside each)
    def _sort_key(t: dict[str, Any]) -> tuple[int, str]:
        if t["status"] == "active" and t["needs_human"]:
            bucket = 0
        elif t["status"] == "active":
            bucket = 1
        else:
            bucket = 2
        return (bucket, t.get("id", ""))

    tasks.sort(key=_sort_key)

    payload: dict[str, Any] = {
        "version": __version__,
        "project": {
            "name": project.name,
            "path": str(project),
            "branch": current_branch(project) or "detached",
        },
        "stages": list(STAGES),
        "tasks": tasks,
    }
    etag = sha256_json(payload)[:16]
    return payload, etag
