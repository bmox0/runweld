"""Strictly read-only global multi-project state & artifact snapshot builder for `runweld ui`."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib.parse import quote

from runweld import __version__
from runweld.core.final_report import FINAL_REPORT_FILENAME
from runweld.core.io import (
    _open_direct_file,
    read_direct_bytes,
    read_direct_bytes_bounded,
    sha256_json,
    sha256_text,
)
from runweld.core.machine import (
    active_round_number,
    display_stage_for_state,
    display_stages_for_state,
)
from runweld.core.models import TaskRef, state_dir
from runweld.core.schema import (
    NAMED_AGENT_ROLES,
    STAGES,
    effective_task_title,
    resolve_role_executor,
)
from runweld.engine.next_router import _route_task
from runweld.engine.status import _redact, classify_task_status, phase_display_status, resource_counts
from runweld.engine.terminal_ui import sanitize_line
from runweld.errors import RunweldError
from runweld.factory.config import (
    list_factory_project_configs,
    read_factory_config,
    read_local_secrets,
    read_project_file,
)
from runweld.git_ops.verify import current_branch, head_sha
from runweld.state import db
from runweld.state.repos.resource_slots import slot_snapshot
from runweld.state.store import effective_task_run, executor_selection, task_worktree_path
from runweld.ui.evidence import (
    DOCUMENTS,
    EVIDENCE_STAGES,
    baseline_log_evidence_id,
    capture_id,
    recorded_capture_paths,
    is_direct_path,
    list_landed_commits,
    load_ui_task,
)
from runweld.ui.icons import discover_project_icon
from runweld.workflow.human_gate import compute_live_human_gate_page_revision
from runweld.workflow.spec_plan import LEGACY_GATE_RE, PHASE_HEAD_RE, plan_readiness


_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_TERMINAL_ADDRESS_RE = re.compile(r"^t[a-z0-9]+$")
_SCOUT_PREFIX_RE = re.compile(r"^scout-(?:\d+-)?")
_REPAIR_SUFFIX_RE = re.compile(r"-repair-\d+$")
_READY_JSON_MAX_BYTES = 16384
_EVENTS_TAIL_MAX_BYTES = 32768
_COMMIT_STATS_CACHE: dict[tuple[str, str], dict[str, Any] | None] = {}
_COMMIT_STATS_CACHE_LIMIT = 1500


def _parse_numstat_records(output: str) -> list[tuple[str, dict[str, Any]]]:
    parsed: list[tuple[str, dict[str, Any]]] = []
    for chunk in output.split("\x1e"):
        chunk = chunk.strip("\r\n")
        if not chunk or "\x1f" not in chunk:
            continue
        fields = chunk.split("\x1f", 4)
        if len(fields) == 5:
            full_sha, subject, body, message, numstat_block = fields
            numstat_lines = numstat_block.splitlines()
        else:
            lines = chunk.splitlines()
            head = lines[0]
            if "\x1f" not in head:
                continue
            full_sha, subject = head.split("\x1f", 1)
            body = ""
            message = subject
            numstat_lines = lines[1:]
        full_sha = full_sha.strip()
        if not full_sha:
            continue
        subject_clean = subject.strip()
        body_clean = body.strip()
        msg_clean = message.strip() or (f"{subject_clean}\n\n{body_clean}" if body_clean else subject_clean)
        added = 0
        removed = 0
        files = 0
        for row in numstat_lines:
            if not row.strip() or "\t" not in row:
                continue
            parts = row.split("\t", 2)
            if len(parts) < 3:
                continue
            files += 1
            if parts[0].isdigit():
                added += int(parts[0])
            if parts[1].isdigit():
                removed += int(parts[1])
        parsed.append(
            (
                full_sha,
                {
                    "sha": full_sha,
                    "added": added,
                    "removed": removed,
                    "files": files,
                    "subject": subject_clean,
                    "body": body_clean,
                    "message": msg_clean,
                },
            )
        )
    return parsed


def _run_git_numstat(repo_dir: Path, shas: list[str]) -> list[tuple[str, dict[str, Any]]]:
    try:
        proc = subprocess.run(
            [
                "git",
                "--no-pager",
                "--no-replace-objects",
                "-c",
                "core.fsmonitor=false",
                "show",
                "--numstat",
                "--format=%x1e%H%x1f%s%x1f%b%x1f%B%x1f",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-show-signature",
                "--diff-merges=first-parent",
                *shas,
            ],
            cwd=str(repo_dir),
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    return _parse_numstat_records(proc.stdout)


def _commit_stat_projection(meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "added": int(meta.get("added") or 0),
        "removed": int(meta.get("removed") or 0),
        "files": int(meta.get("files") or 0),
        "subject": str(meta.get("subject") or ""),
    }


def _read_commit_meta(repo_dir: Path, sha: str) -> dict[str, Any] | None:
    if not isinstance(sha, str) or not _HEX_SHA_RE.match(sha) or not repo_dir.is_dir():
        return None
    repo_key = str(repo_dir)
    low = sha.lower()
    ckey = (repo_key, low)
    if ckey in _COMMIT_STATS_CACHE:
        return _COMMIT_STATS_CACHE[ckey]
    records = _run_git_numstat(repo_dir, [sha])
    meta: dict[str, Any] | None = None
    for full, rec in records:
        if full.lower() == low or full.lower().startswith(low):
            meta = rec
            break
    if len(_COMMIT_STATS_CACHE) > _COMMIT_STATS_CACHE_LIMIT:
        _COMMIT_STATS_CACHE.clear()
    _COMMIT_STATS_CACHE[ckey] = meta
    if meta is not None:
        _COMMIT_STATS_CACHE[(repo_key, meta["sha"].lower())] = meta
    return meta


def _collect_task_commit_stats(
    repo_dir: Path,
    st: dict[str, Any],
    extra_shas: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    raw_shas: list[str] = []
    for phase in (st.get("plan") or {}).get("phases") or []:
        for sha in (phase.get("report") or {}).get("commits") or []:
            if isinstance(sha, str) and _HEX_SHA_RE.match(sha):
                raw_shas.append(sha)
    for rnd in st.get("rounds") or []:
        for sha in (rnd.get("report") or {}).get("commits") or []:
            if isinstance(sha, str) and _HEX_SHA_RE.match(sha):
                raw_shas.append(sha)
    for cyc in (st.get("review") or {}).get("cycles") or []:
        for fix in cyc.get("fixes") or []:
            for sha in (fix.get("report") or {}).get("commits") or []:
                if isinstance(sha, str) and _HEX_SHA_RE.match(sha):
                    raw_shas.append(sha)
    spec_applied = (st.get("spec") or {}).get("applied_commit")
    if isinstance(spec_applied, str) and _HEX_SHA_RE.match(spec_applied):
        raw_shas.append(spec_applied)
    land_head = (((st.get("judge") or {}).get("land") or {}).get("verified") or {}).get("head")
    if isinstance(land_head, str) and _HEX_SHA_RE.match(land_head):
        raw_shas.append(land_head)
    merged_commit = (st.get("finish") or {}).get("merged_commit")
    if isinstance(merged_commit, str) and _HEX_SHA_RE.match(merged_commit):
        raw_shas.append(merged_commit)
    final_report_state = st.get("final_report")
    if isinstance(final_report_state, dict):
        recorded_facts = final_report_state.get("recorded_facts")
        fr_commits = (
            recorded_facts.get("commits")
            if isinstance(recorded_facts, dict)
            else final_report_state.get("commits")
        )
        for item in fr_commits or []:
            sha = item.get("sha") if isinstance(item, dict) else item
            if isinstance(sha, str) and _HEX_SHA_RE.match(sha):
                raw_shas.append(sha)
    if extra_shas is not None:
        for sha in extra_shas:
            if isinstance(sha, str) and _HEX_SHA_RE.match(sha):
                raw_shas.append(sha)

    unique_shas = list(dict.fromkeys(raw_shas))
    if not unique_shas or not repo_dir.is_dir():
        return {}

    repo_key = str(repo_dir)
    result: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for sha in unique_shas:
        ckey = (repo_key, sha.lower())
        if ckey in _COMMIT_STATS_CACHE:
            cached = _COMMIT_STATS_CACHE[ckey]
            if cached is not None:
                result[sha] = _commit_stat_projection(cached)
        else:
            missing.append(sha)

    if missing:
        records = _run_git_numstat(repo_dir, missing)
        if not records and len(missing) > 1:
            records = []
            for sha in missing:
                records.extend(_run_git_numstat(repo_dir, [sha]))
        by_full = {full.lower(): stat for full, stat in records}
        if len(_COMMIT_STATS_CACHE) > _COMMIT_STATS_CACHE_LIMIT:
            _COMMIT_STATS_CACHE.clear()
        for sha in missing:
            low = sha.lower()
            meta = by_full.get(low)
            if meta is None:
                for full_low, s in by_full.items():
                    if full_low.startswith(low):
                        meta = s
                        break
            _COMMIT_STATS_CACHE[(repo_key, low)] = meta
            if meta is not None:
                _COMMIT_STATS_CACHE[(repo_key, meta["sha"].lower())] = meta
                result[sha] = _commit_stat_projection(meta)

    return result


def _build_landed_commit(
    repo_dir: Path,
    st: dict[str, Any],
    commit_stats: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    fin_raw = st.get("finish") or {}
    land_verified = ((st.get("judge") or {}).get("land") or {}).get("verified") or {}
    landed_sha = fin_raw.get("merged_commit") or land_verified.get("head")
    if not isinstance(landed_sha, str) or not _HEX_SHA_RE.match(landed_sha):
        return None
    meta = _read_commit_meta(repo_dir, landed_sha) if repo_dir.is_dir() else None
    full_sha = str((meta or {}).get("sha") or landed_sha)
    subject = str((meta or {}).get("subject") or "")
    body = str((meta or {}).get("body") or "")
    full_msg = str((meta or {}).get("message") or (f"{subject}\n\n{body}" if body else subject))
    added = int((meta or {}).get("added") or 0)
    removed = int((meta or {}).get("removed") or 0)
    files = int((meta or {}).get("files") or 0)
    if meta is not None:
        stat_entry = _commit_stat_projection(meta)
        commit_stats.setdefault(landed_sha, stat_entry)
        commit_stats.setdefault(full_sha, stat_entry)
    fin_cfg = (st.get("run") or {}).get("finish") or {}
    return {
        "sha": full_sha,
        "short_sha": full_sha[:12],
        "subject": subject,
        "body": body,
        "message": full_msg,
        "added": added,
        "removed": removed,
        "files": files,
        "merged": bool(fin_raw.get("merged_at")),
        "target": fin_cfg.get("target") or "main",
        "how": fin_cfg.get("how") or "ff-only",
    }


def _read_optional_text(path: Path) -> str | None:
    try:
        return read_direct_bytes(path).decode("utf-8")
    except (OSError, UnicodeError):
        return None


def _skipped_stages(st: dict[str, Any]) -> list[str]:
    skipped: list[str] = []
    disc = st.get("discovery") or {}
    if not st.get("bug") and (disc.get("clarify") or {}).get("status") == "skipped":
        skipped.append("clarify")
    if (disc.get("prototype") or {}).get("status") == "skipped":
        skipped.append("prototype")
    return skipped


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _compute_attempt_totals(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    now_ts = datetime.now(timezone.utc).timestamp()
    agent_seconds = 0.0
    input_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    for a in attempts:
        input_tokens += int(a.get("input_tokens") or 0)
        output_tokens += int(a.get("output_tokens") or 0)
        cached_tokens += int(a.get("cached_tokens") or 0)
        start = _parse_iso(a.get("started_at"))
        end = _parse_iso(a.get("ended_at")) or (now_ts if a.get("status") == "running" else None)
        if start is not None and end is not None and end >= start:
            agent_seconds += end - start
    return {
        "runs_count": len(attempts),
        "agent_seconds": round(agent_seconds, 1),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def _final_report_summary(task_dir: Path, meta: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(meta, dict):
        return None
    report_path = task_dir / FINAL_REPORT_FILENAME
    try:
        available = is_direct_path(report_path) and report_path.is_file()
    except OSError:
        available = False
    return {
        "status": str(meta.get("status") or ""),
        "revision": int(meta.get("revision") or 0),
        "mode": meta.get("mode"),
        "generated_at": meta.get("generated_at"),
        "error": meta.get("error"),
        "requested_at": meta.get("requested_at"),
        "updated_at": meta.get("updated_at"),
        "available": available,
    }


def _normalize_snapshot_verdict(verdict: dict[str, Any]) -> dict[str, Any]:
    raw_changes = verdict.get("changes")
    changes = [c for c in raw_changes if isinstance(c, dict)] if isinstance(raw_changes, list) else []
    return {
        **verdict,
        "changes": changes,
    }


def _sanitize_plan_imported(raw_imp: Any) -> dict[str, Any] | None:
    if not isinstance(raw_imp, dict):
        return None
    return {
        "source_name": raw_imp.get("source_name"),
        "format_compliant": bool(raw_imp.get("format_compliant")),
        "at": raw_imp.get("at"),
        "processed": bool(raw_imp.get("processed")),
        "has_spec": bool(raw_imp.get("spec_file")),
        "has_summary": bool(raw_imp.get("summary_file")),
    }


def _sanitize_plan_revisions(raw_revisions: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_revisions, list):
        return []
    revisions: list[dict[str, Any]] = []
    for r in raw_revisions:
        if not isinstance(r, dict):
            continue
        rev = r.get("revision")
        if rev is None or isinstance(rev, bool) or not str(rev).strip():
            continue
        revisions.append(
            {
                "revision": str(rev),
                "at": r.get("at"),
                "by": r.get("by"),
                "planner_executor": r.get("planner_executor"),
            }
        )
    return revisions


def _sanitize_baseline_acceptance(
    task_ref: TaskRef,
    raw: Any,
    *,
    step_labels: dict[str, str],
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    step_id = str(raw.get("step") or "").strip()
    if not step_id:
        return None
    reason = _redact_worker_text(task_ref, str(raw.get("reason") or "")) if raw.get("reason") else ""
    words = _redact_worker_text(task_ref, str(raw.get("words") or "")) if raw.get("words") else ""
    return {
        "step": step_id,
        "label": step_labels.get(step_id, step_id),
        "step_status": str(raw.get("step_status") or "failed"),
        "fault_category": raw.get("fault_category"),
        "scope_fingerprint": str(raw.get("scope_fingerprint") or ""),
        "base_sha": str(raw.get("base_sha") or ""),
        "reason": reason,
        "by": str(raw.get("by") or ""),
        "words": words,
        "at": raw.get("at"),
        "stale": bool(raw.get("stale", False)),
    }


def _sanitize_plan_baseline(task_ref: TaskRef, raw_baseline: Any) -> dict[str, Any] | None:
    if not isinstance(raw_baseline, dict):
        return None
    task_dir = task_ref.task_dir
    raw_steps = raw_baseline.get("steps") if isinstance(raw_baseline.get("steps"), list) else []
    step_labels: dict[str, str] = {}
    for step in raw_steps:
        if isinstance(step, dict) and isinstance(step.get("id"), str):
            step_labels[step["id"]] = str(step.get("label") or step["id"])

    steps: list[dict[str, Any]] = []
    for step in raw_steps:
        if not isinstance(step, dict):
            continue
        log_eid = baseline_log_evidence_id(task_dir, step.get("log_path"))
        safe_log_path = log_eid.split(":", 1)[1] if log_eid else None
        raw_detail = step.get("detail")
        detail = _redact_worker_text(task_ref, str(raw_detail)) if isinstance(raw_detail, str) and raw_detail else None
        acceptance = _sanitize_baseline_acceptance(task_ref, step.get("acceptance"), step_labels=step_labels)
        steps.append(
            {
                "id": str(step.get("id") or ""),
                "kind": str(step.get("kind") or ""),
                "label": str(step.get("label") or step.get("id") or ""),
                "executor": str(step.get("executor") or ""),
                "command": step.get("command"),
                "requirement": step.get("requirement"),
                "applicable": bool(step.get("applicable", True)),
                "not_applicable_reason": step.get("not_applicable_reason"),
                "required": bool(step.get("required", True)),
                "scope_fingerprint": str(step.get("scope_fingerprint") or ""),
                "status": str(step.get("status") or "pending"),
                "fresh": bool(step.get("fresh", False)),
                "stale": bool(step.get("stale", False)),
                "pending": bool(step.get("pending", False)),
                "running": bool(step.get("running", False)),
                "reusable": bool(step.get("reusable", False)),
                "needs_run": bool(step.get("needs_run", False)),
                "blocking_failure": bool(step.get("blocking_failure", False)),
                "accepted": bool(step.get("accepted", False)),
                "acceptance": acceptance,
                "stale_acceptance": bool(step.get("stale_acceptance", False)),
                "fault_category": step.get("fault_category"),
                "exit_code": step.get("exit_code"),
                "detail": detail,
                "log_path": safe_log_path,
                "log_evidence_id": log_eid,
                "log_available": bool(log_eid),
                "recorded_at": step.get("recorded_at"),
            }
        )

    accepted_failures = [
        item
        for raw_acc in (raw_baseline.get("accepted_failures") or [])
        if (item := _sanitize_baseline_acceptance(task_ref, raw_acc, step_labels=step_labels)) is not None
    ]
    stale_accepted_failures = [
        item
        for raw_acc in (raw_baseline.get("stale_accepted_failures") or [])
        if (item := _sanitize_baseline_acceptance(task_ref, raw_acc, step_labels=step_labels)) is not None
    ]
    raw_env = raw_baseline.get("env") if isinstance(raw_baseline.get("env"), dict) else {}
    raw_tools = raw_env.get("tools") if isinstance(raw_env.get("tools"), dict) else {}
    raw_lockfiles = raw_env.get("lockfiles") if isinstance(raw_env.get("lockfiles"), dict) else {}
    base_sha = str(raw_baseline.get("base_sha") or "")
    rec_base = raw_baseline.get("recorded_base_sha")
    raw_err = raw_baseline.get("last_error")
    last_error = _redact_worker_text(task_ref, str(raw_err)) if isinstance(raw_err, str) and raw_err else None
    raw_summary = raw_baseline.get("summary") if isinstance(raw_baseline.get("summary"), dict) else {}
    return {
        "status": str(raw_baseline.get("status") or "pending"),
        "blocks_approval": bool(raw_baseline.get("blocks_approval", True)),
        "base_sha": base_sha,
        "base_short": base_sha[:12],
        "recorded_base_sha": str(rec_base) if isinstance(rec_base, str) and rec_base else None,
        "recorded_base_short": str(rec_base)[:12] if isinstance(rec_base, str) and rec_base else None,
        "env": {
            "digest": str(raw_env.get("digest") or ""),
            "tools": {str(k): str(v) for k, v in raw_tools.items()},
            "lockfiles": {str(k): str(v) for k, v in raw_lockfiles.items()},
            "probed_tools": bool(raw_env.get("probed_tools", False)),
        },
        "steps": steps,
        "accepted_failures": accepted_failures,
        "stale_accepted_failures": stale_accepted_failures,
        "failed_steps": list(raw_baseline.get("failed_steps") or []),
        "stale_steps": list(raw_baseline.get("stale_steps") or []),
        "pending_steps": list(raw_baseline.get("pending_steps") or []),
        "updated_at": raw_baseline.get("updated_at"),
        "repair_attempts": int(raw_baseline.get("repair_attempts") or 0),
        "last_error": last_error,
        "summary": dict(raw_summary),
    }


def _normalize_string_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [item.strip() for item in raw if isinstance(item, str) and item.strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    return []


def _parse_plan_phase_descriptions(plan_text: str | None) -> dict[int, str]:
    """Parse prose descriptions under `### Phase N:` headings in `plan.md`, excluding metadata lines."""
    if not isinstance(plan_text, str) or not plan_text:
        return {}
    descriptions: dict[int, list[str]] = {}
    in_fence = False
    section = ""
    cur_phase_n: int | None = None

    for raw in plan_text.splitlines():
        if raw.lstrip().startswith("```"):
            in_fence = not in_fence
            if section == "phases" and cur_phase_n is not None:
                descriptions[cur_phase_n].append(raw)
            continue
        if in_fence:
            if section == "phases" and cur_phase_n is not None:
                descriptions[cur_phase_n].append(raw)
            continue
        if raw.startswith("## "):
            section = raw[3:].strip().lower()
            cur_phase_n = None
            continue
        if section != "phases":
            continue
        pm = PHASE_HEAD_RE.match(raw.strip())
        if pm:
            cur_phase_n = int(pm.group(1))
            descriptions.setdefault(cur_phase_n, [])
            continue
        if cur_phase_n is None:
            continue
        stripped = raw.strip()
        low = stripped.lower()
        if low.startswith("territory:") or low.startswith("waits:") or LEGACY_GATE_RE.match(stripped):
            continue
        descriptions[cur_phase_n].append(raw)

    return {n: "\n".join(lines).strip() for n, lines in descriptions.items()}


def _normalize_scout_name(att: dict[str, Any]) -> str:
    subkey = str(att.get("subkey") or "").strip()
    base = _REPAIR_SUFFIX_RE.sub("", subkey)
    cleaned = _SCOUT_PREFIX_RE.sub("", base).strip()
    if cleaned:
        return cleaned
    if base:
        return base
    return f"scout-{att.get('id', '')}".rstrip("-")


def _build_scouts(task_dir: Path, attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build normalized scout rows from scout attempts, falling back to direct `briefs/scout-*.md` files."""
    scout_attempts = [
        att
        for att in attempts
        if isinstance(att, dict)
        and (att.get("role") == "scout" or str(att.get("subkey") or "").startswith("scout-"))
    ]
    if scout_attempts:
        order: list[str] = []
        by_name: dict[str, dict[str, Any]] = {}
        for att in scout_attempts:
            name = _normalize_scout_name(att)
            if name not in by_name:
                order.append(name)
            started_at = att.get("started_at") or None
            ended_at = att.get("ended_at") or None
            start_ts = _parse_iso(started_at)
            end_ts = _parse_iso(ended_at)
            duration = round(end_ts - start_ts, 1) if (start_ts is not None and end_ts is not None and end_ts >= start_ts) else None
            by_name[name] = {
                "name": name,
                "status": str(att.get("status") or "done"),
                "duration_seconds": duration,
                "started_at": started_at,
                "ended_at": ended_at,
            }
        return [by_name[name] for name in order]

    briefs_dir = task_dir / "briefs"
    if not is_direct_path(briefs_dir) or not briefs_dir.is_dir():
        return []
    scouts: list[dict[str, Any]] = []
    try:
        candidates = sorted(briefs_dir.glob("scout-*.md"), key=lambda p: p.name)
    except OSError:
        return []
    for path in candidates:
        try:
            if not is_direct_path(path) or not path.is_file():
                continue
        except OSError:
            continue
        stem = path.stem
        name = stem[len("scout-") :] if stem.startswith("scout-") and len(stem) > len("scout-") else stem
        scouts.append(
            {
                "name": name,
                "status": "done",
                "duration_seconds": None,
                "started_at": None,
                "ended_at": None,
            }
        )
    return scouts


