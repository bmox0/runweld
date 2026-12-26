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

_PLACEHOLDER = re.compile(r"(?:todo|tbd|placeholder|none|n/?a|<[^>]*>|\.{3}|…)[.!]?", re.I)
_FAILURE = re.compile(
    r'(?m)^\s*(?:ok\s+\d+\.[^\n]*? — )?FAILED\b'
    r'|^\s*(?:[A-Za-z]+Error|Exception|scenario error outside a step):'
    r'|"(?:status|outcome|result)"\s*:\s*"(?:FAILED|failed)"'
)
_UNAVAILABLE = re.compile(r'(?m)^\s*NOT REACHED\b|"(?:status|outcome|result)"\s*:\s*"not-reached"')

COMPARISON_VERDICTS = (
    "match",
    "reference_update",
    "accepted_deviation",
    "regression",
    "not_comparable",
    "missing_data",
)
COMPARISON_FAILING_VERDICTS = ("regression", "not_comparable", "missing_data")
COMPARISON_DIFFERENCES_REQUIRED_VERDICTS = ("reference_update", "accepted_deviation", "regression")
_COMPARISON_FIELDS = (
    "reference",
    "data_confirmed",
    "conditions_comparable",
    "conditions",
    "differences",
    "verdict",
)


def _normalize_comparison(
    raw: Any,
    *,
    step: str,
    outcome: str,
    secrets: tuple[str, ...],
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise RunweldError("bad-steps", f"{step}: comparison must be an object")
    if raw.keys() - set(_COMPARISON_FIELDS):
        raise RunweldError("bad-steps", f"{step}: unrecognized comparison fields")

    raw_ref = raw.get("reference")
    if not isinstance(raw_ref, str) or not _text(raw_ref) or "\n" in raw_ref or "\r" in raw_ref:
        raise RunweldError("bad-steps", f"{step}: comparison.reference must be a non-empty single-line string")
    reference = raw_ref.strip()

    data_confirmed = raw.get("data_confirmed")
    if not isinstance(data_confirmed, bool):
        raise RunweldError("bad-steps", f"{step}: comparison.data_confirmed must be a boolean")

    conditions_comparable = raw.get("conditions_comparable")
    if not isinstance(conditions_comparable, bool):
        raise RunweldError("bad-steps", f"{step}: comparison.conditions_comparable must be a boolean")

    raw_conditions = raw.get("conditions")
    if raw_conditions is not None:
        if not isinstance(raw_conditions, str) or not _text(raw_conditions):
            raise RunweldError("bad-steps", f"{step}: comparison.conditions must be nonempty text when provided")
        conditions: str | None = raw_conditions.strip()
    else:
        conditions = None

    raw_differences = raw.get("differences")
    if raw_differences is not None:
        if not isinstance(raw_differences, str) or not _text(raw_differences):
            raise RunweldError("bad-steps", f"{step}: comparison.differences must be nonempty text when provided")
        differences: str | None = raw_differences.strip()
    else:
        differences = None

    verdict = raw.get("verdict")
    if not isinstance(verdict, str) or verdict not in COMPARISON_VERDICTS:
        raise RunweldError(
            "bad-steps",
            f"{step}: comparison.verdict must be one of {', '.join(COMPARISON_VERDICTS)}",
        )

    if any(
        secret in reference or secret in (conditions or "") or secret in (differences or "")
        for secret in secrets
    ):
        raise RunweldError("secret-evidence", f"{step}: remove machine-local secrets from evidence")

    if verdict in COMPARISON_DIFFERENCES_REQUIRED_VERDICTS and not differences:
        raise RunweldError("bad-steps", f"{step}: comparison verdict {verdict!r} requires non-empty differences")

    if outcome == "passed":
        if not data_confirmed:
            raise RunweldError("bad-steps", f"{step}: cannot pass visual comparison when data_confirmed is false")
        if not conditions_comparable:
            raise RunweldError(
                "bad-steps",
                f"{step}: cannot pass visual comparison when conditions_comparable is false",
            )
        if verdict in COMPARISON_FAILING_VERDICTS:
            raise RunweldError("bad-steps", f"{step}: cannot pass visual comparison with verdict {verdict!r}")

    return {
        "reference": reference,
        "data_confirmed": data_confirmed,
        "conditions_comparable": conditions_comparable,
        "conditions": conditions,
        "differences": differences,
        "verdict": verdict,
    }


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def concrete_instructions(value: Any) -> bool:
    return _text(value) and _PLACEHOLDER.fullmatch(value.strip()) is None


def duplicate_done_problems(done_cases: list[dict[str, Any]]) -> list[str]:
    return [f"duplicate Done number {n}" for n, count in Counter(c["n"] for c in done_cases).items() if count > 1]


def verification_problems(run_cfg: dict[str, Any], done_cases: list[dict[str, Any]]) -> list[str]:
    """List gaps in the approved run contract for automated Done cases."""
    _ = run_cfg
    return duplicate_done_problems(done_cases)


def normalize_steps(
    raw: Any,
    artifacts: Path,
    *,
    secrets: tuple[str, ...] = (),
    prior_captures: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Validate ordered verification steps and derive step outcomes from their evidence."""
    if not isinstance(raw, list) or not raw or not all(isinstance(s, dict) for s in raw):
        raise RunweldError("bad-steps", "steps must be a non-empty ordered list of outcome objects")
    steps = []
    seen_steps: set[str] = set()
    captures = set()
    evidence_details: dict[str, set[str]] = {}
    for item in raw:
        raw_step = item.get("step")
        if not _text(raw_step) or "\n" in raw_step or "\r" in raw_step:
            raise RunweldError("bad-steps", "each step must have a non-empty single-line step name")
        step = raw_step.strip()
        if step in seen_steps:
            raise RunweldError("bad-steps", f"duplicate step name: {step}")
        seen_steps.add(step)
        outcome, capture, detail, mock = (item.get(f) for f in ("outcome", "capture", "detail", "mock"))
        if item.keys() - {"step", "outcome", "capture", "detail", "mock", "sha256", "comparison"}:
            raise RunweldError("bad-steps", f"{step}: unrecognized outcome fields")
        if outcome not in VERIFY_OUTCOMES:
            raise RunweldError("bad-steps", f"{step}: outcome must be passed, failed, or not-reached")
        if detail is not None and not _text(detail):
            raise RunweldError("bad-steps", f"{step}: detail must be nonempty text when provided")
        if mock is not None:
            if not _text(mock) or "\n" in mock or "\r" in mock:
                raise RunweldError("bad-steps", f"{step}: mock must be a non-empty single-line string when provided")
            mock = mock.strip()
        raw_comparison = item.get("comparison")
        comparison = (
            _normalize_comparison(raw_comparison, step=step, outcome=outcome, secrets=secrets)
            if raw_comparison is not None
            else None
        )
        if any(
            secret in (detail or "") or secret in str(capture or "") or secret in (mock or "")
            for secret in secrets
        ):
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
        step_out: dict[str, Any] = {
            "step": step,
            "outcome": outcome,
            "capture": str(path) if path is not None else None,
            "detail": detail.strip() if detail else None,
            "mock": mock,
            "sha256": digest,
        }
        if comparison is not None:
            step_out["comparison"] = comparison
        steps.append(step_out)
    return steps


def case_outcome(steps: list[dict[str, Any]]) -> str:
    outcomes = {s["outcome"] for s in steps}
    if "failed" in outcomes:
        return "failed"
    if "not-reached" in outcomes:
        return "not-reached"
    return "passed"
