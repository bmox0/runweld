"""Stage 6 domain logic (`judge`: fresh judge verdicts and hybrid land — Layer 2)."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from runweld.core.defect_history import (
    BLOCKING_SEVERITIES,
    analyze_defect_history,
    format_judge_history_lines,
)
from runweld.core.io import atomic_write_text
from runweld.core.models import TaskRef
from runweld.core.schema import (
    NOTE_CAUSES,
    REVIEWER_SCOPES,
    require_nonempty,
    require_single_line,
    resolve_role_executor,
    utc_now,
)
from runweld.core.skills import format_task_skills_block
from runweld.core.structured import (
    JUDGE_DECISION_ACTIONS,
    dedupe_judge_changes,
    normalize_judge_changes,
    unplanned_accepted_changes,
    unplanned_blocking_changes,
)
from runweld.errors import RunweldError
from runweld.factory.config import load_project_knowledge
from runweld.git_ops.land_finish import (
    create_land_backup,
    land_history_requires_summary,
    revert_land_backup,
    verify_land_tree,
)
from runweld.git_ops.verify import (
    changed_files_range,
    git,
    head_sha,
    norm_rel,
    require_clean_tree,
    require_on_branch,
    resolve_commit,
    tracked_dirty_paths,
)
from runweld.guides.loader import load_role_guide, load_stage_guide
from runweld.prompts import render_prompt
from runweld.spec.engine import list_specs, load_areas_at_rev, parse_spec_draft
from runweld.state.store import load_state, mutate_state, task_worktree_path
from runweld.workflow.build import project_knowledge_lines, require_round_limit_verdict
from runweld.workflow.common import WorkflowResult, resolve_task
from runweld.workflow.guards import record_history, require_registered, require_stage, transition
from runweld.workflow.human_gate import _write_notes_md
from runweld.workflow.review import (
    check_integrity_brief_lines,
    checks_satisfied,
    inspect_check_integrity,
    judge_coverage_lines,
    judge_verify_lines,
    open_defects_and_failures,
    require_cycle_evidence_ready,
    require_passing_verification,
    review_check_notes,
    verified_passing_check_lines,
)

MAX_CONSECUTIVE_JUDGE_ROUNDS = 3

_PHASE_REF_RE = re.compile(r"\b(?:phase\s*#?\s*(\d+)|p(\d+))\b", re.IGNORECASE)
_DONE_REF_RE = re.compile(r"\b(?:done(?:\s+case)?|case)\s*#?\s*(\d+)\b", re.IGNORECASE)
_SPEC_RULE_REF_RE = re.compile(r"\b([a-z0-9][a-z0-9-]*#[a-z0-9][a-z0-9-]*)\b")
_ROUND_REF_RE = re.compile(r"\bround\s*#?\s*(\d+)\b", re.IGNORECASE)
_NOTE_REF_RE = re.compile(r"\bnote\s*#?\s*(\d+)\b", re.IGNORECASE)
_DECISION_REF_RE = re.compile(r"\bdecision\s+([A-Za-z0-9_-]+)\b", re.IGNORECASE)


def _valid_spec_rule_ids(st: dict[str, Any], task_dir: Path, tree: Path) -> set[str]:
    rule_ids: set[str] = set()
    spec_file = task_dir / "spec.md"
    if spec_file.is_file():
        try:
            spec_text = spec_file.read_text(encoding="utf-8")
            parsed = parse_spec_draft(spec_text)
            for entry in parsed.get("entries") or []:
                fid = f"{entry['area']}#{entry['rule']}"
                if fid != "example-area#rule-name":
                    rule_ids.add(fid)
        except (OSError, UnicodeError):
            pass
    base = str(st.get("base") or "").strip()
    if base and tree.is_dir():
        try:
            for area, data in load_areas_at_rev(tree, base).items():
                for rule in (data.get("rules") or {}):
                    rule_ids.add(f"{area}#{rule}")
        except (RunweldError, OSError):
            pass
    if tree.is_dir():
        try:
            for item in list_specs(tree):
                fid = str(item.get("id") or "").strip()
                if fid:
                    rule_ids.add(fid)
        except (RunweldError, OSError):
            pass
    return rule_ids


def validate_judge_plan_refs(
    changes: list[dict[str, Any]],
    *,
    st: dict[str, Any],
    task_dir: Path,
    tree: Path,
) -> list[str]:
    """Verify every non-null `changes[].plan_ref` cites an existing plan phase, Done case, spec rule, round, note, or decision."""
    if not changes:
        return []
    plan = st.get("plan") or {}
    phases = [p for p in (plan.get("phases") or []) if isinstance(p, dict)]
    valid_phases = {int(p["n"]) for p in phases if isinstance(p.get("n"), int)}
    valid_phase_titles = {
        str(p.get("title") or "").strip().lower()
        for p in phases
        if str(p.get("title") or "").strip()
    }
    valid_done = {
        int(c["n"])
        for c in (plan.get("done_cases") or [])
        if isinstance(c, dict) and isinstance(c.get("n"), int)
    }
    valid_rounds = {
        int(r["n"])
        for r in (st.get("rounds") or [])
        if isinstance(r, dict) and isinstance(r.get("n"), int)
    }
    valid_notes = {
        int(n["n"])
        for n in (st.get("notes") or [])
        if isinstance(n, dict) and isinstance(n.get("n"), int)
    }
    valid_decisions = {
        str(d.get("id") or "").strip()
        for d in (st.get("decisions") or [])
        if isinstance(d, dict) and str(d.get("id") or "").strip()
    }
    valid_rules = _valid_spec_rule_ids(st, task_dir, tree)

    errors: list[str] = []
    for idx, ch in enumerate(changes):
        if not isinstance(ch, dict):
            continue
        raw_ref = ch.get("plan_ref")
        if not isinstance(raw_ref, str) or not raw_ref.strip():
            continue
        ref = raw_ref.strip()
        matched_any = False

        for m in _SPEC_RULE_REF_RE.finditer(ref):
            matched_any = True
            fid = m.group(1)
            if fid not in valid_rules:
                errors.append(f"changes[{idx}].plan_ref references nonexistent spec rule `{fid}`")

        ref_no_spec = _SPEC_RULE_REF_RE.sub(" ", ref)
        for m in _PHASE_REF_RE.finditer(ref_no_spec):
            matched_any = True
            num = int(m.group(1) or m.group(2))
            if num not in valid_phases:
                valid_list = ", ".join(str(p) for p in sorted(valid_phases)) or "none"
                errors.append(f"changes[{idx}].plan_ref references nonexistent Phase {num} (valid phases: {valid_list})")

        for m in _DONE_REF_RE.finditer(ref_no_spec):
            matched_any = True
            num = int(m.group(1))
            if num not in valid_done:
                valid_list = ", ".join(str(c) for c in sorted(valid_done)) or "none"
                errors.append(f"changes[{idx}].plan_ref references nonexistent Done case #{num} (valid cases: {valid_list})")

        for m in _ROUND_REF_RE.finditer(ref_no_spec):
            matched_any = True
            num = int(m.group(1))
            if num not in valid_rounds:
                valid_list = ", ".join(str(r) for r in sorted(valid_rounds)) or "none"
                errors.append(f"changes[{idx}].plan_ref references nonexistent Round {num} (valid rounds: {valid_list})")

        for m in _NOTE_REF_RE.finditer(ref_no_spec):
            matched_any = True
            num = int(m.group(1))
            if num not in valid_notes:
                valid_list = ", ".join(str(n) for n in sorted(valid_notes)) or "none"
                errors.append(f"changes[{idx}].plan_ref references nonexistent Note #{num} (valid notes: {valid_list})")

        for m in _DECISION_REF_RE.finditer(ref_no_spec):
            matched_any = True
            did = m.group(1)
            if did not in valid_decisions:
                errors.append(f"changes[{idx}].plan_ref references nonexistent Decision `{did}`")

        if not matched_any:
            if ref.lower() in valid_phase_titles or ref in valid_decisions:
                matched_any = True

        if not matched_any:
            errors.append(
                f"changes[{idx}].plan_ref {ref!r} must cite an existing Phase N, Done #N, area#rule, "
                "Round N, Note #N, or Decision ID (or null if unplanned)"
            )
    return errors


DEFAULT_UNCOVERED_FILES_LIMIT = 10

_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_.~@+\\/*:-]+(?:#L\d+(?:-L?\d+)?)?")
_LINE_LOCATOR_RE = re.compile(r"(?::\d+(?:[:-]\d+)?|#L\d+(?:-L?\d+)?)$")
_EXPLICIT_PATH_KEYS = ("files", "file", "path", "paths")
_CHANGE_TEXT_KEYS = ("behavior", "change", "summary", "why")


def _normalize_path_ref(raw: str) -> tuple[str, bool]:
    """Normalize a candidate file/dir reference and report whether it explicitly denotes a directory/glob."""
    s = raw.strip().strip("`\"'()[]{}<>,;!?")
    if not s:
        return "", False
    # Strip trailing sentence punctuation (keep leading dot for dotfiles like `.gitignore`).
    s = s.rstrip(".:")
    if not s:
        return "", False
    s = _LINE_LOCATOR_RE.sub("", s).rstrip(":")
    s = s.replace("\\", "/")
    is_dir = s.endswith("/") or s.endswith("/*") or s.endswith("/**")
    while s.endswith("/**") or s.endswith("/*"):
        s = s.removesuffix("/**").removesuffix("/*")
    cleaned = norm_rel(s)
    if not cleaned or cleaned == ".":
        return "", False
    return cleaned, is_dir


def _looks_like_filename(name: str) -> bool:
    """Return True if a bare basename looks like a filename with an extension or dotfile (not plain prose)."""
    if not name or "/" in name or name.endswith(".") or name.startswith(".."):
        return False
    if name.startswith("."):
        return len(name) > 1 and any(ch.isalnum() for ch in name[1:])
    return "." in name[1:-1]


def _extract_change_path_refs(
    changes: list[dict[str, Any]] | None,
) -> tuple[set[str], set[str], set[str], str]:
    """Extract explicit paths, text path tokens, explicit directory tokens, and combined text from `changes[]`."""
    explicit_paths: set[str] = set()
    text_tokens: set[str] = set()
    text_dir_tokens: set[str] = set()
    text_parts: list[str] = []

    for item in changes or []:
        if not isinstance(item, dict):
            continue
        for key in _EXPLICIT_PATH_KEYS:
            val = item.get(key)
            raw_items: list[str] = []
            if isinstance(val, str):
                raw_items.append(val)
            elif isinstance(val, (list, tuple, set)):
                raw_items.extend(x for x in val if isinstance(x, str))
            for raw in raw_items:
                cleaned, _is_dir = _normalize_path_ref(raw)
                if cleaned:
                    explicit_paths.add(cleaned)

        for key in _CHANGE_TEXT_KEYS:
            val = item.get(key)
            if not isinstance(val, str) or not val.strip():
                continue
            text_parts.append(val)
            # Treat arrow notation like `old/a.py->new/b.py` as separate tokens.
            scan_text = val.replace("->", " ")
            for m in _PATH_TOKEN_RE.finditer(scan_text):
                cleaned, is_dir = _normalize_path_ref(m.group(0))
                if not cleaned:
                    continue
                if is_dir:
                    text_dir_tokens.add(cleaned)
                else:
                    text_tokens.add(cleaned)

    return explicit_paths, text_tokens, text_dir_tokens, "\n".join(text_parts)


def _is_diff_file_covered(
    diff_file: str,
    *,
    explicit_paths: set[str],
    text_tokens: set[str],
    text_dir_tokens: set[str],
    combined_text: str,
) -> bool:
    f = norm_rel(diff_file)
    if not f:
        return True
    fname = f.rsplit("/", 1)[-1]

    for p in explicit_paths:
        if p == f or f.endswith("/" + p) or f.startswith(p + "/"):
            return True

    for d in text_dir_tokens:
        if f.startswith(d + "/"):
            return True

    if f in text_tokens:
        return True

    for tok in text_tokens:
        if "/" in tok and (f.endswith("/" + tok) or f.startswith(tok + "/")):
            return True

    if _looks_like_filename(fname) and fname in text_tokens:
        return True

    if " " in f and combined_text:
        pattern = r"(?<![A-Za-z0-9_./-])" + re.escape(f) + r"(?![A-Za-z0-9_./-])"
        if re.search(pattern, combined_text):
            return True

    return False


def find_uncovered_diff_files(
    changes: list[dict[str, Any]] | None,
    *,
    base: str,
    head: str = "HEAD",
    tree: Path,
) -> list[str]:
    """Return tracked files modified in `base..head` that are not referenced in Judge `changes[]`.

    Purely advisory: callers must NEVER fail validation or downgrade a verdict based on this list.
    """
    base_ref = str(base or "").strip()
    head_ref = str(head or "").strip()
    if not base_ref or not head_ref or not tree.is_dir():
        return []
    try:
        diff_files = changed_files_range(tree, base_ref, head_ref)
    except (RunweldError, OSError):
        return []
    if not diff_files:
        return []

    explicit_paths, text_tokens, text_dir_tokens, combined_text = _extract_change_path_refs(changes)
    return [
        f
        for f in diff_files
        if not _is_diff_file_covered(
            f,
            explicit_paths=explicit_paths,
            text_tokens=text_tokens,
            text_dir_tokens=text_dir_tokens,
            combined_text=combined_text,
        )
    ]


def format_uncovered_diff_advisory(
    uncovered_files: list[str],
    *,
    limit: int = DEFAULT_UNCOVERED_FILES_LIMIT,
) -> str | None:
    """Format a concise soft advisory note listing diff files unmentioned in Judge `changes[]`."""
    cleaned = [norm_rel(p) for p in uncovered_files if isinstance(p, str) and norm_rel(p)]
    if not cleaned:
        return None
    cap = max(1, int(limit))
    shown = ", ".join(f"`{p}`" for p in cleaned[:cap])
    extra = len(cleaned) - cap
    suffix = f" (+{extra} more)" if extra > 0 else ""
    return f"Diff file coverage advisory: {len(cleaned)} modified file(s) not mentioned in Judge changes[]: {shown}{suffix}"


def _current_cycle(st: dict[str, Any]) -> dict[str, Any]:
    cycles = st["review"]["cycles"]
    if not cycles:
        raise RunweldError("no-cycle", "review has not been started yet", f"run `runweld review start {st['id']}`")
    return cycles[-1]


def _open_fix(cycle: dict[str, Any]) -> dict[str, Any] | None:
    fixes = cycle.get("fixes", [])
    if fixes and fixes[-1]["status"] == "open":
        return fixes[-1]
    return None


def _project_knowledge_summary(knowledge: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, secret-safe summary of factory knowledge paths and key names."""
    return {
        "agents_path": knowledge.get("agents_path"),
        "knowledge_path": knowledge.get("knowledge_path"),
        "lessons_path": knowledge.get("lessons_path"),
        "shared_lessons_path": knowledge.get("shared_lessons_path"),
        "local_secrets_path": knowledge.get("local_secrets_path"),
        "local_secret_env_keys": list(knowledge.get("local_secret_env_keys") or []),
        "local_secret_account_keys": list(knowledge.get("local_secret_account_keys") or []),
    }