def _read_direct_tail_bytes(path: Path, *, max_bytes: int = _EVENTS_TAIL_MAX_BYTES) -> bytes | None:
    """Read up to the last `max_bytes` of a regular file without following any symlinks."""
    try:
        fd = _open_direct_file(str(path), os.O_RDONLY)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            seeked = size > max_bytes
            if seeked:
                handle.seek(size - max_bytes, os.SEEK_SET)
            data = handle.read(max_bytes)
    except OSError:
        return None
    if seeked:
        data = data.split(b"\n", 1)[1] if b"\n" in data else b""
    return data


def _redact_worker_text(task_ref: TaskRef, text: str) -> str:
    if not text:
        return ""
    redacted = _redact(task_ref, text)
    extra_secrets: list[str] = []
    try:
        secrets_doc = read_local_secrets(task_ref.project)
        for section in ("accounts", "notes"):
            mapping = secrets_doc.get(section)
            if isinstance(mapping, dict):
                for val in mapping.values():
                    if isinstance(val, str) and len(val) >= 4:
                        extra_secrets.append(val)
    except (OSError, RunweldError, ValueError):
        pass
    for value in sorted(set(extra_secrets), key=len, reverse=True):
        redacted = redacted.replace(value, "[redacted]")
    return redacted


def _read_worker_ready_terminal(worker_dir: Path) -> str | None:
    ready_path = worker_dir / "ready.json"
    try:
        raw = read_direct_bytes_bounded(ready_path, max_bytes=_READY_JSON_MAX_BYTES)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, RunweldError):
        return None
    if not isinstance(data, dict):
        return None
    addr = data.get("address")
    if isinstance(addr, str) and _TERMINAL_ADDRESS_RE.fullmatch(addr):
        return addr
    return None


