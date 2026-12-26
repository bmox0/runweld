"""Zero-dependency structured JSON extraction, validation, and repair prompts for Runweld agents."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import shlex
from typing import Any

from runweld.core.baseline import FAULT_CATEGORIES
from runweld.core.defect_history import (
    BLOCKING_SEVERITIES,
    effective_finding_severity,
    finding_references_req,
    mandatory_failure_reason,
)
from runweld.core.schema import (
    FINDING_KINDS,
    FINDING_SEVERITIES,
    MAX_TASK_TITLE_CHARS,
    NOTE_CAUSES,
    REVIEW_COVERAGE_STATUSES,
    REVIEWER_SCOPES,
    VERIFY_OUTCOMES,
    default_finding_severity,
)
from runweld.core.verification import COMPARISON_VERDICTS, case_outcome, normalize_steps
from runweld.errors import RunweldError

GUIDE_CLI_COMMANDS = frozenset({
    "help",
    "factory",
    "project",
    "next",
    "task",
    "profile",
    "ui",
    "run",
    "stop",
    "daemon",
    "resources",
    "inbox",
    "tools",
    "skills",
    "approve",
    "skip",
    "handoff",
    "prune",
    "update",
    "clarify",
    "prototype",
    "spec",
    "plan",
    "build",
    "review",
    "judge",
    "human-gate",
    "finish",
})

_CLI_CMD_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]*$")


def _extract_cli_slug_collection(expr: ast.expr) -> set[str]:
    found: set[str] = set()
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Name) and expr.func.id in ("frozenset", "set", "tuple", "list") and len(expr.args) == 1:
            found.update(_extract_cli_slug_collection(expr.args[0]))
        return found
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
        found.update(_extract_cli_slug_collection(expr.left))
        found.update(_extract_cli_slug_collection(expr.right))
        return found
    if isinstance(expr, (ast.Set, ast.List, ast.Tuple)):
        for elt in expr.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and _CLI_CMD_SLUG_RE.fullmatch(elt.value):
                found.add(elt.value)
    return found


def discover_worktree_cli_commands(worktree: Path | None) -> frozenset[str]:
    """Statically discover top-level `runweld <cmd>` names in a Runweld worktree via stdlib AST only."""
    if worktree is None:
        return frozenset()
    root = Path(worktree)
    parser_path = root / "src" / "runweld" / "cli" / "parser.py"
    if not parser_path.is_file():
        return frozenset()

    discovered: set[str] = set()
    parser_files = (
        parser_path,
        root / "src" / "runweld" / "workflow" / "dispatch.py",
    )
    for path in parser_files:
        if not path.is_file():
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_parser"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "top"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and _CLI_CMD_SLUG_RE.fullmatch(node.args[0].value)
            ):
                discovered.add(node.args[0].value)

    structured_path = root / "src" / "runweld" / "core" / "structured.py"
    if structured_path.is_file():
        try:
            tree = ast.parse(structured_path.read_text(encoding="utf-8"), filename=str(structured_path))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            tree = None
        if tree is not None:
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    if any(isinstance(t, ast.Name) and t.id == "GUIDE_CLI_COMMANDS" for t in node.targets):
                        discovered.update(_extract_cli_slug_collection(node.value))
                elif (
                    isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name)
                    and node.target.id == "GUIDE_CLI_COMMANDS"
                    and node.value is not None
                ):
                    discovered.update(_extract_cli_slug_collection(node.value))

    return frozenset(discovered)

BLOCKED_REASONS = ("needs_grant", "question", "error")
JUDGE_VERDICTS = ("pass", "round", "question", "evidence-owed")
JUDGE_RETRO_VALUES = ("yes", "no")
JUDGE_DECISION_ACTIONS = ("let-through", "round", "escalate", "full-review")
JUDGE_OWED_KINDS = ("reviewer", "verify")
PLANNER_STAGE_ACTIONS = ("continue", "ready")
PLANNER_ACTIONS = ("ask_human", "spawn_scouts", "spawn_prototyper", "ready_for_plan_gate")
PROTOTYPER_KINDS = ("ui", "logic")
MAX_SCOUTS_PER_BATCH = 3
SCHEMA_KINDS = (
    "implementer_phase",
    "implementer_fix",
    "implementer_round",
    "reviewer",
    "verifier",
    "baseline_verifier",
    "judge",
    "lander",
    "scout",
    "prototyper",
    "planner_turn",
    "handoff",
)

_LINE_FENCED_RE = re.compile(
    r"^[ \t]*```([a-zA-Z0-9_-]*)[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*$",
    re.DOTALL | re.MULTILINE,
)
_ANY_FENCED_RE = re.compile(
    r"```([a-zA-Z0-9_-]*)[ \t]*(?:\r?\n)?(.*?)```",
    re.DOTALL,
)


class StructuredValidationError(Exception):
    """Raised when an agent's structured JSON output is missing or fails schema validation."""

    def __init__(self, errors: list[str], *, raw_text: str = "") -> None:
        self.errors = list(errors)
        self.raw_text = raw_text
        summary = "; ".join(self.errors) if self.errors else "Structured output validation failed"
        super().__init__(summary)


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the final valid JSON object (dict) from an agent response.

    Extraction order:
    1. Fenced code blocks (`` ```json ... ``` `` or `` ``` ... ``` ``), trying from the last block backwards.
    2. Entire stripped text parsed as JSON.
    3. Last balanced top-level ``{...}`` JSON object decoded via ``json.JSONDecoder().raw_decode``.
    """
    if not isinstance(text, str) or not text.strip():
        raise StructuredValidationError(
            ["No valid JSON object found in agent output"],
            raw_text=text if isinstance(text, str) else "",
        )

    # 1. Collect fenced blocks (prefer line-anchored fences so internal backticks inside JSON strings don't split blocks)
    candidates: list[tuple[int, int, str, str]] = []
    seen_spans: set[tuple[int, int]] = set()
    for pattern in (_LINE_FENCED_RE, _ANY_FENCED_RE):
        for match in pattern.finditer(text):
            span = (match.start(), match.end())
            if span in seen_spans:
                continue
            seen_spans.add(span)
            lang = (match.group(1) or "").strip().lower()
            if lang not in ("", "json"):
                continue
            body = match.group(2).strip()
            candidates.append((match.end(), match.end() - match.start(), lang, body))

    # Try from the last fenced block backwards (preferring larger span when ending at the same offset)
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _end, _length, _lang, body in candidates:
        if not body:
            continue
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed

    # 2. Entire stripped text as JSON object
    stripped = text.strip()
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 3. Scan for the last top-level balanced `{...}` JSON object using JSONDecoder.raw_decode
    decoder = json.JSONDecoder()
    last_dict: dict[str, Any] | None = None
    pos = 0
    length = len(text)
    while pos < length:
        brace = text.find("{", pos)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            pos = brace + 1
            continue
        if isinstance(obj, dict):
            last_dict = obj
            pos = end
        else:
            pos = brace + 1

    if last_dict is not None:
        return last_dict

    raise StructuredValidationError(["No valid JSON object found in agent output"], raw_text=text)


# ---------------------------------------------------------------------------
# Internal validation helpers
# ---------------------------------------------------------------------------

def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_nonempty_str(value: Any, field: str, errors: list[str], *, single_line: bool = False) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        errors.append(f"'{field}' must be a non-empty string")
        return ""
    if single_line and ("\n" in value or "\r" in value):
        errors.append(f"'{field}' must be a single-line string")
        return ""
    return value.strip()


def _check_optional_str(value: Any, field: str, errors: list[str], *, single_line: bool = False) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or "\0" in value:
        errors.append(f"'{field}' must be a string or null")
        return None
    if single_line and ("\n" in value or "\r" in value):
        errors.append(f"'{field}' must be a single-line string")
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def _check_commits(value: Any, errors: list[str]) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append("'commits' must be a list of non-empty commit SHA strings")
        return []
    cleaned: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or "\n" in item or "\r" in item or "\0" in item:
            errors.append(f"commits[{idx}] must be a non-empty single-line string")
            continue
        cleaned.append(item.strip())
    return cleaned


def _check_relative_paths(value: Any, field: str, errors: list[str]) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append(f"'{field}' must be a list of relative path strings")
        return []
    cleaned: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or "\n" in item or "\r" in item or "\0" in item:
            errors.append(f"{field}[{idx}] must be a non-empty relative path string")
            continue
        rel = item.strip().replace("\\", "/")
        if rel.startswith("/") or ".." in rel.split("/"):
            errors.append(f"{field}[{idx}] must be a relative path inside the repository (got {item!r})")
            continue
        cleaned.append(rel)
    return cleaned


def _validate_blocked_payload(data: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    raw_reason = data.get("reason")
    if raw_reason is None or raw_reason == "":
        reason = "question"
    elif isinstance(raw_reason, str) and raw_reason.strip() in BLOCKED_REASONS:
        reason = raw_reason.strip()
    else:
        errors.append(f"'reason' must be one of {', '.join(BLOCKED_REASONS)} (got {raw_reason!r})")
        reason = "question"

    question = _check_nonempty_str(data.get("question"), "question", errors)
    paths = _check_relative_paths(data.get("paths"), "paths", errors)
    partial_became = _check_optional_str(data.get("partial_became"), "partial_became", errors)

    return {
        "status": "blocked",
        "reason": reason,
        "question": question,
        "paths": paths,
        "partial_became": partial_became,
    }


def _raise_if_errors(errors: list[str], raw_text: str) -> None:
    if errors:
        raise StructuredValidationError(errors, raw_text=raw_text)


# ---------------------------------------------------------------------------
# Role schema validators
# ---------------------------------------------------------------------------

def validate_implementer_phase(
    data: Any,
    *,
    configured_checks: list[str] | None = None,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize implementer phase output."""
    del configured_checks
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    status = data.get("status")
    if status not in ("done", "blocked"):
        errors.append(f"'status' must be 'done' or 'blocked' (got {status!r})")
        raise StructuredValidationError(errors, raw_text=raw_text)

    if status == "blocked":
        out = _validate_blocked_payload(data, errors)
        _raise_if_errors(errors, raw_text)
        return out

    became = _check_nonempty_str(data.get("became"), "became", errors)
    commits = _check_commits(data.get("commits"), errors)

    raw_checks = data.get("checks")
    normalized_checks: dict[str, str] = {}
    if not isinstance(raw_checks, dict):
        errors.append("'checks' must be a non-empty object mapping command -> 'passed' | 'failed: <reason>'")
    elif not raw_checks:
        errors.append("'checks' must include at least one local check outcome")
    else:
        for cmd, outcome in raw_checks.items():
            if not isinstance(cmd, str) or not cmd.strip():
                errors.append(f"checks key must be a non-empty string (got {cmd!r})")
                continue
            cmd_clean = cmd.strip()
            if not isinstance(outcome, str) or not outcome.strip():
                errors.append(f"checks[{cmd_clean!r}] must be 'passed' or 'failed: <reason>'")
                continue
            low = outcome.strip().lower()
            if low == "passed":
                normalized_checks[cmd_clean] = "passed"
            elif low.startswith("failed:") and outcome.split(":", 1)[1].strip():
                normalized_checks[cmd_clean] = f"failed: {outcome.split(':', 1)[1].strip()}"
            else:
                errors.append(
                    f"checks[{cmd_clean!r}] must be 'passed' or 'failed: <non-empty reason>' (got {outcome!r})"
                )

    interfaces = _check_optional_str(data.get("interfaces"), "interfaces", errors)

    raw_decisions = data.get("decisions")
    normalized_decisions: list[dict[str, str]] = []
    if raw_decisions is not None:
        if not isinstance(raw_decisions, list):
            errors.append("'decisions' must be a list of objects")
        else:
            for idx, item in enumerate(raw_decisions):
                if not isinstance(item, dict):
                    errors.append(f"decisions[{idx}] must be an object")
                    continue
                dec: dict[str, str] = {}
                for key in ("question", "source", "answer", "why", "cost"):
                    dec[key] = _check_nonempty_str(item.get(key), f"decisions[{idx}].{key}", errors)
                normalized_decisions.append(dec)

    _raise_if_errors(errors, raw_text)
    return {
        "status": "done",
        "became": became,
        "commits": commits,
        "checks": normalized_checks,
        "interfaces": interfaces,
        "decisions": normalized_decisions,
    }