def format_judge_open_items(open_items: list[dict[str, Any]]) -> list[str]:
    """Render open items with severity and recurrence badges for the Judge brief."""
    if not open_items:
        return ["- None"]
    lines: list[str] = []
    for item in open_items:
        tags = [str(item.get("kind") or "")]
        if item.get("severity"):
            tags.append(str(item["severity"]))
        occ = int(item.get("occurrences") or 1)
        if occ >= 2:
            tags.append(f"occurrence #{occ}")
        lines.append(f"- `{item['id']}` ({', '.join(tags)}): {item['summary']}")
    return lines


def _build_verdict_dispositions(
    open_items: list[dict[str, Any]],
    decisions: list[dict[str, str]],
    *,
    default_action: str,
    default_reason: str,
) -> list[dict[str, Any]]:
    by_id = {d["id"]: d for d in decisions if d.get("id")}
    dispositions: list[dict[str, Any]] = []
    for item in open_items:
        iid = str(item["id"])
        dec = by_id.get(iid)
        dispositions.append(
            {
                "id": iid,
                "kind": item.get("kind"),
                "severity": item.get("severity"),
                "occurrences": int(item.get("occurrences") or 1),
                "action": dec["action"] if dec else default_action,
                "reason": dec["reason"] if dec else default_reason,
                "summary": item.get("summary") or "",
            }
        )
    return dispositions


