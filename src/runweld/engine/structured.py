"""Zero-dependency structured JSON extraction, validation, and repair prompts for Runweld agents."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from runweld.state.schema import FINDING_KINDS, NOTE_CAUSES, VERIFY_OUTCOMES

BLOCKED_REASONS = ("needs_grant", "question", "error")
JUDGE_VERDICTS = ("pass", "round", "question", "evidence-owed")
JUDGE_DECISION_ACTIONS = ("let-through", "round")
JUDGE_OWED_KINDS = ("reviewer", "verify")
PLANNER_STAGE_ACTIONS = ("continue", "ready")
SCHEMA_KINDS = (
    "implementer_phase",
    "implementer_fix",
    "implementer_round",
    "reviewer",
    "verifier",
    "judge",
    "lander",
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
    if raw_checks is not None:
        if not isinstance(raw_checks, dict):
            errors.append("'checks' must be an object mapping command -> 'passed' | 'failed: <reason>'")
        else:
            for cmd, outcome in raw_checks.items():
                if not isinstance(cmd, str) or not cmd.strip():
                    errors.append(f"checks key must be a non-empty string (got {cmd!r})")
                    continue
                cmd_clean = cmd.strip()
                if configured_checks and cmd_clean not in configured_checks:
                    errors.append(
                        f"checks[{cmd_clean!r}] is not in configured phase checks ({', '.join(configured_checks)})"
                    )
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

    if configured_checks:
        missing_checks = [c for c in configured_checks if c not in normalized_checks]
        if missing_checks:
            errors.append(f"missing required phase check outcome(s) in 'checks': {', '.join(missing_checks)}")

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


def validate_reviewer(data: Any, *, raw_text: str = "") -> dict[str, Any]:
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

                normalized_findings.append(
                    {
                        "kind": kind_norm,
                        "text": text,
                        "where": where,
                        "source": source,
                        "again": again,
                    }
                )

    _raise_if_errors(errors, raw_text)
    return {
        "summary": summary,
        "findings": normalized_findings,
    }


def _resolve_capture_path(capture: str, search_roots: list[Path]) -> str | None:
    p = Path(capture)
    if p.is_absolute():
        return str(p.resolve()) if p.is_file() else None
    for root in search_roots:
        cand = (Path(root) / p).resolve()
        if cand.is_file():
            return str(cand)
    return None


def validate_verifier(
    data: Any,
    *,
    expected_cases: list[int],
    search_roots: list[Path] | None = None,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize E2E verifier output, verifying capture files on disk when search_roots is provided."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    raw_summary = data.get("summary")
    if raw_summary is None:
        summary = ""
    elif isinstance(raw_summary, str):
        summary = raw_summary.strip()
    else:
        errors.append("'summary' must be a string")
        summary = ""

    raw_results = data.get("results")
    if not isinstance(raw_results, list):
        errors.append("'results' must be a list of case result objects")
        raise StructuredValidationError(errors, raw_text=raw_text)

    expected_set = set(expected_cases)
    seen_cases: set[int] = set()
    normalized_results: list[dict[str, Any]] = []

    for idx, item in enumerate(raw_results):
        if not isinstance(item, dict):
            errors.append(f"results[{idx}] must be an object")
            continue

        case_val = item.get("case")
        if not _is_int(case_val):
            errors.append(f"results[{idx}].case must be an integer (got {case_val!r})")
            case_num: int | None = None
        else:
            case_num = int(case_val)
            if case_num in seen_cases:
                errors.append(f"duplicate result for case #{case_num}")
            seen_cases.add(case_num)
            if expected_cases and case_num not in expected_set:
                errors.append(f"results[{idx}].case #{case_num} is not in expected cases {expected_cases}")

        outcome = item.get("outcome")
        if not isinstance(outcome, str) or outcome not in VERIFY_OUTCOMES:
            errors.append(f"results[{idx}].outcome must be one of {', '.join(VERIFY_OUTCOMES)} (got {outcome!r})")
            outcome_norm = ""
        else:
            outcome_norm = outcome

        capture = _check_optional_str(item.get("capture"), f"results[{idx}].capture", errors)
        detail = _check_optional_str(item.get("detail"), f"results[{idx}].detail", errors)

        raw_width = item.get("width")
        width: str | None = None
        if raw_width is None:
            width = None
        elif isinstance(raw_width, str):
            width = raw_width.strip() or None
        elif _is_int(raw_width):
            width = str(raw_width)
        else:
            errors.append(f"results[{idx}].width must be a string, integer, or null")

        if outcome_norm in ("passed", "failed"):
            if not capture:
                errors.append(f"results[{idx}].capture is required when outcome is '{outcome_norm}'")
            elif search_roots is not None:
                resolved = _resolve_capture_path(capture, search_roots)
                if resolved is None:
                    errors.append(f"results[{idx}].capture file does not exist: {capture!r}")
                else:
                    capture = resolved
        elif capture and search_roots is not None:
            resolved = _resolve_capture_path(capture, search_roots)
            if resolved is not None:
                capture = resolved

        if outcome_norm and outcome_norm != "passed" and not detail:
            errors.append(f"results[{idx}].detail is required when outcome is '{outcome_norm}'")

        normalized_results.append(
            {
                "case": case_num,
                "outcome": outcome_norm,
                "capture": capture,
                "detail": detail,
                "width": width,
            }
        )

    missing_cases = [c for c in expected_cases if c not in seen_cases]
    if missing_cases:
        errors.append(f"results missing expected Done case(s): {', '.join(f'#{c}' for c in missing_cases)}")

    _raise_if_errors(errors, raw_text)
    return {
        "summary": summary,
        "results": normalized_results,
    }


def validate_judge(
    data: Any,
    *,
    is_first: bool,
    open_item_ids: list[str],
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

        _raise_if_errors(errors, raw_text)
        return {
            "verdict": "evidence-owed",
            "report": report,
            "owed": owed_norm,
            "cases": cases,
        }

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

    raw_decisions = data.get("decisions")
    normalized_decisions: list[dict[str, str]] = []
    if raw_decisions is not None:
        if not isinstance(raw_decisions, list):
            errors.append("'decisions' must be a list of {id, action, reason} objects")
        else:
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

    if verdict in ("pass", "round"):
        decided_ids = {d["id"] for d in normalized_decisions if d["id"]}
        missing_ids = [oid for oid in open_item_ids if oid not in decided_ids]
        if missing_ids:
            errors.append(f"'decisions' missing open item(s): {', '.join(missing_ids)}")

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

    _raise_if_errors(errors, raw_text)
    return {
        "verdict": verdict,
        "report": report,
        "predicted": predicted,
        "decisions": normalized_decisions,
        "notes": normalized_notes,
        "question": question,
    }


def validate_lander(
    data: Any,
    *,
    require_merge_message: bool = False,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize lander (commit shaping + human review guide) output."""
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    guide = _check_nonempty_str(data.get("guide"), "guide", errors)
    merge_message = _check_optional_str(data.get("merge_message"), "merge_message", errors)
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
        "commits_shaped": commits_shaped,
    }


