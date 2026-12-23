"""Pure domain logic for post-finish retrospective recommendations, lesson extraction, sanitization, and deduplication (Layer 0)."""

from __future__ import annotations

import re
from typing import Any

from runweld.core.final_report import sanitize_text
from runweld.core.schema import utc_now
from runweld.errors import RunweldError

RETRO_SCOPES = ("project", "shared")
REGRESSION_NOTE_CAUSES = frozenset({"bug", "off-plan", "proto-mismatch", "clarify-miss", "proto-miss"})
WISH_NOTE_CAUSES = frozenset({"task", "feel-ui", "code-taste"})

_URL_CREDS_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE)
_BEARER_TOKEN_RE = re.compile(r"\b(Bearer)\s+[A-Za-z0-9._~+/=-]{8,}\b", re.IGNORECASE)
_KNOWN_SECRET_PREFIX_RE = re.compile(
    r"\b(?:"
    r"sk-[A-Za-z0-9_-]{10,}|"
    r"ghp_[A-Za-z0-9]{16,}|"
    r"gho_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{16,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{20,}|"
    r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r")\b"
)
_KV_SECRET_RE = re.compile(
    r"\b([A-Za-z0-9_]*(?:api[_-]?key|secret|token|password|passwd|pwd|private[_-]?key|access[_-]?key|auth[_-]?key|credential)[A-Za-z0-9_]*)"
    r"(\s*[:=]\s*)"
    r"(?:\"[^\"]{3,}\"|'[^']{3,}'|[^\s,;\"')\]}]+)",
    re.IGNORECASE,
)

# File-path and project-specific stack/E2E markers that MUST route a lesson to project scope, never shared.
_REPO_PATH_RE = re.compile(
    r"(?:^|[\s`('\"])"
    r"(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}(?::\d+)?"
    r"|(?:^|[\s`('\"])[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|vue|svelte|go|rs|rb|java|kt|swift|sql|sh|yml|yaml|toml|json|css|scss|html)(?::\d+)?\b"
    r"|(?:^|[\s`('\"])(?:scripts|src|app|lib|pkg|cmd|internal|migrations|fixtures|components|pages|routes|tests?)/[A-Za-z0-9_./-]+"
    r"|(?:^|[\s`('\"])(?:/api/|/v[0-9]+/)[A-Za-z0-9_./-]*",
    re.IGNORECASE,
)
_PROJECT_STACK_MARKER_RE = re.compile(
    r"\b(?:"
    r"pytest|unittest|vitest|jest|mocha|playwright|cypress|selenium|storybook|"
    r"electron|cdp|xcodebuild|xcode|swiftui|uikit|cocoapods|ios|android|flutter|dart|"
    r"react|nextjs|next\.js|vue|nuxt|svelte|angular|django|flask|fastapi|rails|spring|express|nestjs|"
    r"prisma|alembic|sqlalchemy|drizzle|typeorm|knex|"
    r"postgres|postgresql|mysql|mariadb|sqlite|redis|mongodb|mongo|kafka|rabbitmq|"
    r"docker|docker-compose|dockerfile|kubernetes|k8s|helm|terraform|nginx|"
    r"npm|pnpm|yarn|bun|cargo|gradle|maven|poetry|pipenv|uvx|webpack|vite|rollup|tailwind|"
    r"graphql|grpc|protobuf|makefile|pyproject\.toml|package\.json|cargo\.toml|go\.mod|"
    r"e2e|end-to-end|tab\.mjs|browser\s+attach|dev\s+server|seed\s+script|"
    r"runweld_port|runweld_data_dir|localhost:\d+|127\.0\.0\.1:\d+"
    r")\b",
    re.IGNORECASE,
)
_ENV_VAR_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,}(?:_[A-Z0-9]{2,})+\b")