def judge_guide(_args: Any) -> WorkflowResult:
    text = load_stage_guide("judge")
    return WorkflowResult(data={"stage": "judge", "guide": text}, raw_text=text.removesuffix("\n"))


def judge_brief(args: Any) -> WorkflowResult:
    """STRICTLY read-only judge brief generator (NEVER silently mutates task state!)."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    st = load_state(task_ref)
    require_stage(st, "review", "judge")
    tree = task_worktree_path(task_ref, st)
    require_on_branch(tree, st["branch"])
    note = getattr(args, "note", None)
    cycle, cur_head = require_cycle_evidence_ready(st, tree, tdir / "artifacts", allow_e2e_exception=bool(note))

    pq = st["judge"].get("pending_question")
    if pq and not pq.get("answer"):
        raise RunweldError(
            "question-unanswered",
            f"human has not answered the pending judge question yet: {pq['text']!r}",
            f"record the human's answer explicitly via `runweld judge answer {tid} --text \"...\"`",
        )

    ec = resolve_role_executor(st["run"], "judge")
    ec_label = " / ".join(p for p in (ec.get("provider"), ec.get("model"), ec.get("effort")) if p)
    knowledge = load_project_knowledge(task_ref.project)
    knowledge_lines = [
        *project_knowledge_lines(knowledge),
        *review_check_notes(st, cycle, cur_head),
        *check_integrity_brief_lines(st, tdir, tree, head=cur_head),
        *verified_passing_check_lines(cycle, cur_head, task_dir=tdir),
    ]
    open_items = open_defects_and_failures(st, cycle, cur_head)
    analysis = analyze_defect_history(st, cycle=cycle, head=cur_head)
    brief_path = tdir / "briefs" / f"judge-cycle-{cycle['id']}.md"
    content = render_prompt(
        "judge",
        task_id=tid,
        cycle_id=cycle["id"],
        executor=ec_label,
        worktree=str(tree),
        branch=st["branch"],
        head=cur_head,
        spec_file=str(tdir / "spec.md"),
        plan_file=str(tdir / "plan.md"),
        knowledge_block="\n".join(knowledge_lines),
        skills_block=format_task_skills_block(st["run"].get("skills") or [], role="judge"),
        question_answer_block=(f"- **Human answer to question:** {pq['answer']}" if pq and pq.get("answer") else ""),
        note_block=(f"- **Evidence note:** {note}" if note else ""),
        items_block="\n".join([
            *format_judge_open_items(open_items),
            *format_judge_history_lines(analysis),
            *judge_coverage_lines(st, cycle),
            *judge_verify_lines(st, cycle, cur_head, tdir / "artifacts"),
        ]),
        output_instructions=(
            "## Verdict commands\n\n"
            f'- `runweld judge verdict pass {tid} --report "..." --engine <name> --predicted pass|round --retro yes|no [--retro-reason "..."] --changes-json \'[...]\'`\n'
            f'- `runweld judge verdict round {tid} --report "..." --note "text" <cause> [--question "..."] [--changes-json \'[...]\']`\n'
            f'- `runweld judge verdict question {tid} --report "..." --question "..." [--changes-json \'[...]\']`\n'
            f'- `runweld judge verdict evidence-owed {tid} --owed reviewer|verify [--reviewer-scope full|delta] --report "..."`'
        ),
        role_guide=load_role_guide("judge").strip(),
    )
    atomic_write_text(brief_path, content)
    return WorkflowResult(
        data={
            "id": tid,
            "cycle": cycle["id"],
            "head": cur_head,
            "brief": str(brief_path),
            "executor": ec,
            "project_knowledge": _project_knowledge_summary(knowledge),
            "recurrence_history": analysis["recurrence_history"],
            "area_churn": analysis["area_churn"],
            "requires_human_escalation": analysis["requires_human_escalation"],
        },
        lines=[f"Wrote judge brief (judge): {brief_path}"],
    )


def record_judge_answer(task_ref: TaskRef, text: str) -> dict[str, Any]:
    """Explicitly record the human's answer to a pending judge question."""
    require_registered(task_ref)
    ans = require_nonempty(text, "--text")
    with mutate_state(task_ref) as st:
        require_stage(st, "judge", "review")
        pq = st["judge"].get("pending_question")
        if not pq:
            raise RunweldError("no-question", "there is no pending judge question to answer")
        if pq.get("answer"):
            raise RunweldError("already-answered", "the pending judge question already has an answer")
        pq["answer"] = ans
        pq["answered_at"] = utc_now()
        record_history(st, "judge.answer", ans[:80])
    return pq