def validate_implementer_fix(data: Any, *, raw_text: str = "") -> dict[str, Any]:
    """Validate and normalize implementer fix output."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    status = data.get("status")
    if status not in ("done", "blocked"):
        errors.append(f"'status' must be 'done' or 'blocked' (got {status!r})")
        raise StructuredValidationError(errors, raw_text=raw_text)

    if status == "blocked":
        out = _validate_blocked_payload(data, errors)
        _raise_if_errors(errors, raw_text)
        return out

    became = _check_nonempty_str(data.get("became"), "became", errors)
    commits = _check_commits(data.get("commits"), errors)

    _raise_if_errors(errors, raw_text)
    return {
        "status": "done",
        "became": became,
        "commits": commits,
    }


def validate_implementer_round(
    data: Any,
    *,
    human_note_ids: list[int] | None = None,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize implementer feedback-round output."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    status = data.get("status")
    if status not in ("done", "blocked"):
        errors.append(f"'status' must be 'done' or 'blocked' (got {status!r})")
        raise StructuredValidationError(errors, raw_text=raw_text)

    if status == "blocked":
        out = _validate_blocked_payload(data, errors)
        _raise_if_errors(errors, raw_text)
        return out

    became = _check_nonempty_str(data.get("became"), "became", errors)
    commits = _check_commits(data.get("commits"), errors)

    raw_sources = data.get("note_sources")
    normalized_sources: dict[str, str] = {}
    if raw_sources is not None:
        if not isinstance(raw_sources, dict):
            errors.append("'note_sources' must be an object mapping note id -> root-cause source")
        else:
            for k, v in raw_sources.items():
                if _is_int(k):
                    key_str = str(k)
                elif isinstance(k, str) and k.strip():
                    key_str = k.strip()
                    if key_str.startswith("#") and key_str[1:].isdigit():
                        key_str = key_str[1:]
                else:
                    errors.append(f"note_sources key must be a note number or string (got {k!r})")
                    continue
                val_str = _check_nonempty_str(v, f"note_sources[{key_str!r}]", errors, single_line=True)
                if val_str:
                    normalized_sources[key_str] = val_str

    if human_note_ids:
        for nid in human_note_ids:
            nid_key = str(nid)
            if nid_key not in normalized_sources:
                errors.append(f"note_sources missing required root-cause source for human note #{nid_key}")

    _raise_if_errors(errors, raw_text)
    return {
        "status": "done",
        "became": became,
        "commits": commits,
        "note_sources": normalized_sources,
    }


def _finding_references_req(finding: dict[str, Any], req_id: str) -> bool:
    """Return True when a `defect` finding references `req_id` in its `source` or `text`."""
    return finding_references_req(finding, req_id)


def normalize_reviewer_coverage(
    raw_coverage: Any,
    *,
    expected_reqs: list[str] | None = None,
    scope: str = "full",
    findings: list[dict[str, Any]] | None = None,
    errors: list[str],
) -> list[dict[str, str]]:
    """Validate and normalize reviewer `coverage[]` entries according to Full vs Delta scope."""
    if scope not in ("full", "delta"):
        raise ValueError(f"unknown reviewer scope {scope!r}")

    expected = list(
        dict.fromkeys(
            r.strip() for r in (expected_reqs or []) if isinstance(r, str) and r.strip()
        )
    )
    require_full_coverage = scope == "full" and bool(expected)

    if raw_coverage is None:
        if require_full_coverage:
            errors.append(
                f"'coverage' is required on full reviews and must account for every expected requirement: "
                f"{', '.join(expected)}"
            )
        return []
    if not isinstance(raw_coverage, list):
        errors.append("'coverage' must be a list of {req, status, evidence} objects")
        return []

    normalized: list[dict[str, str]] = []
    seen_reqs: set[str] = set()
    for idx, item in enumerate(raw_coverage):
        if not isinstance(item, dict):
            errors.append(f"coverage[{idx}] must be an object")
            continue
        req = _check_nonempty_str(item.get("req"), f"coverage[{idx}].req", errors, single_line=True)
        if req:
            if req in seen_reqs:
                errors.append(f"duplicate coverage entry for requirement {req!r}")
                continue
            seen_reqs.add(req)

        raw_status = item.get("status")
        if not isinstance(raw_status, str) or raw_status.strip() not in REVIEW_COVERAGE_STATUSES:
            errors.append(
                f"coverage[{idx}].status must be one of {', '.join(REVIEW_COVERAGE_STATUSES)} (got {raw_status!r})"
            )
            status_norm = ""
        else:
            status_norm = raw_status.strip()

        evidence = _check_nonempty_str(item.get("evidence"), f"coverage[{idx}].evidence", errors)
        normalized.append({"req": req, "status": status_norm, "evidence": evidence})

    if require_full_coverage:
        missing_expected = [req_id for req_id in expected if req_id not in seen_reqs]
        if missing_expected:
            errors.append(f"'coverage' missing expected requirement(s): {', '.join(missing_expected)}")

    if findings is not None:
        for entry in normalized:
            if entry["status"] == "missing" and entry["req"]:
                matching = [f for f in findings if _finding_references_req(f, entry["req"])]
                if not matching:
                    errors.append(
                        f"coverage entry {entry['req']!r} has status 'missing' without a corresponding "
                        f"'defect' in findings referencing {entry['req']!r}"
                    )
                elif not any(
                    effective_finding_severity(f) in BLOCKING_SEVERITIES
                    for f in matching
                ):
                    errors.append(
                        f"coverage entry {entry['req']!r} has status 'missing' and its matching defect "
                        f"cannot be downgraded below 'major' (use 'major' or 'critical')"
                    )

    return normalized


def validate_reviewer(
    data: Any,
    *,
    expected_reqs: list[str] | None = None,
    scope: str = "full",
    required_checks: list[str] | None = None,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize code reviewer output."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    summary = _check_nonempty_str(data.get("summary"), "summary", errors)

    raw_findings = data.get("findings")
    normalized_findings: list[dict[str, Any]] = []
    if raw_findings is not None:
        if not isinstance(raw_findings, list):
            errors.append("'findings' must be a list of finding objects")
        else:
            for idx, item in enumerate(raw_findings):
                if not isinstance(item, dict):
                    errors.append(f"findings[{idx}] must be an object")
                    continue
                kind = item.get("kind")
                if not isinstance(kind, str) or kind not in FINDING_KINDS:
                    errors.append(f"findings[{idx}].kind must be one of {', '.join(FINDING_KINDS)} (got {kind!r})")
                    kind_norm = ""
                else:
                    kind_norm = kind

                raw_severity = item.get("severity")
                if raw_severity is None or raw_severity == "":
                    severity_norm = default_finding_severity(kind_norm) if kind_norm else "major"
                elif isinstance(raw_severity, str) and raw_severity.strip().lower() in FINDING_SEVERITIES:
                    severity_norm = raw_severity.strip().lower()
                else:
                    errors.append(
                        f"findings[{idx}].severity must be one of {', '.join(FINDING_SEVERITIES)} (got {raw_severity!r})"
                    )
                    severity_norm = default_finding_severity(kind_norm) if kind_norm else "major"

                text = _check_nonempty_str(item.get("text"), f"findings[{idx}].text", errors)
                where = _check_optional_str(item.get("where"), f"findings[{idx}].where", errors)
                if kind_norm == "defect" and not where:
                    errors.append(f"findings[{idx}].where is required for kind 'defect'")
                source = _check_optional_str(item.get("source"), f"findings[{idx}].source", errors)

                raw_again = item.get("again")
                again: str | None = None
                if raw_again is None or raw_again is False:
                    again = None
                elif isinstance(raw_again, str):
                    again = raw_again.strip() or None
                else:
                    errors.append(f"findings[{idx}].again must be a prior defect ID string or null")

                entry = {
                    "kind": kind_norm,
                    "severity": severity_norm,
                    "text": text,
                    "where": where,
                    "source": source,
                    "again": again,
                }
                if severity_norm not in BLOCKING_SEVERITIES:
                    mand_reason = mandatory_failure_reason(entry, required_checks=required_checks)
                    if mand_reason:
                        errors.append(
                            f"findings[{idx}].severity cannot be downgraded to {severity_norm!r} "
                            f"because it {mand_reason}; use 'major' or 'critical'"
                        )
                normalized_findings.append(entry)

    normalized_coverage = normalize_reviewer_coverage(
        data.get("coverage"),
        expected_reqs=expected_reqs,
        scope=scope,
        findings=normalized_findings,
        errors=errors,
    )

    _raise_if_errors(errors, raw_text)
    return {
        "summary": summary,
        "findings": normalized_findings,
        "coverage": normalized_coverage,
    }


def validate_verifier(
    data: Any,
    *,
    expected_cases: list[int],
    run_cfg: dict[str, Any] | None = None,
    artifacts: Path,
    secrets: tuple[str, ...] = (),
    prior_captures: dict[int, frozenset[str]] | None = None,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate a complete batch of revision-bound verification steps."""
    del run_cfg
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise StructuredValidationError(["Expected a JSON object with a results list"], raw_text=raw_text)

    errors: list[str] = []
    summary = _check_optional_str(data.get("summary"), "summary", errors) or ""
    seen: set[int] = set()
    results = []
    for item in data["results"]:
        case = item.get("case") if isinstance(item, dict) else None
        if not _is_int(case) or case not in expected_cases or case in seen:
            errors.append("each result must identify a distinct expected Done case")
            continue
        seen.add(case)
        if item.keys() - {"case", "steps", "outcome", "width"}:
            errors.append(f"Done #{case}: unrecognized result fields")
            continue
        width = item.get("width")
        if width is not None and (not _is_int(width) or width <= 0):
            errors.append(f"Done #{case}: width must be a positive integer")
        try:
            steps = normalize_steps(
                item.get("steps"),
                artifacts,
                secrets=secrets,
                prior_captures=(prior_captures or {}).get(case, frozenset()),
            )
        except RunweldError as exc:
            errors.append(f"Done #{case}: {exc.message}")
            continue
        outcome = case_outcome(steps)
        if "outcome" in item and item["outcome"] != outcome:
            errors.append(f"Done #{case}: reported outcome contradicts step evidence ({outcome})")
        results.append({"case": case, "steps": steps, "outcome": outcome, "width": width})

    missing = [str(n) for n in expected_cases if n not in seen]
    if missing:
        errors.append(f"results missing expected Done case(s): {', '.join(missing)}")
    _raise_if_errors(errors, raw_text)
    return {"summary": summary, "results": results}


