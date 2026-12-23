"""Pure domain logic for finding severity tiers, recurrence matching, and same-area churn detection (Layer 0)."""

from __future__ import annotations

import re
from typing import Any, Collection

from runweld.core.schema import (
    FINDING_SEVERITIES,
    default_finding_severity,
)

BLOCKING_SEVERITIES = ("critical", "major")
NON_FIX_SEVERITIES = ("improvement",)

_SPEC_RULE_RE = re.compile(r"\b([a-z0-9][a-z0-9-]*#[a-z0-9][a-z0-9-]*)\b")
_DONE_REF_RE = re.compile(r"\bdone(?:\s+case)?\s*(?::|#\s*)(\d+)\b", re.IGNORECASE)
_CASE_REF_RE = re.compile(r"\bcase\s*#\s*(\d+)\b", re.IGNORECASE)
_ASSIGNMENT_FIX_RE = re.compile(r"-fix-(\d+)(?:-full)?$")
_WHERE_LINE_RE = re.compile(r"^(.*?)(?::(\d+)(?:[:-]\d+)?|#L(\d+)(?:-L?\d+)?)$")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9]+")

_MANDATORY_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:required|mandatory)\s+check\b.*\b(?:fail|failed|failing|broken|error|exit)\b"
            r"|\b(?:fail|failed|failing)\s+(?:required|mandatory)\s+check\b",
            re.IGNORECASE,
        ),
        "describes a failed required check",
    ),
    (
        re.compile(
            r"\b(?:missing|absent|unimplemented|omitted)\b.{0,40}\bdone(?:\s+(?:case|item))?\s*#?\s*\d+\b"
            r"|\bdone(?:\s+(?:case|item))?\s*#?\s*\d+\b.{0,40}\b(?:missing|absent|unimplemented|not\s+implemented)\b",
            re.IGNORECASE,
        ),
        "describes a missing required Done item",
    ),
    (
        re.compile(
            r"\b(?:violat(?:es|ed|ing|ion)|break(?:s|ing)?|broken|breach(?:es|ed)?)\b.{0,40}\bspec(?:\s+rule)?\b"
            r"|\bspec(?:\s+rule)?\b.{0,40}\b(?:violat(?:es|ed|ing|ion)|broken|breach(?:es|ed)?)\b",
            re.IGNORECASE,
        ),
        "describes a broken product spec rule",
    ),
)

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "because", "been", "being",
    "but", "by", "can", "cannot", "code", "could", "defect", "did", "do",
    "does", "done", "during", "each", "error", "fail", "failed", "failing",
    "fails", "file", "fix", "fixed", "for", "from", "function", "get", "had",
    "has", "have", "in", "incorrect", "into", "is", "issue", "it", "its",
    "line", "may", "method", "might", "module", "must", "no", "not", "of",
    "on", "only", "or", "other", "our", "problem", "remain", "remains",
    "same", "should", "so", "some", "still", "such", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "to", "under", "use",
    "used", "using", "was", "were", "what", "when", "where", "which", "while",
    "will", "with", "without", "would", "wrong",
})


def normalize_finding_severity(kind: str, severity: str | None) -> str:
    """Validate and normalize finding severity, applying kind-based defaults when omitted."""
    if severity is None or severity == "":
        return default_finding_severity(kind)
    cleaned = severity.strip().lower()
    if cleaned not in FINDING_SEVERITIES:
        raise ValueError(
            f"invalid severity {severity!r} (expected one of {', '.join(FINDING_SEVERITIES)})"
        )
    return cleaned


def finding_references_req(finding: dict[str, Any], req_id: str) -> bool:
    """Return True when a `defect` finding references `req_id` in its `source` or `text`."""
    if finding.get("kind") != "defect":
        return False
    haystack = " ".join(
        part.strip().lower()
        for part in (finding.get("source"), finding.get("text"))
        if isinstance(part, str) and part.strip()
    )
    if not haystack:
        return False
    req_low = req_id.strip().lower()
    if not req_low:
        return False

    def _matches_token(tok: str) -> bool:
        return bool(re.search(r"(?<![a-z0-9_#:-])" + re.escape(tok) + r"(?![a-z0-9_#:-])", haystack))

    if _matches_token(req_low):
        return True
    if req_low.startswith("done:"):
        suffix = req_low.removeprefix("done:").strip()
        if suffix.isdigit():
            if re.search(rf"\bdone(?:\s+case)?\s*#?\s*{re.escape(suffix)}\b", haystack):
                return True
    elif req_low.startswith("spec:"):
        rule_ref = req_low.removeprefix("spec:").strip()
        if rule_ref and _matches_token(rule_ref):
            return True
    return False