def judge_answer(args: Any) -> WorkflowResult:
    """Explicitly record the human's answer to a pending judge question (pure state transition)."""
    task_ref = resolve_task(args)
    pq = record_judge_answer(task_ref, args.text)
    tid = task_ref.task_id
    return WorkflowResult(
        data=pq,
        lines=[f"Recorded human answer for `{tid}`. Next: `runweld run {tid}`."],
    )


def _write_judge_md(tdir: Path, tid: str, st: dict[str, Any]) -> None:
    """Write `<task>/judge.md` from recorded substantive judge verdicts."""
    substantive = [v for v in (st.get("judge", {}).get("verdicts") or []) if isinstance(v, dict) and v.get("kind") != "evidence-owed"]
    if not substantive:
        return
    first = substantive[0]
    latest_retro_v = next((v for v in reversed(substantive) if v.get("retro") in ("yes", "no")), None)
    lines: list[str] = [
        f"# Judge Record — `{tid}`",
        "",
        f"- Engine: {first.get('engine') or '-'}",
        f"- Predicted: {first.get('predicted') or '-'}",
    ]
    if latest_retro_v is not None:
        lines.append(f"- Retro: {latest_retro_v['retro']}")
        if latest_retro_v.get("retro_reason"):
            lines.append(f"- Retro Reason: {latest_retro_v['retro_reason']}")
    lines.extend([
        f"- At: {first.get('at') or utc_now()}",
        "",
        str(first.get("report") or ""),
    ])
    for idx, verdict in enumerate(substantive[1:], start=2):
        lines.extend([
            "",
            f"## Verdict #{idx}: `{verdict.get('kind') or 'unknown'}`",
            "",
        ])
        if verdict.get("retro") in ("yes", "no"):
            lines.append(f"- Retro: {verdict['retro']}")
        if verdict.get("retro_reason"):
            lines.append(f"- Retro Reason: {verdict['retro_reason']}")
        if verdict.get("at"):
            lines.append(f"- At: {verdict['at']}")
        lines.extend(["", str(verdict.get("report") or "")])
    atomic_write_text(tdir / "judge.md", "\n".join(lines).rstrip("\n") + "\n")