BASELINE_VERIFIER_STATUSES = ("passed", "failed", "unavailable", "not_applicable")


def validate_baseline_verifier(
    data: Any,
    *,
    expected_steps: list[str],
    secrets: tuple[str, ...] = (),
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize structured output from a fresh `verifier` in `baseline` mode."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    summary = _check_nonempty_str(data.get("summary"), "summary", errors)
    secret_list = [s for s in secrets if isinstance(s, str) and s]

    if summary and any(sec in summary for sec in secret_list):
        errors.append("'summary' contains a machine-local secret; remove secret values before returning")

    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list):
        errors.append("'steps' must be a list of baseline step verification objects")
        _raise_if_errors(errors, raw_text)
        return {}

    expected_set = set(expected_steps)
    seen: set[str] = set()
    by_id: dict[str, dict[str, Any]] = {}

    for idx, item in enumerate(raw_steps):
        if not isinstance(item, dict):
            errors.append(f"steps[{idx}] must be an object")
            continue
        extra_keys = set(item.keys()) - {"id", "status", "fault_category", "detail", "log"}
        if extra_keys:
            errors.append(f"steps[{idx}] has unrecognized field(s): {', '.join(sorted(extra_keys))}")
        step_id = _check_nonempty_str(item.get("id"), f"steps[{idx}].id", errors, single_line=True)
        if not step_id:
            continue
        if step_id not in expected_set:
            errors.append(f"steps[{idx}].id {step_id!r} is not in expected baseline steps ({', '.join(expected_steps)})")
            continue
        if step_id in seen:
            errors.append(f"duplicate baseline step result for {step_id!r}")
            continue
        seen.add(step_id)

        raw_status = item.get("status")
        if not isinstance(raw_status, str) or raw_status.strip() not in BASELINE_VERIFIER_STATUSES:
            errors.append(
                f"steps[{idx}].status must be one of {', '.join(BASELINE_VERIFIER_STATUSES)} (got {raw_status!r})"
            )
            status = ""
        else:
            status = raw_status.strip()

        raw_fault = item.get("fault_category")
        fault_category: str | None = None
        if raw_fault is not None and raw_fault != "":
            if not isinstance(raw_fault, str) or raw_fault.strip() not in FAULT_CATEGORIES:
                errors.append(
                    f"steps[{idx}].fault_category must be one of {', '.join(FAULT_CATEGORIES)} or null (got {raw_fault!r})"
                )
            else:
                fault_category = raw_fault.strip()

        if status in ("passed", "not_applicable") and fault_category is not None:
            errors.append(f"steps[{idx}].fault_category must be null when status is {status!r}")
        elif status == "failed" and fault_category is None:
            errors.append(
                f"steps[{idx}].fault_category is required when status is 'failed' "
                f"(one of {', '.join(FAULT_CATEGORIES)})"
            )
        elif status == "unavailable" and fault_category is None:
            fault_category = "unavailable"

        detail = _check_optional_str(item.get("detail"), f"steps[{idx}].detail", errors)
        if status and status != "passed" and not detail:
            errors.append(f"steps[{idx}].detail is required when status is {status!r}")
        log = _check_optional_str(item.get("log"), f"steps[{idx}].log", errors)

        for field_name, text_val in (("detail", detail), ("log", log)):
            if text_val and any(sec in text_val for sec in secret_list):
                errors.append(
                    f"steps[{idx}].{field_name} contains a machine-local secret; remove secret values before returning"
                )

        by_id[step_id] = {
            "id": step_id,
            "status": status,
            "fault_category": fault_category,
            "detail": detail,
            "log": log,
        }

    missing = [sid for sid in expected_steps if sid not in seen]
    if missing:
        errors.append(f"steps missing expected baseline step(s): {', '.join(missing)}")

    _raise_if_errors(errors, raw_text)
    ordered = [by_id[sid] for sid in expected_steps if sid in by_id]
    return {"summary": summary, "steps": ordered}


def _has_plan_ref(change: dict[str, Any]) -> bool:
    ref = change.get("plan_ref")
    return isinstance(ref, str) and bool(ref.strip())


def _judge_change_key(change: dict[str, Any]) -> tuple[str, str | None, bool, str | None]:
    behavior = str(change.get("behavior") or "").strip()
    ref_raw = change.get("plan_ref")
    plan_ref = ref_raw.strip() if isinstance(ref_raw, str) and ref_raw.strip() else None
    unplanned_ok = False if plan_ref is not None else (change.get("unplanned_ok") is True)
    why_raw = change.get("why")
    why = why_raw.strip() if isinstance(why_raw, str) and why_raw.strip() else None
    return (behavior, plan_ref, unplanned_ok, why)