def mandatory_failure_reason(
    finding: dict[str, Any],
    *,
    missing_reqs: Collection[str] | None = None,
    required_checks: Collection[str] | None = None,
) -> str | None:
    """Return a reason string when `finding` represents a mandatory failure that cannot be downgraded."""
    kind = str(finding.get("kind") or "")
    source = str(finding.get("source") or "").strip()
    text = str(finding.get("text") or "").strip()

    if missing_reqs:
        for req_id in missing_reqs:
            if isinstance(req_id, str) and req_id.strip() and finding_references_req(finding, req_id):
                return f"references missing required coverage item {req_id!r}"

    if kind not in ("defect", "convention"):
        return None

    source_low = source.lower()
    if source_low.startswith("spec:") or _SPEC_RULE_RE.search(source_low):
        return f"references product spec rule {source!r}"
    if source_low.startswith("done:") or _DONE_REF_RE.search(source_low) or _CASE_REF_RE.search(source_low):
        return f"references required Done item {source!r}"
    if source_low.startswith("check:") or "required check" in source_low or "mandatory check" in source_low:
        return f"references failed required check {source!r}"

    if required_checks:
        haystack = f"{source} {text}".lower()
        for cmd in required_checks:
            c = str(cmd or "").strip().lower()
            if not c:
                continue
            if source_low == c or (
                len(c) >= 4
                and c in haystack
                and re.search(r"\b(?:fail|failed|failing|broken|exit\s+[1-9]|non-zero)\b", haystack)
            ):
                return f"references failed required check {cmd!r}"

    for pattern, reason in _MANDATORY_TEXT_PATTERNS:
        if pattern.search(text):
            return reason

    return None


def effective_finding_severity(
    finding: dict[str, Any],
    *,
    missing_reqs: Collection[str] | None = None,
    required_checks: Collection[str] | None = None,
) -> str:
    """Compute effective finding severity, preventing mandatory failures from bypassing blocking."""
    kind = str(finding.get("kind") or "observation")
    raw_sev = finding.get("severity")
    if isinstance(raw_sev, str) and raw_sev.strip().lower() in FINDING_SEVERITIES:
        sev = raw_sev.strip().lower()
    else:
        sev = default_finding_severity(kind)

    if sev not in BLOCKING_SEVERITIES and mandatory_failure_reason(
        finding,
        missing_reqs=missing_reqs,
        required_checks=required_checks,
    ):
        return "major"
    return sev


def finding_opens_fix(
    finding: dict[str, Any],
    *,
    missing_reqs: Collection[str] | None = None,
    required_checks: Collection[str] | None = None,
) -> bool:
    """Return True when a finding is eligible to open a local Fix."""
    if str(finding.get("kind") or "") not in ("defect", "convention"):
        return False
    sev = effective_finding_severity(finding, missing_reqs=missing_reqs, required_checks=required_checks)
    return sev not in NON_FIX_SEVERITIES


def finding_requires_judge_decision(
    finding: dict[str, Any],
    *,
    missing_reqs: Collection[str] | None = None,
    required_checks: Collection[str] | None = None,
) -> bool:
    """Return True when an open finding requires an explicit Judge decision."""
    if str(finding.get("kind") or "") not in ("defect", "convention", "unjudged"):
        return False
    sev = effective_finding_severity(finding, missing_reqs=missing_reqs, required_checks=required_checks)
    return sev not in NON_FIX_SEVERITIES


def finding_blocks_pass(
    finding: dict[str, Any],
    *,
    missing_reqs: Collection[str] | None = None,
    required_checks: Collection[str] | None = None,
) -> bool:
    """Return True when an open finding has blocking severity (`critical` or `major`)."""
    if str(finding.get("kind") or "") not in ("defect", "convention", "unjudged"):
        return False
    sev = effective_finding_severity(finding, missing_reqs=missing_reqs, required_checks=required_checks)
    return sev in BLOCKING_SEVERITIES


def parse_where_location(where: str | None) -> tuple[str | None, int | None]:
    """Normalize a finding `where` string (`path/to/file.py:42`) into `(rel_path, line)`."""
    if not isinstance(where, str) or not where.strip():
        return None, None
    cleaned = where.strip().strip("`\"'()[]")
    cleaned = cleaned.replace("\\", "/")
    m = _WHERE_LINE_RE.match(cleaned)
    line: int | None = None
    if m:
        path_part = m.group(1).strip()
        line_str = m.group(2) or m.group(3)
        if line_str and line_str.isdigit():
            line = int(line_str)
    else:
        path_part = cleaned
    while path_part.startswith("./"):
        path_part = path_part[2:]
    path_part = path_part.rstrip(":/")
    if not path_part:
        return None, line
    return path_part, line