def judge_verdict(args: Any, *, kind: str) -> WorkflowResult:
    """Record a judge verdict (pass | round | question | evidence-owed).

    A `round` verdict can also carry `--question`, stored independently in
    `judge.pending_question` so the question is preserved across the round.
    """
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    tdir = task_ref.task_dir
    report = require_nonempty(args.report, "--report")

    changes: list[dict[str, Any]] = []
    raw_changes_json = getattr(args, "changes_json", None) if kind != "evidence-owed" else None
    if raw_changes_json is not None:
        try:
            parsed_changes = json.loads(raw_changes_json)
        except json.JSONDecodeError as exc:
            raise RunweldError(
                "bad-changes",
                f"--changes-json must be valid JSON: {exc.msg}",
                "pass a JSON list of {behavior, plan_ref, unplanned_ok?, why?} objects",
            ) from exc
        if not isinstance(parsed_changes, list):
            raise RunweldError(
                "bad-changes",
                "--changes-json must be a JSON list of behavior change objects",
                "pass a JSON list of {behavior, plan_ref, unplanned_ok?, why?} objects",
            )
        change_errors: list[str] = []
        changes = normalize_judge_changes(
            parsed_changes,
            required_nonempty=False,
            errors=change_errors,
        )
        if change_errors:
            raise RunweldError(
                "bad-changes",
                f"invalid --changes-json: {'; '.join(change_errors)}",
                "fix the change objects in --changes-json",
            )

    retro: str | None = None
    retro_reason: str | None = None
    if kind != "evidence-owed":
        raw_retro = getattr(args, "retro", None)
        if raw_retro is not None:
            if raw_retro not in ("yes", "no"):
                raise RunweldError(
                    "bad-retro",
                    f"--retro must be 'yes' or 'no' (got {raw_retro!r})",
                    'pass `--retro yes --retro-reason "..."` or `--retro no`',
                )
            retro = raw_retro
        raw_retro_reason = getattr(args, "retro_reason", None)
        if raw_retro_reason is not None and str(raw_retro_reason).strip():
            retro_reason = require_single_line(str(raw_retro_reason), "--retro-reason")
        if retro == "yes" and not retro_reason:
            raise RunweldError(
                "bad-retro",
                "`--retro yes` requires a non-empty single-line `--retro-reason`",
                'pass `--retro-reason "<concise 1-line reason>"`',
            )
        if retro is None and retro_reason:
            raise RunweldError(
                "bad-retro",
                "`--retro-reason` requires `--retro yes|no`",
                'pass `--retro yes --retro-reason "..."`',
            )

    with mutate_state(task_ref) as st:
        require_stage(st, "review", "judge")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        cycle = _current_cycle(st)
        cur_head = head_sha(tree)

        round_override = None
        blocker = st.get("build_blocker") or {}
        if blocker.get("reason") == "max_auto_rounds":
            if kind != "pass":
                raise RunweldError("round-limit", "the judge round is awaiting a human decision", f"see `runweld next {tid}`")
            round_override = require_round_limit_verdict(st, blocker, cur_head)

        if kind == "evidence-owed":
            if _open_fix(cycle):
                raise RunweldError("fix-open", "cannot request evidence-owed while a fix is open")
            reviewer_scope = getattr(args, "reviewer_scope", None)
            if reviewer_scope is not None:
                if reviewer_scope not in REVIEWER_SCOPES:
                    raise RunweldError(
                        "bad-reviewer-scope",
                        f"invalid --reviewer-scope {reviewer_scope!r} (expected {', '.join(REVIEWER_SCOPES)})",
                    )
                if args.owed != "reviewer":
                    raise RunweldError(
                        "bad-reviewer-scope",
                        "--reviewer-scope is only valid when --owed reviewer",
                    )
            auto_cases = {c["n"] for c in st["plan"]["done_cases"] if not c["manual"]}
            invalid_cases = set(args.case or []) - auto_cases
            if invalid_cases:
                raise RunweldError("unknown-case", f"no automated Done case(s) {sorted(invalid_cases)}")
            ev_decisions = [{"id": d[0], "action": d[1], "reason": d[2]} for d in (getattr(args, "decide", None) or [])]
            for dec in ev_decisions:
                if dec["action"] not in JUDGE_DECISION_ACTIONS:
                    raise RunweldError(
                        "bad-decision",
                        f"invalid decision action {dec['action']!r} (expected {', '.join(JUDGE_DECISION_ACTIONS)})",
                    )
            ev_open_items = open_defects_and_failures(st, cycle, cur_head)
            ev_analysis = analyze_defect_history(st, cycle=cycle, head=cur_head)
            default_ev_action = "full-review" if (args.owed == "reviewer" and reviewer_scope == "full") else "evidence-owed"
            verdict: dict[str, Any] = {
                "cycle": cycle["id"],
                "head": cur_head,
                "kind": "evidence-owed",
                "owed": args.owed,
                "reviewer_scope": reviewer_scope,
                "cases": list(args.case or []),
                "prior_reviews": len(cycle.get("reviews", [])),
                "prior_results": len(cycle.get("results", [])),
                "report": report,
                "at": utc_now(),
            }
            if ev_decisions:
                verdict["decisions"] = ev_decisions
            if ev_open_items:
                verdict["dispositions"] = _build_verdict_dispositions(
                    ev_open_items,
                    ev_decisions,
                    default_action=default_ev_action,
                    default_reason=report,
                )
            if ev_analysis["recurrence_history"]:
                verdict["recurrence_history"] = ev_analysis["recurrence_history"]
            if ev_analysis["area_churn"]:
                verdict["area_churn"] = ev_analysis["area_churn"]
            st["judge"]["verdicts"].append(verdict)
            scope_detail = f"/{reviewer_scope}" if reviewer_scope else ""
            transition(st, "review", action="judge.verdict.evidence-owed", detail=f"owed={args.owed}{scope_detail}")
            return WorkflowResult(data=verdict, lines=[f"Recorded `evidence-owed` ({args.owed}{scope_detail}) for `{tid}`."])

        # Substantive verdicts (pass / round / question) require full current evidence
        cycle, cur_head = require_cycle_evidence_ready(
            st, tree, tdir / "artifacts",
            allow_e2e_exception=kind != "pass" and bool(getattr(args, "evidence_note", None)),
        )
        if kind == "pass":
            if tracked_dirty_paths(tree):
                raise RunweldError("dirty-tree", "restore tracked files before passing verification")
            require_passing_verification(st, cycle, cur_head, tdir / "artifacts")
        _all_chk, _missing_chk, failed_req = checks_satisfied(st, cycle, cur_head)

        # Cannot pass while an unanswered pending_question still exists!
        pq = st["judge"].get("pending_question")
        if kind == "pass" and pq and not pq.get("answer"):
            raise RunweldError(
                "question-unanswered",
                f"cannot pass while human question remains unanswered: {pq['text']!r}",
                f"get the human's answer and run `runweld judge answer {tid} --text \"...\"` first",
            )
        if kind == "pass" and failed_req:
            raise RunweldError(
                "mandatory-check-failed",
                f"cannot pass while mandatory check(s) failed: {', '.join(failed_req)}",
                "fix the mandatory check failures and rerun checks",
            )
        approved_deviations: list[dict[str, Any]] = []
        if kind == "pass":
            integrity = inspect_check_integrity(st, tdir, tree, head=cur_head)
            if integrity["blocking"]:
                summary_parts = [
                    f"`{item['id']}` ({item['category']}, `{item['path']}`: `{item['old_value']}` -> `{item['new_value']}`)"
                    for item in integrity["blocking"]
                ]
                first_id = integrity["blocking"][0]["id"]
                raise RunweldError(
                    "check-integrity-blocked",
                    f"cannot pass with unplanned check/baseline weakening ({len(integrity['blocking'])} item(s)): "
                    + "; ".join(summary_parts),
                    f'revert/fix the weakened checks or explicitly approve each item via `runweld review deviation approve {tid} --item {first_id} --by "<name>" --reason "..."`',
                )
            approved_deviations = [item["deviation"] for item in integrity["approved"]]
        if kind == "pass" and not changes and not round_override:
            raise RunweldError(
                "bad-changes",
                "verdict `pass` requires a non-empty `--changes-json` listing observable behavior changes",
                'pass `--changes-json \'[{"behavior": "...", "plan_ref": "Phase 1"}]\'`',
            )
        if changes and not round_override:
            ref_errors = validate_judge_plan_refs(changes, st=st, task_dir=tdir, tree=tree)
            if ref_errors:
                raise RunweldError(
                    "bad-changes",
                    f"invalid --changes-json: {'; '.join(ref_errors)}",
                    "cite existing Phase N, Done #N, area#rule, Round N, Note #N, or Decision IDs (or set plan_ref to null)",
                )
        blocking_changes = unplanned_blocking_changes(changes)
        if kind == "pass" and blocking_changes and not round_override:
            behaviors = "; ".join(c["behavior"] for c in blocking_changes)
            raise RunweldError(
                "unplanned-changes",
                f"cannot pass with unmapped behavior change(s): {behaviors}",
                "order a fix round or remove the unplanned change(s)",
            )

        if kind == "pass" and not round_override and retro is None:
            raise RunweldError(
                "bad-retro",
                "verdict `pass` requires `--retro yes|no`",
                'pass `--retro yes --retro-reason "..."` or `--retro no`',
            )

        substantive = [v for v in st["judge"]["verdicts"] if v["kind"] != "evidence-owed"]
        is_first = len(substantive) == 0
        first_engine: str | None = getattr(args, "engine", None)
        if is_first:
            if not getattr(args, "predicted", None) or not first_engine:
                raise RunweldError(
                    "first-verdict-fields",
                    "first substantive verdict requires `--predicted pass|round` and `--engine NAME`",
                    "pass both `--predicted` and `--engine`",
                )
            first_engine = require_single_line(first_engine, "--engine")

        # Check all open items have explicit --decide on pass/round and enforce severity / recurrence guards
        decisions = [{"id": d[0], "action": d[1], "reason": d[2]} for d in (getattr(args, "decide", None) or [])]
        for dec in decisions:
            if dec["action"] not in JUDGE_DECISION_ACTIONS:
                raise RunweldError(
                    "bad-decision",
                    f"invalid decision action {dec['action']!r} (expected {', '.join(JUDGE_DECISION_ACTIONS)})",
                )
        decided_ids = {d["id"] for d in decisions}
        open_items = open_defects_and_failures(st, cycle, cur_head)
        analysis = analyze_defect_history(st, cycle=cycle, head=cur_head)
        if kind in ("pass", "round"):
            undecided = [i["id"] for i in open_items if i["id"] not in decided_ids]
            if round_override:
                decisions.extend({"id": item_id, "action": "let-through", "reason": report} for item_id in undecided)
                undecided = []
            if undecided:
                raise RunweldError(
                    "undecided-items",
                    f"verdict must decide open item(s): {', '.join(undecided)}",
                    "add `--decide ID let-through|round REASON` for each open item",
                )
        if kind == "pass" and not round_override:
            blocking_open = [
                i for i in open_items
                if i.get("severity") in BLOCKING_SEVERITIES or i.get("kind") in ("check", "verify")
            ]
            if blocking_open:
                ids_str = ", ".join(f"{i['id']} ({i.get('severity') or i['kind']})" for i in blocking_open)
                raise RunweldError(
                    "blocking-severity",
                    f"cannot pass while critical/major open item(s) remain unresolved: {ids_str}",
                    "fix blocking items via a round or escalate to the human owner",
                )
            bad_pass_decisions = [d for d in decisions if d["action"] != "let-through"]
            if bad_pass_decisions:
                raise RunweldError(
                    "bad-decision",
                    f"verdict `pass` cannot carry non-`let-through` decision(s): {', '.join(d['id'] for d in bad_pass_decisions)}",
                    "use `let-through` with recorded risk only for deferred minor items, or issue `round`/`question`",
                )
        if kind == "round" and analysis["requires_human_escalation"] and not (pq and pq.get("answer")):
            rec_ids = ", ".join(
                f"{r['id']} ({r['occurrences']} occurrences)"
                for r in analysis["recurrence_history"]
                if r["occurrences"] >= 3
            )
            raise RunweldError(
                "recurrence-escalation-required",
                f"recurring blocking defect(s) hit 3+ occurrences ({rec_ids}); stop blind rounds and escalate to the human owner",
                f"issue `runweld judge verdict question {tid} --report \"...\" --question \"...\"` with a revised approach (or request a Full re-review via `evidence-owed --owed reviewer --reviewer-scope full`)",
            )

        # Store independent pending_question if asked (on EITHER `question` OR combined `round --question`)!
        q_text = getattr(args, "question", None)
        if q_text:
            st["judge"]["pending_question"] = {
                "text": require_nonempty(q_text, "--question"),
                "asked_at": utc_now(),
                "answer": None,
                "answered_at": None,
            }
        elif kind == "pass" and pq and pq.get("answer"):
            # Clear answered question once judge passes
            st["judge"]["pending_question"] = None

        stopped = False
        stop_reason = None
        added_notes: list[dict[str, Any]] = []
        if kind == "round":
            raw_notes = getattr(args, "note", None) or []
            if not raw_notes:
                raise RunweldError("missing-note", "verdict `round` requires at least one `--note TEXT CAUSE`")
            st["judge"]["judge_rounds_streak"] += 1
            if st["judge"]["judge_rounds_streak"] > MAX_CONSECUTIVE_JUDGE_ROUNDS:
                require_passing_verification(st, cycle, cur_head, tdir / "artifacts")
                stopped = True
                stop_reason = f"exceeded cap of {MAX_CONSECUTIVE_JUDGE_ROUNDS} consecutive judge rounds"
            else:
                for text_val, cause_val in raw_notes:
                    if cause_val not in NOTE_CAUSES:
                        raise RunweldError("bad-cause", f"invalid note cause {cause_val!r}")
                    note_n = len(st["notes"]) + 1
                    note_obj = {
                        "n": note_n,
                        "text": require_nonempty(text_val, "--note text"),
                        "cause": cause_val,
                        "author": "judge",
                        "status": "open",
                        "round": None,
                        "source": None,
                        "at": utc_now(),
                    }
                    st["notes"].append(note_obj)
                    added_notes.append(note_obj)

        stored_changes = dedupe_judge_changes(changes)
        if round_override:
            prior_changes = round_override.get("changes") or []
            if raw_changes_json is None:
                stored_changes = dedupe_judge_changes(prior_changes)
            else:
                stored_changes = dedupe_judge_changes(
                    [*stored_changes, *unplanned_accepted_changes(prior_changes)]
                )

        uncovered_diff_files = find_uncovered_diff_files(
            stored_changes,
            base=str(st.get("base") or ""),
            head=cur_head,
            tree=tree,
        )
        advisory_note = format_uncovered_diff_advisory(uncovered_diff_files)

        default_disp_action = "escalate" if kind == "question" else ("let-through" if kind == "pass" else "round")
        dispositions = _build_verdict_dispositions(
            open_items,
            decisions,
            default_action=default_disp_action,
            default_reason=report,
        )
        verdict = {
            "cycle": cycle["id"],
            "head": cur_head,
            "kind": kind,
            "report": report,
            "predicted": getattr(args, "predicted", None),
            "engine": first_engine,
            "retro": retro,
            "retro_reason": retro_reason,
            "decisions": decisions,
            "dispositions": dispositions,
            "changes": stored_changes,
            "notes": [n["n"] for n in added_notes],
            "question": q_text,
            "stopped": stopped,
            "stop_reason": stop_reason,
            "at": utc_now(),
        }
        if analysis["recurrence_history"]:
            verdict["recurrence_history"] = analysis["recurrence_history"]
        if analysis["area_churn"]:
            verdict["area_churn"] = analysis["area_churn"]
        if uncovered_diff_files and advisory_note:
            verdict["uncovered_diff_files"] = uncovered_diff_files
            verdict["advisory_notes"] = [advisory_note]
        if approved_deviations:
            verdict["approved_deviations"] = approved_deviations
        if kind == "pass":
            st["judge"]["judge_rounds_streak"] = 0
        if round_override:
            deferred_notes = []
            for note in st["notes"]:
                if note["n"] in round_override.get("notes", []) and note["author"] == "judge" and note["status"] == "open":
                    note["status"] = "superseded"
                    deferred_notes.append(note["n"])
            deferred_unplanned = dedupe_judge_changes(
                [*unplanned_blocking_changes(round_override.get("changes")), *blocking_changes]
            )
            override_payload: dict[str, Any] = {"notes": deferred_notes, "items": open_items}
            if deferred_unplanned:
                override_payload["unplanned_changes"] = deferred_unplanned
            verdict["round_override"] = override_payload
            st["build_blocker"] = None
            _write_notes_md(tdir, st)
        st["judge"]["verdicts"].append(verdict)
        _write_judge_md(tdir, tid, st)
        transition(st, "judge", action=f"judge.verdict.{kind}", detail=stop_reason or kind)

    lines = [f"Recorded judge verdict `{kind}` for `{tid}`."]
    if advisory_note:
        lines.append(advisory_note)
    if stopped:
        next_step = "fix the mandatory checks and obtain a fresh verdict" if failed_req else "escalate to land / human-gate"
        lines.append(f"Round cap reached ({stop_reason}) — {next_step}.")
    elif kind == "pass":
        lines.append(f"Next: `runweld judge land backup {tid}`.")
    elif kind == "round":
        lines.append(f"Next: `runweld build round start {tid}`" + (" (and remember: pending human question is preserved!)" if q_text else "."))
    elif kind == "question":
        lines.append(f"Ask human: {q_text}\nThen record answer with `runweld judge answer {tid} --text \"...\"`.")
    return WorkflowResult(data=verdict, lines=lines)