_BULLET_PREFIX_RE = re.compile(r"^\s*[-*]\s+")
_DATE_PREFIX_RE = re.compile(r"^\[\d{4}-\d{2}-\d{2}\]\s*")
_ROLE_PREFIX_RE = re.compile(r"^\([^)]+\)\s*")
_CLAUSE_SPLIT_RE = re.compile(r"\s+(?:Example|Why missed|Prevention):", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_CAUSE_PREVENTIONS: dict[str, str] = {
    "bug": "Add a regression test covering this failure mode and verify it before closing the phase or review cycle.",
    "off-plan": "Compare the final diff behavior against the approved plan and spec requirements before passing review.",
    "proto-mismatch": "Check implemented UI states and interactions directly against the approved prototype before judge.",
    "clarify-miss": "Settle edge-case behavior and acceptance expectations explicitly during clarify before writing the plan.",
    "proto-miss": "Build a quick throwaway prototype for ambiguous interactions before committing to implementation.",
}


def _collapse_single_line(text: str) -> str:
    return " ".join(part.strip() for part in text.replace("\r\n", "\n").replace("\r", "\n").splitlines() if part.strip())


def _ensure_sentence(text: str) -> str:
    cleaned = _collapse_single_line(text).strip()
    if not cleaned:
        return ""
    if cleaned[-1] in ".!?":
        return cleaned
    return cleaned + "."


def sanitize_retro_text(
    text: str,
    *,
    secrets: tuple[str, ...] | list[str] = (),
    forbidden_roots: tuple[str, ...] | list[str] = (),
) -> str:
    """Scrub machine-local paths and secret values from retrospective prose."""
    if not isinstance(text, str) or not text.strip():
        return ""
    out = sanitize_text(text, forbidden_roots=forbidden_roots)

    literal_secrets = sorted(
        {s for s in secrets if isinstance(s, str) and len(s.strip()) >= 4},
        key=len,
        reverse=True,
    )
    for sec in literal_secrets:
        out = out.replace(sec, "[redacted]")

    out = _URL_CREDS_RE.sub(r"\1[redacted]@", out)
    out = _BEARER_TOKEN_RE.sub(r"\1 [redacted]", out)
    out = _KNOWN_SECRET_PREFIX_RE.sub("[redacted]", out)
    out = _KV_SECRET_RE.sub(r"\1\2[redacted]", out)
    return _collapse_single_line(out)


_GENERIC_PROJECT_SLUGS = frozenset({
    "app",
    "demo",
    "example",
    "main",
    "proj",
    "project",
    "repo",
    "sample",
    "service",
    "test",
    "web",
})


def classify_lesson_scope(
    text: str,
    *,
    project_slug: str = "",
    where: str | None = None,
) -> str:
    """Route project-specific stack/file/E2E lessons to `project` and general discipline lessons to `shared`."""
    if isinstance(where, str) and where.strip():
        return "project"
    combined = text.strip()
    if not combined:
        return "project"
    slug = project_slug.strip().lower()
    if (
        len(slug) >= 4
        and slug not in _GENERIC_PROJECT_SLUGS
        and re.search(rf"(?<![A-Za-z0-9_-]){re.escape(slug)}(?![A-Za-z0-9_-])", combined, re.IGNORECASE)
    ):
        return "project"
    if _REPO_PATH_RE.search(combined):
        return "project"
    if _PROJECT_STACK_MARKER_RE.search(combined):
        return "project"
    if _ENV_VAR_RE.search(combined):
        return "project"
    return "shared"


def _strip_lesson_prefix(text: str) -> str:
    cleaned = _collapse_single_line(text)
    cleaned = _BULLET_PREFIX_RE.sub("", cleaned)
    cleaned = _DATE_PREFIX_RE.sub("", cleaned)
    cleaned = _ROLE_PREFIX_RE.sub("", cleaned)
    return cleaned.strip()


def lesson_dedupe_key(text: str) -> str:
    """Return a deterministic normalized deduplication key for a full lesson line."""
    body = _strip_lesson_prefix(text)
    return _NON_ALNUM_RE.sub(" ", body.lower()).strip()


def lesson_rule_key(text: str) -> str:
    """Return a deterministic normalized deduplication key for the core rule portion of a lesson."""
    body = _strip_lesson_prefix(text)
    head = _CLAUSE_SPLIT_RE.split(body, maxsplit=1)[0]
    return _NON_ALNUM_RE.sub(" ", head.lower()).strip()


def extract_existing_lesson_keys(markdown: str) -> set[str]:
    """Collect normalized deduplication keys from all bullet entries in an existing `lessons.md`."""
    keys: set[str] = set()
    if not isinstance(markdown, str) or not markdown.strip():
        return keys
    for line in markdown.splitlines():
        if not _BULLET_PREFIX_RE.match(line):
            continue
        full_key = lesson_dedupe_key(line)
        rule_key = lesson_rule_key(line)
        if full_key:
            keys.add(full_key)
        if rule_key:
            keys.add(rule_key)
    return keys


def format_lesson_entry(
    lesson: dict[str, Any],
    *,
    task_id: str,
    date_str: str | None = None,
) -> str:
    """Format a candidate lesson as a single-line markdown bullet for `lessons.md`."""
    day = (date_str or utc_now()[:10]).strip()
    rule = _ensure_sentence(str(lesson.get("rule") or ""))
    example = _ensure_sentence(str(lesson.get("example") or ""))
    why_missed = _ensure_sentence(str(lesson.get("why_missed") or ""))
    prevention = _ensure_sentence(str(lesson.get("prevention") or ""))
    parts = [rule]
    if example:
        parts.append(f"Example: {example}")
    if why_missed:
        parts.append(f"Why missed: {why_missed}")
    if prevention:
        parts.append(f"Prevention: {prevention}")
    body = " ".join(p for p in parts if p)
    return f"- [{day}] (retro:{task_id}) {body}\n"


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _as_list(val: Any) -> list[Any]:
    return val if isinstance(val, list) else []


def _latest_judge_retro_signal(state: dict[str, Any]) -> tuple[str | None, str | None]:
    judge_obj = _as_dict(state.get("judge"))
    verdicts = _as_list(judge_obj.get("verdicts"))
    substantive = [v for v in verdicts if isinstance(v, dict) and v.get("kind") != "evidence-owed"]
    for v in reversed(substantive):
        if v.get("kind") == "pass" and v.get("retro") in ("yes", "no"):
            reason = str(v.get("retro_reason") or "").strip() or None
            return str(v["retro"]), reason
    for v in reversed(substantive):
        if v.get("retro") in ("yes", "no"):
            reason = str(v.get("retro_reason") or "").strip() or None
            return str(v["retro"]), reason
    return None, None


def evaluate_retro_recommendation(task_id: str, state: dict[str, Any]) -> dict[str, Any]:
    """Decide whether post-finish should suggest running `runweld finish retro <task_id>`."""
    judge_retro, judge_reason = _latest_judge_retro_signal(state)
    notes = _as_list(state.get("notes"))
    rounds = _as_list(state.get("rounds"))

    human_notes = [
        n
        for n in notes
        if isinstance(n, dict) and n.get("author") == "human" and n.get("status") != "dropped"
    ]
    human_rounds = [r for r in rounds if isinstance(r, dict) and r.get("kind") == "human"]

    reasons: list[str] = []
    if judge_retro == "yes":
        reasons.append(judge_reason or "Judge flagged this task for retrospective")
    if human_notes or human_rounds:
        parts: list[str] = []
        if human_notes:
            parts.append(f"{len(human_notes)} human-gate note(s)")
        if human_rounds:
            parts.append(f"{len(human_rounds)} human follow-up round(s)")
        reasons.append("Human gate recorded " + " and ".join(parts))

    recommended = bool(reasons)
    return {
        "recommended": recommended,
        "judge_retro": judge_retro,
        "judge_reason": judge_reason,
        "human_gate_notes": len(human_notes),
        "human_gate_rounds": len(human_rounds),
        "reason": "; ".join(reasons) if reasons else None,
        "command": f"runweld finish retro {task_id}",
    }


def _tokens(text: str) -> set[str]:
    return {t for t in _NON_ALNUM_RE.sub(" ", text.lower()).split() if len(t) >= 4}


def _overlaps_existing(text: str, existing_candidates: list[dict[str, Any]]) -> bool:
    cand_key = lesson_rule_key(text)
    cand_toks = _tokens(text)
    for item in existing_candidates:
        existing_text = f"{item.get('rule', '')} {item.get('example', '')}"
        if cand_key and cand_key == lesson_rule_key(str(item.get("rule") or "")):
            return True
        ex_toks = _tokens(existing_text)
        if cand_toks and ex_toks:
            overlap = len(cand_toks & ex_toks) / min(len(cand_toks), len(ex_toks))
            if overlap >= 0.65:
                return True
    return False


def _extract_notes_md_sources(notes_md: str) -> dict[int, str]:
    """Parse `--source` annotations from `<task>/notes.md` as a fallback when state lacks them."""
    parsed: dict[int, str] = {}
    if not notes_md:
        return parsed
    for m in re.finditer(r"^\s*-\s*#(\d+)\s+\[[^\]]+\]\s*\(source:\s*([^)]+)\)", notes_md, re.MULTILINE):
        src = m.group(2).strip()
        if src and src != "-":
            parsed[int(m.group(1))] = src
    return parsed


def analyze_task_retro(
    *,
    task_id: str,
    project_slug: str,
    state: dict[str, Any],
    task_docs: dict[str, str] | None = None,
    secrets: tuple[str, ...] | list[str] = (),
    forbidden_roots: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """Analyze a finished task's state and durable docs into sanitized, routed candidate lessons."""
    docs = task_docs or {}
    sources_analyzed = [name for name in ("report.md", "notes.md", "judge.md", "plan.md") if docs.get(name)]
    sources_analyzed.extend(["state.review", "state.verify", "state.judge", "state.notes"])

    def _clean(raw: Any) -> str:
        return sanitize_retro_text(str(raw or ""), secrets=secrets, forbidden_roots=forbidden_roots)

    recommendation = evaluate_retro_recommendation(task_id, state)
    judge_retro = recommendation["judge_retro"]
    judge_reason = recommendation["judge_reason"]

    notes_md_sources = _extract_notes_md_sources(docs.get("notes.md") or "")
    notes = _as_list(state.get("notes"))
    rounds = _as_list(state.get("rounds"))
    review_obj = _as_dict(state.get("review"))
    cycles = _as_list(review_obj.get("cycles"))
    judge_obj = _as_dict(state.get("judge"))
    verdicts = _as_list(judge_obj.get("verdicts"))
    plan_obj = _as_dict(state.get("plan"))
    done_cases_by_n = {
        int(c["n"]): str(c.get("text") or "")
        for c in _as_list(plan_obj.get("done_cases"))
        if isinstance(c, dict) and isinstance(c.get("n"), int)
    }

    candidates: list[dict[str, Any]] = []
    seen_rule_keys: set[str] = set()
    excluded_wishes: list[dict[str, str]] = []
    excluded_exceptions: list[dict[str, str]] = []

    def _add_candidate(
        *,
        rule: str,
        example: str,
        why_missed: str,
        prevention: str,
        raw_context: str = "",
        where: str | None = None,
    ) -> None:
        c_rule = _ensure_sentence(_clean(rule))
        c_example = _ensure_sentence(_clean(example))
        c_why = _ensure_sentence(_clean(why_missed))
        c_prev = _ensure_sentence(_clean(prevention))
        if not c_rule:
            return
        rkey = lesson_rule_key(c_rule)
        if not rkey or rkey in seen_rule_keys:
            return
        seen_rule_keys.add(rkey)
        # Hard scope-safety invariant: check rule, prevention, and raw context before allowing `shared`.
        scope_text = " ".join(part for part in (c_rule, c_prev, _clean(raw_context)) if part)
        scope = classify_lesson_scope(scope_text, project_slug=project_slug, where=where)
        candidates.append(
            {
                "id": "",  # numbered sequentially after collection
                "scope": scope,
                "rule": c_rule,
                "example": c_example,
                "why_missed": c_why,
                "prevention": c_prev,
            }
        )

    # 1. Classify consciously accepted exceptions (never turned into lessons).
    for verdict in verdicts:
        if not isinstance(verdict, dict):
            continue
        for dec in verdict.get("decisions") or []:
            if isinstance(dec, dict) and dec.get("action") == "let-through":
                excluded_exceptions.append(
                    {
                        "source": f"judge.decision:{dec.get('id') or '-'}",
                        "text": _clean(dec.get("reason") or dec.get("id") or ""),
                        "reason": "Consciously accepted via judge let-through decision",
                    }
                )
        for ch in verdict.get("changes") or []:
            if isinstance(ch, dict) and ch.get("unplanned_ok") is True:
                excluded_exceptions.append(
                    {
                        "source": "judge.unplanned_ok",
                        "text": _clean(f"{ch.get('behavior') or ''} ({ch.get('why') or ''})"),
                        "reason": "Consciously justified incidental adjustment accepted at human gate",
                    }
                )
        if verdict.get("round_override"):
            excluded_exceptions.append(
                {
                    "source": "judge.round_override",
                    "text": _clean(verdict.get("report") or "Manual review override"),
                    "reason": "Human explicitly chose manual review override at round limit",
                }
            )

    land_obj = _as_dict(judge_obj.get("land"))
    land_verified = _as_dict(land_obj.get("verified"))
    if land_verified.get("diff_accepted_note"):
        excluded_exceptions.append(
            {
                "source": "judge.land.accept-diff",
                "text": _clean(land_verified["diff_accepted_note"]),
                "reason": "Consciously accepted landing tree difference",
            }
        )

    baseline_obj = _as_dict(state.get("baseline"))
    accepted_baseline = _as_dict(baseline_obj.get("accepted"))
    for step_id, item in sorted(accepted_baseline.items()):
        reason_txt = item.get("reason") if isinstance(item, dict) else str(item)
        excluded_exceptions.append(
            {
                "source": f"baseline.accepted:{step_id}",
                "text": _clean(reason_txt),
                "reason": "Consciously accepted known baseline failure",
            }
        )

    # 2. Classify notes: separate missed regressions from new feature wishes / taste / dropped notes.
    superseded_judge_note_ids: set[int] = set()
    for verdict in verdicts:
        if isinstance(verdict, dict) and isinstance(verdict.get("round_override"), dict):
            for nid in verdict["round_override"].get("notes") or []:
                if isinstance(nid, int):
                    superseded_judge_note_ids.add(nid)

    for note in notes:
        if not isinstance(note, dict):
            continue
        n_num = note.get("n")
        cause = str(note.get("cause") or "").strip()
        author = str(note.get("author") or "human").strip()
        status = str(note.get("status") or "open").strip()
        text = _clean(note.get("text") or "")
        if not text:
            continue

        if status == "dropped":
            excluded_exceptions.append(
                {
                    "source": f"note #{n_num}",
                    "text": text,
                    "reason": "Note was explicitly dropped by the owner",
                }
            )
            continue

        if status == "task" or cause in WISH_NOTE_CAUSES:
            reason_msg = (
                "Follow-up feature wish (cause=task), not a missed regression"
                if (status == "task" or cause == "task")
                else f"Subjective preference ({cause}), not a missed regression"
            )
            excluded_wishes.append(
                {
                    "source": f"note #{n_num}",
                    "text": text,
                    "reason": reason_msg,
                }
            )
            continue

        if status == "superseded" or (isinstance(n_num, int) and n_num in superseded_judge_note_ids):
            excluded_exceptions.append(
                {
                    "source": f"note #{n_num}",
                    "text": text,
                    "reason": "Superseded by explicit human round-limit override",
                }
            )
            continue

        if cause in REGRESSION_NOTE_CAUSES:
            src_tag = str(note.get("source") or "").strip()
            if not src_tag and isinstance(n_num, int):
                src_tag = notes_md_sources.get(n_num, "")
            if author == "human":
                origin = f"root-cause source `{src_tag}`" if src_tag else "missed before human gate"
                why_missed = f"Caught during human acceptance ({cause}, {origin}) after automated checks and judge passed"
                example = f"Human-gate note #{n_num} ({cause}): {text}"
                _add_candidate(
                    rule=text,
                    example=example,
                    why_missed=why_missed,
                    prevention=_CAUSE_PREVENTIONS.get(cause, _CAUSE_PREVENTIONS["bug"]),
                    raw_context=text,
                )
            elif author == "judge" and (judge_retro == "yes" or len(rounds) > 0):
                why_missed = f"Judge required a fix round ({cause}) because the defect escaped phase build and review"
                example = f"Judge round note #{n_num} ({cause}): {text}"
                _add_candidate(
                    rule=text,
                    example=example,
                    why_missed=why_missed,
                    prevention=_CAUSE_PREVENTIONS.get(cause, _CAUSE_PREVENTIONS["bug"]),
                    raw_context=text,
                )

    # 3. Extract recurring review defects (`again` set) and failed verify steps (when retro flagged or reworked).
    has_rework = bool(rounds) or len(cycles) > 1
    for cycle in cycles:
        if not isinstance(cycle, dict):
            continue
        cid = cycle.get("id")
        for finding in cycle.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            fkind = str(finding.get("kind") or "")
            ftext = _clean(finding.get("text") or "")
            fwhere = _clean(finding.get("where") or "") or None
            if not ftext:
                continue
            if fkind == "observation":
                continue
            if fkind in ("defect", "convention") and finding.get("again"):
                where_part = f" at `{fwhere}`" if fwhere else ""
                _add_candidate(
                    rule=ftext,
                    example=f"Recurring {fkind} `{finding.get('id')}` (survived fix of `{finding.get('again')}`){where_part} in cycle {cid}",
                    why_missed="Initial fix did not fully resolve the root cause and the defect recurred on delta review",
                    prevention="Reproduce the defect with a targeted test before fixing and verify all affected call sites",
                    raw_context=f"{fwhere or ''} {ftext}",
                    where=fwhere,
                )

        if judge_retro == "yes" or has_rework:
            for res in cycle.get("results") or []:
                if not isinstance(res, dict):
                    continue
                outcome = str(res.get("outcome") or "")
                if outcome not in ("failed", "not-reached"):
                    continue
                case_n = res.get("case")
                case_title = _clean(done_cases_by_n.get(int(case_n), "")) if isinstance(case_n, int) else ""
                failed_steps = [
                    s
                    for s in (res.get("steps") or [])
                    if isinstance(s, dict) and s.get("outcome") in ("failed", "not-reached")
                ]
                detail_bits = [
                    _clean(f"{s.get('step')}: {s.get('detail') or s.get('outcome')}")
                    for s in failed_steps
                    if s.get("step")
                ]
                detail = "; ".join(detail_bits) or _clean(res.get("detail") or f"Done case #{case_n} {outcome}")
                rule_txt = f"Ensure verification prerequisites and test data satisfy Done case #{case_n}: {detail}"
                ex_txt = (
                    f"Cycle {cid} Done case #{case_n}"
                    + (f" ({case_title})" if case_title else "")
                    + f" was `{outcome}` ({detail})"
                )
                _add_candidate(
                    rule=rule_txt,
                    example=ex_txt,
                    why_missed="Verification gap or missing runtime/data setup only surfaced during Stage 5 verify",
                    prevention="Document required fixtures/setup in the verification contract and validate them before review",
                    raw_context=f"{case_title} {detail}",
                )

    # 4. Judge `retro == "yes"` explicit signal: include if not already covered by a specific candidate above.
    if judge_retro == "yes" and judge_reason:
        clean_reason = _clean(judge_reason)
        if clean_reason and not _overlaps_existing(clean_reason, candidates):
            goal_clean = _clean(state.get("goal") or "")
            ex_txt = f"Judge flagged task `{task_id}`" + (f" ({goal_clean})" if goal_clean else "") + f": {clean_reason}"
            _add_candidate(
                rule=clean_reason,
                example=ex_txt,
                why_missed="Judge flagged this pattern at Stage 6 pass as worth preventing in future tasks",
                prevention="Check this condition explicitly during implementation and verification before judge",
                raw_context=clean_reason,
            )

    for idx, item in enumerate(candidates, start=1):
        item["id"] = f"L{idx}"

    return {
        "recommendation": recommendation,
        "candidates": candidates,
        "excluded": {
            "new_wishes": excluded_wishes,
            "accepted_exceptions": excluded_exceptions,
        },
        "sources_analyzed": sources_analyzed,
    }


def parse_apply_selection(raw_apply: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parse `--apply all` or comma-separated 1-based indices / lesson IDs (`1,2`, `L1`)."""
    cleaned = str(raw_apply or "").strip()
    if not cleaned:
        raise RunweldError(
            "bad-apply-selection",
            "--apply requires `all` or one or more comma-separated lesson indices/IDs (e.g. `1,2` or `L1`)",
            "pass `--apply all` or `--apply 1`",
        )
    if cleaned.lower() == "all":
        return list(candidates)

    by_id = {str(c["id"]).upper(): idx for idx, c in enumerate(candidates)}
    chosen_indices: list[int] = []
    seen: set[int] = set()
    for raw_tok in cleaned.split(","):
        tok = raw_tok.strip()
        if not tok:
            raise RunweldError(
                "bad-apply-selection",
                f"empty entry in --apply {raw_apply!r}",
                "pass comma-separated indices/IDs like `1,2` or `L1,L2`, or `all`",
            )
        idx: int | None = None
        if tok.isdigit():
            num = int(tok)
            if 1 <= num <= len(candidates):
                idx = num - 1
        else:
            idx = by_id.get(tok.upper())
        if idx is None:
            valid = ", ".join(c["id"] for c in candidates) or "(none)"
            raise RunweldError(
                "bad-apply-selection",
                f"unknown lesson selection {tok!r} (available: {valid})",
                "run `runweld finish retro <TASK_ID>` to view valid lesson IDs and indices",
            )
        if idx not in seen:
            seen.add(idx)
            chosen_indices.append(idx)

    return [candidates[i] for i in chosen_indices]
