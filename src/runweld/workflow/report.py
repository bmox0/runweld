"""Deterministic task completion report (`report.md`) and TTL pruning for ephemeral task files."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
from typing import Any

from runweld.core.final_report import FINAL_REPORT_FILENAME
from runweld.core.io import atomic_write_text
from runweld.core.models import TaskRef
from runweld.core.structured import StructuredValidationError, extract_json_object, validate_implementer_phase
from runweld.errors import RunweldError
from runweld.state import db
from runweld.state.repos.resource_slots import held_tasks
from runweld.state.store import EPHEMERAL_TASK_DIRS
from runweld.workflow.review import verify_secret_values

DURABLE_TASK_FILES = (
    "run.toml",
    "spec.md",
    "plan.md",
    "summary.md",
    "guide.md",
    "judge.md",
    "notes.md",
    "handoff.md",
    "report.md",
    FINAL_REPORT_FILENAME,
)
DURABLE_TASK_DIRS = ("artifacts", "prototype")
_SCREENSHOT_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_PROTOTYPE_EXTS = frozenset({".html", ".htm"})
_CASE_CAPTURE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".log"})
_MAX_LISTED_CASE_CAPTURES = 10


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into an aware UTC datetime, or return None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_seconds(total_seconds: float) -> str:
    secs = max(0, int(round(total_seconds)))
    hours, rem = divmod(secs, 3600)
    mins, sec = divmod(rem, 60)
    if hours:
        return f"{hours}h {mins:02d}m {sec:02d}s"
    if mins:
        return f"{mins}m {sec:02d}s"
    return f"{sec}s"


def _attempt_duration(attempt: dict[str, Any]) -> tuple[str, float]:
    start = _parse_iso_utc(attempt.get("started_at"))
    end = _parse_iso_utc(attempt.get("ended_at"))
    if start is None or end is None:
        return "-", 0.0
    delta = max(0.0, (end - start).total_seconds())
    return _format_seconds(delta), delta


def _md_cell(value: Any) -> str:
    text = str(value if value is not None else "").replace("\r\n", "\n").replace("\r", "\n")
    single = " ".join(part.strip() for part in text.splitlines() if part.strip())
    return single.replace("|", "\\|")


def _short_sha(sha: Any) -> str:
    if not isinstance(sha, str):
        return ""
    s = sha.strip()
    return s[:12] if s else ""


def _format_approval(raw: Any) -> str:
    """Format an approval metadata dict (`by`, `words`, `at`) into a clean human string."""
    if isinstance(raw, dict):
        parts: list[str] = []
        by = str(raw.get("by") or "").strip()
        words = str(raw.get("words") or "").strip()
        at = str(raw.get("at") or "").strip()
        if by:
            parts.append(f"by {by}")
        if words:
            parts.append(f'("{words}")')
        if at:
            parts.append(f"at {at}")
        return " ".join(parts) if parts else "yes"
    return str(raw)


def _load_task_attempts(task_pk: int) -> list[dict[str, Any]]:
    try:
        return db.list_attempts(task_pk)
    except Exception:
        return []


def _load_task_events(task_pk: int, state: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        with db.readonly() as conn:
            rows = conn.execute(
                "SELECT id, task_pk, at, action, stage, detail FROM task_events WHERE task_pk = ? ORDER BY id ASC",
                (task_pk,),
            ).fetchall()
        if rows:
            return [
                {
                    "id": int(r["id"]),
                    "task_pk": int(r["task_pk"]),
                    "at": str(r["at"]),
                    "action": str(r["action"]),
                    "stage": str(r["stage"]),
                    "detail": str(r["detail"]),
                }
                for r in rows
            ]
    except Exception:
        pass
    hist = state.get("history")
    return list(hist) if isinstance(hist, list) else []


def _resolve_updated_at(state: dict[str, Any], events: list[dict[str, Any]]) -> str:
    if isinstance(state.get("updated_at"), str) and state["updated_at"].strip():
        return state["updated_at"].strip()
    for ev in reversed(events):
        if isinstance(ev, dict) and isinstance(ev.get("at"), str) and ev["at"].strip():
            return ev["at"].strip()
    for ev in reversed(state.get("history") or []):
        if isinstance(ev, dict) and isinstance(ev.get("at"), str) and ev["at"].strip():
            return ev["at"].strip()
    merged_at = (state.get("finish") or {}).get("merged_at")
    if isinstance(merged_at, str) and merged_at.strip():
        return merged_at.strip()
    if isinstance(state.get("created_at"), str) and state["created_at"].strip():
        return state["created_at"].strip()
    return "-"


def _summarize_durable_dir(task_dir: Path, subdir: Path) -> list[str]:
    files = [
        sub
        for sub in sorted(subdir.rglob("*"), key=lambda p: p.as_posix())
        if sub.is_file() and not any(part.startswith(".") for part in sub.relative_to(task_dir).parts)
    ]
    if not files:
        return []
    total = len(files)
    screenshots = sum(1 for f in files if f.suffix.lower() in _SCREENSHOT_EXTS)
    prototypes = sum(1 for f in files if f.suffix.lower() in _PROTOTYPE_EXTS)
    logs = sum(1 for f in files if f.suffix.lower() == ".log")

    breakdown: list[str] = []
    if screenshots:
        breakdown.append(f"{screenshots} screenshot{'s' if screenshots != 1 else ''}")
    if prototypes:
        breakdown.append(f"{prototypes} prototype{'s' if prototypes != 1 else ''}")
    if logs:
        breakdown.append(f"{logs} log{'s' if logs != 1 else ''}")
    suffix = f" ({', '.join(breakdown)})" if breakdown else ""
    file_word = "file" if total == 1 else "files"
    lines = [f"- `{subdir.name}/` — {total} {file_word}{suffix}"]

    if subdir.name == "artifacts":
        case_captures = sorted(
            (
                f
                for f in files
                if f.parent == subdir and f.name.startswith("case-") and f.suffix.lower() in _CASE_CAPTURE_EXTS
            ),
            key=lambda p: p.name,
        )
        if 0 < len(case_captures) <= _MAX_LISTED_CASE_CAPTURES:
            for cap in case_captures:
                lines.append(f"  - `artifacts/{cap.name}`")
        elif len(case_captures) > _MAX_LISTED_CASE_CAPTURES:
            lines.append(f"  - _{len(case_captures)} case captures — see Verify Cases above_")
    return lines


def _collect_durable_artifacts(task_dir: Path) -> list[str]:
    if not task_dir.is_dir():
        return []
    ephemeral = set(EPHEMERAL_TASK_DIRS)
    top_files: list[str] = []
    subdirs: list[Path] = []
    for child in sorted(task_dir.iterdir(), key=lambda p: p.name):
        if child.name.startswith(".") or child.name in ephemeral:
            continue
        if child.is_file():
            top_files.append(child.name)
        elif child.is_dir():
            subdirs.append(child)

    priority = {name: idx for idx, name in enumerate(DURABLE_TASK_FILES)}
    top_files.sort(key=lambda name: (priority.get(name, len(DURABLE_TASK_FILES)), name))

    lines: list[str] = [f"- `{name}`" for name in top_files]
    dir_priority = {name: idx for idx, name in enumerate(DURABLE_TASK_DIRS)}
    subdirs.sort(key=lambda p: (dir_priority.get(p.name, len(DURABLE_TASK_DIRS)), p.name))
    for subdir in subdirs:
        lines.extend(_summarize_durable_dir(task_dir, subdir))
    return lines


def _render_verdict_lines(verdict: dict[str, Any]) -> list[str]:
    kind = str(verdict.get("kind") or "unknown")
    meta_parts: list[str] = []
    if verdict.get("engine"):
        meta_parts.append(f"engine={verdict['engine']}")
    if verdict.get("predicted"):
        meta_parts.append(f"predicted={verdict['predicted']}")
    if verdict.get("retro"):
        meta_parts.append(f"retro={verdict['retro']}")
    if verdict.get("head"):
        meta_parts.append(f"head=`{_short_sha(verdict['head'])}`")
    if verdict.get("at"):
        meta_parts.append(str(verdict["at"]))
    meta_suffix = f" ({', '.join(meta_parts)})" if meta_parts else ""
    lines = [f"- **Verdict:** `{kind}`{meta_suffix}"]
    if verdict.get("retro_reason"):
        lines.append(f"  - **Retro reason:** {verdict['retro_reason']}")
    if verdict.get("stopped") and verdict.get("stop_reason"):
        lines.append(f"  - **Stopped:** {verdict['stop_reason']}")
    if verdict.get("owed"):
        lines.append(f"  - **Evidence owed:** `{verdict['owed']}`")
    summary = str(verdict.get("report") or "").strip()
    if summary:
        lines.append(f"  - **Summary:** {summary}")
    if verdict.get("question"):
        lines.append(f"  - **Question:** {verdict['question']}")
    decisions = verdict.get("decisions") or []
    if decisions:
        lines.append("  - **Decisions:**")
        for dec in decisions:
            if not isinstance(dec, dict):
                continue
            did = dec.get("id") or "-"
            action = dec.get("action") or "-"
            reason = dec.get("reason") or ""
            lines.append(f"    - `{did}` -> `{action}`" + (f": {reason}" if reason else ""))
    raw_changes = verdict.get("changes") if isinstance(verdict.get("changes"), list) else []
    change_lines: list[str] = []
    for ch in raw_changes:
        if not isinstance(ch, dict):
            continue
        behavior = str(ch.get("behavior") or "").strip()
        if not behavior:
            continue
        plan_ref = str(ch.get("plan_ref") or "").strip()
        if plan_ref:
            ref_tag = f"`{plan_ref}`"
        elif ch.get("unplanned_ok") is True:
            why = str(ch.get("why") or "").strip()
            ref_tag = "`unplanned-ok`" + (f" ({why})" if why else "")
        else:
            ref_tag = "`unplanned`"
        change_lines.append(f"    - {behavior} — {ref_tag}")
    if change_lines:
        lines.append("  - **Changes:**")
        lines.extend(change_lines)
    return lines


def _project_overrides(state: dict[str, Any]) -> dict[str, Any]:
    defaults = state.get("project_run_defaults")
    if not defaults or not (state.get("plan") or {}).get("approved"):
        return {}
    run = state["run"]
    overrides: dict[str, Any] = {}
    for section, keys in (
        ("finish", ("how", "target", "delete_backups", "delete_branch")),
        ("runtime", ("port", "data_dir")),
    ):
        for key in keys:
            value = run[section].get(key)
            if value is not None and value != defaults[section].get(key):
                overrides[f"{section}.{key}"] = value
    for role, executor in (run.get("executors") or {}).items():
        previous = defaults["executors"].get(role, {})
        changed = {key: value for key, value in executor.items() if value != previous.get(key)}
        if changed:
            overrides[f"executors.{role}"] = changed
    return overrides


def _retro_suggestions(task_ref: TaskRef, state: dict[str, Any]) -> list[str]:
    if state.get("status") != "merged" or not (overrides := _project_overrides(state)):
        return []
    try:
        secrets = verify_secret_values(task_ref)
    except RunweldError:
        return []
    merged = {
        ref.task_id: _project_overrides(other)
        for ref, other in db.list_tasks(project_id=task_ref.project.id)
        if other["status"] == "merged"
    }
    suggestions = []
    for setting, value in sorted(overrides.items()):
        tasks = sorted(task_id for task_id, values in merged.items() if values.get(setting) == value)
        display = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if len(tasks) >= 2 and not any(secret in display for secret in secrets):
            task_list = ", ".join(f"`{task_id}`" for task_id in tasks)
            suggestions.append(f"- Consider `{setting}` = `{display}` in project.toml. Used by {task_list}.")
    return ["## Project settings to consider", "", *suggestions, ""] if suggestions else []


def _rejected_phase_checks(attempts: list[dict[str, Any]], phase_n: int) -> list[str]:
    lines = []
    for attempt in attempts:
        if (attempt.get("role") != "implementer" or attempt.get("status") != "failed"
                or not attempt.get("result_head")
                or not re.fullmatch(rf"phase-{phase_n}(?:-repair-[0-9]+)?", str(attempt.get("subkey", "")))):
            continue
        try:
            result = json.loads(attempt.get("result_json") or "{}")
            raw = result.get("text") if isinstance(result, dict) and result.get("repair_errors") else None
            if not isinstance(raw, str):
                continue
            parsed = validate_implementer_phase(extract_json_object(raw))
        except (ValueError, StructuredValidationError):
            continue
        if not (checks := parsed.get("checks")):
            continue
        head = _short_sha(attempt["result_head"])
        detail = ", ".join(f"`{cmd}`: {outcome}" for cmd, outcome in sorted(checks.items()))
        lines.append(f"- Rejected agent attempt #{attempt['id']} at `{head}` — {detail}")
    return lines


def render_task_report(
    task_ref: TaskRef,
    state: dict[str, Any],
    *,
    attempts: list[dict[str, Any]] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> str:
    """Deterministically render a Markdown report summarizing a Runweld task's full lifecycle."""
    resolved_attempts = _load_task_attempts(task_ref.pk) if attempts is None else list(attempts)
    resolved_events = _load_task_events(task_ref.pk, state) if events is None else list(events)

    task_id = str(state.get("id") or task_ref.task_id)
    project_key = task_ref.project.key
    goal = str(state.get("goal") or "").strip() or "-"
    status = str(state.get("status") or "unknown")
    outcome = state.get("outcome")
    stage = str(state.get("stage") or "unknown")
    branch = str(state.get("branch") or "-")
    base_sha = str(state.get("base") or "-")
    created_at = str(state.get("created_at") or "-")
    updated_at = _resolve_updated_at(state, resolved_events)

    finish = state.get("finish") if isinstance(state.get("finish"), dict) else {}
    acc = (state.get("human_gate") or {}).get("acceptance") if isinstance(state.get("human_gate"), dict) else None
    is_finished = status in ("merged", "completed", "cancelled")

    raw_accepted = finish.get("accepted_head")
    if not (isinstance(raw_accepted, str) and raw_accepted.strip()) and is_finished and isinstance(acc, dict):
        raw_accepted = acc.get("head")
    accepted_head = raw_accepted.strip() if isinstance(raw_accepted, str) and raw_accepted.strip() else None

    raw_merged = finish.get("merged_commit")
    merged_head = raw_merged.strip() if isinstance(raw_merged, str) and raw_merged.strip() else None

    raw_replayed = finish.get("replayed")
    replayed_val: bool | None = raw_replayed if isinstance(raw_replayed, bool) else (False if status == "merged" else None)

    lines: list[str] = [
        f"# Task Report: `{task_id}`",
        "",
        f"- **Task ID:** `{task_id}`",
        f"- **Project:** `{project_key}`",
        f"- **Goal:** {goal}",
        f"- **Type:** {'bug' if state.get('bug') else 'feature'}",
        f"- **Status:** `{status}`" + (f" ({outcome})" if outcome else ""),
        f"- **Final Stage:** `{stage}`",
        f"- **Branch:** `{branch}`",
        f"- **Base SHA:** `{base_sha}`",
    ]
    if accepted_head:
        lines.append(f"- **Accepted HEAD:** `{accepted_head}`")
    if merged_head:
        lines.append(f"- **Merged HEAD:** `{merged_head}`")
    if replayed_val is not None:
        lines.append(f"- **Replayed:** `{'true' if replayed_val else 'false'}`")
    lines.extend(
        [
            f"- **Created:** {created_at}",
            f"- **Updated:** {updated_at}",
            "",
        ]
    )

    # Discovery, Spec & Plan summary
    discovery = state.get("discovery") if isinstance(state.get("discovery"), dict) else {}
    clarify = discovery.get("clarify") if isinstance(discovery.get("clarify"), dict) else {}
    bug_disc = discovery.get("bug") if isinstance(discovery.get("bug"), dict) else {}
    proto = discovery.get("prototype") if isinstance(discovery.get("prototype"), dict) else {}
    spec = state.get("spec") if isinstance(state.get("spec"), dict) else {}
    plan = state.get("plan") if isinstance(state.get("plan"), dict) else {}
    phases = plan.get("phases") if isinstance(plan.get("phases"), list) else []
    done_cases = plan.get("done_cases") if isinstance(plan.get("done_cases"), list) else []

    lines.extend(["## Discovery, Spec & Plan", ""])

    clarify_detail = clarify.get("result") or clarify.get("reason")
    lines.append(
        f"- **Clarify:** `{clarify.get('status') or 'pending'}`" + (f" — {clarify_detail}" if clarify_detail else "")
    )
    if state.get("bug") or (bug_disc.get("status") not in (None, "not-applicable")):
        bug_parts = [p for p in (bug_disc.get("result"), f"cmd=`{bug_disc['command']}`" if bug_disc.get("command") else "", f"artifact=`{bug_disc['artifact']}`" if bug_disc.get("artifact") else "") if p]
        lines.append(
            f"- **Bug Repro:** `{bug_disc.get('status') or 'pending'}`"
            + (f" — {'; '.join(bug_parts)}" if bug_parts else "")
        )
    proto_parts = [p for p in (proto.get("result"), proto.get("reason"), f"artifact=`{proto['artifact']}`" if proto.get("artifact") else "") if p]
    lines.append(
        f"- **Prototype:** `{proto.get('status') or 'pending'}`" + (f" — {'; '.join(proto_parts)}" if proto_parts else "")
    )

    if spec.get("none"):
        reason = spec.get("none_reason") or "no specification required"
        lines.append(f"- **Spec:** `none` — {reason}")
    else:
        spec_parts: list[str] = []
        if spec.get("approved"):
            spec_parts.append(f"approved {_format_approval(spec['approved'])}")
        if spec.get("applied_commit"):
            spec_parts.append(f"applied=`{_short_sha(spec['applied_commit'])}`")
        lines.append(
            f"- **Spec:** `{spec.get('status') or 'pending'}`" + (f" ({', '.join(spec_parts)})" if spec_parts else "")
        )

    plan_parts = [
        f"phases={len(phases)}",
        f"done_cases={len(done_cases)}",
    ]
    if plan.get("revision") is not None:
        plan_parts.append(f"rev={plan['revision']}")
    if plan.get("approved"):
        plan_parts.append(f"approved {_format_approval(plan['approved'])}")
    plan_title = f" — {plan['title']}" if plan.get("title") else ""
    lines.append(f"- **Plan:** `{plan.get('status') or 'pending'}` ({', '.join(plan_parts)}){plan_title}")
    lines.append("")

    # Build Phases
    lines.extend(["## Build Phases", ""])
    if not phases:
        lines.append("_No build phases recorded._")
        lines.append("")
    else:
        for ph in sorted(phases, key=lambda item: int(item.get("n") or 0)):
            ph_n = ph.get("n")
            ph_title = str(ph.get("title") or "").strip() or f"Phase {ph_n}"
            ph_status = str(ph.get("status") or "waiting")
            lines.append(f"### Phase {ph_n}: {ph_title} (`{ph_status}`)")
            lines.append("")
            report = ph.get("report") if isinstance(ph.get("report"), dict) else None
            if report:
                became = str(report.get("became") or "").strip()
                if became:
                    lines.append(f"- **Became:** {became}")
                commits = [c for c in (report.get("commits") or []) if isinstance(c, str) and c.strip()]
                commits_str = ", ".join(f"`{_short_sha(c)}`" for c in commits) if commits else "none"
                lines.append(f"- **Commits:** {commits_str}")
                checks = report.get("checks") if isinstance(report.get("checks"), dict) else {}
                if checks:
                    check_items = ", ".join(f"`{cmd}`: {out}" for cmd, out in sorted(checks.items()))
                    lines.append(f"- **Checks:** {check_items}")
                else:
                    lines.append("- **Checks:** none")
                if report.get("interfaces"):
                    lines.append(f"- **Interfaces:** {report['interfaces']}")
            else:
                lines.append("- _No phase report recorded._")
            check_history = ph.get("check_history") or []
            rejected = _rejected_phase_checks(resolved_attempts, ph_n)
            if len(check_history) > 1 or rejected:
                for n, prior in enumerate(check_history, start=1):
                    detail = ", ".join(f"`{cmd}`: {outcome}" for cmd, outcome in sorted(prior["checks"].items()))
                    lines.append(f"- Check report #{n} for `{_short_sha(prior['head'])}` at {prior['at']} — {detail}")
                lines.extend(rejected)
            lines.append("")

    # Review Cycles & Judge
    review_obj = state.get("review") if isinstance(state.get("review"), dict) else {}
    cycles = review_obj.get("cycles") if isinstance(review_obj.get("cycles"), list) else []
    judge_obj = state.get("judge") if isinstance(state.get("judge"), dict) else {}
    verdicts = judge_obj.get("verdicts") if isinstance(judge_obj.get("verdicts"), list) else []

    lines.extend(["## Review Cycles & Judge", ""])
    if not cycles and not verdicts:
        lines.append("_No review cycles recorded._")
        lines.append("")
    else:
        matched_verdict_indices: set[int] = set()
        for cycle in cycles:
            cid = cycle.get("id")
            c_meta: list[str] = []
            if cycle.get("head"):
                c_meta.append(f"head=`{_short_sha(cycle['head'])}`")
            if cycle.get("round") is not None:
                c_meta.append(f"round=R{cycle['round']}")
            c_suffix = f" ({', '.join(c_meta)})" if c_meta else ""
            lines.append(f"### Cycle {cid}{c_suffix}")
            lines.append("")

            checks = cycle.get("checks") if isinstance(cycle.get("checks"), list) else []
            if checks:
                lines.append("**Checks:**")
                for chk in checks:
                    if not isinstance(chk, dict):
                        continue
                    code = chk.get("exit_code")
                    badge = "PASS" if code == 0 else f"FAIL (exit {code})"
                    head_part = f" @ `{_short_sha(chk.get('head'))}`" if chk.get("head") else ""
                    if chk.get("reused") is True:
                        reused_by = [str(r) for r in (chk.get("reused_by") or []) if r]
                        by_str = f" by {', '.join(f'`{r}`' for r in reused_by)}" if reused_by else ""
                        src_att = chk.get("reused_from_attempt")
                        from_str = f", from attempt #{src_att}" if src_att is not None else ""
                        mode_tag = f" [reused{by_str}{from_str}]"
                    else:
                        exec_parts = ["executed"]
                        if chk.get("attempt_id") is not None:
                            exec_parts.append(f"attempt #{chk['attempt_id']}")
                        if chk.get("rerun_reason"):
                            exec_parts.append(f"forced: {chk['rerun_reason']}")
                        elif chk.get("forced"):
                            exec_parts.append("forced")
                        mode_tag = f" [{', '.join(exec_parts)}]"
                    lines.append(f"- `{chk.get('cmd') or '-'}`: {badge}{mode_tag}{head_part}")
            else:
                lines.append("**Checks:** none")
            lines.append("")

            findings = cycle.get("findings") if isinstance(cycle.get("findings"), list) else []
            if findings:
                lines.append("**Reviewer Findings:**")
                for f in findings:
                    if not isinstance(f, dict):
                        continue
                    fid = f.get("id") or "-"
                    fkind = f.get("kind") or "observation"
                    fsev = f.get("severity")
                    fstatus = f.get("status") or "open"
                    fwhere = f" `{f['where']}`" if f.get("where") else ""
                    ftext = str(f.get("text") or "").strip()
                    badge = f"{fkind} / {fsev} / {fstatus}" if fsev else f"{fkind} / {fstatus}"
                    lines.append(f"- `{fid}` [{badge}]{fwhere}: {ftext}")
            else:
                lines.append("**Reviewer Findings:** none")
            lines.append("")

            results = cycle.get("results") if isinstance(cycle.get("results"), list) else []
            if results:
                lines.append("**Verify Cases:**")
                for res in results:
                    if not isinstance(res, dict):
                        continue
                    case_n = res.get("case")
                    res_outcome = res.get("outcome") or "-"
                    capture = f" — capture: `{res['capture']}`" if res.get("capture") else ""
                    detail = f" ({res['detail']})" if res.get("detail") else ""
                    attempt = f" (`{res['id']}` at `{_short_sha(res['head'])}`)" if res.get("id") and res.get("head") else ""
                    retry = f" — retry of `{res['retry_of']}`" if res.get("retry_of") else ""
                    lines.append(f"- Case #{case_n}: `{res_outcome}`{attempt}{retry}{capture}{detail}")
                    for step in res.get("steps") or []:
                        step_detail = f" — {step['detail']}" if step.get("detail") else ""
                        step_capture = f" — `{step['capture']}`" if step.get("capture") else ""
                        digest = f" (SHA-256 `{step['sha256']}`)" if step.get("sha256") else ""
                        mock = f" — mock: {step['mock']}" if step.get("mock") else ""
                        lines.append(f"  - `{step['step']}` — {step['outcome']}{step_detail}{step_capture}{digest}{mock}")
            else:
                lines.append("**Verify Cases:** none")
            lines.append("")

            fixes = cycle.get("fixes") if isinstance(cycle.get("fixes"), list) else []
            if fixes:
                lines.append("**Review Fixes:**")
                for fx in fixes:
                    if not isinstance(fx, dict):
                        continue
                    frep = fx.get("report") if isinstance(fx.get("report"), dict) else {}
                    fcommits = [c for c in (frep.get("commits") or []) if isinstance(c, str) and c.strip()]
                    fcommit_str = f" ({', '.join(f'`{_short_sha(c)}`' for c in fcommits)})" if fcommits else ""
                    fbecame = f" — {frep['became']}" if frep.get("became") else ""
                    lines.append(f"- Fix #{fx.get('n')}: `{fx.get('status') or 'open'}`{fcommit_str}{fbecame}")
                lines.append("")

            cycle_verdicts = []
            for idx, v in enumerate(verdicts):
                if isinstance(v, dict) and v.get("cycle") == cid:
                    matched_verdict_indices.add(idx)
                    cycle_verdicts.append(v)
            if cycle_verdicts:
                lines.append("**Judge:**")
                for v in cycle_verdicts:
                    lines.extend(_render_verdict_lines(v))
                lines.append("")

        orphan_verdicts = [v for idx, v in enumerate(verdicts) if idx not in matched_verdict_indices and isinstance(v, dict)]
        if orphan_verdicts:
            lines.append("### Additional Judge Verdicts")
            lines.append("")
            for v in orphan_verdicts:
                lines.extend(_render_verdict_lines(v))
            lines.append("")

        pq = judge_obj.get("pending_question")
        if isinstance(pq, dict) and pq.get("text"):
            lines.append(f"- **Pending Judge Question:** {pq['text']}")
            if pq.get("answer"):
                lines.append(f"  - **Answer:** {pq['answer']}")
            lines.append("")

    coord_decisions = state.get("decisions") if isinstance(state.get("decisions"), list) else []
    if coord_decisions:
        lines.extend(["### Coordinator Decisions", ""])
        for dec in coord_decisions:
            if not isinstance(dec, dict):
                continue
            did = dec.get("id") or "-"
            q = dec.get("question") or ""
            ans = dec.get("answer") or ""
            why = f" ({dec['why']})" if dec.get("why") else ""
            lines.append(f"- `{did}`: {q} -> {ans}{why}")
        lines.append("")

    # Feedback Rounds & Blockers
    rounds = state.get("rounds") if isinstance(state.get("rounds"), list) else []
    notes = state.get("notes") if isinstance(state.get("notes"), list) else []
    notes_by_n = {n.get("n"): n for n in notes if isinstance(n, dict) and n.get("n") is not None}

    lines.extend(["## Feedback Rounds & Blockers", ""])
    if not rounds:
        lines.append("_No feedback rounds recorded._")
    else:
        for rnd in rounds:
            if not isinstance(rnd, dict):
                continue
            rn = rnd.get("n")
            rkind = rnd.get("kind") or "human"
            rstatus = rnd.get("status") or "open"
            rep = rnd.get("report") if isinstance(rnd.get("report"), dict) else {}
            rcommits = [c for c in (rep.get("commits") or []) if isinstance(c, str) and c.strip()]
            rcommits_str = ", ".join(f"`{_short_sha(c)}`" for c in rcommits) if rcommits else "none"
            lines.append(f"- **Round {rn}** (`{rkind}`, `{rstatus}`) — commits: {rcommits_str}")
            if rnd.get("conflict"):
                lines.append(f"  - Conflict: {rnd['conflict']}")
            if rep.get("became"):
                lines.append(f"  - Became: {rep['became']}")
            for note_n in rnd.get("notes") or []:
                note = notes_by_n.get(note_n)
                if note:
                    lines.append(
                        f"  - Note #{note_n} [{note.get('author') or 'human'}/{note.get('cause') or '-'}]: {note.get('text') or ''}"
                    )
                else:
                    lines.append(f"  - Note #{note_n}")
    lines.append("")

    unattached_notes = [n for n in notes if isinstance(n, dict) and n.get("round") is None]
    if unattached_notes:
        lines.append("**Other Notes:**")
        for note in unattached_notes:
            lines.append(
                f"- Note #{note.get('n')} [{note.get('author') or 'human'}/{note.get('cause') or '-'} / `{note.get('status') or 'open'}`]: {note.get('text') or ''}"
            )
        lines.append("")

    blockers: list[str] = []
    build_blocker = state.get("build_blocker")
    if isinstance(build_blocker, dict) and build_blocker:
        reason = build_blocker.get("reason") or "blocked"
        question = build_blocker.get("question") or ""
        phase_part = f" (Phase {build_blocker['phase']})" if build_blocker.get("phase") is not None else ""
        blockers.append(f"Active build blocker{phase_part}: `{reason}`" + (f" — {question}" if question else ""))
    land_stops = (judge_obj.get("land") or {}).get("stops") if isinstance(judge_obj.get("land"), dict) else None
    if isinstance(land_stops, list):
        for stop in land_stops:
            blockers.append(f"Land stop: {stop}")
    cleanup_pending = (state.get("finish") or {}).get("cleanup_pending") if isinstance(state.get("finish"), dict) else None
    if isinstance(cleanup_pending, list) and cleanup_pending:
        blockers.append(f"Cleanup leftovers pending: {', '.join(str(x) for x in cleanup_pending)}")
    for ev in resolved_events:
        if not isinstance(ev, dict):
            continue
        action = str(ev.get("action") or "")
        if "block" in action.lower():
            at = str(ev.get("at") or "")
            detail = str(ev.get("detail") or "")
            blockers.append(f"{at} `{action}`" + (f": {detail}" if detail else ""))

    if blockers:
        lines.append("**Blockers:**")
        for b in blockers:
            lines.append(f"- {b}")
    else:
        lines.append("**Blockers:** none")
    lines.append("")

    # Agent Attempts table
    lines.extend(["## Agent Attempts", ""])
    if not resolved_attempts:
        lines.append("_No agent attempts recorded._")
        lines.append("")
    else:
        lines.append("| # | Subkey | Role | Provider / Model | Status | Duration | Input | Cached | Output |")
        lines.append("| --- | --- | --- | --- | --- | --- | ---: | ---: | ---: |")
        total_seconds = 0.0
        total_in = 0
        total_cached = 0
        total_out = 0
        for idx, att in enumerate(resolved_attempts, start=1):
            if not isinstance(att, dict):
                continue
            aid = att.get("id", idx)
            subkey = att.get("subkey") or att.get("stage") or "-"
            role = att.get("role") or "-"
            prov_parts = [str(p).strip() for p in (att.get("provider"), att.get("model"), att.get("effort")) if p]
            prov_model = " / ".join(prov_parts) or "-"
            astatus = att.get("status") or "-"
            dur_str, dur_sec = _attempt_duration(att)
            in_tok = int(att.get("input_tokens") or 0)
            cached_tok = int(att.get("cached_tokens") or 0)
            out_tok = int(att.get("output_tokens") or 0)
            total_seconds += dur_sec
            total_in += in_tok
            total_cached += cached_tok
            total_out += out_tok
            lines.append(
                f"| {_md_cell(aid)} | {_md_cell(subkey)} | {_md_cell(role)} | {_md_cell(prov_model)} | "
                f"{_md_cell(astatus)} | {_md_cell(dur_str)} | {in_tok:,} | {cached_tok:,} | {out_tok:,} |"
            )
        lines.append(
            f"| **Total** | **{len(resolved_attempts)} attempt(s)** | | | | **{_format_seconds(total_seconds)}** | "
            f"**{total_in:,}** | **{total_cached:,}** | **{total_out:,}** |"
        )
        lines.append("")

    lines.extend(_retro_suggestions(task_ref, state))

    # Durable Artifacts
    lines.extend(["## Durable Artifacts", ""])
    artifacts = _collect_durable_artifacts(task_ref.task_dir)
    if not artifacts:
        lines.append("_No durable artifacts found._")
    else:
        lines.extend(artifacts)
    lines.append("")

    return "\n".join(lines)