# ---------------------------------------------------------------------------
# Stage 6b: Hybrid judge land {backup|record|verify|accept-diff|revert}
# ---------------------------------------------------------------------------


def _require_judge_passed(st: dict[str, Any], artifacts: Path) -> dict[str, Any]:
    verdicts = st["judge"].get("verdicts", [])
    if not verdicts:
        raise RunweldError("no-verdict", "judge has not issued a verdict yet")
    last = verdicts[-1]
    if last["kind"] != "pass" and not last.get("stopped"):
        raise RunweldError("not-passed", f"last judge verdict is `{last['kind']}`, expected `pass`")
    pq = st["judge"].get("pending_question")
    if pq and not pq.get("answer"):
        raise RunweldError("question-unanswered", "cannot land while a judge question is unanswered")
    cycle = _current_cycle(st)
    if last["cycle"] != cycle["id"]:
        raise RunweldError("verdict-cycle-mismatch", "the verdict applies to a different review cycle")
    require_passing_verification(st, cycle, last["head"], artifacts)
    _, missing, failed = checks_satisfied(st, cycle, last["head"])
    required = set((st["run"].get("checks") or {}).get("required") or [])
    unpassed = failed + [cmd for cmd in missing if cmd in required]
    if unpassed:
        raise RunweldError(
            "mandatory-check-failed",
            f"cannot land without passing mandatory check(s): {', '.join(unpassed)}",
            "fix the mandatory checks and obtain a fresh verdict",
        )
    return last