def dedupe_judge_changes(changes: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return a shallow-copied list of change dicts deduplicated in order by normalized fields."""
    if not changes:
        return []
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None, bool, str | None]] = set()
    for ch in changes:
        if not isinstance(ch, dict):
            continue
        key = _judge_change_key(ch)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(dict(ch))
    return deduped


def normalize_judge_changes(
    raw_changes: Any,
    *,
    required_nonempty: bool,
    errors: list[str],
) -> list[dict[str, Any]]:
    """Validate and normalize judge behavioral `changes[]` entries (deduplicated in order)."""
    if raw_changes is None:
        if required_nonempty:
            errors.append("'changes' is required and must be a non-empty list of behavior change objects")
        return []
    if not isinstance(raw_changes, list):
        errors.append("'changes' must be a list of behavior change objects")
        return []
    if required_nonempty and not raw_changes:
        errors.append("'changes' must be a non-empty list of behavior change objects")
        return []

    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None, bool, str | None]] = set()
    for idx, item in enumerate(raw_changes):
        if not isinstance(item, dict):
            errors.append(f"changes[{idx}] must be an object")
            continue
        behavior = _check_nonempty_str(item.get("behavior"), f"changes[{idx}].behavior", errors)
        plan_ref = _check_optional_str(item.get("plan_ref"), f"changes[{idx}].plan_ref", errors)

        raw_unplanned_ok = item.get("unplanned_ok")
        if raw_unplanned_ok is None:
            unplanned_ok = False
        elif isinstance(raw_unplanned_ok, bool):
            unplanned_ok = raw_unplanned_ok
        else:
            errors.append(f"changes[{idx}].unplanned_ok must be a boolean (got {raw_unplanned_ok!r})")
            unplanned_ok = False
        if plan_ref is not None:
            unplanned_ok = False

        why = _check_optional_str(item.get("why"), f"changes[{idx}].why", errors)
        if plan_ref is None and unplanned_ok and not why:
            errors.append(f"changes[{idx}].why is required and must be non-empty when unplanned_ok is true")

        entry = {
            "behavior": behavior,
            "plan_ref": plan_ref,
            "unplanned_ok": unplanned_ok,
            "why": why,
        }
        key = _judge_change_key(entry)
        if key not in seen:
            seen.add(key)
            normalized.append(entry)
    return normalized


def unplanned_blocking_changes(changes: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return behavioral changes lacking a plan/spec reference and not marked unplanned_ok."""
    if not changes:
        return []
    return [
        c
        for c in changes
        if isinstance(c, dict) and not _has_plan_ref(c) and c.get("unplanned_ok") is not True
    ]


def unplanned_accepted_changes(changes: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return behavioral changes lacking a plan/spec reference and explicitly justified via unplanned_ok."""
    if not changes:
        return []
    return [
        c
        for c in changes
        if isinstance(c, dict) and not _has_plan_ref(c) and c.get("unplanned_ok") is True
    ]


def _normalize_judge_decisions(raw_decisions: Any, errors: list[str]) -> list[dict[str, str]]:
    normalized_decisions: list[dict[str, str]] = []
    if raw_decisions is None:
        return normalized_decisions
    if not isinstance(raw_decisions, list):
        errors.append("'decisions' must be a list of {id, action, reason} objects")
        return normalized_decisions
    for idx, item in enumerate(raw_decisions):
        if not isinstance(item, dict):
            errors.append(f"decisions[{idx}] must be an object")
            continue
        item_id = _check_nonempty_str(item.get("id"), f"decisions[{idx}].id", errors, single_line=True)
        action = item.get("action")
        if not isinstance(action, str) or action not in JUDGE_DECISION_ACTIONS:
            errors.append(
                f"decisions[{idx}].action must be one of {', '.join(JUDGE_DECISION_ACTIONS)} (got {action!r})"
            )
            action_norm = ""
        else:
            action_norm = action
        reason = _check_nonempty_str(item.get("reason"), f"decisions[{idx}].reason", errors)
        normalized_decisions.append({"id": item_id, "action": action_norm, "reason": reason})
    return normalized_decisions


def validate_judge(
    data: Any,
    *,
    is_first: bool,
    open_item_ids: list[str],
    blocking_item_ids: list[str] | None = None,
    require_human_escalation: bool = False,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize judge verdict output."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    verdict = data.get("verdict")
    if not isinstance(verdict, str) or verdict not in JUDGE_VERDICTS:
        errors.append(f"'verdict' must be one of {', '.join(JUDGE_VERDICTS)} (got {verdict!r})")
        raise StructuredValidationError(errors, raw_text=raw_text)

    report = _check_nonempty_str(data.get("report"), "report", errors)

    if verdict == "evidence-owed":
        owed = data.get("owed")
        if not isinstance(owed, str) or owed not in JUDGE_OWED_KINDS:
            errors.append(f"'owed' must be one of {', '.join(JUDGE_OWED_KINDS)} (got {owed!r})")
            owed_norm = ""
        else:
            owed_norm = owed

        raw_cases = data.get("cases")
        cases: list[int] = []
        if raw_cases is not None:
            if not isinstance(raw_cases, list):
                errors.append("'cases' must be a list of integer case numbers")
            else:
                for idx, c in enumerate(raw_cases):
                    if not _is_int(c):
                        errors.append(f"cases[{idx}] must be an integer (got {c!r})")
                    else:
                        cases.append(int(c))

        raw_scope = data.get("reviewer_scope")
        reviewer_scope: str | None = None
        if raw_scope is not None and raw_scope != "":
            if not isinstance(raw_scope, str) or raw_scope.strip().lower() not in REVIEWER_SCOPES:
                errors.append(
                    f"'reviewer_scope' must be one of {', '.join(REVIEWER_SCOPES)} or null (got {raw_scope!r})"
                )
            else:
                reviewer_scope = raw_scope.strip().lower()
                if owed_norm and owed_norm != "reviewer":
                    errors.append("'reviewer_scope' is only valid when 'owed' is 'reviewer'")

        ev_decisions = _normalize_judge_decisions(data.get("decisions"), errors)

        _raise_if_errors(errors, raw_text)
        out: dict[str, Any] = {
            "verdict": "evidence-owed",
            "report": report,
            "owed": owed_norm,
            "cases": cases,
            "reviewer_scope": reviewer_scope,
        }
        if ev_decisions:
            out["decisions"] = ev_decisions
        return out

    # Substantive verdict: pass | round | question
    raw_predicted = data.get("predicted")
    predicted: str | None = None
    if is_first:
        if raw_predicted not in ("pass", "round"):
            errors.append(f"'predicted' is required on the first verdict and must be 'pass' or 'round' (got {raw_predicted!r})")
        else:
            predicted = raw_predicted
    elif raw_predicted is not None:
        if raw_predicted not in ("pass", "round"):
            errors.append(f"'predicted' must be 'pass' or 'round' when provided (got {raw_predicted!r})")
        else:
            predicted = raw_predicted

    normalized_decisions = _normalize_judge_decisions(data.get("decisions"), errors)

    if verdict in ("pass", "round"):
        decided_ids = {d["id"] for d in normalized_decisions if d["id"]}
        missing_ids = [oid for oid in open_item_ids if oid not in decided_ids]
        if missing_ids:
            errors.append(f"'decisions' missing open item(s): {', '.join(missing_ids)}")

    if verdict == "pass":
        if blocking_item_ids:
            errors.append(
                f"verdict 'pass' is blocked by critical/major open item(s): {', '.join(blocking_item_ids)}; "
                "issue 'round', 'question', or 'evidence-owed' instead"
            )
        for dec in normalized_decisions:
            if dec["action"] and dec["action"] != "let-through":
                errors.append(
                    f"verdict 'pass' cannot carry decision action {dec['action']!r} for {dec['id']!r}; "
                    "only deferred minor items with action 'let-through' may accompany 'pass'"
                )

    if require_human_escalation and verdict in ("pass", "round"):
        errors.append(
            "recurring defect reached 3+ occurrences (2+ failed fixes); stop blind rounds and escalate "
            "to the human owner with verdict 'question' and a revised approach (or 'evidence-owed' with reviewer_scope='full')"
        )

    raw_notes = data.get("notes")
    normalized_notes: list[dict[str, str]] = []
    if raw_notes is not None:
        if not isinstance(raw_notes, list):
            errors.append("'notes' must be a list of {text, cause} objects")
        else:
            for idx, item in enumerate(raw_notes):
                if not isinstance(item, dict):
                    errors.append(f"notes[{idx}] must be an object")
                    continue
                note_text = _check_nonempty_str(item.get("text"), f"notes[{idx}].text", errors)
                cause = item.get("cause")
                if not isinstance(cause, str) or cause not in NOTE_CAUSES:
                    errors.append(f"notes[{idx}].cause must be one of {', '.join(NOTE_CAUSES)} (got {cause!r})")
                    cause_norm = ""
                else:
                    cause_norm = cause
                normalized_notes.append({"text": note_text, "cause": cause_norm})

    if verdict == "round" and not normalized_notes:
        errors.append("verdict 'round' requires a non-empty 'notes' list")

    question = _check_optional_str(data.get("question"), "question", errors)
    if verdict == "question" and not question:
        errors.append("verdict 'question' requires a non-empty 'question' string")

    changes = normalize_judge_changes(
        data.get("changes"),
        required_nonempty=(verdict == "pass"),
        errors=errors,
    )

    raw_retro = data.get("retro")
    retro: str | None = None
    if verdict == "pass":
        if raw_retro not in JUDGE_RETRO_VALUES:
            errors.append(
                f"'retro' is required on verdict 'pass' and must be 'yes' or 'no' (got {raw_retro!r})"
            )
        else:
            retro = raw_retro
    elif raw_retro is not None:
        if raw_retro not in JUDGE_RETRO_VALUES:
            errors.append(f"'retro' must be 'yes' or 'no' when provided (got {raw_retro!r})")
        else:
            retro = raw_retro

    retro_reason = _check_optional_str(data.get("retro_reason"), "retro_reason", errors, single_line=True)
    if retro == "yes" and not retro_reason:
        errors.append("'retro_reason' is required and must be a non-empty single-line string when 'retro' is 'yes'")
    elif retro is None and retro_reason:
        errors.append("'retro_reason' requires 'retro' to be set to 'yes' or 'no'")

    if verdict == "pass":
        normalized_notes = []
        question = None

    _raise_if_errors(errors, raw_text)
    return {
        "verdict": verdict,
        "report": report,
        "predicted": predicted,
        "retro": retro,
        "retro_reason": retro_reason,
        "decisions": normalized_decisions,
        "changes": changes,
        "notes": normalized_notes,
        "question": question,
    }


_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(`+)([^`\n]+?)\1")
_UNFENCED_RUNWELD_NOTE_RE = re.compile(r"\brunweld\s+note\b")
_TRAILING_CONT_RE = re.compile(r"(?<!\\)\\$")


def _split_shell_commands(line: str) -> list[str]:
    """Split a shell line on unquoted `&&`, `||`, or `;` and stop at unquoted `#` comments."""
    chunks: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if escaped:
            cur.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            cur.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch == "#" and (not cur or cur[-1].isspace()):
                break
            if ch == ";" or (ch == "&" and i + 1 < n and line[i + 1] == "&") or (
                ch == "|" and i + 1 < n and line[i + 1] == "|"
            ):
                chunk = "".join(cur).strip()
                if chunk:
                    chunks.append(chunk)
                cur = []
                i += 1 if ch == ";" else 2
                continue
        cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        chunks.append(tail)
    return chunks


def _extract_flag_value(args: list[str], flag: str) -> tuple[bool, str | None]:
    for idx, tok in enumerate(args):
        if tok == flag:
            if idx + 1 < len(args) and not args[idx + 1].startswith("--"):
                val = args[idx + 1].strip()
                return True, (val if val else None)
            return True, None
        if tok.startswith(flag + "="):
            val = tok.split("=", 1)[1].strip()
            return True, (val if val else None)
    return False, None


def _is_cli_placeholder(val: str) -> bool:
    s = val.strip()
    if not s:
        return False
    if (
        (s.startswith("<") and s.endswith(">"))
        or (s.startswith("[") and s.endswith("]"))
        or (s.startswith("{") and s.endswith("}"))
    ):
        return True
    return s.startswith("$") or "|" in s


def _tokenize_cli_chunk(chunk: str) -> list[str]:
    cleaned = re.sub(r"^\s*\$\s+", "", chunk).strip()
    if not cleaned:
        return []
    try:
        return shlex.split(cleaned)
    except ValueError:
        return cleaned.split()


def _validate_runweld_tokens(
    tokens: list[str],
    errors: list[str],
    *,
    allowed_commands: frozenset[str] = GUIDE_CLI_COMMANDS,
) -> None:
    if not tokens:
        return
    head = tokens[0]
    if head != "runweld" and not head.endswith("/runweld"):
        return
    if len(tokens) < 2:
        return
    subcmd = tokens[1]
    if subcmd in ("--version", "--help", "-h"):
        return
    if subcmd not in allowed_commands:
        if subcmd == "note":
            errors.append(
                'guide cites invalid command `runweld note`; use `runweld human-gate note add <task_id> --text "..." --cause <cause>`'
            )
        else:
            errors.append(f"guide cites unknown command `runweld {subcmd}`")
        return

    rest = tokens[2:]
    if subcmd == "approve":
        missing = [f for f in ("--revision", "--by", "--words") if not _extract_flag_value(rest, f)[1]]
        if missing:
            errors.append(f"guide cites `runweld approve` missing required flag(s): {', '.join(missing)}")
        return

    if subcmd == "human-gate":
        pos_idx = 0
        while pos_idx < len(rest) and rest[pos_idx].startswith("-"):
            tok = rest[pos_idx]
            if tok in ("-f", "--factory", "-p", "--project") and pos_idx + 1 < len(rest):
                pos_idx += 2
            else:
                pos_idx += 1
        if pos_idx >= len(rest):
            return
        l2 = rest[pos_idx]
        l2_rest = rest[pos_idx + 1 :]
        if l2 == "accept":
            missing = [f for f in ("--page-revision", "--by", "--words") if not _extract_flag_value(l2_rest, f)[1]]
            if missing:
                errors.append(
                    f"guide cites `runweld human-gate accept` missing required flag(s): {', '.join(missing)}"
                )
        elif l2 == "note":
            l3 = l2_rest[0] if l2_rest else ""
            if l3 not in ("add", "edit", "drop"):
                errors.append(
                    "guide cites `runweld human-gate note` without a valid subcommand (`add`, `edit`, or `drop`)"
                )
            elif l3 == "add":
                add_args = l2_rest[1:]
                _has_text, text_val = _extract_flag_value(add_args, "--text")
                _has_cause, cause_val = _extract_flag_value(add_args, "--cause")
                missing = []
                if not text_val:
                    missing.append("--text")
                if not cause_val:
                    missing.append("--cause")
                if missing:
                    errors.append(
                        f"guide cites `runweld human-gate note add` missing required flag(s): {', '.join(missing)}"
                    )
                elif cause_val and not _is_cli_placeholder(cause_val) and cause_val not in NOTE_CAUSES:
                    errors.append(
                        f"guide cites `runweld human-gate note add` with invalid `--cause` {cause_val!r} "
                        f"(expected one of {', '.join(NOTE_CAUSES)})"
                    )


def validate_guide_commands(
    guide: str,
    *,
    extra_commands: frozenset[str] | set[str] | None = None,
) -> list[str]:
    """Validate any `runweld ...` CLI invocations cited inside a human-gate review guide."""
    if not isinstance(guide, str) or not guide.strip():
        return []

    allowed = GUIDE_CLI_COMMANDS | frozenset(extra_commands) if extra_commands else GUIDE_CLI_COMMANDS
    raw_errors: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_lines: list[str] = []
    unfenced_prose_lines: list[str] = []

    def _process_fenced_block(lines: list[str]) -> None:
        buf = ""
        for raw_line in lines:
            if not buf and raw_line.lstrip().startswith("#"):
                continue
            stripped = raw_line.rstrip()
            if _TRAILING_CONT_RE.search(stripped):
                piece = stripped[:-1]
                buf = (buf + " " + piece.lstrip()) if buf else piece
                continue
            logical = (buf + " " + raw_line.lstrip()) if buf else raw_line
            buf = ""
            for chunk in _split_shell_commands(logical):
                _validate_runweld_tokens(_tokenize_cli_chunk(chunk), raw_errors, allowed_commands=allowed)
        if buf:
            for chunk in _split_shell_commands(buf):
                _validate_runweld_tokens(_tokenize_cli_chunk(chunk), raw_errors, allowed_commands=allowed)

    for line in guide.splitlines():
        if not in_fence:
            m_open = _FENCE_OPEN_RE.match(line)
            if m_open:
                marker = m_open.group(1)
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                fence_lines = []
                continue
            for m_code in _INLINE_CODE_RE.finditer(line):
                span = m_code.group(2)
                for chunk in _split_shell_commands(span):
                    _validate_runweld_tokens(_tokenize_cli_chunk(chunk), raw_errors, allowed_commands=allowed)
            unfenced_prose_lines.append(_INLINE_CODE_RE.sub("", line))
        else:
            stripped_close = line.strip()
            if (
                len(stripped_close) >= fence_len
                and set(stripped_close) == {fence_char}
            ):
                _process_fenced_block(fence_lines)
                in_fence = False
                fence_lines = []
            else:
                fence_lines.append(line)

    if in_fence and fence_lines:
        _process_fenced_block(fence_lines)

    prose = "\n".join(unfenced_prose_lines)
    if _UNFENCED_RUNWELD_NOTE_RE.search(prose):
        raw_errors.append(
            'guide cites invalid command `runweld note`; use `runweld human-gate note add <task_id> --text "..." --cause <cause>`'
        )

    return list(dict.fromkeys(raw_errors))


def _first_nonempty_line(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    for line in value.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned
    return ""


def summarize_structured_result(
    result: dict[str, Any] | None,
    *,
    raw_text: str = "",
    error: str = "",
) -> tuple[str, str]:
    """Return `(full_summary, short_summary)` for a worker attempt without raw JSON fences."""
    res = result if isinstance(result, dict) else None

    # 1. Blocked implementer payload
    if res is not None and res.get("status") == "blocked":
        reason = str(res.get("reason") or "question")
        question = str(res.get("question") or "")
        full = f"blocked ({reason}): {question}"
        short = f"blocked ({reason}): {question[:140]}"
        return full, short

    # 2. Direct narrative summary keys
    if res is not None:
        for key in ("summary", "settled", "became", "reply"):
            line = _first_nonempty_line(res.get(key))
            if line:
                return line, line[:180]

    # 3. Judge verdict payload
    if res is not None and isinstance(res.get("verdict"), str) and res["verdict"].strip():
        verdict = res["verdict"].strip()
        report_line = _first_nonempty_line(res.get("report"))
        full = f"{verdict}: {report_line}" if report_line else verdict
        return full, full[:180]

    # 4. Lander payload
    if res is not None and ("guide" in res or "history_note" in res or "merge_message" in res):
        history_line = _first_nonempty_line(res.get("history_note"))
        if history_line:
            return history_line, history_line[:180]
        merge_line = _first_nonempty_line(res.get("merge_message"))
        if merge_line:
            return merge_line, merge_line[:180]
        guide_line = _first_nonempty_line(res.get("guide")).lstrip("#").strip()
        if guide_line:
            return guide_line, guide_line[:180]
        full = "Landed commits and drafted human review guide"
        return full, full[:180]

    # 5. Verifier payload
    if res is not None and isinstance(res.get("results"), list):
        items = [r for r in res["results"] if isinstance(r, dict)]
        total = len(items)
        passed = sum(1 for r in items if r.get("outcome") == "passed")
        failed = sum(1 for r in items if r.get("outcome") == "failed")
        not_reached = sum(1 for r in items if r.get("outcome") == "not-reached")
        extras: list[str] = []
        if failed:
            extras.append(f"{failed} failed")
        if not_reached:
            extras.append(f"{not_reached} not-reached")
        suffix = f" ({', '.join(extras)})" if extras else ""
        full = f"Verified {passed}/{total} Done case(s){suffix}"
        return full, full[:180]

    # 6. Failure dicts (application_error / repair_errors) — never leak raw text/JSON
    if res is not None and ("application_error" in res or "repair_errors" in res):
        app_line = _first_nonempty_line(res.get("application_error"))
        if app_line:
            return app_line, app_line[:180]
        err_line = _first_nonempty_line(error)
        if err_line:
            return err_line, err_line[:180]
        rep_errs = res.get("repair_errors")
        if isinstance(rep_errs, list):
            for item in rep_errs:
                line = _first_nonempty_line(item)
                if line:
                    return line, line[:180]
        return "", ""

    # 7. Fallback on raw_text (strip fenced blocks; skip fence markers and bare JSON punctuation)
    if isinstance(raw_text, str) and raw_text.strip():
        stripped = _LINE_FENCED_RE.sub("", raw_text)
        stripped = _ANY_FENCED_RE.sub("", stripped)
        for line in stripped.splitlines():
            cleaned = line.strip()
            if not cleaned:
                continue
            if cleaned.startswith("```") or cleaned in ("{", "}", "[", "]", "},", "],"):
                continue
            return cleaned, cleaned[:180]

    return "", ""


def validate_lander(
    data: Any,
    *,
    require_merge_message: bool = False,
    extra_cli_commands: frozenset[str] | set[str] | None = None,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize lander (commit shaping + human review guide) output."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    guide = _check_nonempty_str(data.get("guide"), "guide", errors)
    if guide:
        errors.extend(validate_guide_commands(guide, extra_commands=extra_cli_commands))
    merge_message = _check_optional_str(data.get("merge_message"), "merge_message", errors)
    history_note = _check_optional_str(data.get("history_note"), "history_note", errors)
    if require_merge_message and not merge_message:
        errors.append("'merge_message' is required and must be a non-empty string")

    raw_shaped = data.get("commits_shaped")
    if raw_shaped is None:
        commits_shaped = True
    elif isinstance(raw_shaped, bool):
        commits_shaped = raw_shaped
    else:
        errors.append(f"'commits_shaped' must be a boolean (got {raw_shaped!r})")
        commits_shaped = True

    _raise_if_errors(errors, raw_text)
    return {
        "guide": guide,
        "merge_message": merge_message,
        "history_note": history_note,
        "commits_shaped": commits_shaped,
    }


def _check_string_list(
    value: Any,
    field: str,
    errors: list[str],
    *,
    required: bool = False,
    single_line: bool = False,
) -> list[str]:
    if value is None:
        if required:
            errors.append(f"'{field}' is required and must be a list of non-empty strings")
        return []
    if not isinstance(value, list):
        errors.append(f"'{field}' must be a list of non-empty strings")
        return []
    cleaned: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or "\0" in item:
            errors.append(f"{field}[{idx}] must be a non-empty string")
            continue
        if single_line and ("\n" in item or "\r" in item):
            errors.append(f"{field}[{idx}] must be a single-line string")
            continue
        cleaned.append(item.strip())
    return cleaned


def _normalize_scout_label(value: Any, field: str, errors: list[str]) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value or "\n" in value or "\r" in value:
        errors.append(f"'{field}' must be a non-empty single-line string")
        return ""
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    slug = slug[:40].strip("-")
    if not slug:
        errors.append(f"'{field}' must contain alphanumeric characters that normalize to a slug ([a-z0-9-]+)")
        return ""
    return slug


def validate_scout(data: Any, *, raw_text: str = "") -> dict[str, Any]:
    """Validate and normalize read-only scout reconnaissance output."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    summary = _check_nonempty_str(data.get("summary"), "summary", errors)
    findings = _check_string_list(data.get("findings"), "findings", errors, required=True)
    files = _check_string_list(data.get("files"), "files", errors, required=False, single_line=True)
    risks = _check_string_list(data.get("risks"), "risks", errors, required=False)

    _raise_if_errors(errors, raw_text)
    return {
        "summary": summary,
        "findings": findings,
        "files": files,
        "risks": risks,
    }


def validate_prototyper(data: Any, *, raw_text: str = "") -> dict[str, Any]:
    """Validate and normalize throwaway prototyper output."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    summary = _check_nonempty_str(data.get("summary"), "summary", errors)
    artifact = _check_nonempty_str(data.get("artifact"), "artifact", errors, single_line=True)
    notes = _check_string_list(data.get("notes"), "notes", errors, required=False)

    _raise_if_errors(errors, raw_text)
    return {
        "summary": summary,
        "artifact": artifact,
        "notes": notes,
    }


def validate_planner_turn(
    data: Any,
    *,
    stage: str,
    is_bug: bool = False,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize a reactive planner turn response (backward-compatible with legacy payloads)."""
    _ = (stage, is_bug)
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    reply = _check_nonempty_str(data.get("reply"), "reply", errors)

    raw_stage_action = data.get("stage_action")
    if raw_stage_action is None:
        stage_action = "continue"
    elif isinstance(raw_stage_action, str) and raw_stage_action.strip() in PLANNER_STAGE_ACTIONS:
        stage_action = raw_stage_action.strip()
    else:
        errors.append(
            f"'stage_action' must be one of {', '.join(PLANNER_STAGE_ACTIONS)} (got {raw_stage_action!r})"
        )
        stage_action = "continue"

    raw_questions = data.get("questions")
    questions: list[str] = []
    question_items: list[dict[str, Any]] = []
    if raw_questions is not None:
        if not isinstance(raw_questions, list):
            errors.append("'questions' must be a list of non-empty strings or question objects")
        else:
            for idx, item in enumerate(raw_questions):
                if isinstance(item, str):
                    if not item.strip() or "\0" in item:
                        errors.append(f"questions[{idx}] must be a non-empty string")
                        continue
                    q_txt = item.strip()
                    questions.append(q_txt)
                    question_items.append({"question": q_txt, "context": None, "options": []})
                elif isinstance(item, dict):
                    q_txt = _check_nonempty_str(item.get("question"), f"questions[{idx}].question", errors)
                    q_ctx = _check_optional_str(item.get("context"), f"questions[{idx}].context", errors)
                    q_opts = _check_string_list(item.get("options"), f"questions[{idx}].options", errors, required=False)
                    if q_txt:
                        questions.append(q_txt)
                        question_items.append({"question": q_txt, "context": q_ctx, "options": q_opts})
                else:
                    errors.append(f"questions[{idx}] must be a non-empty string or question object")

    raw_scouts = data.get("scouts")
    scouts: list[dict[str, str]] = []
    if raw_scouts is not None:
        if not isinstance(raw_scouts, list):
            errors.append("'scouts' must be a list of {label, focus, prompt} objects")
        else:
            if len(raw_scouts) > MAX_SCOUTS_PER_BATCH:
                errors.append(
                    f"'scouts' may contain at most {MAX_SCOUTS_PER_BATCH} entries per batch (got {len(raw_scouts)})"
                )
            seen_labels: set[str] = set()
            for idx, item in enumerate(raw_scouts):
                if not isinstance(item, dict):
                    errors.append(f"scouts[{idx}] must be an object")
                    continue
                label = _normalize_scout_label(item.get("label"), f"scouts[{idx}].label", errors)
                if label:
                    if label in seen_labels:
                        errors.append(f"duplicate scout label {label!r} in 'scouts' batch")
                    seen_labels.add(label)
                focus = _check_nonempty_str(item.get("focus"), f"scouts[{idx}].focus", errors)
                s_prompt = _check_nonempty_str(item.get("prompt"), f"scouts[{idx}].prompt", errors)
                scouts.append({"label": label, "focus": focus, "prompt": s_prompt})

    raw_proto = data.get("prototyper")
    prototyper: dict[str, Any] | None = None
    if raw_proto is not None:
        if not isinstance(raw_proto, dict):
            errors.append("'prototyper' must be an object with {brief, kind?, artifact_name?, skills?}")
        else:
            brief = _check_nonempty_str(raw_proto.get("brief"), "prototyper.brief", errors)
            raw_kind = raw_proto.get("kind")
            if raw_kind is None or raw_kind == "":
                p_kind = "ui"
            elif isinstance(raw_kind, str) and raw_kind.strip() in PROTOTYPER_KINDS:
                p_kind = raw_kind.strip()
            else:
                errors.append(
                    f"'prototyper.kind' must be one of {', '.join(PROTOTYPER_KINDS)} (got {raw_kind!r})"
                )
                p_kind = "ui"
            artifact_name = _check_optional_str(
                raw_proto.get("artifact_name"), "prototyper.artifact_name", errors, single_line=True
            )
            if artifact_name is not None:
                if "/" in artifact_name or "\\" in artifact_name or ".." in artifact_name or artifact_name == ".":
                    errors.append(
                        f"'prototyper.artifact_name' must be a safe basename without '/' or '..' (got {artifact_name!r})"
                    )
            proto_skills = _check_string_list(
                raw_proto.get("skills"), "prototyper.skills", errors, required=False, single_line=True
            )
            prototyper = {
                "brief": brief,
                "kind": p_kind,
                "artifact_name": artifact_name,
                **({"skills": proto_skills} if proto_skills else {}),
            }

    raw_action = data.get("action")
    if raw_action is None:
        if scouts and prototyper is not None:
            errors.append("cannot specify both 'scouts' and 'prototyper' in the same planner turn")
            action = "spawn_scouts"
        elif scouts:
            action = "spawn_scouts"
        elif prototyper is not None:
            action = "spawn_prototyper"
        elif stage_action == "ready":
            action = "ready_for_plan_gate"
        else:
            action = "ask_human"
    elif isinstance(raw_action, str) and raw_action.strip() in PLANNER_ACTIONS:
        action = raw_action.strip()
    else:
        errors.append(f"'action' must be one of {', '.join(PLANNER_ACTIONS)} (got {raw_action!r})")
        action = "ask_human"

    if action == "spawn_scouts":
        if not scouts:
            errors.append("action='spawn_scouts' requires a non-empty 'scouts' list")
        if stage_action == "ready":
            errors.append("cannot set action='spawn_scouts' with stage_action='ready'")
        if prototyper is not None:
            errors.append("cannot set 'prototyper' when action='spawn_scouts'")
    elif action == "spawn_prototyper":
        if prototyper is None:
            errors.append("action='spawn_prototyper' requires a 'prototyper' object")
        if stage_action == "ready":
            errors.append("cannot set action='spawn_prototyper' with stage_action='ready'")
        if scouts:
            errors.append("cannot set 'scouts' when action='spawn_prototyper'")
    elif action == "ready_for_plan_gate":
        stage_action = "ready"
        if questions:
            errors.append("cannot set action='ready_for_plan_gate' while open questions remain")
        if scouts:
            errors.append("cannot set non-empty 'scouts' when action='ready_for_plan_gate'")
        if prototyper is not None:
            errors.append("cannot set 'prototyper' when action='ready_for_plan_gate'")
    elif action == "ask_human":
        if stage_action == "ready":
            errors.append("cannot set action='ask_human' with stage_action='ready'")
        if scouts:
            errors.append("cannot set non-empty 'scouts' when action='ask_human'")
        if prototyper is not None:
            errors.append("cannot set 'prototyper' when action='ask_human'")

    settled = _check_optional_str(data.get("settled"), "settled", errors)
    artifact = _check_optional_str(data.get("artifact"), "artifact", errors)
    repro_command = _check_optional_str(data.get("repro_command"), "repro_command", errors)

    raw_title = data.get("title")
    title: str | None = None
    if raw_title is not None:
        if not isinstance(raw_title, str) or "\0" in raw_title:
            errors.append(
                f"'title' must be a single-line string of at most {MAX_TASK_TITLE_CHARS} characters, or null"
            )
        elif "\n" in raw_title or "\r" in raw_title:
            errors.append(
                f"'title' must be a single-line string with no newlines (at most {MAX_TASK_TITLE_CHARS} characters)"
            )
        else:
            cleaned_title = raw_title.strip()
            if len(cleaned_title) > MAX_TASK_TITLE_CHARS:
                errors.append(
                    f"'title' must be at most {MAX_TASK_TITLE_CHARS} characters (got {len(cleaned_title)}); "
                    "shorten it without truncation"
                )
            elif cleaned_title:
                title = cleaned_title

    raw_no_spec = data.get("no_spec_changes")
    if raw_no_spec is None:
        no_spec_changes = False
    elif isinstance(raw_no_spec, bool):
        no_spec_changes = raw_no_spec
    else:
        errors.append(f"'no_spec_changes' must be a boolean (got {raw_no_spec!r})")
        no_spec_changes = False

    if stage_action == "ready" and questions and action != "ready_for_plan_gate":
        errors.append("cannot set stage_action='ready' while open questions remain")

    _raise_if_errors(errors, raw_text)
    return {
        "reply": reply,
        "action": action,
        "stage_action": stage_action,
        "questions": questions,
        "question_items": question_items,
        "scouts": scouts,
        "prototyper": prototyper,
        "title": title,
        "settled": settled,
        "artifact": artifact,
        "repro_command": repro_command,
        "no_spec_changes": no_spec_changes,
    }


def validate_handoff(data: Any, *, raw_text: str = "") -> dict[str, Any]:
    """Validate and normalize a read-only handoff synthesis response."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    handoff_markdown = _check_nonempty_str(data.get("handoff_markdown"), "handoff_markdown", errors)
    summary = _check_nonempty_str(data.get("summary"), "summary", errors, single_line=True)

    _raise_if_errors(errors, raw_text)
    return {
        "handoff_markdown": handoff_markdown,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Output schema & repair prompt formatters
# ---------------------------------------------------------------------------

def _schema_body(kind: str, context: dict[str, Any]) -> str:
    if kind == "implementer_phase":
        configured_checks = list(context.get("configured_checks") or [])
        checks_hint = (
            json.dumps({c: "passed" for c in configured_checks})
            if configured_checks
            else '{"<cmd>": "passed"}'
        )
        req_note = (
            f"Suggested phase checks (optional hints): {', '.join(f'`{c}`' for c in configured_checks)}. "
            "Report at least one real local check covering your territory (`passed` or `failed: <reason>`); "
            "you may adapt or add local checks."
            if configured_checks
            else "Report at least one real local check covering your territory (`passed` or `failed: <reason>`)."
        )
        return (
            "If the phase succeeded:\n"
            "```json\n"
            "{\n"
            '  "status": "done",\n'
            '  "became": "<concise summary of what was implemented and verified>",\n'
            '  "commits": ["<commit-sha>"],\n'
            f'  "checks": {checks_hint},\n'
            '  "interfaces": "<new or changed interfaces, or null>",\n'
            '  "decisions": [\n'
            '    {"question": "...", "source": "...", "answer": "...", "why": "...", "cost": "..."}\n'
            "  ]\n"
            "}\n"
            "```\n"
            f"- {req_note}\n"
            "- `commits`, `interfaces`, and `decisions` are optional (use `[]` / `null` if none).\n\n"
            "If you are blocked and need human input or a territory grant:\n"
            "```json\n"
            "{\n"
            '  "status": "blocked",\n'
            '  "reason": "needs_grant | question | error",\n'
            '  "question": "<clear question or grant request for the human>",\n'
            '  "paths": ["<relative/path/needed>"],\n'
            '  "partial_became": "<optional summary of partial work>"\n'
            "}\n"
            "```"
        )

    if kind == "implementer_fix":
        return (
            "If the fix succeeded:\n"
            "```json\n"
            "{\n"
            '  "status": "done",\n'
            '  "became": "<concise summary of fixes applied>",\n'
            '  "commits": ["<commit-sha>"]\n'
            "}\n"
            "```\n\n"
            "If blocked:\n"
            "```json\n"
            "{\n"
            '  "status": "blocked",\n'
            '  "reason": "needs_grant | question | error",\n'
            '  "question": "<clear explanation of the blocker>"\n'
            "}\n"
            "```"
        )

    if kind == "implementer_round":
        human_note_ids = list(context.get("human_note_ids") or [])
        sources_example = (
            json.dumps({str(nid): "P1" for nid in human_note_ids})
            if human_note_ids
            else "{}"
        )
        notes_req = (
            f"You MUST include a non-empty single-line root-cause source in `note_sources` for every human note ID: {', '.join(f'#{n}' for n in human_note_ids)}."
            if human_note_ids
            else "Use an empty `note_sources` object when no human notes need a root-cause source."
        )
        return (
            "If the feedback round succeeded:\n"
            "```json\n"
            "{\n"
            '  "status": "done",\n'
            '  "became": "<concise summary of round changes>",\n'
            '  "commits": ["<commit-sha>"],\n'
            f'  "note_sources": {sources_example}\n'
            "}\n"
            "```\n"
            f"- {notes_req}\n\n"
            "If blocked:\n"
            "```json\n"
            "{\n"
            '  "status": "blocked",\n'
            '  "reason": "needs_grant | question | error",\n'
            '  "question": "<clear explanation of the blocker>"\n'
            "}\n"
            "```"
        )

    if kind == "reviewer":
        kinds_str = " | ".join(FINDING_KINDS)
        severities_str = " | ".join(FINDING_SEVERITIES)
        statuses_str = " | ".join(REVIEW_COVERAGE_STATUSES)
        scope = str(context.get("scope") or "full")
        expected_reqs = list(context.get("expected_reqs") or [])
        if scope == "full" and expected_reqs:
            example_req = expected_reqs[0]
            coverage_req = (
                f"- `coverage` is REQUIRED on this Full review and MUST include every expected requirement ID "
                f"exactly once: {', '.join(f'`{r}`' for r in expected_reqs)}.\n"
                "- Mark items requiring runtime/E2E/UI/manual verification as `\"deferred_to_verifier\"` or "
                "`\"deferred_to_human\"` (never `\"verified\"`).\n"
                "- Any `\"missing\"` entry MUST have a corresponding blocking `\"defect\"` (`major` or `critical`) in `findings` referencing that requirement ID.\n"
                "- Finish one complete pass over the diff and report all independent findings together (do not stop after the first finding)."
            )
        else:
            example_req = "done:1"
            coverage_req = (
                "- On this Delta review, `coverage` is optional and scoped ONLY to items or open gaps touched by this delta "
                "(do not re-audit untouched parts of the build).\n"
                "- Any `\"missing\"` entry in `coverage` MUST have a corresponding blocking `\"defect\"` (`major` or `critical`) in `findings` referencing that requirement ID."
                if scope == "delta"
                else "- `coverage` is optional (`[]` when no expected requirements apply). "
                     "Any `\"missing\"` entry MUST have a corresponding blocking `\"defect\"` (`major` or `critical`) in `findings` referencing that requirement ID."
            )
        return (
            "```json\n"
            "{\n"
            '  "summary": "<concise overall review summary>",\n'
            '  "findings": [\n'
            "    {\n"
            f'      "kind": "{kinds_str}",\n'
            f'      "severity": "{severities_str}",\n'
            '      "text": "<clear description of the finding, impact, and reproduction details>",\n'
            '      "where": "path/to/file.py:42",\n'
            '      "source": "<requirement ID, phase, or written rule reference, or null>",\n'
            '      "again": "<optional prior defect ID if recurring, or null>"\n'
            "    }\n"
            "  ],\n"
            '  "coverage": [\n'
            "    {\n"
            f'      "req": "{example_req}",\n'
            f'      "status": "{statuses_str}",\n'
            '      "evidence": "<file:line, test/check proof, why deferred, or what is missing>"\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n"
            "- Use `\"findings\": []` when there are no findings.\n"
            "- `where` is REQUIRED and non-empty whenever `kind` is `\"defect\"`.\n"
            "- `severity`: `critical` (data loss/security/secret leak) and `major` (broken required behavior/spec/primary path) always block; "
            "`minor` requires explicit fix or deferred-risk decision; `improvement` is polish/out-of-scope and never opens Fix. "
            "Mandatory failures (failed required check, missing Done item, broken spec rule) cannot be downgraded below `major`.\n"
            f"{coverage_req}"
        )

    if kind == "verifier":
        expected_cases = list(context.get("expected_cases") or [])
        outcomes_str = " | ".join(VERIFY_OUTCOMES)
        verdicts_str = " | ".join(COMPARISON_VERDICTS)
        cases_req = (
            f"Cover EVERY expected Done case exactly once: {', '.join(f'#{c}' for c in expected_cases)}."
            if expected_cases
            else "Report each verified Done case in `results` (or `[]` if no automated cases)."
        )
        return (
            "```json\n"
            "{\n"
            '  "summary": "<optional verification summary>",\n'
            '  "results": [\n'
            "    {\n"
            '      "case": 1,\n'
            '      "steps": [\n'
            '        {\n'
            '          "step": "setup",\n'
            f'          "outcome": "{outcomes_str}",\n'
            '          "capture": "<file under task artifacts, or null>",\n'
            '          "detail": "<explanation when failed or not-reached, or null>",\n'
            '          "mock": "<mock or substitution used, or null>"\n'
            '        }\n'
            '      ]\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n"
            f"- {cases_req}\n"
            "- Author your own clear ordered `steps` (unique single-line step names) matching how you verified the built implementation. "
            "The case outcome is derived from the step outcomes.\n"
            "- Save a fresh capture for every passed or failed step. "
            "Explain every failed or not-reached step. Continue independent checks and cleanup.\n"
            "- For visual comparison steps only (omit on non-visual steps), include optional `comparison`: "
            f'`{{"reference": "<agreed reference/prototype version or path>", "data_confirmed": true, '
            f'"conditions_comparable": true, "conditions": "<aligned viewport/theme/scale/insets/scroll/moment or null>", '
            f'"differences": "<observed differences or null>", "verdict": "{verdicts_str}"}}`. '
            "Passing is rejected when `data_confirmed` or `conditions_comparable` is false or `verdict` is "
            "`regression`, `not_comparable`, or `missing_data`; `differences` is required for `reference_update`, "
            "`accepted_deviation`, and `regression`."
        )

    if kind == "baseline_verifier":
        expected_steps = list(context.get("expected_steps") or [])
        statuses_str = " | ".join(BASELINE_VERIFIER_STATUSES)
        faults_str = " | ".join(FAULT_CATEGORIES)
        steps_req = (
            f"Cover EVERY expected baseline step ID exactly once: {', '.join(f'`{s}`' for s in expected_steps)}."
            if expected_steps
            else "Report each verified baseline step in `steps`."
        )
        example_id = expected_steps[0] if expected_steps else "requirement:db"
        return (
            "```json\n"
            "{\n"
            '  "summary": "<concise baseline readiness summary>",\n'
            '  "steps": [\n'
            "    {\n"
            f'      "id": "{example_id}",\n'
            f'      "status": "{statuses_str}",\n'
            f'      "fault_category": "{faults_str} | null",\n'
            '      "detail": "<factual observation or failure reason>",\n'
            '      "log": "<optional concise secret-free command or probe output excerpt, or null>"\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n"
            f"- {steps_req}\n"
            "- Set `fault_category` to `null` when `status` is `\"passed\"` or `\"not_applicable\"`.\n"
            "- Set `fault_category` to `\"config_error\"` for broken `run.toml` commands or planner-authored requirement/runtime/E2E instructions; "
            "`\"base_failure\"` for pre-existing failures on `base`; `\"environment_error\"` for missing local tools, dependencies, or services; "
            "and `\"unavailable\"` when an external target or device cannot be reached.\n"
            "- Provide a non-empty `detail` whenever `status` is not `\"passed\"`.\n"
            "- **Read-only on clean base:** do NOT modify tracked repository files or create Git commits, and NEVER include machine-local secret values in `summary`, `detail`, or `log`."
        )

    if kind == "judge":
        is_first = bool(context.get("is_first", False))
        open_item_ids = list(context.get("open_item_ids") or [])
        require_escalation = bool(context.get("require_human_escalation", False))
        causes_str = " | ".join(NOTE_CAUSES)
        actions_str = " | ".join(JUDGE_DECISION_ACTIONS)
        first_req = (
            "- This is the FIRST substantive verdict: `predicted` (`\"pass\"` or `\"round\"`) is REQUIRED for `pass`, `round`, and `question`."
            if is_first
            else "- `predicted` is optional on subsequent verdicts."
        )
        items_req = (
            f"- For `pass` or `round`, `decisions` MUST explicitly cover EVERY open item ID with clear justification: {', '.join(f'`{i}`' for i in open_item_ids)}."
            if open_item_ids
            else "- Use `\"decisions\": []` when there are no open items."
        )
        escalation_req = (
            "- **ESCALATION REQUIRED:** A blocking defect reached 3+ occurrences (2+ failed fixes). "
            "Emit `verdict: \"question\"` proposing a revised approach for the human owner (or `evidence-owed` with `reviewer_scope: \"full\"` first).\n"
            if require_escalation
            else ""
        )
        return (
            "For `pass`, `round`, or `question`:\n"
            "```json\n"
            "{\n"
            '  "verdict": "pass | round | question",\n'
            '  "report": "<detailed verdict rationale>",\n'
            '  "predicted": "pass | round",\n'
            '  "retro": "yes | no",\n'
            '  "retro_reason": "<concise 1-line reason when retro is yes, else null>",\n'
            '  "decisions": [\n'
            f'    {{"id": "<open-item-id>", "action": "{actions_str}", "reason": "<fix / defer-with-risk / escalate / full-review justification>"}}\n'
            "  ],\n"
            '  "changes": [\n'
            "    {\n"
            '      "behavior": "<observable behavior change in the diff>",\n'
            '      "plan_ref": "<existing Phase N, Done #N, area#rule, Round N, or Note #N reference, or null if unplanned>",\n'
            '      "unplanned_ok": false,\n'
            '      "why": "<required when plan_ref is null and unplanned_ok is true, else null>"\n'
            "    }\n"
            "  ],\n"
            '  "notes": [\n'
            f'    {{"text": "<actionable fix instruction>", "cause": "{causes_str}"}}\n'
            "  ],\n"
            '  "question": "<required for verdict=question; optional for verdict=round; null otherwise>"\n'
            "}\n"
            "```\n"
            f"{first_req}\n"
            '- `retro` (`"yes"` or `"no"`) is REQUIRED on `verdict="pass"` (optional on `round`/`question`). When `"yes"`, `retro_reason` MUST be a concise non-empty single-line reason; set `"no"` for clean, routine tasks.\n'
            f"{items_req}\n"
            f"{escalation_req}"
            "- `critical` and `major` open items ALWAYS block `pass`. Only `minor` items may be deferred via `let-through` with recorded risk.\n"
            "- `changes` is REQUIRED and MUST be non-empty for `verdict=\"pass\"`: enumerate every observable behavior change in the diff and cite an existing `plan.md` / `spec.md` item in `plan_ref` (`Phase <N>`, `Done #<N>`, `<area>#<rule>`, `Round <N>`, `Note #<N>`, or `Decision <ID>`), or `null` if unplanned.\n"
            "- Any unmapped change (`plan_ref: null`, `unplanned_ok: false`) mechanically converts `pass` into a `round`.\n"
            "- Only set `unplanned_ok: true` (with a required non-empty `why`) for clearly benign, strictly necessary incidental adjustments; they are always surfaced to the human at `human-gate`.\n"
            "- `notes` MUST be non-empty when `verdict` is `\"round\"`.\n\n"
            "For `evidence-owed` (when reviewer/verify evidence is missing, invalid, or same-area churn warrants a Full re-review from task base):\n"
            "```json\n"
            "{\n"
            '  "verdict": "evidence-owed",\n'
            '  "report": "<why evidence or Full re-review is owed>",\n'
            '  "owed": "reviewer | verify",\n'
            '  "reviewer_scope": "full | delta | null",\n'
            '  "cases": [1]\n'
            "}\n"
            "```\n"
            "- Set `\"reviewer_scope\": \"full\"` with `\"owed\": \"reviewer\"` to force a Full review from task base using the Primary reviewer."
        )

    if kind == "lander":
        require_merge = bool(context.get("require_merge_message", False))
        merge_req = (
            "- `merge_message` is REQUIRED and must be a non-empty commit/PR message."
            if require_merge
            else "- `merge_message` is optional (string or null)."
        )
        return (
            "```json\n"
            "{\n"
            '  "guide": "<complete Markdown human-gate review guide>",\n'
            '  "merge_message": "<optional final merge or PR message, or null>",\n'
            '  "history_note": "<reason for splitting or retaining multiple commits, or null>",\n'
            '  "commits_shaped": true\n'
            "}\n"
            "```\n"
            "- `guide` is REQUIRED and must be non-empty Markdown.\n"
            f"{merge_req}\n"
            "- `history_note` is REQUIRED when the final branch contains more than one commit after the base. Explain why those commits are separate. Otherwise it is optional (string or null).\n"
            "- `commits_shaped` is an optional boolean (default `true`)."
        )

    if kind == "scout":
        return (
            "```json\n"
            "{\n"
            '  "summary": "<concise summary of what was discovered>",\n'
            '  "findings": ["<concrete factual finding with path:line reference>"],\n'
            '  "files": ["path/to/inspected_file.py"],\n'
            '  "risks": ["<edge case, coupling, or pitfall noticed>"]\n'
            "}\n"
            "```\n"
            "- `summary` is REQUIRED and must be a non-empty string.\n"
            "- `findings` is REQUIRED and must be a list of non-empty strings (use `[]` only if nothing matched and `summary` explains why).\n"
            "- `files` and `risks` are optional lists of non-empty strings (use `[]` if none).\n"
            "- **Read-only mode:** do NOT edit files or create commits."
        )

    if kind == "prototyper":
        return (
            "```json\n"
            "{\n"
            '  "summary": "<concise summary of the throwaway prototype created>",\n'
            '  "artifact": "<filename or relative path inside the task artifacts directory>",\n'
            '  "notes": ["<optional variant trade-off or interaction note>"]\n'
            "}\n"
            "```\n"
            "- `summary` is REQUIRED and must be a non-empty string.\n"
            "- `artifact` is REQUIRED and must be a single-line filename or relative path pointing to an existing file strictly inside the task artifacts directory.\n"
            "- `notes` is an optional list of non-empty strings (`[]` if none).\n"
            "- Do NOT modify tracked repository files or create Git commits."
        )

    if kind == "planner_turn":
        stage = str(context.get("stage") or "clarify")
        is_bug = bool(context.get("is_bug", False))
        effective_stage = "clarify-bug" if (stage == "clarify-bug" or (stage == "clarify" and is_bug)) else stage
        actions_str = " | ".join(PLANNER_ACTIONS)
        stage_actions_str = " | ".join(PLANNER_STAGE_ACTIONS)

        if effective_stage == "clarify-bug":
            stage_notes = (
                "- **Current stage (`clarify-bug`):** reproduce the bug cleanly and clarify scope.\n"
                "- Set `artifact` to the relative or absolute path of the failing red-test or reproduction artifact once created.\n"
                "- Set `repro_command` to the exact command that reproduces the bug.\n"
                "- Use `\"action\": \"ready_for_plan_gate\"` (or `\"stage_action\": \"ready\"`) only once the bug is reproduced with both `repro_command` and an existing `artifact`, and `questions` is `[]`."
            )
        elif effective_stage == "clarify":
            stage_notes = (
                "- **Current stage (`clarify`):** gather codebase facts with `spawn_scouts` when needed, surface ambiguities in `questions` (`ask_human`), and summarize agreements in `settled`.\n"
                "- Use `\"action\": \"ready_for_plan_gate\"` (or `\"stage_action\": \"ready\"`) only once discovery is settled and `questions` is `[]`."
            )
        elif effective_stage == "prototype":
            stage_notes = (
                "- **Current stage (`prototype`):** request a throwaway preview via `spawn_prototyper` (or refine an existing artifact reported in `artifact`).\n"
                "- Use `\"action\": \"ready_for_plan_gate\"` (or `\"stage_action\": \"ready\"`) once the prototype direction is settled and `questions` is `[]`."
            )
        elif effective_stage == "plan":
            stage_notes = (
                "- **Current stage (`plan`):** write `spec.md` (if lasting product rules change, or set `\"no_spec_changes\": true`), `plan.md`, and `summary.md` directly on disk.\n"
                "- You may request `spawn_scouts` or `spawn_prototyper` if codebase facts or a throwaway preview are still needed.\n"
                "- Spec validation and plan compilation run automatically after your turn.\n"
                "- Set `\"action\": \"ready_for_plan_gate\"` (and `\"stage_action\": \"ready\"`) once `plan.md` and `summary.md` (and `spec.md` if rules change) are written and `questions` is `[]`."
            )
        else:
            stage_notes = (
                f"- **Current stage (`{effective_stage}`):** guide the human clearly and set `action` to `\"ready_for_plan_gate\"` only when no open `questions` remain."
            )

        return (
            "```json\n"
            "{\n"
            '  "reply": "<Markdown message shown directly to the human>",\n'
            f'  "action": "{actions_str}",\n'
            f'  "stage_action": "{stage_actions_str}",\n'
            '  "questions": [\n'
            '    {"question": "<open question for the human>", "context": "<optional concise proposal or background>", "options": ["<Option A>", "<Option B>"]}\n'
            "  ],\n"
            '  "scouts": [\n'
            '    {"label": "<short-slug>", "focus": "<area to inspect>", "prompt": "<specific read-only investigation question>"}\n'
            "  ],\n"
            '  "prototyper": {"brief": "<throwaway prototype brief>", "kind": "ui | logic", "artifact_name": "preview.html", "skills": ["skill-name"]},\n'
            f'  "title": "<optional refined short single-line task title (<= {MAX_TASK_TITLE_CHARS} chars), or null>",\n'
            '  "settled": "<concise summary of settled decisions, or null>",\n'
            '  "artifact": "<path to prototype or bug red-test artifact, or null>",\n'
            '  "repro_command": "<command reproducing the bug, or null>",\n'
            '  "no_spec_changes": false\n'
            "}\n"
            "```\n"
            "- `reply` is REQUIRED and must be a non-empty Markdown string written for the human.\n"
            "- `action` selects what happens next: `\"ask_human\"` (pause for human reply), `\"spawn_scouts\"` (run parallel read-only scouts listed in `scouts`), `\"spawn_prototyper\"` (run a throwaway prototyper described in `prototyper`), or `\"ready_for_plan_gate\"` (validate `spec.md` + `plan.md` + `summary.md` and pause at Iron Gate #1).\n"
            "- `questions` entries may be either structured objects `{question, context?, options?}` or plain strings (`[]` when none remain). Omit `scouts` unless `action` is `\"spawn_scouts\"`, and omit `prototyper` unless `action` is `\"spawn_prototyper\"`.\n"
            "- `prototyper.skills` is optional (list of single-line skill names from Available Skills; omit or use `[]` when unused).\n"
            "- `stage_action` defaults to `\"continue\"` and must not be `\"ready\"` while `questions` is non-empty or while spawning scouts/prototyper.\n"
            f"- `title` is optional (single-line string of at most {MAX_TASK_TITLE_CHARS} characters with no newlines, or `null` to keep the current title); overlong or multiline titles are rejected rather than truncated.\n"
            "- `settled`, `artifact`, and `repro_command` are optional strings or `null`; `no_spec_changes` is an optional boolean (default `false`).\n"
            f"{stage_notes}\n"
            "- **Never self-approve** — wait for explicit human approval."
        )

    if kind == "handoff":
        return (
            "```json\n"
            "{\n"
            '  "handoff_markdown": "<complete Markdown handoff document>",\n'
            '  "summary": "<concise single-line summary of the handoff>"\n'
            "}\n"
            "```\n"
            "- `handoff_markdown` is REQUIRED and must be a complete Markdown handoff covering:\n"
            "  - **Goal** (one sentence)\n"
            "  - **Repository** (absolute path, not branch)\n"
            "  - **Decided & why** (every decision with its rationale)\n"
            "  - **Rejected & why** (approaches or options rejected by the human or abandoned, and why)\n"
            "  - **Settled terms**\n"
            "  - **Out of scope / constraints**\n"
            "  - **Open items / next stage entry**\n"
            "  - **Receipts** (`path:line`, commit SHA, or command for every checkable claim; no secrets)\n"
            "- `summary` is REQUIRED and must be a non-empty **single-line** string.\n"
            "- **Read-only mode:** do NOT edit repository files or create commits."
        )

    raise ValueError(f"Unknown structured output schema kind: {kind!r}")


def format_output_schema(kind: str, **context: Any) -> str:
    """Return a Markdown section instructing an agent to emit a validated JSON block."""
    body = _schema_body(kind, context)
    return (
        "## Required Output Format\n\n"
        "End your final response with a **single** fenced ```` ```json ```` block matching this exact schema:\n\n"
        f"{body}\n"
    )


def format_repair_prompt(kind: str, errors: list[str], previous_output: str = "") -> str:
    """Return a concise repair prompt detailing exact validation errors for a retry turn."""
    if kind not in SCHEMA_KINDS:
        raise ValueError(f"Unknown structured output schema kind: {kind!r}")
    err_lines = "\n".join(f"- {e}" for e in errors) if errors else "- Invalid or missing JSON object."
    snippet_block = ""
    if previous_output and previous_output.strip():
        snippet = previous_output.strip()
        if len(snippet) > 1500:
            snippet = snippet[-1500:]
            snippet = "...(truncated)\n" + snippet
        snippet_block = f"\nPrevious output excerpt:\n```\n{snippet}\n```\n"
    return (
        f"Your previous `{kind}` structured JSON output failed validation with the following error(s):\n\n"
        f"{err_lines}\n"
        f"{snippet_block}\n"
        f"Fix every error above and reply with ONLY a single corrected ```` ```json ```` block matching the `{kind}` schema.\n"
    )