def write_task_report(task_ref: TaskRef, state: dict[str, Any]) -> Path:
    """Render and atomically write `<task_dir>/report.md`."""
    attempts = _load_task_attempts(task_ref.pk)
    events = _load_task_events(task_ref.pk, state)
    content = render_task_report(task_ref, state, attempts=attempts, events=events)
    report_path = task_ref.task_dir / "report.md"
    atomic_write_text(report_path, content)
    return report_path


def _task_updated_datetime(
    task_pk: int,
    state: dict[str, Any],
    updated_by_pk: dict[int, str],
) -> datetime | None:
    candidates: list[datetime] = []
    db_dt = _parse_iso_utc(updated_by_pk.get(task_pk))
    if db_dt is not None:
        candidates.append(db_dt)
    state_dt = _parse_iso_utc(state.get("updated_at"))
    if state_dt is not None:
        candidates.append(state_dt)
    if candidates:
        return min(candidates)
    merged_dt = _parse_iso_utc((state.get("finish") or {}).get("merged_at"))
    if merged_dt is not None:
        return merged_dt
    for ev in reversed(state.get("history") or []):
        if isinstance(ev, dict):
            ev_dt = _parse_iso_utc(ev.get("at"))
            if ev_dt is not None:
                return ev_dt
    return _parse_iso_utc(state.get("created_at"))


