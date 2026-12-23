"""Approved Done scenarios and revision-bound step evidence."""

from __future__ import annotations

from collections import Counter
from hashlib import sha256
from pathlib import Path
import re
from typing import Any

from runweld.core.io import read_direct_bytes_bounded
from runweld.core.schema import VERIFY_OUTCOMES
from runweld.errors import RunweldError

_TEXT_FIELDS = ("setup", "action", "expected", "cleanup")
_LIST_FIELDS = ("interactions", "needs", "mocks")
_PLACEHOLDER = re.compile(r"(?:todo|tbd|placeholder|none|n/?a|<[^>]*>|\.{3}|…)[.!]?", re.I)
_FAILURE = re.compile(
    r'(?m)^\s*(?:ok\s+\d+\.[^\n]*? — )?FAILED\b'
    r'|^\s*(?:[A-Za-z]+Error|Exception|scenario error outside a step):'
    r'|"(?:status|outcome|result)"\s*:\s*"(?:FAILED|failed)"'
)
_UNAVAILABLE = re.compile(r'(?m)^\s*NOT REACHED\b|"(?:status|outcome|result)"\s*:\s*"not-reached"')


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def concrete_instructions(value: Any) -> bool:
    return _text(value) and _PLACEHOLDER.fullmatch(value.strip()) is None


def duplicate_done_problems(done_cases: list[dict[str, Any]]) -> list[str]:
    return [f"duplicate Done number {n}" for n, count in Counter(c["n"] for c in done_cases).items() if count > 1]


def verification_problems(run_cfg: dict[str, Any], done_cases: list[dict[str, Any]]) -> list[str]:
    """List gaps in the approved run contract for automated Done cases."""
    scenarios = run_cfg.get("verification", {})
    if not isinstance(scenarios, dict):
        return ["[verification] must be a table"]
    case_ids = {str(c["n"]) for c in done_cases if not c["manual"]}
    requirements = run_cfg.get("requirements") or {}
    problems = duplicate_done_problems(done_cases)
    for case_id in sorted(case_ids, key=int):
        path = f'verification."{case_id}"'
        scenario = scenarios.get(case_id)
        if not isinstance(scenario, dict):
            problems.append(f"[{path}] is required for automated Done #{case_id}")
            continue
        for field in _TEXT_FIELDS:
            if not concrete_instructions(scenario.get(field)):
                problems.append(f"{path}.{field} needs a concrete description")
        for field in _LIST_FIELDS:
            values = scenario.get(field)
            if not isinstance(values, list) or not all(map(concrete_instructions, values)):
                problems.append(f"{path}.{field} must be an explicit list of concrete, nonempty strings")
            elif field in ("needs", "mocks") and len(values) != len(set(values)):
                problems.append(f"{path}.{field} contains duplicate entries")
            elif field == "needs":
                for name in values:
                    if not isinstance(requirements, dict) or not _text(requirements.get(name)):
                        problems.append(f"{path}.needs references undeclared task requirement {name!r}")
        for field in sorted(scenario.keys() - set(_TEXT_FIELDS) - set(_LIST_FIELDS)):
            problems.append(f"{path}.{field} is unknown")
    for case_id in sorted(scenarios.keys() - case_ids):
        problems.append(f'verification."{case_id}" has no automated Done case')
    return problems


def scenario_steps(scenario: dict[str, Any]) -> dict[str, str]:
    return {
        "setup": scenario["setup"],
        "action": scenario["action"],
        **{f"interaction-{i}": text for i, text in enumerate(scenario["interactions"], start=1)},
        "expected": scenario["expected"],
        "cleanup": scenario["cleanup"],
    }