def normalize_finding_source(source: str | None) -> str | None:
    """Canonicalize specific rule/requirement references (`spec:<area>#<rule>`, `done:<n>`)."""
    if not isinstance(source, str) or not source.strip():
        return None
    raw = source.strip().lower()
    if raw.startswith("spec:"):
        rule = raw.removeprefix("spec:").strip()
        return f"spec:{rule}" if rule else None
    m_spec = _SPEC_RULE_RE.search(raw)
    if m_spec:
        return f"spec:{m_spec.group(1)}"
    if raw.startswith("done:"):
        suffix = raw.removeprefix("done:").strip()
        if suffix.isdigit():
            return f"done:{int(suffix)}"
    m_done = _DONE_REF_RE.search(raw) or _CASE_REF_RE.search(raw)
    if m_done:
        return f"done:{int(m_done.group(1))}"
    return raw


def _stem_token(tok: str) -> str:
    if len(tok) <= 3:
        return tok
    if tok.endswith("ies") and len(tok) >= 5:
        return tok[:-3] + "y"
    if tok.endswith("ation") and len(tok) >= 8:
        return tok[:-5]
    if tok.endswith("tion") and len(tok) >= 7:
        return tok[:-4]
    if tok.endswith("ing") and len(tok) >= 6:
        stem = tok[:-3]
        if len(stem) >= 3 and stem[-1] == stem[-2] and stem[-1] not in "lsz":
            stem = stem[:-1]
        return stem
    if tok.endswith("ed") and len(tok) >= 5:
        stem = tok[:-2]
        if len(stem) >= 3 and stem[-1] == stem[-2] and stem[-1] not in "lsz":
            stem = stem[:-1]
        return stem
    if tok.endswith("es") and len(tok) >= 5 and tok[-3] in ("s", "x", "z", "h", "c"):
        return tok[:-2]
    if tok.endswith("s") and not tok.endswith("ss") and len(tok) >= 4:
        stem = tok[:-1]
        if stem.endswith("e") and len(stem) >= 6:
            return stem[:-1]
        return stem
    if tok.endswith("e") and len(tok) >= 6:
        return tok[:-1]
    return tok


def _symptom_tokens(finding: dict[str, Any]) -> set[str]:
    text = str(finding.get("text") or "")
    expanded = _CAMEL_BOUNDARY_RE.sub(r"\1 \2", text).lower()
    tokens: set[str] = set()
    for raw in _TOKEN_RE.findall(expanded):
        if raw.isdigit() or raw in _STOPWORDS:
            continue
        stemmed = _stem_token(raw)
        if len(stemmed) >= 2 and stemmed not in _STOPWORDS:
            tokens.add(stemmed)
    return tokens


def _is_specific_rule_source(norm_source: str | None) -> bool:
    return bool(norm_source and (norm_source.startswith("spec:") or norm_source.startswith("done:")))


def _lines_close(line_a: int | None, line_b: int | None, *, max_dist: int = 15) -> bool:
    return line_a is not None and line_b is not None and abs(line_a - line_b) <= max_dist


def findings_match_same_defect(
    curr: dict[str, Any],
    prev: dict[str, Any],
    *,
    prev_cycle_id: int | None = None,
) -> tuple[bool, str]:
    """Return `(matched, reason)` indicating whether `curr` and `prev` describe the same defect."""
    again_raw = curr.get("again")
    if isinstance(again_raw, str) and again_raw.strip():
        again = again_raw.strip()
        prev_id = str(prev.get("id") or "").strip()
        if prev_id and (
            again == prev_id
            or (prev_cycle_id is not None and again == f"cycle-{prev_cycle_id}:{prev_id}")
        ):
            return True, "explicit_again"

    curr_kind = str(curr.get("kind") or "")
    prev_kind = str(prev.get("kind") or "")
    if curr_kind != prev_kind and not ({curr_kind, prev_kind} <= {"defect", "convention"}):
        return False, ""

    src_a = normalize_finding_source(curr.get("source"))
    src_b = normalize_finding_source(prev.get("source"))
    if _is_specific_rule_source(src_a) and _is_specific_rule_source(src_b) and src_a != src_b:
        return False, ""

    file_a, line_a = parse_where_location(curr.get("where"))
    file_b, line_b = parse_where_location(prev.get("where"))
    toks_a = _symptom_tokens(curr)
    toks_b = _symptom_tokens(prev)
    shared = toks_a & toks_b
    min_len = min(len(toks_a), len(toks_b))
    union_len = len(toks_a | toks_b)
    overlap = (len(shared) / min_len) if min_len > 0 else 0.0
    jaccard = (len(shared) / union_len) if union_len > 0 else 0.0

    # Exact normalized text match on same file (or both unlocated)
    norm_text_a = " ".join(str(curr.get("text") or "").lower().split())
    norm_text_b = " ".join(str(prev.get("text") or "").lower().split())
    if norm_text_a and norm_text_a == norm_text_b and (file_a == file_b or not file_a or not file_b):
        return True, "exact_text"

    if file_a and file_b and file_a != file_b:
        # Different files only match if citing the exact same spec rule with strong symptom overlap.
        if src_a and src_a == src_b and src_a.startswith("spec:") and len(shared) >= 2 and overlap >= 0.50:
            return True, "spec_rule_moved_file"
        return False, ""

    # Same file (or at least one has no file location)
    if src_a and src_a == src_b and src_a.startswith("spec:"):
        if len(shared) >= 2 or overlap >= 0.30 or (len(shared) >= 1 and _lines_close(line_a, line_b, max_dist=20)):
            return True, "normalized_spec_rule"

    if len(shared) >= 3 and overlap >= 0.45:
        return True, "normalized_symptom"
    if len(shared) >= 2 and jaccard >= 0.35:
        return True, "normalized_symptom"
    if len(shared) >= 2 and overlap >= 0.50 and _lines_close(line_a, line_b, max_dist=15):
        return True, "normalized_location_symptom"

    return False, ""