def prune_expired_ephemeral_files(
    *,
    retention_days: int = 30,
    dry_run: bool = False,
    db_file: Path | None = None,
) -> list[dict[str, Any]]:
    """Prune ephemeral task dirs (`briefs/`, `logs/`) for finished tasks older than `retention_days`."""
    if retention_days <= 0:
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    tasks = db.list_tasks(db_file=db_file)
    held = held_tasks(db_file=db_file)
    updated_by_pk: dict[int, str] = {}
    with db.readonly(db_file) as conn:
        for row in conn.execute("SELECT pk, updated_at FROM tasks").fetchall():
            updated_by_pk[int(row["pk"])] = str(row["updated_at"] or "")

    pruned: list[dict[str, Any]] = []
    for ref, state in tasks:
        status = str(state.get("status") or "active")
        if status == "active" or ref.pk in held:
            continue
        updated_dt = _task_updated_datetime(ref.pk, state, updated_by_pk)
        if updated_dt is None or updated_dt >= cutoff:
            continue
        if not ref.task_dir.is_dir():
            continue
        removed: list[str] = []
        for name in EPHEMERAL_TASK_DIRS:
            target = ref.task_dir / name
            if target.is_symlink():
                if not dry_run:
                    target.unlink()
                removed.append(name)
            elif target.is_dir():
                if not dry_run:
                    shutil.rmtree(target)
                removed.append(name)
        if removed:
            pruned.append(
                {
                    "task_id": ref.task_id,
                    "project": ref.project.key,
                    "task_dir": str(ref.task_dir),
                    "removed": removed,
                }
            )
    return pruned