def validate_planner_turn(
    data: Any,
    *,
    stage: str,
    is_bug: bool = False,
    raw_text: str = "",
) -> dict[str, Any]:
    """Validate and normalize an interactive planner turn response."""
    _ = (stage, is_bug)
    if not isinstance(data, dict):
        raise StructuredValidationError(["Expected a JSON object"], raw_text=raw_text)

    errors: list[str] = []
    reply = _check_nonempty_str(data.get("reply"), "reply", errors)

    raw_action = data.get("stage_action")
    if raw_action is None:
        stage_action = "continue"
    elif isinstance(raw_action, str) and raw_action.strip() in PLANNER_STAGE_ACTIONS:
        stage_action = raw_action.strip()
    else:
        errors.append(
            f"'stage_action' must be one of {', '.join(PLANNER_STAGE_ACTIONS)} (got {raw_action!r})"
        )
        stage_action = "continue"

    raw_questions = data.get("questions")
    questions: list[str] = []
    if raw_questions is not None:
        if not isinstance(raw_questions, list):
            errors.append("'questions' must be a list of non-empty strings")
        else:
            for idx, item in enumerate(raw_questions):
                if not isinstance(item, str) or not item.strip() or "\0" in item:
                    errors.append(f"questions[{idx}] must be a non-empty string")
                    continue
                questions.append(item.strip())

    settled = _check_optional_str(data.get("settled"), "settled", errors)
    artifact = _check_optional_str(data.get("artifact"), "artifact", errors)
    repro_command = _check_optional_str(data.get("repro_command"), "repro_command", errors)

    raw_no_spec = data.get("no_spec_changes")
    if raw_no_spec is None:
        no_spec_changes = False
    elif isinstance(raw_no_spec, bool):
        no_spec_changes = raw_no_spec
    else:
        errors.append(f"'no_spec_changes' must be a boolean (got {raw_no_spec!r})")
        no_spec_changes = False

    if stage_action == "ready" and questions:
        errors.append("cannot set stage_action='ready' while open questions remain")

    _raise_if_errors(errors, raw_text)
    return {
        "reply": reply,
        "stage_action": stage_action,
        "questions": questions,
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
            f"Required phase check keys: {', '.join(f'`{c}`' for c in configured_checks)}."
            if configured_checks
            else "Include any phase checks you ran (`passed` or `failed: <reason>`)."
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
            else '{"1": "P1 | missed"}'
        )
        notes_req = (
            f"You MUST include a non-empty single-line root-cause source in `note_sources` for every human note ID: {', '.join(f'#{n}' for n in human_note_ids)}."
            if human_note_ids
            else "Include `note_sources` mapping any human note number to its single-line root-cause source (e.g. `P1` or `missed`)."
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
        return (
            "```json\n"
            "{\n"
            '  "summary": "<concise overall review summary>",\n'
            '  "findings": [\n'
            "    {\n"
            f'      "kind": "{kinds_str}",\n'
            '      "text": "<clear description of the finding>",\n'
            '      "where": "path/to/file.py:42",\n'
            '      "source": "<optional phase or spec reference, or null>",\n'
            '      "again": "<optional prior defect ID if recurring, or null>"\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n"
            "- Use `\"findings\": []` when there are no findings.\n"
            "- `where` is REQUIRED and non-empty whenever `kind` is `\"defect\"`."
        )

    if kind == "verifier":
        expected_cases = list(context.get("expected_cases") or [])
        outcomes_str = " | ".join(VERIFY_OUTCOMES)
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
            f'      "outcome": "{outcomes_str}",\n'
            '      "capture": "<path to existing capture/screenshot file on disk>",\n'
            '      "detail": "<required explanation if outcome is failed or not-reached, else null>",\n'
            '      "width": "<optional viewport width, or null>"\n'
            "    }\n"
            "  ]\n"
            "}\n"
            "```\n"
            f"- {cases_req}\n"
            "- `capture` is REQUIRED and MUST point to a saved file on disk for `passed` and `failed`.\n"
            "- `detail` is REQUIRED and non-empty whenever `outcome` is not `passed`."
        )

    if kind == "judge":
        is_first = bool(context.get("is_first", False))
        open_item_ids = list(context.get("open_item_ids") or [])
        causes_str = " | ".join(NOTE_CAUSES)
        first_req = (
            "- This is the FIRST substantive verdict: `predicted` (`\"pass\"` or `\"round\"`) is REQUIRED for `pass`, `round`, and `question`."
            if is_first
            else "- `predicted` is optional on subsequent verdicts."
        )
        items_req = (
            f"- For `pass` or `round`, `decisions` MUST explicitly cover EVERY open item ID: {', '.join(f'`{i}`' for i in open_item_ids)}."
            if open_item_ids
            else "- Use `\"decisions\": []` when there are no open items."
        )
        return (
            "For `pass`, `round`, or `question`:\n"
            "```json\n"
            "{\n"
            '  "verdict": "pass | round | question",\n'
            '  "report": "<detailed verdict rationale>",\n'
            '  "predicted": "pass | round",\n'
            '  "decisions": [\n'
            '    {"id": "<open-item-id>", "action": "let-through | round", "reason": "<why>"}\n'
            "  ],\n"
            '  "notes": [\n'
            f'    {{"text": "<actionable fix instruction>", "cause": "{causes_str}"}}\n'
            "  ],\n"
            '  "question": "<required for verdict=question; optional for verdict=round; null otherwise>"\n'
            "}\n"
            "```\n"
            f"{first_req}\n"
            f"{items_req}\n"
            "- `notes` MUST be non-empty when `verdict` is `\"round\"`.\n\n"
            "For `evidence-owed` (only when reviewer or verify evidence is genuinely missing/invalid):\n"
            "```json\n"
            "{\n"
            '  "verdict": "evidence-owed",\n'
            '  "report": "<why evidence is owed>",\n'
            '  "owed": "reviewer | verify",\n'
            '  "cases": [1]\n'
            "}\n"
            "```"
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
            '  "commits_shaped": true\n'
            "}\n"
            "```\n"
            "- `guide` is REQUIRED and must be non-empty Markdown.\n"
            f"{merge_req}\n"
            "- `commits_shaped` is an optional boolean (default `true`)."
        )

    if kind == "planner_turn":
        stage = str(context.get("stage") or "grill")
        is_bug = bool(context.get("is_bug", False))
        effective_stage = "grill-bug" if (stage == "grill-bug" or (stage == "grill" and is_bug)) else stage
        actions_str = " | ".join(PLANNER_STAGE_ACTIONS)

        if effective_stage == "grill-bug":
            stage_notes = (
                "- **Current stage (`grill-bug`):** reproduce the bug cleanly and clarify scope.\n"
                "- Set `artifact` to the relative or absolute path of the failing red-test or reproduction artifact once created.\n"
                "- Set `repro_command` to the exact command that reproduces the bug.\n"
                "- Set `stage_action` to `\"ready\"` only once the bug is reproduced, `questions` is `[]`, and you are ready to move on."
            )
        elif effective_stage == "grill":
            stage_notes = (
                "- **Current stage (`grill`):** surface ambiguities in `questions` and summarize agreements in `settled`.\n"
                "- Set `stage_action` to `\"ready\"` only once discovery is settled and `questions` is `[]`."
            )
        elif effective_stage == "prototype":
            stage_notes = (
                "- **Current stage (`prototype`):** build or refine the prototype artifact and report its path in `artifact`.\n"
                "- Set `stage_action` to `\"ready\"` once the prototype artifact is ready and `questions` is `[]`."
            )
        elif effective_stage == "spec":
            stage_notes = (
                "- **Current stage (`spec`):** write `spec.md` directly on disk (or set `\"no_spec_changes\": true` if no product rules change).\n"
                "- Runweld automatically validates `spec.md` after your turn — do NOT run `runweld spec check` or `runweld spec approve`.\n"
                "- Set `stage_action` to `\"ready\"` once `spec.md` is ready for human approval (or `no_spec_changes` is `true`) and `questions` is `[]`."
            )
        elif effective_stage == "plan":
            stage_notes = (
                "- **Current stage (`plan`):** write `plan.md` and `summary.md` directly on disk.\n"
                "- Runweld automatically compiles and validates `plan.md` after your turn — do NOT run `runweld plan compile` or `runweld plan approve`.\n"
                "- Set `stage_action` to `\"ready\"` once `plan.md` and `summary.md` are written and `questions` is `[]`."
            )
        else:
            stage_notes = (
                f"- **Current stage (`{effective_stage}`):** guide the human clearly and set `stage_action` to `\"ready\"` only when no open `questions` remain."
            )

        return (
            "```json\n"
            "{\n"
            '  "reply": "<Markdown message shown directly to the human>",\n'
            f'  "stage_action": "{actions_str}",\n'
            '  "questions": ["<open question remaining for the human>"],\n'
            '  "settled": "<concise summary of settled decisions, or null>",\n'
            '  "artifact": "<path to prototype or bug red-test artifact, or null>",\n'
            '  "repro_command": "<command reproducing the bug, or null>",\n'
            '  "no_spec_changes": false\n'
            "}\n"
            "```\n"
            "- `reply` is REQUIRED and must be a non-empty Markdown string written for the human.\n"
            "- `stage_action` must be `\"continue\"` (default) or `\"ready\"`. You MUST NOT set `\"stage_action\": \"ready\"` while `questions` is non-empty.\n"
            "- `questions` is an optional list of non-empty strings (`[]` when none remain).\n"
            "- `settled`, `artifact`, and `repro_command` are optional strings or `null`; `no_spec_changes` is an optional boolean (default `false`).\n"
            f"{stage_notes}\n"
            "- **Never run `runweld` CLI commands and never self-approve** — Runweld automatically validates `spec.md`/`plan.md`, saves progress, and waits for explicit human approval."
        )

    if kind == "handoff":
        return (
            "```json\n"
            "{\n"
            '  "handoff_markdown": "<complete Markdown handoff document>",\n'
            '  "summary": "<concise single-line summary of the handoff>"\n'
            "}\n"
            "```\n"
            "- `handoff_markdown` is REQUIRED and must be a complete Markdown handoff following `workflow/handoff/GUIDE.md`, covering:\n"
            "  - **Goal** (one sentence)\n"
            "  - **Repository** (absolute path, not branch)\n"
            "  - **Decided & why** (every decision with its rationale)\n"
            "  - **Rejected & why** (approaches or options rejected by the human or abandoned, and why)\n"
            "  - **Settled terms**\n"
            "  - **Out of scope / constraints**\n"
            "  - **Open items / next stage entry**\n"
            "  - **Receipts** (`path:line`, commit SHA, or command for every checkable claim; no secrets)\n"
            "- `summary` is REQUIRED and must be a non-empty **single-line** string.\n"
            "- **Read-only mode:** do NOT edit repository files, do NOT create commits, and do NOT invoke `runweld` CLI commands."
        )

    raise ValueError(f"Unknown structured output schema kind: {kind!r}")


def format_output_schema(kind: str, **context: Any) -> str:
    """Return a Markdown section instructing an agent to emit a validated JSON block without calling runweld CLI."""
    body = _schema_body(kind, context)
    return (
        "## Required Output Format\n\n"
        "**Do NOT invoke any `runweld` CLI commands.** The Runweld orchestrator records all state transitions, "
        "findings, results, and verdicts automatically from your structured response.\n\n"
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
        "**Do NOT invoke any `runweld` CLI commands.** Fix every error above and reply with ONLY a single "
        f"corrected ```` ```json ```` block matching the `{kind}` schema.\n"
    )