def _assignment_fix_index(assignment: Any) -> int:
    if not isinstance(assignment, str) or not assignment.strip():
        return 0
    m = _ASSIGNMENT_FIX_RE.search(assignment.strip())
    return int(m.group(1)) if m else 0


def _finding_epoch(cycle_id: int, finding: dict[str, Any]) -> tuple[int, int]:
    return (cycle_id, _assignment_fix_index(finding.get("assignment")))


def _cycle_missing_reqs(cycles: list[dict[str, Any]]) -> set[str]:
    missing: set[str] = set()
    for c in cycles:
        for rev in c.get("reviews") or []:
            if not isinstance(rev, dict):
                continue
            for entry in rev.get("coverage") or []:
                if not isinstance(entry, dict):
                    continue
                req = str(entry.get("req") or "").strip()
                status = str(entry.get("status") or "").strip()
                if not req:
                    continue
                if status == "missing":
                    missing.add(req)
                elif status in ("verified", "deferred_to_verifier", "deferred_to_human"):
                    missing.discard(req)
    return missing


def _required_check_cmds(state: dict[str, Any]) -> set[str]:
    checks_cfg = (state.get("run") or {}).get("checks") or {}
    return {
        str(c).strip()
        for c in (checks_cfg.get("required") or [])
        if isinstance(c, str) and c.strip()
    }


def _collect_fix_touched_files(
    fix: dict[str, Any],
    cycle_findings_by_id: dict[str, dict[str, Any]],
) -> set[str]:
    touched: set[str] = set()
    for raw in fix.get("touched_files") or []:
        rel, _ = parse_where_location(raw)
        if rel:
            touched.add(rel)
    for item in fix.get("items") or []:
        if not isinstance(item, dict):
            continue
        rel, _ = parse_where_location(item.get("where"))
        if rel:
            touched.add(rel)
        iid = str(item.get("id") or "").strip()
        if iid and iid in cycle_findings_by_id:
            rel_f, _ = parse_where_location(cycle_findings_by_id[iid].get("where"))
            if rel_f:
                touched.add(rel_f)
        summary = str(item.get("summary") or "").strip()
        if summary:
            first_tok = summary.split()[0]
            if "/" in first_tok or ":" in first_tok:
                rel_s, _ = parse_where_location(first_tok)
                if rel_s and ("/" in rel_s or "." in rel_s):
                    touched.add(rel_s)
    return touched


def _collect_round_touched_files(
    rnd: dict[str, Any],
    prior_cycle: dict[str, Any] | None,
) -> set[str]:
    touched: set[str] = set()
    for raw in rnd.get("touched_files") or []:
        rel, _ = parse_where_location(raw)
        if rel:
            touched.add(rel)
    if prior_cycle is not None:
        for f in prior_cycle.get("findings") or []:
            if isinstance(f, dict) and f.get("status", "open") == "open":
                rel, _ = parse_where_location(f.get("where"))
                if rel:
                    touched.add(rel)
    return touched