def _read_worker_latest_msg(task_ref: TaskRef, worker_dir: Path) -> str:
    tail = _read_direct_tail_bytes(worker_dir / "events.jsonl", max_bytes=_EVENTS_TAIL_MAX_BYTES)
    if not tail:
        return ""
    for line in reversed(tail.decode("utf-8", errors="replace").splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            ev = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        if str(ev.get("kind") or "") not in ("status", "tool"):
            continue
        raw_msg = str(ev.get("text") or ev.get("detail") or "").strip()
        if not raw_msg:
            continue
        clean = sanitize_line(raw_msg, max_len=len(raw_msg))
        if clean:
            return sanitize_line(_redact_worker_text(task_ref, clean), max_len=140)
    return ""


def _build_live_workers(task_ref: TaskRef, attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build sanitized live-worker rows from running attempts and symlink-safe direct file reads (zero `hc` calls)."""
    workers: list[dict[str, Any]] = []
    logs_dir = task_ref.task_dir / "logs"
    for att in attempts:
        if not isinstance(att, dict) or att.get("status") != "running":
            continue
        try:
            attempt_id = int(att["id"])
        except (KeyError, TypeError, ValueError):
            continue
        worker_dir = logs_dir / f"attempt-{attempt_id}.worker"
        terminal = _read_worker_ready_terminal(worker_dir)
        msg = _read_worker_latest_msg(task_ref, worker_dir)
        workers.append(
            {
                "attempt_id": attempt_id,
                "stage": str(att.get("stage") or ""),
                "subkey": str(att.get("subkey") or ""),
                "role": str(att.get("role") or ""),
                "provider": str(att.get("provider") or ""),
                "model": str(att.get("model") or ""),
                "effort": str(att.get("effort") or ""),
                "started_at": str(att.get("started_at") or ""),
                "terminal": terminal,
                "msg": msg,
            }
        )
    return workers


def _summarize_task(
    task_ref: TaskRef, *, slots: dict[str, Any], final_report_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    task_dir = task_ref.task_dir
    st = load_ui_task(task_ref)
    tree = task_worktree_path(task_ref, st)
    review_head = None
    selection = None
    try:
        if not all(is_direct_path(task_dir / name) for name in ("run.toml", "spec.md", "plan.md")):
            raise RunweldError("unavailable-document", "A task document is unavailable.")
        routed = _route_task(task_ref, st, direct=True, slots=slots)
        next_actions = routed.get("actions") or []
        review_head = routed.get("review_head")
        selection = routed.get("executor_selection")
    except (RunweldError, OSError) as exc:
        code = exc.code if isinstance(exc, RunweldError) else "io-error"
        msg = exc.message if isinstance(exc, RunweldError) else str(exc)
        next_actions = [{"kind": "wait", "summary": f"{code}: {msg}"}]
    except (KeyError, UnicodeError):
        next_actions = [{"kind": "wait", "summary": "The task's workflow records are incomplete."}]

    if review_head is None and st.get("status") == "active" and st.get("stage") == "review" and tree.is_dir():
        try:
            review_head = head_sha(tree)
        except (RunweldError, OSError, UnicodeError):
            pass

    ask_actions = [a for a in next_actions if a.get("kind") == "ask"]
    needs_human = st.get("status") == "active" and len(ask_actions) > 0
    first_ask = ask_actions[0] if ask_actions else None

    artifacts = {name.replace(".", "_"): _read_optional_text(task_dir / name) for name in DOCUMENTS}

    raw_verdicts = (st.get("judge") or {}).get("verdicts") or []
    verdicts = [_normalize_snapshot_verdict(v) for v in raw_verdicts if isinstance(v, dict)]
    latest_verdict = verdicts[-1] if verdicts else None
    run = {}
    run_path = task_dir / "run.toml"
    run_src = None
    run_drifted = False
    approved_run = (st.get("plan") or {}).get("approved")
    try:
        if approved_run or is_direct_path(run_path):
            run, run_src, run_drifted = effective_task_run(task_dir, st, direct=True)
    except (RunweldError, OSError, UnicodeError):
        pass
    checks = run.get("checks") or {}
    if run and selection is None:
        selection = executor_selection(st, run)
    run_source = None
    if run:
        if approved_run:
            run_source = "approved"
        else:
            run_source = "draft" if run_src == str(run_path) else "recorded"

    raw_cycles = (st.get("review") or {}).get("cycles") or []
    capture_paths = recorded_capture_paths(task_dir, raw_cycles)

    def with_capture_id(record: dict[str, Any]) -> dict[str, Any]:
        capture = record.get("capture")
        path = capture_paths.get(capture) if isinstance(capture, str) else None
        return {**record, "capture_id": capture_id(task_dir, path) if path else None}

    cycles = [
        {
            **cycle,
            "results": [
                {
                    **with_capture_id(result),
                    "steps": [with_capture_id(step) for step in (result.get("steps") or [])],
                }
                for result in (cycle.get("results") or [])
            ],
        }
        for cycle in raw_cycles
    ]

    history = list(reversed(st.get("history") or []))
    stage_history: dict[str, list[int]] = {stage: [] for stage in EVIDENCE_STAGES}
    for index, event in enumerate(history):
        action = event.get("action") or ""
        origin = "rounds" if action.startswith("build.round.") else action.split(".", 1)[0]
        for raw_stage in dict.fromkeys((origin, event.get("stage"))):
            mapped = "plan" if raw_stage == "spec" else raw_stage
            if mapped in stage_history:
                stage_history[mapped].append(index)

    attempts = db.list_attempts(task_ref.pk)
    totals = _compute_attempt_totals(attempts)
    messages = db.list_messages(task_ref.pk)
    live_proc = db.has_live_task_process(task_ref.pk, worktree_path=str(tree))
    display = classify_task_status(
        task_ref,
        st,
        routed={"actions": next_actions},
        live_process=live_proc if live_proc is not None else False,
        attempts=attempts,
        slots=slots,
        direct=True,
    )
    needs_human = bool(display["needs_human"])
    git_dir = task_ref.project.checkout if task_ref.project.checkout.is_dir() else tree
    landed_commits = list_landed_commits(git_dir, st)
    commit_stats = _collect_task_commit_stats(
        git_dir,
        st,
        extra_shas=[c["sha"] for c in landed_commits if c.get("sha")],
    )
    landed_commit = _build_landed_commit(git_dir, st, commit_stats)
    finish_payload = dict(st.get("finish") or {})
    if landed_commit is not None:
        finish_payload["landed_commit"] = landed_commit

    spec_payload = dict(st.get("spec") or {})
    if artifacts.get("spec_md") is not None:
        spec_payload["current_digest"] = sha256_text(artifacts["spec_md"])

    plan_raw = st.get("plan") if isinstance(st.get("plan"), dict) else {}
    raw_plan_qa = plan_raw.get("qa")
    plan_qa = raw_plan_qa if isinstance(raw_plan_qa, list) else []
    plan_state = plan_readiness(task_dir, st, direct=True)
    plan_review_rev = plan_state["revision"]
    plan_baseline = _sanitize_plan_baseline(task_ref, plan_state.get("baseline"))
    phase_descriptions = _parse_plan_phase_descriptions(artifacts.get("plan_md"))
    enriched_phases = [
        {
            **phase,
            "display_status": phase_display_status(phase, display["queue"]),
            "description": phase_descriptions.get(phase.get("n"), str(phase.get("description") or ""))
            if isinstance(phase.get("n"), int)
            else str(phase.get("description") or ""),
        }
        for phase in (plan_raw.get("phases") or [])
        if isinstance(phase, dict)
    ]
    configured_checks = {
        **({"build": checks["build"]} if checks.get("build") else {}),
        "phase": _normalize_string_list(checks.get("phase")),
        "full": _normalize_string_list(checks.get("full")),
        "required": _normalize_string_list(checks.get("required")),
        "phases": checks.get("phases", {}),
        "rationale": checks.get("rationale", {}),
    }
    scouts = _build_scouts(task_dir, attempts)
    live_workers = _build_live_workers(task_ref, attempts)

    hg_raw = st.get("human_gate") or {}
    hg_payload = dict(hg_raw)
    if isinstance(hg_raw.get("page"), dict):
        page_copy = dict(hg_raw["page"])
        live_rev, guide_drifted = compute_live_human_gate_page_revision(task_dir, page_copy, direct=True)
        page_copy["revision"] = live_rev
        page_copy["guide_drifted"] = guide_drifted
        hg_payload["page"] = page_copy

    return {
        "uid": task_ref.full_id,
        "project_key": task_ref.project.key,
        "factory": task_ref.project.factory.name,
        "project_slug": task_ref.project.slug,
        "id": task_ref.task_id,
        "folder": st.get("folder"),
        "title": effective_task_title(st),
        "goal": st.get("goal", ""),
        "bug": bool(st.get("bug", False)),
        "status": st.get("status", "active"),
        "state": display["state"],
        "state_label": display["label"],
        "state_reason": display["reason"],
        "display_status": display,
        "is_running": bool(display["is_running"]),
        "is_blocked": bool(display["is_blocked"]),
        "herdr_terminal": (live_proc.get("herdr_terminal") or None) if isinstance(live_proc, dict) else None,
        "stage": st.get("stage", "clarify"),
        "display_stage": display_stage_for_state(st),
        "active_round": active_round_number(st),
        "display_stages": display_stages_for_state(st),
        "workspace": st.get("workspace", "worktree"),
        "created_at": st.get("created_at"),
        "branch": st.get("branch", ""),
        "base": (st.get("base") or "")[:12],
        "worktree": str(tree),
        "task_dir": str(task_dir),
        "port": (st.get("alloc") or {}).get("port"),
        "profile": run.get("profile"),
        "tiers": run.get("tiers"),
        "roles": {role: resolve_role_executor(run, role) for role in NAMED_AGENT_ROLES},
        "assignments": selection["assignments"] if selection else [],
        "executor_selection": selection,
        "run_source": run_source,
        "run_drifted": run_drifted,
        "checks": configured_checks,
        "project_requirements": st.get("project_requirements") or {},
        "requirements": run.get("requirements") or {},
        "runtime": run.get("runtime"),
        "finish_settings": run.get("finish"),
        "skills": list(run.get("skills") or []),
        "scouts": scouts,
        "live_workers": live_workers,
        "attempts": attempts,
        "totals": totals,
        "messages": messages,
        "build_blocker": st.get("build_blocker"),
        "needs_human": needs_human,
        "checkpoint": first_ask.get("checkpoint") if first_ask else None,
        "checkpoint_label": (first_ask.get("checkpoint") or st.get("stage")) if first_ask else None,
        "human_prompt": first_ask.get("summary") if first_ask else None,
        "next_command": (display.get("next_action") if display.get("log_path") else None)
        or (first_ask or {}).get("command")
        or next((action["command"] for action in next_actions if action.get("command")), None),
        "next_actions": next_actions,
        "skipped_stages": _skipped_stages(st),
        "rounds_count": len(st.get("rounds") or []),
        "rounds": st.get("rounds") or [],
        "outcome": st.get("outcome"),
        "discovery": st.get("discovery") or {},
        "spec": spec_payload,
        "plan": {
            "status": plan_raw.get("status"),
            "readiness": plan_state["state"],
            "ready_for_approval": bool(plan_state["ready_for_approval"]),
            "contract_problems": plan_state["contract_problems"],
            "baseline": plan_baseline,
            "questions": plan_raw.get("questions") or [],
            "qa": plan_qa,
            "imported": _sanitize_plan_imported(plan_raw.get("imported")),
            "title": plan_raw.get("title"),
            "revision": plan_raw.get("revision"),
            "review_revision": plan_review_rev,
            "revisions": _sanitize_plan_revisions(plan_raw.get("revisions")),
            "phases": enriched_phases,
            "done_cases": plan_raw.get("done_cases") or [],
            "approved": plan_raw.get("approved"),
        },
        "decisions": st.get("decisions") or [],
        "notes": st.get("notes") or [],
        "review": {
            "current_head": review_head,
            "cycles_count": len(cycles),
            "latest_cycle": cycles[-1] if cycles else None,
            "cycles": cycles,
            "check_commands": list(dict.fromkeys([*(checks.get("full") or []), *(checks.get("required") or [])])),
        },
        "judge": {
            "verdicts_count": len(verdicts),
            "latest_verdict": latest_verdict,
            "verdicts": verdicts,
            "pending_question": (st.get("judge") or {}).get("pending_question"),
            "land": (st.get("judge") or {}).get("land") or {},
        },
        "human_gate": hg_payload,
        "finish": finish_payload,
        "final_report": _final_report_summary(task_dir, final_report_meta),
        "landed_commit": landed_commit,
        "landed_commits": landed_commits,
        "commit_stats": commit_stats,
        "history": history,
        "stage_history": stage_history,
        "artifacts": artifacts,
    }


def _task_sort_key(t: dict[str, Any]) -> tuple[int, str, str]:
    order = {"waiting": 0, "blocked": 1, "running": 2, "queued": 3, "idle": 4, "completed": 5, "cancelled": 6}
    bucket = order.get(str(t.get("state") or ""), 7)
    return (bucket, t.get("project_key", ""), t.get("id", ""))


def _etag_for_snapshot(payload: dict[str, Any]) -> str:
    """Compute a deterministic ETag without elapsed wait and attempt times."""
    projects = payload.get("projects")
    if not isinstance(projects, list):
        return sha256_json(payload)[:16]
    stable_projects: list[dict[str, Any]] = []
    for proj in projects:
        tasks = proj.get("tasks")
        if not isinstance(tasks, list):
            stable_projects.append(proj)
            continue
        stable_tasks: list[dict[str, Any]] = []
        for task in tasks:
            if task.get("live_workers") and isinstance(task.get("totals"), dict):
                stable_totals = {k: v for k, v in task["totals"].items() if k != "agent_seconds"}
                task = {**task, "totals": stable_totals}
            display = task.get("display_status") or {}
            if display.get("queue"):
                stable_queue = [{k: v for k, v in entry.items() if k != "wait_seconds"} for entry in display["queue"]]
                task = {**task, "display_status": {**display, "queue": stable_queue}}
            stable_tasks.append(task)
        stable_projects.append({**proj, "tasks": stable_tasks})
    return sha256_json({**payload, "projects": stable_projects})[:16]


def build_global_snapshot() -> tuple[dict[str, Any], str]:
    """Build a strictly read-only global JSON snapshot across all factories & projects plus ETag."""
    froot, froot_source = db.get_factories_root()
    linked_projects_all = db.list_projects()
    linked_by_factory: dict[str, set[str]] = {}
    for pref in linked_projects_all:
        linked_by_factory.setdefault(pref.factory.name, set()).add(pref.slug)

    factories_payload: list[dict[str, Any]] = []
    for f in db.list_factories():
        fcfg: dict[str, Any] = {}
        try:
            fcfg = read_factory_config(f, required=False) or {}
        except (RunweldError, OSError):
            fcfg = {}
        defined_list: list[dict[str, Any]] = []
        try:
            linked_slugs = linked_by_factory.get(f.name, set())
            for d in list_factory_project_configs(f):
                slug = str(d.get("slug") or "").strip()
                if not slug:
                    continue
                defined_list.append(
                    {
                        "slug": slug,
                        "remote": str(d.get("remote") or ""),
                        "linked": slug in linked_slugs,
                    }
                )
        except (RunweldError, OSError):
            defined_list = []
        raw_profiles = fcfg.get("profiles")
        raw_pipeline = fcfg.get("pipeline")
        raw_cleanup = fcfg.get("cleanup")
        factories_payload.append(
            {
                "name": f.name,
                "path": str(f.root),
                "exists": f.root.is_dir(),
                "executors_configured": bool(raw_profiles),
                "profiles": dict(raw_profiles) if isinstance(raw_profiles, dict) else {},
                "pipeline": dict(raw_pipeline) if isinstance(raw_pipeline, dict) else {},
                "cleanup": dict(raw_cleanup) if isinstance(raw_cleanup, dict) else {},
                "defined_projects": defined_list,
            }
        )
    projects_payload: list[dict[str, Any]] = []
    needs_human_payload: list[dict[str, Any]] = []
    final_report_meta_by_pk = db.list_final_report_meta()
    slots = slot_snapshot()

    for pref in linked_projects_all:
        tasks: list[dict[str, Any]] = []
        for tref, _st in db.list_tasks(project_id=pref.id):
            try:
                summary = _summarize_task(tref, slots=slots, final_report_meta=final_report_meta_by_pk.get(tref.pk))
            except (RunweldError, UnicodeError):
                continue
            tasks.append(summary)
            if summary["needs_human"]:
                needs_human_payload.append(
                    {
                        "uid": summary["uid"],
                        "project_key": pref.key,
                        "factory": pref.factory.name,
                        "project_slug": pref.slug,
                        "task_id": summary["id"],
                        "title": summary["title"],
                        "goal": summary["goal"],
                        "stage": summary["stage"],
                        "checkpoint": summary["checkpoint"],
                        "checkpoint_label": summary["checkpoint_label"],
                        "state_reason": summary["state_reason"],
                        "human_prompt": summary["human_prompt"],
                        "next_command": summary["next_command"],
                    }
                )
        tasks.sort(key=_task_sort_key)
        checkout_exists = pref.checkout.is_dir()
        branch = (current_branch(pref.checkout) or "detached") if checkout_exists else "missing"
        pcfg: dict[str, Any] = {}
        try:
            pcfg = read_project_file(pref, required=False) or {}
        except (RunweldError, OSError):
            pcfg = {}
        icon = discover_project_icon(pref.checkout) if checkout_exists else None
        projects_payload.append(
            {
                "key": pref.key,
                "factory": pref.factory.name,
                "slug": pref.slug,
                "name": pref.checkout.name if pref.checkout and pref.checkout.name else pref.slug,
                "path": str(pref.checkout),
                "branch": branch,
                "checkout_exists": checkout_exists,
                "profile": pcfg.get("profile"),
                "executors_overrides": sorted((pcfg.get("executors") or {}).keys())
                if isinstance(pcfg.get("executors"), dict)
                else [],
                "workspace": (pcfg.get("runtime") or {}).get("workspace") if isinstance(pcfg.get("runtime"), dict) else None,
                "icon_source": icon.rel_path if icon else None,
                "icon_url": f"/api/project/icon?project={quote(pref.key, safe='')}&v={icon.digest}" if icon else None,
                "active_count": sum(1 for t in tasks if t["status"] == "active"),
                "needs_human_count": sum(1 for t in tasks if t["needs_human"]),
                "running_count": sum(1 for t in tasks if t.get("state") == "running"),
                "queued_count": sum(1 for t in tasks if t.get("state") == "queued"),
                "blocked_count": sum(1 for t in tasks if t.get("state") == "blocked"),
                "idle_count": sum(1 for t in tasks if t.get("state") == "idle"),
                "completed_count": sum(1 for t in tasks if t.get("state") == "completed"),
                "cancelled_count": sum(1 for t in tasks if t.get("state") == "cancelled"),
                "tasks": tasks,
            }
        )

    needs_human_payload.sort(key=lambda item: (item["project_key"], item["task_id"]))

    payload: dict[str, Any] = {
        "version": __version__,
        "read_only": True,
        "state_dir": str(state_dir()),
        "factories_root": str(froot),
        "factories_root_source": froot_source,
        "stages": list(STAGES),
        "factories": factories_payload,
        "projects": projects_payload,
        "needs_human": needs_human_payload,
        "running_tasks": [t["uid"] for p in projects_payload for t in p["tasks"] if t["state"] == "running"],
        "active_sessions": db.list_live_session_task_uids(),
        "resources": resource_counts(slots),
    }
    etag = _etag_for_snapshot(payload)
    return payload, etag
