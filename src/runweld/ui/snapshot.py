"""Strictly read-only global multi-project state & artifact snapshot builder for `runweld ui`."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib.parse import quote

from runweld import __version__
from runweld.core.final_report import FINAL_REPORT_FILENAME
from runweld.core.io import read_direct_bytes, sha256_json, sha256_text
from runweld.core.models import TaskRef, state_dir
from runweld.core.schema import DEFAULT_EXECUTOR_KEY, NAMED_AGENT_ROLES, STAGES, resolve_role_executor, validate_executors
from runweld.engine.next_router import _route_task
from runweld.engine.status import classify_task_status
from runweld.errors import RunweldError
from runweld.factory.config import (
    list_factory_project_configs,
    read_factory_config,
    read_project_file,
    resolve_profile_executors,
)
from runweld.git_ops.verify import current_branch, head_sha
from runweld.state import db
from runweld.state.store import effective_task_run, task_worktree_path
from runweld.ui.evidence import DOCUMENTS, EVIDENCE_STAGES, index_evidence, is_direct_path, load_ui_task
from runweld.ui.icons import discover_project_icon
from runweld.workflow.human_gate import compute_live_human_gate_page_revision
from runweld.workflow.spec_plan import plan_readiness


_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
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


def _collect_task_commit_stats(repo_dir: Path, st: dict[str, Any]) -> dict[str, dict[str, Any]]:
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
    land_head = (((st.get("judge") or {}).get("land") or {}).get("verified") or {}).get("head")
    if isinstance(land_head, str) and _HEX_SHA_RE.match(land_head):
        raw_shas.append(land_head)
    merged_commit = (st.get("finish") or {}).get("merged_commit")
    if isinstance(merged_commit, str) and _HEX_SHA_RE.match(merged_commit):
        raw_shas.append(merged_commit)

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


def _format_executor(ec: dict[str, Any] | None) -> str:
    if not isinstance(ec, dict):
        return "—"
    parts = [str(ec.get("model") or ec.get("provider") or "—")]
    if ec.get("effort"):
        parts.append(str(ec["effort"]))
    return " · ".join(parts)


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


def _summarize_task(task_ref: TaskRef, *, final_report_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    task_dir = task_ref.task_dir
    st = load_ui_task(task_ref)
    tree = task_worktree_path(task_ref, st)
    review_head = None
    try:
        if not all(is_direct_path(task_dir / name) for name in ("run.toml", "spec.md", "plan.md")):
            raise RunweldError("unavailable-document", "A task document is unavailable.")
        routed = _route_task(task_ref, st, direct=True)
        next_actions = routed.get("actions") or []
        review_head = routed.get("review_head")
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
    run = st.get("run") or {}
    try:
        if is_direct_path(task_dir / "run.toml"):
            run, _run_src, _run_drifted = effective_task_run(task_dir, st, direct=True)
    except (RunweldError, UnicodeError):
        pass
    executors = run.get("executors") or {}
    checks = run.get("checks") or {}
    default_exec = executors.get(DEFAULT_EXECUTOR_KEY)
    resolved_roles = {role: resolve_role_executor(run, role) for role in NAMED_AGENT_ROLES}

    evidence: dict[str, list[dict[str, Any]]] = {stage: [] for stage in EVIDENCE_STAGES}
    entries, capture_ids = index_evidence(task_ref, st)
    for item in entries.values():
        stage_bucket = "plan" if item.descriptor["stage"] == "spec" else item.descriptor["stage"]
        if stage_bucket in evidence:
            evidence[stage_bucket].append(item.descriptor)
    cycles = [
        {
            **cycle,
            "results": [
                {
                    **result,
                    "capture_id": capture_ids.get(capture) if isinstance(capture := result.get("capture"), str) else None,
                }
                for result in (cycle.get("results") or [])
            ],
        }
        for cycle in ((st.get("review") or {}).get("cycles") or [])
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
        direct=True,
    )
    needs_human = bool(display["needs_human"])
    git_dir = task_ref.project.checkout if task_ref.project.checkout.is_dir() else tree
    commit_stats = _collect_task_commit_stats(git_dir, st)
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
        "workspace": st.get("workspace", "worktree"),
        "created_at": st.get("created_at"),
        "branch": st.get("branch", ""),
        "base": (st.get("base") or "")[:12],
        "worktree": str(tree),
        "task_dir": str(task_dir),
        "port": (st.get("alloc") or {}).get("port"),
        "profile": run.get("profile"),
        "executors": {
            DEFAULT_EXECUTOR_KEY: _format_executor(default_exec) if isinstance(default_exec, dict) else "—",
            **{role: _format_executor(resolved_roles[role]) for role in NAMED_AGENT_ROLES},
        },
        "executors_raw": executors,
        "roles": resolved_roles,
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
            "questions": plan_raw.get("questions") or [],
            "qa": plan_qa,
            "imported": _sanitize_plan_imported(plan_raw.get("imported")),
            "title": plan_raw.get("title"),
            "revision": plan_raw.get("revision"),
            "review_revision": plan_review_rev,
            "revisions": _sanitize_plan_revisions(plan_raw.get("revisions")),
            "phases": plan_raw.get("phases") or [],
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
        "commit_stats": commit_stats,
        "history": history,
        "stage_history": stage_history,
        "artifacts": artifacts,
        "evidence": evidence,
    }


def _task_sort_key(t: dict[str, Any]) -> tuple[int, str, str]:
    order = {"waiting": 0, "blocked": 1, "running": 2, "idle": 3, "completed": 4, "cancelled": 5}
    bucket = order.get(str(t.get("state") or ""), 6)
    return (bucket, t.get("project_key", ""), t.get("id", ""))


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
        eff_execs: dict[str, Any] = dict(fcfg.get("executors") or {}) if isinstance(fcfg.get("executors"), dict) else {}
        if fcfg.get("default_profile"):
            try:
                _dp, prof_execs = resolve_profile_executors(fcfg, str(fcfg["default_profile"]))
                eff_execs = {**eff_execs, **prof_execs}
            except RunweldError:
                pass
        factories_payload.append(
            {
                "name": f.name,
                "path": str(f.root),
                "exists": f.root.is_dir(),
                "executors": eff_execs,
                "executors_configured": len(validate_executors(eff_execs)) == 0,
                "profiles": dict(raw_profiles) if isinstance(raw_profiles, dict) else {},
                "default_profile": fcfg.get("default_profile"),
                "pipeline": dict(raw_pipeline) if isinstance(raw_pipeline, dict) else {},
                "cleanup": dict(raw_cleanup) if isinstance(raw_cleanup, dict) else {},
                "defined_projects": defined_list,
            }
        )
    projects_payload: list[dict[str, Any]] = []
    needs_human_payload: list[dict[str, Any]] = []
    final_report_meta_by_pk = db.list_final_report_meta()

    for pref in linked_projects_all:
        tasks: list[dict[str, Any]] = []
        for tref, _st in db.list_tasks(project_id=pref.id):
            try:
                summary = _summarize_task(tref, final_report_meta=final_report_meta_by_pk.get(tref.pk))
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
        "running_tasks": db.list_live_running_task_uids(),
        "active_sessions": db.list_live_session_task_uids(),
    }
    etag = sha256_json(payload)[:16]
    return payload, etag