def analyze_defect_history(
    state: dict[str, Any],
    *,
    cycle: dict[str, Any] | None = None,
    head: str | None = None,
) -> dict[str, Any]:
    """Analyze defect recurrence, single-pass deduplication, and same-area churn across task history."""
    del head
    all_cycles = [c for c in ((state.get("review") or {}).get("cycles") or []) if isinstance(c, dict)]
    if not all_cycles:
        return {
            "groups": [],
            "open_by_id": {},
            "recurrence_history": [],
            "area_churn": [],
            "same_area_churn": False,
            "max_occurrences": 0,
            "needs_root_cause_brief": False,
            "stop_local_fix": False,
            "requires_human_escalation": False,
            "escalation_reasons": [],
        }

    target_cycle = cycle if cycle is not None else all_cycles[-1]
    target_cycle_id = int(target_cycle.get("id") or len(all_cycles))
    cycles: list[dict[str, Any]] = []
    for c in all_cycles:
        cycles.append(c)
        if int(c.get("id") or 0) == target_cycle_id:
            break

    missing_reqs = _cycle_missing_reqs(cycles)
    req_checks = _required_check_cmds(state)

    # 1. Group findings across cycles & passes, deduplicating within the same revision epoch.
    groups: list[dict[str, Any]] = []
    finding_to_group: dict[tuple[int, str], int] = {}

    for c in cycles:
        cid = int(c.get("id") or 1)
        for f in c.get("findings") or []:
            if not isinstance(f, dict):
                continue
            fid = str(f.get("id") or "").strip()
            if not fid:
                continue
            epoch = _finding_epoch(cid, f)
            sev = effective_finding_severity(f, missing_reqs=missing_reqs, required_checks=req_checks)
            rel_file, line = parse_where_location(f.get("where"))
            norm_src = normalize_finding_source(f.get("source"))

            matched_idx: int | None = None
            match_reason = ""
            # Try explicit `again` match first (preferring most recent matching finding).
            if isinstance(f.get("again"), str) and f["again"].strip():
                for g_idx in range(len(groups) - 1, -1, -1):
                    for prev_entry in reversed(groups[g_idx]["entries"]):
                        ok, why = findings_match_same_defect(
                            f,
                            prev_entry["finding"],
                            prev_cycle_id=prev_entry["cycle_id"],
                        )
                        if ok and why == "explicit_again":
                            matched_idx = g_idx
                            match_reason = why
                            break
                    if matched_idx is not None:
                        break

            # Otherwise try normalized rule/symptom matching (most recent group first).
            if matched_idx is None:
                for g_idx in range(len(groups) - 1, -1, -1):
                    for prev_entry in reversed(groups[g_idx]["entries"]):
                        ok, why = findings_match_same_defect(
                            f,
                            prev_entry["finding"],
                            prev_cycle_id=prev_entry["cycle_id"],
                        )
                        if ok:
                            matched_idx = g_idx
                            match_reason = why
                            break
                    if matched_idx is not None:
                        break

            entry = {
                "cycle_id": cid,
                "id": fid,
                "kind": str(f.get("kind") or ""),
                "severity": sev,
                "where": f.get("where"),
                "file": rel_file,
                "line": line,
                "source": f.get("source"),
                "norm_source": norm_src,
                "text": str(f.get("text") or ""),
                "again": f.get("again"),
                "assignment": f.get("assignment"),
                "range": f.get("range"),
                "status": str(f.get("status") or "open"),
                "epoch": epoch,
                "match_reason": match_reason,
                "finding": f,
            }

            if matched_idx is None:
                matched_idx = len(groups)
                groups.append(
                    {
                        "key": f"defect-group-{matched_idx + 1}",
                        "entries": [entry],
                        "epochs": [epoch],
                    }
                )
            else:
                grp = groups[matched_idx]
                grp["entries"].append(entry)
                if epoch not in grp["epochs"]:
                    grp["epochs"].append(epoch)
            finding_to_group[(cid, fid)] = matched_idx

    # 2. Collect completed code-modification events (fixes and rounds) and their touched files & addressed groups.
    modifications: list[dict[str, Any]] = []
    rounds_by_n = {
        int(r["n"]): r
        for r in (state.get("rounds") or [])
        if isinstance(r, dict) and isinstance(r.get("n"), int)
    }

    for idx_c, c in enumerate(cycles):
        cid = int(c.get("id") or 1)
        if idx_c > 0 and c.get("round") is not None:
            rnd = rounds_by_n.get(int(c["round"]))
            if rnd and rnd.get("status") == "done":
                prev_c = cycles[idx_c - 1]
                prev_cid = int(prev_c.get("id") or cid - 1)
                touched = _collect_round_touched_files(rnd, prev_c)
                addressed_groups = {
                    finding_to_group[(prev_cid, str(pf.get("id") or ""))]
                    for pf in (prev_c.get("findings") or [])
                    if isinstance(pf, dict)
                    and pf.get("status", "open") == "open"
                    and (prev_cid, str(pf.get("id") or "")) in finding_to_group
                }
                raw_rep = rnd.get("report")
                rep: dict[str, Any] = raw_rep if isinstance(raw_rep, dict) else {}
                modifications.append(
                    {
                        "kind": "round",
                        "label": f"Round {rnd['n']}",
                        "cycle_id": cid,
                        "epoch_before": (prev_cid, len([fx for fx in (prev_c.get("fixes") or []) if fx.get("status") == "done"])),
                        "epoch_after": (cid, 0),
                        "touched_files": touched,
                        "addressed_groups": addressed_groups,
                        "addressed_ids": [
                            str(pf.get("id"))
                            for pf in (prev_c.get("findings") or [])
                            if isinstance(pf, dict) and pf.get("status", "open") == "open" and pf.get("id")
                        ],
                        "became": str(rep.get("became") or ""),
                        "commits": list(rep.get("commits") or []),
                    }
                )

        c_findings_by_id = {
            str(f.get("id") or ""): f
            for f in (c.get("findings") or [])
            if isinstance(f, dict) and f.get("id")
        }
        done_fix_n = 0
        for fx in c.get("fixes") or []:
            if not isinstance(fx, dict) or fx.get("status") != "done":
                continue
            done_fix_n += 1
            touched = _collect_fix_touched_files(fx, c_findings_by_id)
            addressed_groups: set[int] = set()
            addressed_ids: list[str] = []
            for item in fx.get("items") or []:
                if not isinstance(item, dict):
                    continue
                iid = str(item.get("id") or "").strip()
                if iid:
                    addressed_ids.append(iid)
                    if (cid, iid) in finding_to_group:
                        addressed_groups.add(finding_to_group[(cid, iid)])
            raw_fx_rep = fx.get("report")
            fx_rep: dict[str, Any] = raw_fx_rep if isinstance(raw_fx_rep, dict) else {}
            modifications.append(
                {
                    "kind": "fix",
                    "label": f"Cycle {cid} Fix {fx.get('n', done_fix_n)}",
                    "cycle_id": cid,
                    "epoch_before": (cid, done_fix_n - 1),
                    "epoch_after": (cid, done_fix_n),
                    "touched_files": touched,
                    "addressed_groups": addressed_groups,
                    "addressed_ids": addressed_ids,
                    "became": str(fx_rep.get("became") or ""),
                    "commits": list(fx_rep.get("commits") or []),
                }
            )

    # 3. Inspect active cycle open findings: compute occurrences, deduplicate same-epoch duplicates, detect area churn.
    open_by_id: dict[str, dict[str, Any]] = {}
    recurrence_history: list[dict[str, Any]] = []
    area_churn: list[dict[str, Any]] = []
    seen_churn_keys: set[tuple[str, str, str]] = set()

    # Map (group_idx, epoch) -> canonical open finding id in target cycle
    canonical_for_group_epoch: dict[tuple[int, tuple[int, int]], str] = {}
    duplicates_for_canonical: dict[str, list[str]] = {}

    active_findings = [
        f for f in (target_cycle.get("findings") or [])
        if isinstance(f, dict) and str(f.get("status") or "open") == "open" and f.get("id")
    ]

    for f in active_findings:
        fid = str(f["id"])
        g_idx = finding_to_group.get((target_cycle_id, fid))
        if g_idx is None:
            continue
        grp = groups[g_idx]
        epoch = _finding_epoch(target_cycle_id, f)
        ge_key = (g_idx, epoch)
        if ge_key in canonical_for_group_epoch:
            canon_id = canonical_for_group_epoch[ge_key]
            duplicates_for_canonical.setdefault(canon_id, []).append(fid)
            is_dup = True
        else:
            canonical_for_group_epoch[ge_key] = fid
            duplicates_for_canonical.setdefault(fid, [])
            is_dup = False

        distinct_epochs = sorted(set(grp["epochs"]))
        occurrences = len(distinct_epochs)
        failed_fixes = max(0, occurrences - 1)
        sev = effective_finding_severity(f, missing_reqs=missing_reqs, required_checks=req_checks)
        rel_file, _line = parse_where_location(f.get("where"))
        first_epoch = distinct_epochs[0]

        # Prior occurrences (from strictly earlier epochs)
        prior_occurrences: list[dict[str, Any]] = []
        seen_prior_epochs: set[tuple[int, int]] = set()
        for ent in grp["entries"]:
            if ent["epoch"] < epoch and ent["epoch"] not in seen_prior_epochs:
                seen_prior_epochs.add(ent["epoch"])
                prior_occurrences.append(
                    {
                        "cycle": ent["cycle_id"],
                        "id": ent["id"],
                        "assignment": ent["assignment"],
                        "where": ent["where"],
                        "text": ent["text"],
                        "match_reason": ent["match_reason"] or "initial",
                    }
                )

        # Prior modification attempts that intervened between earlier occurrences and this one
        prior_attempts: list[dict[str, Any]] = []
        for mod in modifications:
            if mod["epoch_after"] <= epoch and mod["epoch_before"] >= first_epoch:
                if g_idx in mod["addressed_groups"] or (rel_file and rel_file in mod["touched_files"]):
                    prior_attempts.append(
                        {
                            "label": mod["label"],
                            "kind": mod["kind"],
                            "became": mod["became"],
                            "commits": mod["commits"],
                            "addressed_ids": mod["addressed_ids"],
                            "touched_files": sorted(mod["touched_files"]),
                        }
                    )

        # Detect same-area regression / ping-pong for open blocking findings
        finding_churn_events: list[dict[str, Any]] = []
        if not is_dup and rel_file and finding_blocks_pass(f, missing_reqs=missing_reqs, required_checks=req_checks):
            for mod in modifications:
                if rel_file not in mod["touched_files"] or epoch < mod["epoch_after"]:
                    continue
                # Case 1: New blocking defect appeared in an area that an earlier fix/round just modified.
                if first_epoch >= mod["epoch_after"]:
                    ckey = (rel_file, fid, mod["label"])
                    ev = {
                        "area": rel_file,
                        "reason": "new_defect_in_fixed_area",
                        "finding_id": fid,
                        "severity": sev,
                        "triggered_by": mod["label"],
                        "prior_addressed_ids": list(mod["addressed_ids"]),
                        "summary": (
                            f"New blocking {sev} defect `{fid}` in `{rel_file}` after "
                            f"{mod['label']} modified `{rel_file}`"
                        ),
                    }
                    finding_churn_events.append(ev)
                    if ckey not in seen_churn_keys:
                        seen_churn_keys.add(ckey)
                        area_churn.append(ev)
                # Case 2: Ping-pong reopening — a fix for a DIFFERENT defect in the same file reopened this prior defect.
                elif (
                    g_idx not in mod["addressed_groups"]
                    and mod["addressed_groups"]
                    and any(
                        ent["epoch"] <= mod["epoch_before"] and ent["status"] == "fixed"
                        for ent in grp["entries"]
                    )
                ):
                    ckey = (rel_file, fid, mod["label"])
                    ev = {
                        "area": rel_file,
                        "reason": "reopened_defect_in_fixed_area",
                        "finding_id": fid,
                        "severity": sev,
                        "triggered_by": mod["label"],
                        "prior_addressed_ids": list(mod["addressed_ids"]),
                        "summary": (
                            f"Prior defect `{fid}` in `{rel_file}` reopened after "
                            f"{mod['label']} modified `{rel_file}` for another item"
                        ),
                    }
                    finding_churn_events.append(ev)
                    if ckey not in seen_churn_keys:
                        seen_churn_keys.add(ckey)
                        area_churn.append(ev)

        meta = {
            "id": fid,
            "group_key": grp["key"],
            "kind": str(f.get("kind") or ""),
            "severity": sev,
            "where": f.get("where"),
            "file": rel_file,
            "source": f.get("source"),
            "text": str(f.get("text") or ""),
            "occurrences": occurrences,
            "failed_fixes": failed_fixes,
            "prior_occurrences": prior_occurrences,
            "prior_attempts": prior_attempts,
            "area_churn": finding_churn_events,
            "is_duplicate": is_dup,
            "duplicate_of": None if not is_dup else canonical_for_group_epoch[ge_key],
            "duplicate_ids": duplicates_for_canonical.get(fid, []),
        }
        open_by_id[fid] = meta

    # Backfill duplicate_ids references on canonical entries and build recurrence_history
    max_occurrences = 0
    requires_human_escalation = False
    for fid, meta in open_by_id.items():
        if meta["is_duplicate"]:
            continue
        meta["duplicate_ids"] = list(duplicates_for_canonical.get(fid, []))
        is_actionable = meta["kind"] in ("defect", "convention") and meta["severity"] not in NON_FIX_SEVERITIES
        is_blocking = meta["kind"] in ("defect", "convention", "unjudged") and meta["severity"] in BLOCKING_SEVERITIES
        if is_actionable and meta["occurrences"] > max_occurrences:
            max_occurrences = meta["occurrences"]
        if is_blocking and meta["occurrences"] >= 3:
            requires_human_escalation = True
        if is_actionable and meta["occurrences"] >= 2:
            recurrence_history.append(
                {
                    "id": fid,
                    "group_key": meta["group_key"],
                    "severity": meta["severity"],
                    "where": meta["where"],
                    "source": meta["source"],
                    "text": meta["text"],
                    "occurrences": meta["occurrences"],
                    "failed_fixes": meta["failed_fixes"],
                    "prior_occurrences": meta["prior_occurrences"],
                    "prior_attempts": meta["prior_attempts"],
                }
            )

    same_area_churn = bool(area_churn)
    stop_local_fix = same_area_churn or requires_human_escalation or max_occurrences >= 3
    needs_root_cause_brief = bool(recurrence_history) or same_area_churn

    escalation_reasons: list[str] = []
    for rec in recurrence_history:
        if rec["occurrences"] >= 3:
            escalation_reasons.append(
                f"Defect `{rec['id']}` ({rec['severity']}) recurred {rec['occurrences']} times "
                f"({rec['failed_fixes']} failed fixes)"
            )
    for ev in area_churn:
        escalation_reasons.append(ev["summary"])

    public_groups = [
        {
            "key": grp["key"],
            "occurrences": len(set(grp["epochs"])),
            "failed_fixes": max(0, len(set(grp["epochs"])) - 1),
            "entries": [
                {
                    "cycle": e["cycle_id"],
                    "id": e["id"],
                    "kind": e["kind"],
                    "severity": e["severity"],
                    "where": e["where"],
                    "source": e["source"],
                    "assignment": e["assignment"],
                    "status": e["status"],
                }
                for e in grp["entries"]
            ],
        }
        for grp in groups
    ]

    return {
        "groups": public_groups,
        "open_by_id": open_by_id,
        "recurrence_history": recurrence_history,
        "area_churn": area_churn,
        "same_area_churn": same_area_churn,
        "max_occurrences": max_occurrences,
        "needs_root_cause_brief": needs_root_cause_brief,
        "stop_local_fix": stop_local_fix,
        "requires_human_escalation": requires_human_escalation,
        "escalation_reasons": escalation_reasons,
    }