def normalize_steps(
    raw: Any,
    scenario: dict[str, Any],
    artifacts: Path,
    *,
    secrets: tuple[str, ...] = (),
    prior_captures: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Validate the full ordered scenario and derive step outcomes from its evidence."""
    expected = list(scenario_steps(scenario))
    if not isinstance(raw, list) or not all(isinstance(s, dict) for s in raw):
        raise RunweldError("bad-steps", "steps must be an ordered list of outcome objects")
    if [s.get("step") for s in raw] != expected:
        raise RunweldError("bad-steps", f"steps must appear exactly once in order: {', '.join(expected)}")
    steps = []
    captures = set()
    evidence_details: dict[str, set[str]] = {}
    for step, item in zip(expected, raw, strict=True):
        outcome, capture, detail, mock = (item.get(f) for f in ("outcome", "capture", "detail", "mock"))
        if item.keys() - {"step", "outcome", "capture", "detail", "mock", "sha256"}:
            raise RunweldError("bad-steps", f"{step}: unrecognized outcome fields")
        if outcome not in VERIFY_OUTCOMES:
            raise RunweldError("bad-steps", f"{step}: outcome must be passed, failed, or not-reached")
        if detail is not None and not _text(detail):
            raise RunweldError("bad-steps", f"{step}: detail must be nonempty text when provided")
        if mock is not None and mock not in scenario["mocks"]:
            raise RunweldError("bad-steps", f"{step}: mock must be listed in the approved scenario")
        if any(secret in (detail or "") or secret in str(capture or "") for secret in secrets):
            raise RunweldError("secret-evidence", f"{step}: remove machine-local secrets from evidence")
        path = None
        digest = None
        evidence_text = detail or ""
        if capture is not None:
            if not _text(capture):
                raise RunweldError("bad-steps", f"{step}: capture must be a file path in task artifacts")
            path = artifacts / capture
            if not path.is_relative_to(artifacts) or ".." in path.parts:
                raise RunweldError("bad-capture", f"{step}: capture must be inside task artifacts")
            if str(path) in prior_captures:
                raise RunweldError("stale-capture", f"{step}: save a fresh capture path for this verification run")
            try:
                contents = read_direct_bytes_bounded(path, max_bytes=16 * 1024 * 1024)
            except (OSError, ValueError):
                raise RunweldError("bad-capture", f"{step}: capture must be an existing regular file without symlinks") from None
            if path in captures:
                raise RunweldError("bad-capture", f"{step}: each step requires its own capture")
            captures.add(path)
            if not contents:
                raise RunweldError("bad-capture", f"{step}: capture must contain evidence")
            if any(secret.encode() in contents for secret in secrets):
                raise RunweldError("secret-evidence", f"{step}: remove machine-local secrets from the capture")
            digest = sha256(contents).hexdigest()
            if b"\0" not in contents:
                evidence_text += "\n" + contents.decode("utf-8-sig", errors="replace")
        if "sha256" in item and item["sha256"] != digest:
            raise RunweldError("stale-capture", f"{step}: capture changed after its digest was recorded")
        if outcome != "failed" and _FAILURE.search(evidence_text):
            outcome, detail = "failed", "The recorded evidence reports a failure."
        elif outcome == "passed" and _UNAVAILABLE.search(evidence_text):
            outcome, detail = "not-reached", "The recorded evidence reports that this step was not reached."
        if outcome != "not-reached" and path is None:
            raise RunweldError("bad-steps", f"{step}: {outcome} requires a capture in task artifacts")
        if outcome != "passed" and not detail:
            raise RunweldError("bad-steps", f"{step}: {outcome} requires an explanation")
        if digest:
            details = evidence_details.setdefault(digest, set())
            observation = detail.strip() if detail else ""
            if details and (not observation or "" in details or observation in details):
                raise RunweldError("bad-capture", f"{step}: identical captures require a distinct observation for each step")
            details.add(observation)
        steps.append({
            "step": step,
            "outcome": outcome,
            "capture": str(path) if path is not None else None,
            "detail": detail.strip() if detail else None,
            "mock": mock,
            "sha256": digest,
        })
    return steps


def case_outcome(steps: list[dict[str, Any]]) -> str:
    outcomes = {s["outcome"] for s in steps}
    if "failed" in outcomes:
        return "failed"
    if "not-reached" in outcomes:
        return "not-reached"
    return "passed"


def cases_requiring(
    run_cfg: dict[str, Any],
    done_cases: list[dict[str, Any]],
    unavailable_requirements: set[str] | list[str] | tuple[str, ...],
) -> tuple[list[int], list[int]]:
    """Partition automated Done case numbers into (blocked_by_unavailable_requirements, unaffected)."""
    unavail = {str(r).strip() for r in unavailable_requirements if str(r).strip()}
    scenarios = run_cfg.get("verification") if isinstance(run_cfg.get("verification"), dict) else {}
    blocked: list[int] = []
    unaffected: list[int] = []
    for case in done_cases:
        if not isinstance(case, dict) or case.get("manual") or "n" not in case:
            continue
        case_n = int(case["n"])
        scenario = scenarios.get(str(case_n)) if isinstance(scenarios, dict) else None
        needs = set(scenario.get("needs") or []) if isinstance(scenario, dict) else set()
        if unavail and (needs & unavail):
            blocked.append(case_n)
        else:
            unaffected.append(case_n)
    return sorted(blocked), sorted(unaffected)
