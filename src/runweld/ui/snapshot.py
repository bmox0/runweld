"""Strictly read-only global multi-project state & artifact snapshot builder for `runweld ui` (v9)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
from typing import Any
from urllib.parse import quote

from runweld import __version__
from runweld.cli.commands.judge_finish import compute_live_human_gate_page_revision
from runweld.cli.commands.spec_plan import compute_live_plan_revision
from runweld.engine.next_router import _route_task
from runweld.errors import RunweldError
from runweld.factory.config import list_factory_project_configs, read_factory_config, read_project_file
from runweld.factory.models import TaskRef, state_dir
from runweld.git_ops.verify import current_branch, head_sha
from runweld.state import db
from runweld.state.schema import NAMED_AGENT_ROLES, STAGES, resolve_role_executor
from runweld.state.store import effective_task_run, read_direct_bytes, sha256_json, sha256_text, task_worktree_path
from runweld.ui.evidence import DOCUMENTS, EVIDENCE_STAGES, index_evidence, is_direct_path, load_ui_task
from runweld.ui.icons import discover_project_icon


_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_COMMIT_STATS_CACHE: dict[tuple[str, str], dict[str, Any] | None] = {}
_COMMIT_STATS_CACHE_LIMIT = 1500


def _parse_numstat_records(output: str) -> list[tuple[str, dict[str, Any]]]:
    parsed: list[tuple[str, dict[str, Any]]] = []
    for chunk in output.split("\x1e"):
        chunk = chunk.strip("\r\n")
        if not chunk:
            continue
        lines = chunk.splitlines()
        head = lines[0]
        if "\x1f" not in head:
            continue
        full_sha, subject = head.split("\x1f", 1)
        full_sha = full_sha.strip()
        if not full_sha:
            continue
        added = 0
        removed = 0
        files = 0
        for row in lines[1:]:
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
        parsed.append((full_sha, {"added": added, "removed": removed, "files": files, "subject": subject.strip()}))
    return parsed


def _run_git_numstat(repo_dir: Path, shas: list[str]) -> list[tuple[str, dict[str, Any]]]:
    try:
        proc = subprocess.run(
            ["git", "show", "--numstat", "--format=%x1e%H%x1f%s", "--no-color", *shas],
            cwd=str(repo_dir),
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
                result[sha] = cached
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
            stat = by_full.get(low)
            if stat is None:
                for full_low, s in by_full.items():
                    if full_low.startswith(low):
                        stat = s
                        break
            _COMMIT_STATS_CACHE[(repo_key, low)] = stat
            if stat is not None:
                result[sha] = stat

    return result


def _read_optional_text(path: Path) -> str | None:
    try:
        return read_direct_bytes(path).decode("utf-8")
    except (OSError, UnicodeError):
        return None


def _skipped_stages(st: dict[str, Any]) -> list[str]:
    skipped: list[str] = []
    disc = st.get("discovery") or {}
    if not st.get("bug") and (disc.get("grill") or {}).get("status") == "skipped":
        skipped.append("grill")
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


def _summarize_task(task_ref: TaskRef) -> dict[str, Any]:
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

    verdicts = (st.get("judge") or {}).get("verdicts") or []
    latest_verdict = verdicts[-1] if verdicts else None
    run = st.get("run") or {}
    try:
        if is_direct_path(task_dir / "run.toml"):
            run, _run_src, _run_drifted = effective_task_run(task_dir, st, direct=True)
    except (RunweldError, UnicodeError):
        pass
    executors = run.get("executors") or {}
    checks = run.get("checks") or {}
    prototyper_exec = resolve_role_executor(run, "prototyper")
    resolved_roles = {role: resolve_role_executor(run, role) for role in NAMED_AGENT_ROLES}
    resolved_roles.setdefault("prototyper", prototyper_exec)

    evidence: dict[str, list[dict[str, Any]]] = {stage: [] for stage in EVIDENCE_STAGES}
    entries, capture_ids = index_evidence(task_ref, st)
    for item in entries.values():
        evidence[item.descriptor["stage"]].append(item.descriptor)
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
        for stage in dict.fromkeys((origin, event.get("stage"))):
            if stage in stage_history:
                stage_history[stage].append(index)

    attempts = db.list_attempts(task_ref.pk)
    totals = _compute_attempt_totals(attempts)
    messages = db.list_messages(task_ref.pk)
    git_dir = task_ref.project.checkout if task_ref.project.checkout.is_dir() else tree
    commit_stats = _collect_task_commit_stats(git_dir, st)

    spec_payload = dict(st.get("spec") or {})
    if artifacts.get("spec_md") is not None:
        spec_payload["current_digest"] = sha256_text(artifacts["spec_md"])

    plan_review_rev = compute_live_plan_revision(task_dir, st, direct=True)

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
        "stage": st.get("stage", "grill"),
        "workspace": st.get("workspace", "worktree"),
        "created_at": st.get("created_at"),
        "branch": st.get("branch", ""),
        "base": (st.get("base") or "")[:12],
        "worktree": str(tree),
        "port": (st.get("alloc") or {}).get("port"),
        "profile": run.get("profile"),
        "executors": {
            "primary": _format_executor(executors.get("primary")),
            "secondary": _format_executor(executors.get("secondary")),
            "prototyper": _format_executor(prototyper_exec),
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
        "next_command": (first_ask or {}).get("command")
        or next((action["command"] for action in next_actions if action.get("command")), None),
        "next_actions": next_actions,
        "skipped_stages": _skipped_stages(st),
        "rounds_count": len(st.get("rounds") or []),
        "rounds": st.get("rounds") or [],
        "outcome": st.get("outcome"),
        "discovery": st.get("discovery") or {},
        "spec": spec_payload,
        "plan": {
            "status": (st.get("plan") or {}).get("status"),
            "title": (st.get("plan") or {}).get("title"),
            "gate_level": (st.get("plan") or {}).get("gate_level"),
            "revision": (st.get("plan") or {}).get("revision"),
            "review_revision": plan_review_rev,
            "phases": (st.get("plan") or {}).get("phases") or [],
            "done_cases": (st.get("plan") or {}).get("done_cases") or [],
            "approved": (st.get("plan") or {}).get("approved"),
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
        "finish": st.get("finish") or {},
        "commit_stats": commit_stats,
        "history": history,
        "stage_history": stage_history,
        "artifacts": artifacts,
        "evidence": evidence,
    }


def _task_sort_key(t: dict[str, Any]) -> tuple[int, str, str]:
    if t["status"] == "active" and t["needs_human"]:
        bucket = 0
    elif t["status"] == "active":
        bucket = 1
    else:
        bucket = 2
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
        factories_payload.append(
            {
                "name": f.name,
                "path": str(f.root),
                "exists": f.root.is_dir(),
                "profiles": dict(raw_profiles) if isinstance(raw_profiles, dict) else {},
                "default_profile": fcfg.get("default_profile"),
                "pipeline": dict(raw_pipeline) if isinstance(raw_pipeline, dict) else {},
                "cleanup": dict(raw_cleanup) if isinstance(raw_cleanup, dict) else {},
                "defined_projects": defined_list,
            }
        )
    projects_payload: list[dict[str, Any]] = []
    needs_human_payload: list[dict[str, Any]] = []

    for pref in linked_projects_all:
        tasks: list[dict[str, Any]] = []
        for tref, _st in db.list_tasks(project_id=pref.id):
            try:
                summary = _summarize_task(tref)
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
                        "checkpoint_label": summary["checkpoint_label"],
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
                "tasks": tasks,
            }
        )

    needs_human_payload.sort(key=lambda item: (item["project_key"], item["task_id"]))

    payload: dict[str, Any] = {
        "version": __version__,
        "state_dir": str(state_dir()),
        "factories_root": str(froot),
        "factories_root_source": froot_source,
        "stages": list(STAGES),
        "factories": factories_payload,
        "projects": projects_payload,
        "needs_human": needs_human_payload,
    }
    etag = sha256_json(payload)[:16]
    return payload, etag