def format_recurrence_brief_block(analysis: dict[str, Any]) -> str:
    """Format concise recurrence history and mandatory root-cause/adjacent-case instructions for Fix/Round briefs."""
    recurrence = list(analysis.get("recurrence_history") or [])
    churn = list(analysis.get("area_churn") or [])
    if not recurrence and not churn:
        return ""

    lines = [
        "## Recurrence History & Mandatory Root-Cause Protocol",
        "",
        "- **Do NOT apply another blind local patch.**",
        "- **Root-cause analysis required:** diagnose why the prior fix failed before editing code.",
        "- **Adjacent-case check required:** inspect sibling paths, callers, boundary inputs, and related logic in the same file/area so fixing this defect does not introduce regressions elsewhere.",
    ]
    if recurrence:
        lines.append("")
        lines.append("### Prior failure history")
        for rec in recurrence:
            where = f" at `{rec['where']}`" if rec.get("where") else ""
            lines.append(
                f"- `{rec['id']}` [{rec['severity']}] (occurrence #{rec['occurrences']}, "
                f"{rec['failed_fixes']} failed fix(es)){where}: {rec['text']}"
            )
            for prev in rec.get("prior_occurrences") or []:
                p_where = f" `{prev['where']}`" if prev.get("where") else ""
                lines.append(
                    f"  - Prior Cycle {prev['cycle']} `{prev['id']}` ({prev.get('assignment') or '-'}){p_where}: {prev['text']}"
                )
            for att in rec.get("prior_attempts") or []:
                became = f" — {att['became']}" if att.get("became") else ""
                lines.append(f"  - Failed attempt {att['label']}{became}")
    if churn:
        lines.append("")
        lines.append("### Same-area churn detected")
        for ev in churn:
            lines.append(f"- {ev['summary']}")
    return "\n".join(lines)