def _current_land_backup(st: dict[str, Any], verdict: dict[str, Any]) -> dict[str, Any] | None:
    for b in reversed(st["judge"]["land"].get("backups", [])):
        if (b.get("verdict_head") or b.get("head")) == verdict["head"] and (
            b.get("cycle") is None or b.get("cycle") == verdict["cycle"]
        ):
            return b
    return None


def judge_land_backup(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    project = task_ref.project.checkout
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "judge")
        last = _require_judge_passed(st, task_ref.task_dir / "artifacts")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        cur_head = head_sha(tree)
        if cur_head != last["head"]:
            raise RunweldError(
                "verdict-head-mismatch",
                f"HEAD {cur_head[:12]} does not match passed judge verdict HEAD {last['head'][:12]}",
                "reset to the judged commit or re-verify and obtain a new judge verdict",
            )
        backup = create_land_backup(project, tree, st["branch"])
        backup["verdict_head"] = last["head"]
        backup["cycle"] = last["cycle"]
        st["judge"]["land"]["backups"].append(backup)
        st["judge"]["land"]["recorded"] = None
        st["judge"]["land"]["verified"] = None
        record_history(st, "judge.land.backup", f"{backup['branch']} tree={backup['tree_id'][:12]}")
    return WorkflowResult(
        data=backup,
        lines=[
            f"Created backup `{backup['branch']}` (tree `{backup['tree_id'][:12]}`).",
            f"Prepare reviewable commits per `runweld judge guide`, then use `runweld judge land record {tid} --head <sha>`.",
        ],
    )


