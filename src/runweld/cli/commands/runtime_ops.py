"""CLI commands for autonomous execution (`runweld run`, `stop`), checkpoints (`approve`/`skip`/`handoff`), profiles, and CLI runner inspection (`runweld tools`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from runweld.cli.commands.base import _fmt_executor, read_tier_flags
from runweld.core.schema import format_tier_assignment, task_tier_assignments, validate_run_executors
from runweld.engine.herdr import hc_status
from runweld.engine.machine import record_history, require_registered
from runweld.engine.runner import TaskOrchestrator, synthesize_deterministic_handoff
from runweld.engine.status import classify_task_status, task_dashboard_url
from runweld.engine.supervisor import (
    daemon_status,
    pending_coordinator_deliveries,
    pending_notifications,
    run_supervised,
    start_daemon,
    stop_daemon,
    stop_supervised,
)
from runweld.errors import RunweldError
from runweld.factory import config as factory_config
from runweld.factory.config import DEFAULT_RETENTION_DAYS, factory_retention_days
from runweld.factory.models import FactoryRef, TaskRef, validate_slug
from runweld.runners import DEFAULT_REGISTRY, test_runner_connection
from runweld.state import db
from runweld.state.schema import (
    require_nonempty,
    require_single_line,
)
from runweld.state.store import (
    executor_selection,
    load_state,
    mutate_state,
    read_task_run_toml,
    require_draft_run,
    resolve_project_ref,
    resolve_task_ref,
    write_task_run_toml,
)
from runweld.workflow.baseline import format_baseline_lines
from runweld.workflow.spec_plan import executor_change_lines, executor_selection_lines


def _emit(payload: Any, *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


def _resolve_task(args: Any) -> TaskRef:
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    require_registered(tref)
    return tref


def _parse_runner_bins(args: Any) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for item in getattr(args, "runner_bin", None) or []:
        if "=" not in item:
            raise RunweldError("bad-runner-bin", f"expected NAME=PATH, got {item!r}")
        k, v = item.split("=", 1)
        overrides[k.strip().lower()] = v.strip()
    return overrides


def _make_orchestrator(args: Any) -> TaskOrchestrator:
    return TaskOrchestrator(
        binary_overrides=_parse_runner_bins(args),
        max_parallel_phases=getattr(args, "max_parallel", 3) or 3,
    )


def cmd_tools_check(args: Any) -> int:
    probes = asyncio.run(DEFAULT_REGISTRY.probe_all())
    herdr = hc_status()
    payload = {
        "tools": [p.to_dict() for p in probes],
        "runners": DEFAULT_REGISTRY.describe_all(),
        "herdr": herdr,
    }
    lines = ["Runweld tools & runners:"]
    for p in probes:
        status = "OK" if p.available else "MISSING"
        ver = f" ({p.version})" if p.version else ""
        loc = p.path or p.error or ""
        lines.append(f"  {p.name:<10} [{status:<7}] {loc}{ver}")
    h_status = "OK" if (herdr["available"] and herdr["server_running"]) else ("STOPPED" if herdr["available"] else "MISSING")
    h_detail = herdr["path"] if herdr["available"] else herdr["error"]
    if herdr["available"] and not herdr["server_running"] and herdr["error"]:
        h_detail = f"{herdr['path']} ({herdr['error']})"
    lines.append(f"  {'hc':<10} [{h_status:<7}] {h_detail}")
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_tools_models(args: Any) -> int:
    norm = DEFAULT_REGISTRY.normalize(args.provider)
    runner = DEFAULT_REGISTRY.get(norm)
    if runner is None:
        raise RunweldError(
            "unknown-provider",
            f"unknown provider {args.provider!r}",
            f"available: {', '.join(DEFAULT_REGISTRY.list_names())}",
        )
    res = asyncio.run(runner.list_models())
    provider_name = str(res.get("provider") or norm)
    source = str(res.get("source") or "unknown")
    default_model = str(res.get("default_model") or "")
    models = res.get("models") if isinstance(res.get("models"), list) else []

    if not res.get("ok"):
        lines = [
            f"Models for {provider_name} (source: {source}): FAILED",
            *(["  error: " + str(res["error"])] if res.get("error") else []),
        ]
    elif not models:
        lines = [f"Models for {provider_name} (source: {source}): (none)"]
    else:
        id_w = max(len("MODEL"), *(len(str(m.get("id") or "")) for m in models))
        name_w = max(len("NAME"), *(len(str(m.get("name") or m.get("id") or "")) for m in models))
        eff_strs = [", ".join(str(e) for e in (m.get("efforts") or [])) or "-" for m in models]
        eff_w = max(len("EFFORTS"), *(len(s) for s in eff_strs))
        lines = [
            f"Models for {provider_name} (source: {source}):",
            f"  {'MODEL':<{id_w}}  {'NAME':<{name_w}}  {'EFFORTS':<{eff_w}}  DEFAULT",
        ]
        for m, eff_str in zip(models, eff_strs, strict=True):
            mid = str(m.get("id") or "")
            mname = str(m.get("name") or mid)
            marker = "*" if (default_model and mid == default_model) else ""
            lines.append(f"  {mid:<{id_w}}  {mname:<{name_w}}  {eff_str:<{eff_w}}  {marker}".rstrip())

    _emit(res, as_json=bool(getattr(args, "json", False)), lines=lines)
    return 0 if res.get("ok") else 1


def cmd_tools_test(args: Any) -> int:
    res = asyncio.run(
        test_runner_connection(
            args.provider,
            model=getattr(args, "model", None),
            effort=getattr(args, "effort", None),
            cwd=Path.cwd(),
        )
    )
    lines = [
        f"Runner test ({res['provider']}): {'OK' if res['ok'] else 'FAILED'}",
        *(["  reply: " + res["reply"]] if res.get("reply") else []),
        *(["  error: " + res["error"]] if res.get("error") else []),
        *(["  latency: " + f"{res['duration_ms']}ms"] if res.get("duration_ms") is not None else []),
    ]
    code = _emit(res, as_json=args.json, lines=lines)
    return code if res.get("ok") else 1


def _run_options(args: Any) -> dict[str, Any]:
    return {
        "detach": bool(getattr(args, "detach", False)),
        "max_parallel": getattr(args, "max_parallel", 3) or 3,
        "runner_bins": _parse_runner_bins(args),
    }


def _fmt_run_lines(run: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    for w in run.get("active_workers") or []:
        if not isinstance(w, dict):
            continue
        label = f"{w.get('stage')}/{w.get('subkey')}" if w.get("subkey") else str(w.get("stage") or "")
        term = f" (hc:{w['terminal']})" if w.get("terminal") else ""
        parts.append(f"#{w.get('attempt_id')} {label}{term}")
    lines = [f"  workers: {', '.join(parts)}"] if parts else []
    if not parts and run.get("outcome") == "failed" and run.get("workers_started") == 0:
        lines.append("  workers: 0 started")
    if run.get("delivery"):
        lines.append(f"  request: {run['request_id']} ({run['delivery']})")
    return lines


def cmd_run(args: Any) -> int:
    tref = _resolve_task(args)
    raw_msg = getattr(args, "message", None)
    msg = require_nonempty(raw_msg, "--message") if raw_msg is not None else None
    res = run_supervised(
        tref, **_run_options(args),
        grant_round=bool(getattr(args, "grant_round", False)),
        owner_comment=getattr(args, "owner_comment", None),
        clear_blocker=bool(getattr(args, "clear_blocker", False)),
        prep=bool(getattr(args, "prep", False)),
        message=msg,
    )
    lines = [
        *(["Error: " + res["error"]] if res.get("error") else []),
        f"Run for `{tref.task_id}`: outcome={res['outcome']} · state={res.get('state') or res['status']} · stage={res['stage']}",
        *(["  reason: " + res["reason"]] if res.get("reason") and not res.get("error") else []),
        *(["  reply: " + str(res["reply"]).splitlines()[0][:200]] if res.get("reply") else []),
        *(["  prototype: " + str(res["prototype_artifact"])] if res.get("prototype_artifact") else []),
        *[f"  question: {q}" for q in (res.get("questions") or []) if isinstance(q, str)],
        *_fmt_run_lines(res),
        *(["  dashboard: " + res["dashboard_url"]] if res.get("dashboard_url") else []),
        *(["  log: " + res["log_path"]] if res.get("log_path") else []),
        *(["  revision: " + res["revision"]] if res.get("revision") else []),
        *(["  next: " + res["next_action"]] if res.get("next_action") else []),
    ]
    _emit(res, as_json=args.json, lines=lines)
    return (130 if res["outcome"] == "client_disconnected" else 1) if not res["ok"] else 0


def cmd_plan_baseline_run(args: Any) -> int:
    tref = _resolve_task(args)
    res = run_supervised(
        tref,
        **_run_options(args),
        baseline_only=True,
    )
    bl_lines = (
        format_baseline_lines(tref.task_id, res["baseline"])
        if isinstance(res.get("baseline"), dict)
        else []
    )
    lines = [
        *(["Error: " + res["error"]] if res.get("error") else []),
        f"Baseline preflight for `{tref.task_id}`: outcome={res['outcome']} · state={res.get('state') or res['status']} · stage={res['stage']}",
        *(["  reason: " + res["reason"]] if res.get("reason") and not res.get("error") else []),
        *bl_lines,
        *_fmt_run_lines(res),
        *(["  dashboard: " + res["dashboard_url"]] if res.get("dashboard_url") else []),
        *(["  log: " + res["log_path"]] if res.get("log_path") else []),
        *(["  next: " + res["next_action"]] if res.get("next_action") else []),
    ]
    _emit(res, as_json=args.json, lines=lines)
    return (130 if res["outcome"] == "client_disconnected" else 1) if not res["ok"] else 0


def cmd_daemon(args: Any) -> int:
    result = {"start": start_daemon, "stop": stop_daemon, "status": daemon_status}[args.l2]()
    result["pending_notifications"] = pending_notifications()
    result["pending_coordinator_deliveries"] = pending_coordinator_deliveries()
    lines = [
        f"Run daemon running (pid {result['pid']})" if result["running"] else "Run daemon stopped",
        f"Log: {result['log_path']}",
    ]
    inbox = result.get("inbox")
    if isinstance(inbox, dict):
        lines.append(
            "Inbox outbox: "
            f"pending={inbox.get('pending', 0)} "
            f"due={inbox.get('due', 0)} "
            f"delivered={inbox.get('delivered', 0)} "
            f"paused={inbox.get('paused', 0)} "
            f"failed={inbox.get('failed', 0)}"
        )
    for notice in result["pending_notifications"]:
        lines.append(f"  {notice['task_uid']} [{notice['outcome']}] {notice['cause']}")
        if notice["next_action"]:
            lines.append(f"    Next: {notice['next_action']}")
    if result["pending_coordinator_deliveries"]:
        lines.append(f"Pending coordinator deliveries: {len(result['pending_coordinator_deliveries'])}")
        for item in result["pending_coordinator_deliveries"]:
            target = item["address"] or "-"
            app = f" ({item['app']})" if item.get("app") else ""
            lines.append(
                f"  {item['task_uid']} [coordinator {target}{app}] req={item['request_id'][:8]} tries={item['tries']}"
            )
            if item["next_action"]:
                lines.append(f"    Next: {item['next_action']}")
    _emit(result, as_json=args.json, lines=lines)
    return 1 if args.l2 == "stop" and result["running"] else 0


def cmd_stop(args: Any) -> int:
    tref = _resolve_task(args)
    stop_res = stop_supervised(tref)
    st = load_state(tref)
    disp = classify_task_status(tref, st)
    payload = {
        "ok": not bool(stop_res["still_alive"]),
        "project": tref.project.key,
        "id": tref.task_id,
        "task_uid": tref.full_id,
        "stage": st["stage"],
        "status": st["status"],
        "state": disp["state"],
        "reason": disp["reason"],
        **stop_res,
    }
    if stop_res["stopped"]:
        lines = [
            f"Stopped running execution for `{tref.task_id}` (stage={st['stage']}, state={disp['label']}).",
            f"Resume later with `runweld run {tref.task_id} --detach`.",
        ]
    elif stop_res["cleaned_stale"]:
        lines = [
            f"No live process for `{tref.task_id}`; cleaned {stop_res['cleaned_stale']} stale attempt record(s).",
            f"State: {disp['label']} — {disp['reason']}",
        ]
    else:
        lines = [f"No live run active for `{tref.task_id}` (stage={st['stage']}, state={disp['label']})."]
    if stop_res["still_alive"]:
        lines.append(f"Warning: process(es) still alive: {stop_res['still_alive']}")
    _emit(payload, as_json=args.json, lines=lines)
    return 0 if payload["ok"] else 1


def cmd_approve(args: Any) -> int:
    tref = _resolve_task(args)
    orch = _make_orchestrator(args)
    no_auto = bool(getattr(args, "no_auto", False))
    auto_advance = (not no_auto) or bool(getattr(args, "run", False))
    res = asyncio.run(
        orch.approve_stage(
            tref,
            by=args.by,
            words=args.words,
            auto_run=False,
            reason=args.reason,
            artifact=args.artifact,
            repro_command=args.command,
            revision=getattr(args, "revision", None),
            do_handoff=not bool(args.no_handoff),
        )
    )
    if res.get("ok") and auto_advance and res.get("stage") in ("plan", "build", "review", "judge"):
        res["run"] = run_supervised(tref, **_run_options(args))
        res["stage"] = res["run"]["stage"]
        res["ok"] = bool(res["run"]["ok"])
    run_res = res.get("run")
    res["dashboard_url"] = run_res.get("dashboard_url") if isinstance(run_res, dict) else task_dashboard_url(tref)
    lines = [
        f"Approved `{res.get('approved_stage')}` for `{tref.task_id}` -> stage={res.get('stage')}",
    ]
    ho = res.get("handoff")
    if isinstance(ho, dict):
        if ho.get("path"):
            lines.append(f"  handoff: {ho['path']}")
        elif ho.get("error"):
            lines.append(f"  handoff warning: {ho['error']}")
    if isinstance(run_res, dict):
        lines.append(
            f"  run: outcome={run_res.get('outcome')} · stage={run_res.get('stage')} · status={run_res.get('status')}"
        )
        lines.extend(_fmt_run_lines(run_res))
        if run_res.get("error"):
            lines.append(f"  run error: {run_res['error']}")
    if res.get("dashboard_url"):
        lines.append(f"  dashboard: {res['dashboard_url']}")
    if res.get("error"):
        lines.append(f"  error: {res['error']}")
    _emit(res, as_json=args.json, lines=lines)
    return 0 if res.get("ok") else 1


def cmd_skip(args: Any) -> int:
    tref = _resolve_task(args)
    orch = _make_orchestrator(args)
    by = getattr(args, "by", None) or "Human"
    reason = args.reason
    words = getattr(args, "words", None) or reason
    no_auto = bool(getattr(args, "no_auto", False))
    auto_advance = not no_auto
    res = asyncio.run(
        orch.skip_stage(
            tref,
            reason=reason,
            by=by,
            words=words,
            auto_run=False,
        )
    )
    if res.get("ok") and auto_advance and res.get("stage") in ("plan", "build", "review", "judge"):
        res["run"] = run_supervised(tref, **_run_options(args))
        res["stage"] = res["run"]["stage"]
        res["ok"] = bool(res["run"]["ok"])
    run_res = res.get("run")
    res["dashboard_url"] = run_res.get("dashboard_url") if isinstance(run_res, dict) else task_dashboard_url(tref)
    lines = [f"Skipped `{res.get('skipped_stage')}` for `{tref.task_id}` -> stage={res.get('stage')}"]
    if isinstance(run_res, dict):
        lines.append(f"  run: outcome={run_res.get('outcome')} · stage={run_res.get('stage')}")
        lines.extend(_fmt_run_lines(run_res))
    if res.get("dashboard_url"):
        lines.append(f"  dashboard: {res['dashboard_url']}")
    _emit(res, as_json=args.json, lines=lines)
    return 0 if res.get("ok") else 1


def cmd_handoff(args: Any) -> int:
    tref = _resolve_task(args)
    custom_markdown: str | None = None
    raw_text = getattr(args, "text", None)
    raw_file = getattr(args, "file", None)
    raw_summary = getattr(args, "summary", None)

    if raw_text is not None and raw_file is not None:
        raise RunweldError(
            "conflicting-options",
            "cannot pass both `--text` and `--file` to `runweld handoff`",
            "pass either `--text`, `--file`, or neither for deterministic synthesis from task state",
        )
    if raw_file is not None:
        fpath = Path(raw_file).expanduser()
        if not fpath.is_absolute():
            for base in (Path.cwd(), tref.task_dir):
                cand = (base / fpath).resolve()
                if cand.is_file():
                    fpath = cand
                    break
        if not fpath.is_file():
            raise RunweldError(
                "missing-handoff-file",
                f"handoff file {raw_file!r} does not exist",
                "pass an existing Markdown file path to `--file`",
            )
        custom_markdown = require_nonempty(fpath.read_text(encoding="utf-8"), "--file")
    elif raw_text is not None:
        custom_markdown = require_nonempty(raw_text, "--text")

    extra_summary = require_nonempty(raw_summary, "--summary") if raw_summary is not None else None

    res = synthesize_deterministic_handoff(
        tref,
        custom_markdown=custom_markdown,
        extra_summary=extra_summary,
        reason="manual",
    )
    lines = [
        f"Handoff saved for `{tref.task_id}` (stage={res.get('from_stage')}, count={res.get('handoff_count')})",
        *(["  path: " + res["path"]] if res.get("path") else []),
        *(["  summary: " + res["summary"]] if res.get("summary") else []),
    ]
    _emit(res, as_json=bool(getattr(args, "json", False)), lines=lines)
    return 0 if res.get("ok") else 1


def _default_prune_retention_days() -> int:
    pref = resolve_project_ref(required=False)
    if pref is not None:
        return factory_retention_days(pref.factory)
    factories = db.list_factories()
    if len(factories) == 1:
        return factory_retention_days(factories[0])
    return DEFAULT_RETENTION_DAYS


def cmd_prune(args: Any) -> int:
    days_arg = getattr(args, "days", None)
    if days_arg is not None:
        if days_arg < 0:
            raise RunweldError(
                "bad-days",
                f"--days must be >= 0, got {days_arg}",
                "pass a non-negative integer (0 disables pruning)",
            )
        retention_days = days_arg
    else:
        retention_days = _default_prune_retention_days()

    dry_run = bool(getattr(args, "dry_run", False))
    from runweld.engine.report import prune_expired_ephemeral_files

    pruned = prune_expired_ephemeral_files(
        retention_days=retention_days,
        dry_run=dry_run,
    )
    payload = {
        "retention_days": retention_days,
        "dry_run": dry_run,
        "count": len(pruned),
        "pruned": pruned,
    }
    if retention_days == 0:
        lines = ["Pruning disabled (retention_days=0)."]
    else:
        verb = "Would prune" if dry_run else "Pruned"
        lines = [f"{verb} {len(pruned)} expired task(s) (retention_days={retention_days})."]
        for item in pruned:
            if item.get("project") and item.get("task_id"):
                label = f"{item['project']}:{item['task_id']}"
            else:
                label = (
                    item.get("task_uid")
                    or item.get("task_id")
                    or item.get("id")
                    or item.get("task_dir")
                    or str(item)
                )
            dirs = item.get("removed") or item.get("dirs") or []
            suffix = f" ({', '.join(str(d) for d in dirs)})" if dirs else ""
            lines.append(f"  - {label}{suffix}")
    return _emit(payload, as_json=bool(getattr(args, "json", False)), lines=lines)


# ---------------------------------------------------------------------------
# profile {list|add|use}
# ---------------------------------------------------------------------------

def _resolve_factory(
    factory_name: str | None = None,
    project_slug: str | None = None,
) -> FactoryRef:
    if project_slug:
        pref = resolve_project_ref(factory_name=factory_name, project_slug=project_slug, required=True)
        assert pref is not None
        return pref.factory
    if factory_name:
        fref = db.get_factory(factory_name)
        if fref is None:
            raise RunweldError(
                "no-factory",
                f"factory {factory_name!r} is not registered",
                f"run `runweld factory init {factory_name}` or `runweld factory list`",
            )
        return fref
    pref = resolve_project_ref(required=False)
    if pref is not None:
        return pref.factory
    factories = db.list_factories()
    if len(factories) == 1:
        return factories[0]
    if not factories:
        raise RunweldError(
            "no-factories",
            "no Runweld factories are registered on this machine",
            "run `runweld factory init <name>` or `runweld factory clone <name> <git-url>` first",
        )
    names = ", ".join(f.name for f in factories)
    raise RunweldError(
        "ambiguous-factory",
        f"multiple factories are registered ({names}); specify which one to use",
        "pass `--factory <name>`",
    )


def cmd_profile_list(args: Any) -> int:
    fref = _resolve_factory(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
    )
    fcfg = factory_config.read_factory_config(fref, required=True)
    assert fcfg is not None
    profiles = dict(fcfg.get("profiles") or {})
    payload = {"factory": fref.name, "profiles": profiles}
    if not profiles:
        lines = [
            f"No executor profiles defined in factory `{fref.name}`.",
            "Add one with `runweld profile add NAME --primary MODEL --primary-provider P --secondary MODEL --secondary-provider P`.",
        ]
    else:
        lines = [f"Executor profiles in factory `{fref.name}`:"]
        for name, tiers in sorted(profiles.items()):
            lines.append(f"  {name}")
            lines.extend(f"    {tier.capitalize()}: {_fmt_executor(tiers[tier])}" for tier in ("primary", "secondary"))
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_profile_add(args: Any) -> int:
    fref = _resolve_factory(factory_name=args.factory)
    name = validate_slug(args.name, "profile")
    tiers = read_tier_flags(args, error_code="bad-profile")
    assert tiers is not None

    fcfg = factory_config.read_factory_config(fref, required=True)
    assert fcfg is not None
    fcfg.setdefault("profiles", {})[name] = tiers
    cfg_path = factory_config.write_factory_config(fref, fcfg)
    payload = {"factory": fref.name, "profile": name, "tiers": tiers, "config": str(cfg_path)}
    lines = [
        f"Saved profile `{name}` in factory `{fref.name}`",
        *(f"  {tier.capitalize()}: {_fmt_executor(tiers[tier])}" for tier in ("primary", "secondary")),
        f"  config: {cfg_path}",
    ]
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_profile_use(args: Any) -> int:
    if args.id and args.project == "":
        raise RunweldError(
            "conflicting-scope",
            "cannot combine TASK_ID with bare --project",
            "omit TASK_ID when updating the project profile, or pass --project PROJECT to select a task",
        )

    name = require_single_line(args.name, "NAME")
    if args.project is not None and not args.id:
        if args.revision is not None:
            raise RunweldError("conflicting-scope", "--revision requires a task selection")
        pref = resolve_project_ref(factory_name=args.factory, project_slug=args.project or None, required=True)
        assert pref is not None
        run_cfg = factory_config.load_effective_project_config(pref, required=True, profile_override=name)
        assert run_cfg is not None
        problems = validate_run_executors(run_cfg)
        if problems:
            raise RunweldError("bad-profile", "; ".join(problems))
        pcfg = factory_config.read_project_file(pref, required=True)
        assert pcfg is not None
        pcfg["profile"] = run_cfg["profile"]
        cfg_path = factory_config.write_project_file(pref, pcfg)
        assignments = task_tier_assignments(run_cfg)
        payload = {
            "scope": "project",
            "project": pref.key,
            "profile": run_cfg["profile"],
            "tiers": run_cfg["tiers"],
            "executors": run_cfg["executors"],
            "assignments": assignments,
            "config": str(cfg_path),
        }
        lines = [
            f"Set profile for project `{pref.key}` to `{run_cfg['profile']}`",
            *(f"  {format_tier_assignment(row)}" for row in assignments),
            f"  config: {cfg_path}",
        ]
        return _emit(payload, as_json=args.json, lines=lines)

    tref = resolve_task_ref(factory_name=args.factory, project_slug=args.project, task_id=args.id)
    with mutate_state(tref) as st:
        require_draft_run(st)
        run_cfg, _ = read_task_run_toml(tref.task_dir, fallback=st["run"])
        fcfg = factory_config.read_factory_config(tref.project.factory, required=True)
        assert fcfg is not None
        stale = RunweldError(
            "selection-stale",
            "executor preset selection changed since it was offered",
            f"run `runweld next {tref.task_id} -p {tref.project.key}` to review the current executor choices",
        )
        if args.revision is not None and name not in fcfg.get("profiles", {}):
            raise stale
        name, tiers = factory_config.resolve_profile_executors(fcfg, name)
        run_cfg.update(profile=name, tiers=tiers)
        if args.revision is not None and args.revision != executor_selection(st, run_cfg)["revision"]:
            raise stale
        problems = validate_run_executors(run_cfg)
        if problems:
            raise RunweldError("bad-profile", "; ".join(problems))

        selected_run = {**st["run"], "profile": name, "tiers": tiers}
        if args.revision is not None:
            selected_run["executors"] = run_cfg["executors"]
        problems = validate_run_executors(selected_run)
        if problems:
            raise RunweldError(
                "bad-profile",
                "; ".join(problems),
                "review and select your draft executor edits before switching profiles",
            )
        applied = executor_selection(st, selected_run)["changes"]
        run_file = write_task_run_toml(tref.task_dir, run_cfg)
        st["run"] = selected_run
        selection = executor_selection(st, run_cfg)
        record_history(st, "profile.use", f"profile={name}")

    payload = {
        "scope": "task",
        "project": tref.project.key,
        "task_id": tref.task_id,
        "profile": name,
        "tiers": tiers,
        "executors": run_cfg["executors"],
        "assignments": selection["assignments"],
        "executor_selection": selection,
        "changes": applied,
        "run_file": str(run_file),
    }
    lines = [
        f"Switched task `{tref.task_id}` ({tref.project.key}) to profile `{name}`",
        *executor_change_lines(applied),
        *executor_selection_lines(selection),
        f"  run file: {run_file}",
    ]
    return _emit(payload, as_json=args.json, lines=lines)