def format_judge_history_lines(analysis: dict[str, Any]) -> list[str]:
    """Format defect recurrence and same-area churn details for the Judge brief."""
    recurrence = list(analysis.get("recurrence_history") or [])
    churn = list(analysis.get("area_churn") or [])
    if not recurrence and not churn:
        return []

    lines = ["", "## Defect recurrence & area churn", ""]
    if analysis.get("requires_human_escalation"):
        lines.append(
            "- **ESCALATION REQUIRED:** At least one blocking defect reached 3+ occurrences (2+ failed fixes). "
            "Do NOT open another blind round — escalate to the human owner with `verdict: \"question\"` and a revised approach "
            "(or request `evidence-owed` with `reviewer_scope: \"full\"` if a full re-review from base is needed first)."
        )
    if churn:
        lines.append(
            "- **SAME-AREA CHURN DETECTED:** Local fix destabilized a previously edited file/area (local Fix loop stopped). "
            "Consider `evidence-owed` with `owed: \"reviewer\"` and `reviewer_scope: \"full\"` to re-audit from task base, "
            "or a root-cause `round` / human `question`."
        )
        for ev in churn:
            lines.append(f"  - {ev['summary']}")
    if recurrence:
        for rec in recurrence:
            where = f" (`{rec['where']}`)" if rec.get("where") else ""
            lines.append(
                f"- Recurring `{rec['id']}` [{rec['severity']}]{where}: occurrence #{rec['occurrences']} "
                f"({rec['failed_fixes']} failed fix(es)) — {rec['text']}"
            )
            for att in rec.get("prior_attempts") or []:
                became = f": {att['became']}" if att.get("became") else ""
                lines.append(f"  - Prior attempt {att['label']}{became}")
    return lines