def judge_land_record(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "judge")
        verdict = _require_judge_passed(st, task_ref.task_dir / "artifacts")
        backup = _current_land_backup(st, verdict)
        if not backup:
            raise RunweldError("no-backup", "create a backup for the current verdict first", f"run `runweld judge land backup {tid}`")
        if args.backup and backup["branch"] != args.backup:
            raise RunweldError("land-backup-stale", "the judged backup changed while landing")
        tree = task_worktree_path(task_ref, st)
        require_on_branch(tree, st["branch"])
        require_clean_tree(tree)
        cur_head = head_sha(tree)
        if resolve_commit(tree, args.head) != cur_head:
            raise RunweldError("land-stale", "the reported landing commit does not match current HEAD")
        summary = require_nonempty(args.summary, "--summary") if args.summary is not None else None
        if summary is None:
            if land_history_requires_summary(tree, st["base"], cur_head):
                raise RunweldError("land-history-unexplained", "explain the split or retained commit history with --summary")
            summary = "Retained the reviewed history." if cur_head == backup["head"] else "Prepared reviewable history."
        record = {
            "backup_branch": backup["branch"],
            "backup_head": backup["head"],
            "head": cur_head,
            "summary": summary,
            "at": utc_now(),
        }
        st["judge"]["land"]["recorded"] = record
        record_history(st, "judge.land.record", f"{backup['branch']} -> {cur_head[:12]}")
    return WorkflowResult(
        data=record,
        lines=[f"Recorded landing at {cur_head[:12]}. Next: `runweld judge land verify {tid}`."],
    )


def landing_record_matches(st: dict[str, Any], backup: dict[str, Any], head: str) -> bool:
    record = st["judge"]["land"].get("recorded") or {}
    return (
        record.get("backup_branch") == backup["branch"]
        and record.get("backup_head") == backup["head"]
        and record.get("head") == head
    )


def _check_landed_tree(st: dict[str, Any], tree: Path, backup: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    matches, info = verify_land_tree(tree, st["branch"], backup)
    if not landing_record_matches(st, backup, info["head"]):
        raise RunweldError(
            "land-not-recorded",
            "landing has no record for the current backup and HEAD",
            f"review the history and run `runweld judge land record {st['id']} --head {info['head']}`",
        )
    return matches, info


def judge_land_verify(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "judge")
        last = _require_judge_passed(st, task_ref.task_dir / "artifacts")
        backup = _current_land_backup(st, last)
        if not backup:
            raise RunweldError(
                "no-backup",
                f"create a backup for current verdict (cycle {last['cycle']}, HEAD {last['head'][:12]}) before verifying land",
                f"run `runweld judge land backup {tid}`",
            )
        tree = task_worktree_path(task_ref, st)
        matches, info = _check_landed_tree(st, tree, backup)
        if not matches:
            diff = git("diff", "--stat", backup["head"], info["head"], "--", cwd=tree).stdout.rstrip()
            raise RunweldError(
                "land-tree-mismatch",
                f"HEAD tree `{info['actual_tree_id'][:12]}` differs from checked backup `{info['expected_tree_id'][:12]}`\n{diff}",
                f"run `runweld judge land revert {tid}` or explicitly accept hook diff via `runweld judge land accept-diff {tid} --note \"...\"`",
            )
        st["judge"]["land"]["verified"] = {**info, "diff_accepted_note": None}
        transition(st, "human-gate", action="judge.land.verify", detail=f"head={info['head'][:12]}")
    return WorkflowResult(
        data=info,
        lines=[
            f"Land verified for `{tid}` — tree `{info['actual_tree_id'][:12]}` matches backup identically.",
            f"Next stage: `human-gate` (`runweld human-gate page write {tid} ...`).",
        ],
    )


def judge_land_accept_diff(args: Any) -> WorkflowResult:
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    note = require_nonempty(args.note, "--note")
    with mutate_state(task_ref) as st:
        require_stage(st, "judge")
        last = _require_judge_passed(st, task_ref.task_dir / "artifacts")
        backup = _current_land_backup(st, last)
        if not backup:
            raise RunweldError(
                "no-backup",
                f"no backup exists for current verdict (cycle {last['cycle']}, HEAD {last['head'][:12]})",
                f"run `runweld judge land backup {tid}`",
            )
        tree = task_worktree_path(task_ref, st)
        matches, info = _check_landed_tree(st, tree, backup)
        if matches:
            raise RunweldError("land-no-diff", "the tree matches the checked backup", f"run `runweld judge land verify {tid}`")
        verified = {**info, "diff_accepted_note": note}
        st["judge"]["land"]["verified"] = verified
        transition(st, "human-gate", action="judge.land.accept-diff", detail=note)
    return WorkflowResult(
        data=verified,
        lines=[f"Accepted land tree diff for `{tid}` ({note}). Next stage: `human-gate`."],
    )


def judge_land_revert(args: Any) -> WorkflowResult:
    """Reset the branch to a land backup (allowed only in `judge` or `human-gate`)."""
    task_ref = resolve_task(args)
    require_registered(task_ref)
    tid = task_ref.task_id
    with mutate_state(task_ref) as st:
        require_stage(st, "judge", "human-gate")
        backups = st["judge"]["land"]["backups"]
        if not backups:
            raise RunweldError("no-backup", "no land backup to revert to")
        verdicts = st["judge"].get("verdicts", [])
        last = verdicts[-1] if verdicts else None
        target_backup = None
        if last and (last["kind"] == "pass" or last.get("stopped")):
            target_backup = _current_land_backup(st, last)
        if target_backup is None:
            target_backup = backups[-1]
        tree = task_worktree_path(task_ref, st)
        restored = revert_land_backup(tree, st["branch"], target_backup, force=bool(getattr(args, "force", False)))
        st["judge"]["land"]["recorded"] = None
        st["judge"]["land"]["verified"] = None
        st["human_gate"]["page"] = None
        st["judge"]["land"]["stops"].append({"kind": "revert", "backup": target_backup["branch"], "at": utc_now()})
        transition(st, "judge", action="judge.land.revert", detail=f"restored {restored[:12]}")
    return WorkflowResult(
        data={"id": tid, "restored_head": restored, "stage": "judge"},
        lines=[f"Reverted `{tid}` to `{target_backup['branch']}` ({restored[:12]})."],
    )
