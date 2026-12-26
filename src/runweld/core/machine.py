"""Pure task state-machine guards, stage transitions, and discovery question helpers."""

from __future__ import annotations

import re
from typing import Any

from runweld.core.schema import STAGES, utc_now
from runweld.errors import RunweldError

_ROUND_STAGE_RE = re.compile(r"^round-([1-9]\d*)$")
_REPAIR_SUFFIX_RE = re.compile(r"-repair-\d+$", re.I)
_SUBKEY_ROUND_RE = re.compile(r"^round-([1-9]\d*)$", re.I)
_SUBKEY_CYCLE_PATTERNS = (
    re.compile(r"^check-v\d+-(\d+)-", re.I),
    re.compile(r"^(?:review|verify|judge|land)-(?:cycle-|c)(\d+)(?:-|$)", re.I),
    re.compile(r"^fix-c(\d+)-\d+$", re.I),
)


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


def question_text(item: Any) -> str:
    """Return the question string from either a structured question dict or a plain value."""
    if isinstance(item, dict):
        raw = item.get("question")
        return raw if isinstance(raw, str) else ("" if raw is None else str(raw))
    if item is None:
        return ""
    return item if isinstance(item, str) else str(item)


def has_open_questions(bucket: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for item in bucket.get("questions", []) or []:
        if isinstance(item, (str, dict)):
            txt = question_text(item).strip()
            if txt:
                out.append(txt)
    return out


def _is_valid_pos_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _valid_rounds(rounds: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    if not isinstance(rounds, list):
        return []
    return [r for r in rounds if isinstance(r, dict) and _is_valid_pos_int(r.get("n"))]


def cycle_round_number(
    cycle: dict[str, Any] | None,
    rounds: list[dict[str, Any]] | None = None,
) -> int | None:
    """Resolve the feedback round number `N >= 1` associated with a review cycle, or None for initial Cycle 1."""
    if not isinstance(cycle, dict):
        return None
    raw_round = cycle.get("round")
    if isinstance(raw_round, int) and _is_valid_pos_int(raw_round):
        return int(raw_round)
    if "round" in cycle and raw_round is None:
        return None
    cid = cycle.get("id")
    if isinstance(cid, int) and _is_valid_pos_int(cid) and int(cid) > 1:
        target_n = int(cid) - 1
        if any(r["n"] == target_n for r in _valid_rounds(rounds)):
            return target_n
    return None


def active_round_number(state: dict[str, Any]) -> int | None:
    """Return the active feedback round number `N >= 1` for a task state, or None when not executing a round."""
    if not isinstance(state, dict):
        return None
    rounds = _valid_rounds(state.get("rounds"))
    if not rounds:
        return None
    stage = state.get("stage")
    if stage == "build":
        open_ns = [r["n"] for r in rounds if r.get("status") in ("open", "in progress")]
        return max(open_ns) if open_ns else None
    if stage in ("review", "judge"):
        cycles = (state.get("review") or {}).get("cycles") or []
        if isinstance(cycles, list) and cycles:
            rn = cycle_round_number(cycles[-1], rounds)
            if rn is not None and any(r["n"] == rn for r in rounds):
                return rn
        return None
    return None


def display_stage_for_state(state: dict[str, Any]) -> str:
    """Return the UI/observability display stage (`round-N` during active rounds, else canonical stage)."""
    rn = active_round_number(state)
    if rn is not None:
        return f"round-{rn}"
    stage = state.get("stage") if isinstance(state, dict) else None
    if stage == "spec":
        return "plan"
    return str(stage or "clarify")


def display_stages_for_state(state: dict[str, Any]) -> list[str]:
    """Return the ordered stage IDs for a task, inserting `round-N` dynamically after `build` when rounds exist."""
    stages: list[str] = list(STAGES)
    rounds = _valid_rounds(state.get("rounds") if isinstance(state, dict) else None)
    if not rounds:
        return stages
    round_nums = sorted({r["n"] for r in rounds})
    insert_at = stages.index("build") + 1
    return [*stages[:insert_at], *(f"round-{n}" for n in round_nums), *stages[insert_at:]]


def display_stage_label(stage_id: str) -> str:
    """Format a display stage ID for human/terminal display (`round-N` -> `Round N`)."""
    raw = str(stage_id or "")
    match = _ROUND_STAGE_RE.match(raw)
    if match:
        return f"Round {match.group(1)}"
    return raw


def attempt_round_number(
    attempt: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    cycle_to_round: dict[int, int] | None = None,
) -> int | None:
    """Resolve the feedback round number `N >= 1` for an attempt/worker record, or None for initial pipeline work."""
    if not isinstance(attempt, dict):
        return None
    raw_subkey = str(attempt.get("subkey") or "").strip()
    if not raw_subkey:
        return None
    base_subkey = _REPAIR_SUFFIX_RE.sub("", raw_subkey)
    rm = _SUBKEY_ROUND_RE.match(base_subkey)
    if rm:
        return int(rm.group(1))
    cycle_id: int | None = None
    for pat in _SUBKEY_CYCLE_PATTERNS:
        cm = pat.match(base_subkey)
        if cm:
            cycle_id = int(cm.group(1))
            break
    if cycle_id is None:
        return None

    known_cycle_ids: set[int] = set()
    rounds = _valid_rounds(state.get("rounds") if isinstance(state, dict) else None)
    if cycle_to_round is not None:
        mapping = cycle_to_round
    elif isinstance(state, dict):
        mapping = {}
        cycles = (state.get("review") or {}).get("cycles") or []
        if isinstance(cycles, list):
            for cyc in cycles:
                if isinstance(cyc, dict) and _is_valid_pos_int(cyc.get("id")):
                    cid = int(cyc["id"])
                    known_cycle_ids.add(cid)
                    rn = cycle_round_number(cyc, rounds)
                    if rn is not None:
                        mapping[cid] = rn
    else:
        mapping = {}

    if cycle_id in mapping:
        return mapping[cycle_id]
    if (
        cycle_id > 1
        and cycle_id not in known_cycle_ids
        and any(r["n"] == cycle_id - 1 for r in rounds)
    ):
        return cycle_id - 1
    return None
