"""CLI commands for autonomous execution (`runweld run`), headless sessions (`session`/`approve`/`skip`/`handoff`), and CLI runner inspection (`runweld tools`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from runweld.engine.machine import record_history, require_active_task, require_registered
from runweld.engine.runner import TaskOrchestrator
from runweld.errors import RunweldError
from runweld.factory import config as factory_config
from runweld.factory.config import DEFAULT_RETENTION_DAYS, factory_retention_days
from runweld.factory.models import FactoryRef, TaskRef, validate_slug
from runweld.runners import DEFAULT_REGISTRY, test_runner_connection
from runweld.state import db
from runweld.state.schema import EXECUTOR_ROLES, require_single_line, validate_executors
from runweld.state.store import (
    load_state,
    mutate_state,
    read_task_run_toml,
    resolve_project_ref,
    resolve_task_ref,
    write_task_run_toml,
)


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
    require_registered(tref.project)
    return tref


def _parse_runner_bins(args: Any) -> dict[str, str]:
    overrides: dict[str, str] = {}
    for item in getattr(args, "runner_bin", None) or []:
        if "=" not in item:
            raise RunweldError("bad-runner-bin", f"expected NAME=PATH, got {item!r}")
        k, v = item.split("=", 1)
        overrides[k.strip().lower()] = v.strip()
    return overrides


def _make_orchestrator(args: Any, *, quiet: bool = False) -> TaskOrchestrator:
    orch = TaskOrchestrator(
        binary_overrides=_parse_runner_bins(args),
        max_parallel_phases=getattr(args, "max_parallel", 3) or 3,
    )
    if not getattr(args, "json", False) and not quiet:
        def _log(ev: dict[str, Any]) -> None:
            et = ev.get("type")
            if et == "attempt.started":
                a = ev["attempt"]
                print(f"▶ {a['stage']}/{a['subkey'] or '-'} ({a['role']}: {a['provider']}/{a['model']})", flush=True)
            elif et == "attempt.finished":
                a = ev["attempt"]
                print(f"■ {a['stage']}/{a['subkey'] or '-'} [{a['status']}] {a.get('summary') or a.get('error') or ''}", flush=True)
        orch.subscribe(_log)
    return orch


def _collect_open_questions(state: dict[str, Any]) -> list[str]:
    questions: list[str] = []
    stage = state.get("stage")
    discovery = state.get("discovery") or {}
    if stage == "grill":
        bucket = discovery.get("bug" if state.get("bug") else "grill") or {}
        for q in bucket.get("questions") or []:
            if isinstance(q, str) and q.strip():
                questions.append(q.strip())
    elif stage == "prototype":
        bucket = discovery.get("prototype") or {}
        for q in bucket.get("questions") or []:
            if isinstance(q, str) and q.strip():
                questions.append(q.strip())
    pending = (state.get("judge") or {}).get("pending_question")
    if isinstance(pending, str) and pending.strip():
        questions.append(pending.strip())
    elif isinstance(pending, dict):
        text = pending.get("text") or pending.get("question")
        if isinstance(text, str) and text.strip():
            questions.append(text.strip())
    return questions


def _print_session_turn(tref: TaskRef, res: dict[str, Any], *, in_repl: bool = False) -> None:
    reply = res.get("reply")
    if reply:
        print(reply)
    if not res.get("ok") and res.get("error"):
        print(f"Error: {res['error']}")

    stage = res.get("stage") or "-"
    channel = res.get("channel")
    tag = f"stage={stage}" + (f" · channel={channel}" if channel else "")
    print(f"[{tag}]")

    questions = res.get("questions") or []
    if questions:
        print("Open questions:")
        for q in questions:
            print(f"  - {q}")

    if res.get("ready_for_approval"):
        if in_repl:
            print(f"Ready for approval — run `/approve` (or `runweld approve {tref.task_id}`).")
        else:
            print(f"Ready for approval — run `runweld approve {tref.task_id}`")


def _print_status(tref: TaskRef) -> dict[str, Any]:
    state = load_state(tref)
    print(
        f"Task: {tref.project.slug}/{tref.task_id} · stage={state['stage']} · status={state['status']} · branch={state.get('branch') or '-'}"
    )
    questions = _collect_open_questions(state)
    if questions:
        print(f"Open questions ({len(questions)}):")
        for q in questions:
            print(f"  - {q}")
    blocker = state.get("build_blocker")
    if blocker:
        if isinstance(blocker, dict):
            summary = blocker.get("reason") or blocker.get("message") or json.dumps(blocker, ensure_ascii=False)
        else:
            summary = str(blocker)
        print(f"Build blocker: {summary}")
    phases = (state.get("plan") or {}).get("phases") or []
    if phases:
        done = sum(1 for p in phases if p.get("status") == "done")
        active = sum(1 for p in phases if p.get("status") in ("in-progress", "active", "running"))
        print(f"Phases: {done}/{len(phases)} done" + (f", {active} active" if active else ""))
        for p in phases:
            num = p.get("number") or p.get("n") or p.get("id") or "?"
            st = p.get("status") or "pending"
            title = p.get("title") or p.get("name") or ""
            print(f"  P{num} [{st}] {title}".rstrip())
    return state


def cmd_tools_check(args: Any) -> int:
    probes = asyncio.run(DEFAULT_REGISTRY.probe_all())
    payload = {
        "tools": [p.to_dict() for p in probes],
        "runners": DEFAULT_REGISTRY.describe_all(),
    }
    lines = ["Runweld tools & runners:"]
    for p in probes:
        status = "OK" if p.available else "MISSING"
        ver = f" ({p.version})" if p.version else ""
        loc = p.path or p.error or ""
        lines.append(f"  {p.name:<10} [{status:<7}] {loc}{ver}")
    return _emit(payload, as_json=args.json, lines=lines)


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


def cmd_run(args: Any) -> int:
    tref = _resolve_task(args)
    orch = _make_orchestrator(args)

    res = asyncio.run(orch.drive_task(tref))
    lines = [
        f"Run finished for `{tref.task_id}`: outcome={res['outcome']} · stage={res['stage']} · status={res['status']}",
        *(["  error: " + res["error"]] if res.get("error") else []),
    ]
    _emit(res, as_json=args.json, lines=lines)
    return 0 if res["ok"] else 1


def cmd_session(args: Any) -> int:
    tref = _resolve_task(args)

    if args.message is not None:
        orch = _make_orchestrator(args)
        res = asyncio.run(orch.session_turn(tref, args.message))
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            _print_session_turn(tref, res, in_repl=False)
        return 0 if res.get("ok") else 1

    if args.json:
        raise RunweldError("missing-message", "`runweld session --json` requires `-m TEXT`")

    orch = _make_orchestrator(args)
    state = load_state(tref)
    print(f"Runweld session · {tref.project.slug}/{tref.task_id} · stage={state['stage']} · branch={state.get('branch') or '-'}")
    print("Commands: /approve [words], /skip [reason], /handoff, /run, /status, /quit")

    while True:
        state = load_state(tref)
        stage = state["stage"]
        try:
            raw = input(f"[{stage}]> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        line = raw.strip()
        if not line:
            continue
        if line in ("/quit", "/exit"):
            return 0
        if line == "/status":
            _print_status(tref)
            continue
        if line == "/handoff":
            try:
                res = asyncio.run(orch.generate_handoff(tref, reason="manual"))
            except RunweldError as exc:
                print(f"Error ({exc.code}): {exc.message}")
                continue
            if res.get("ok"):
                print(f"Handoff written: {res.get('path')}")
                if res.get("summary"):
                    print(res["summary"])
            else:
                print(f"Handoff failed: {res.get('error') or 'unknown error'}")
            continue
        if line == "/skip" or line.startswith("/skip "):
            words = line[len("/skip"):].strip() or "Skipped"
            try:
                res = asyncio.run(orch.skip_stage(tref, reason=words, by="Human", words=words))
            except RunweldError as exc:
                print(f"Error ({exc.code}): {exc.message}")
                continue
            print(f"Skipped `{res.get('skipped_stage')}` -> stage={res.get('stage')}")
            continue
        if line == "/approve" or line.startswith("/approve "):
            words = line[len("/approve"):].strip() or "Approved"
            try:
                res = asyncio.run(orch.approve_stage(tref, by="Human", words=words, auto_run=False))
            except RunweldError as exc:
                print(f"Error ({exc.code}): {exc.message}")
                continue
            new_stage = res.get("stage")
            print(f"Approved `{res.get('approved_stage')}` -> stage={new_stage}")
            ho = res.get("handoff")
            if isinstance(ho, dict) and ho.get("path"):
                print(f"  handoff: {ho['path']}")
            if new_stage == "build":
                print("Run /run to start autonomous build -> review -> judge -> land.")
            continue
        if line == "/run":
            try:
                res = asyncio.run(orch.drive_task(tref))
            except RunweldError as exc:
                print(f"Error ({exc.code}): {exc.message}")
                continue
            print(f"Run finished: outcome={res.get('outcome')} · stage={res.get('stage')} · status={res.get('status')}")
            if res.get("error"):
                print(f"  error: {res['error']}")
            continue

        try:
            res = asyncio.run(orch.session_turn(tref, line))
        except RunweldError as exc:
            print(f"Error ({exc.code}): {exc.message}")
            continue
        _print_session_turn(tref, res, in_repl=True)


def cmd_approve(args: Any) -> int:
    tref = _resolve_task(args)
    orch = _make_orchestrator(args)
    res = asyncio.run(
        orch.approve_stage(
            tref,
            by=args.by,
            words=args.words,
            auto_run=bool(args.run),
            none=bool(args.none),
            reason=args.reason,
            artifact=args.artifact,
            repro_command=args.command,
            do_handoff=not bool(args.no_handoff),
        )
    )
    lines = [
        f"Approved `{res.get('approved_stage')}` for `{tref.task_id}` -> stage={res.get('stage')}",
    ]
    ho = res.get("handoff")
    if isinstance(ho, dict):
        if ho.get("path"):
            lines.append(f"  handoff: {ho['path']}")
        elif ho.get("error"):
            lines.append(f"  handoff warning: {ho['error']}")
    run_res = res.get("run")
    if isinstance(run_res, dict):
        lines.append(
            f"  run: outcome={run_res.get('outcome')} · stage={run_res.get('stage')} · status={run_res.get('status')}"
        )
        if run_res.get("error"):
            lines.append(f"  run error: {run_res['error']}")
    if res.get("error"):
        lines.append(f"  error: {res['error']}")
    _emit(res, as_json=args.json, lines=lines)
    return 0 if res.get("ok") else 1


def cmd_skip(args: Any) -> int:
    tref = _resolve_task(args)
    orch = _make_orchestrator(args, quiet=True)
    by = getattr(args, "by", None) or "Human"
    reason = args.reason
    words = getattr(args, "words", None) or reason
    res = asyncio.run(orch.skip_stage(tref, reason=reason, by=by, words=words))
    lines = [f"Skipped `{res.get('skipped_stage')}` for `{tref.task_id}` -> stage={res.get('stage')}"]
    _emit(res, as_json=args.json, lines=lines)
    return 0 if res.get("ok") else 1


def cmd_handoff(args: Any) -> int:
    tref = _resolve_task(args)
    orch = _make_orchestrator(args)
    res = asyncio.run(orch.generate_handoff(tref, reason="manual"))
    if res.get("ok"):
        lines = [
            f"Handoff generated for `{tref.task_id}` (stage={res.get('from_stage')}, count={res.get('handoff_count')})",
            *(["  path: " + res["path"]] if res.get("path") else []),
            *(["  summary: " + res["summary"]] if res.get("summary") else []),
        ]
    else:
        lines = [f"Handoff failed for `{tref.task_id}`: {res.get('error') or 'unknown error'}"]
    _emit(res, as_json=args.json, lines=lines)
    return 0 if res.get("ok") else 1


def _default_prune_retention_days() -> int:
    pref = resolve_project_ref(required=False)
    if pref is not None:
        return factory_retention_days(pref.factory)
    factories = db.list_factories()
    if len(factories) == 1:
        return factory_retention_days(factories[0])
    return DEFAULT_RETENTION_DAYS


def cmd_admin_prune(args: Any) -> int:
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
# admin profile {list|add|use}
# ---------------------------------------------------------------------------

def _fmt_executor(ec: dict[str, Any] | None) -> str:
    if not isinstance(ec, dict):
        return "-"
    parts = [str(ec.get("provider") or "-"), str(ec.get("model") or "-")]
    if ec.get("effort"):
        parts.append(str(ec["effort"]))
    return " / ".join(parts)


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
                f"run `runweld factory init {factory_name} <path>` or `runweld factory list`",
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
            "run `runweld factory init <name> <path>` first",
        )
    names = ", ".join(f.name for f in factories)
    raise RunweldError(
        "ambiguous-factory",
        f"multiple factories are registered ({names}); specify which one to use",
        "pass `--factory <name>`",
    )


def cmd_admin_profile_list(args: Any) -> int:
    fref = _resolve_factory(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
    )
    fcfg = factory_config.read_factory_config(fref, required=True)
    assert fcfg is not None
    profiles = dict(fcfg.get("profiles") or {})
    default_profile = fcfg.get("default_profile")
    payload = {
        "factory": fref.name,
        "default_profile": default_profile,
        "profiles": profiles,
    }
    if not profiles:
        lines = [
            f"No executor profiles defined in factory `{fref.name}`.",
            "Add one with `runweld admin profile add <name> --primary-provider P --primary-model M --secondary-provider P2 --secondary-model M2`.",
        ]
    else:
        lines = [f"Executor profiles in factory `{fref.name}`:"]
        for pname in sorted(profiles):
            pdef = profiles[pname] or {}
            marker = " (default)" if pname == default_profile else ""
            lines.append(
                f"  {pname}{marker}: primary={_fmt_executor(pdef.get('primary'))} · secondary={_fmt_executor(pdef.get('secondary'))}"
            )
            for role, rcfg in pdef.items():
                if role not in EXECUTOR_ROLES and isinstance(rcfg, dict) and rcfg:
                    lines.append(f"    {role}: {_fmt_executor(rcfg)}")
    return _emit(payload, as_json=bool(getattr(args, "json", False)), lines=lines)


def cmd_admin_profile_add(args: Any) -> int:
    fref = _resolve_factory(factory_name=getattr(args, "factory", None))
    name = validate_slug(args.name, "profile")

    primary: dict[str, Any] = {
        "provider": require_single_line(args.primary_provider, "--primary-provider"),
        "model": require_single_line(args.primary_model, "--primary-model"),
    }
    if getattr(args, "primary_effort", None):
        primary["effort"] = require_single_line(args.primary_effort, "--primary-effort")

    secondary: dict[str, Any] = {
        "provider": require_single_line(args.secondary_provider, "--secondary-provider"),
        "model": require_single_line(args.secondary_model, "--secondary-model"),
    }
    if getattr(args, "secondary_effort", None):
        secondary["effort"] = require_single_line(args.secondary_effort, "--secondary-effort")

    profile_execs: dict[str, Any] = {"primary": primary, "secondary": secondary}
    problems = validate_executors(profile_execs)
    if problems:
        raise RunweldError("bad-profile", "; ".join(problems))

    fcfg = factory_config.read_factory_config(fref, required=True)
    assert fcfg is not None
    profiles = dict(fcfg.get("profiles") or {})
    profiles[name] = profile_execs
    if hasattr(factory_config, "validate_profiles"):
        v_res = factory_config.validate_profiles(profiles)
        if isinstance(v_res, list) and v_res:
            raise RunweldError("bad-profiles", "; ".join(str(x) for x in v_res))
        if isinstance(v_res, dict):
            profiles = v_res

    fcfg["profiles"] = profiles
    if getattr(args, "default", False):
        fcfg["default_profile"] = name
        base_execs = dict(fcfg.get("executors") or {})
        for k, v in profile_execs.items():
            base_execs[k] = dict(v)
        fcfg["executors"] = base_execs

    cfg_path = factory_config.write_factory_config(fref, fcfg)
    payload = {
        "factory": fref.name,
        "profile": name,
        "default_profile": fcfg.get("default_profile"),
        "executors": profile_execs,
        "config": str(cfg_path),
    }
    lines = [
        f"Saved profile `{name}` in factory `{fref.name}`" + (" (default)" if fcfg.get("default_profile") == name else ""),
        f"  primary:   {_fmt_executor(primary)}",
        f"  secondary: {_fmt_executor(secondary)}",
        f"  config:    {cfg_path}",
    ]
    return _emit(payload, as_json=bool(getattr(args, "json", False)), lines=lines)


def cmd_admin_profile_use(args: Any) -> int:
    task_id = getattr(args, "id", None)
    factory_arg = getattr(args, "factory", None)
    project_arg = getattr(args, "project", None)
    set_factory = bool(getattr(args, "set_factory", False))
    set_project = bool(getattr(args, "set_project", False))

    if set_factory and set_project:
        raise RunweldError(
            "conflicting-scope",
            "cannot specify both --factory and --project scopes",
            "choose one of `--factory`, `--project`, or a task target",
        )
    if task_id and (set_factory or set_project):
        raise RunweldError(
            "conflicting-scope",
            "cannot combine TASK_ID with --factory or --project scope flag",
            "omit TASK_ID when updating factory/project profile, or pass `-f`/`-p` with values to select a task",
        )
    if set_factory and project_arg:
        raise RunweldError(
            "conflicting-scope",
            "cannot combine --factory scope with --project selector",
            "pass `-f <factory> --factory` or `--project` alone",
        )

    if set_factory or (factory_arg and not task_id and not project_arg and not set_project):
        mode = "factory"
    elif set_project or (project_arg and not task_id):
        mode = "project"
    else:
        mode = "task"

    raw_name = require_single_line(args.name, "NAME")

    if mode == "factory":
        fref = _resolve_factory(factory_name=factory_arg)
        fcfg = factory_config.read_factory_config(fref, required=True)
        assert fcfg is not None
        prof_name, prof_execs = factory_config.resolve_profile_executors(fcfg, raw_name)
        fcfg["default_profile"] = prof_name
        cur_execs = fcfg.get("executors") if isinstance(fcfg.get("executors"), dict) else {}
        new_execs: dict[str, Any] = {
            k: dict(v) for k, v in cur_execs.items() if k not in EXECUTOR_ROLES and isinstance(v, dict) and v
        }
        for k, v in prof_execs.items():
            if isinstance(v, dict) and v:
                new_execs[k] = dict(v)
        fcfg["executors"] = new_execs
        cfg_path = factory_config.write_factory_config(fref, fcfg)
        payload = {
            "scope": "factory",
            "factory": fref.name,
            "profile": prof_name,
            "executors": prof_execs,
            "config": str(cfg_path),
        }
        lines = [
            f"Set default profile for factory `{fref.name}` -> `{prof_name}`",
            f"  primary:   {_fmt_executor(prof_execs.get('primary'))}",
            f"  secondary: {_fmt_executor(prof_execs.get('secondary'))}",
            f"  config:    {cfg_path}",
        ]
        return _emit(payload, as_json=bool(getattr(args, "json", False)), lines=lines)

    if mode == "project":
        pref = resolve_project_ref(factory_name=factory_arg, project_slug=project_arg, required=True)
        assert pref is not None
        fcfg = factory_config.read_factory_config(pref.factory, required=True)
        assert fcfg is not None
        prof_name, _prof_execs = factory_config.resolve_profile_executors(fcfg, raw_name)
        pcfg = factory_config.read_project_file(pref, required=True)
        assert pcfg is not None
        pcfg["profile"] = prof_name
        old_execs = pcfg.get("executors") if isinstance(pcfg.get("executors"), dict) else {}
        pcfg["executors"] = {
            k: dict(v) for k, v in old_execs.items() if k not in EXECUTOR_ROLES and isinstance(v, dict) and v
        }
        cfg_path = factory_config.write_project_file(pref, pcfg)
        eff = factory_config.load_effective_project_config(pref, required=True)
        assert eff is not None
        payload = {
            "scope": "project",
            "project": pref.key,
            "profile": prof_name,
            "executors": eff["executors"],
            "config": str(cfg_path),
        }
        lines = [
            f"Set profile for project `{pref.key}` -> `{prof_name}`",
            f"  primary:   {_fmt_executor(eff['executors'].get('primary'))}",
            f"  secondary: {_fmt_executor(eff['executors'].get('secondary'))}",
            f"  config:    {cfg_path}",
        ]
        return _emit(payload, as_json=bool(getattr(args, "json", False)), lines=lines)

    # Default: task mode
    tref = resolve_task_ref(
        factory_name=factory_arg,
        project_slug=project_arg,
        task_id=task_id,
    )
    require_registered(tref.project)
    fcfg = factory_config.read_factory_config(tref.project.factory, required=True)
    assert fcfg is not None
    prof_name, prof_execs = factory_config.resolve_profile_executors(fcfg, raw_name)

    with mutate_state(tref) as st:
        require_active_task(st)
        run_cfg, _used_path = read_task_run_toml(tref.task_dir, fallback=st.get("run"))
        cur_execs = run_cfg.get("executors") if isinstance(run_cfg.get("executors"), dict) else {}
        named_overrides = {
            k: dict(v) for k, v in cur_execs.items() if k not in EXECUTOR_ROLES and isinstance(v, dict) and v
        }
        merged_execs: dict[str, Any] = {}
        for k, v in prof_execs.items():
            if isinstance(v, dict) and v:
                merged_execs[k] = dict(v)
        for k, v in named_overrides.items():
            if k in merged_execs:
                merged_execs[k] = {**merged_execs[k], **v}
            else:
                merged_execs[k] = dict(v)

        problems = validate_executors(merged_execs)
        if problems:
            raise RunweldError("bad-profile", "; ".join(problems))

        run_cfg["profile"] = prof_name
        run_cfg["executors"] = merged_execs
        run_file = write_task_run_toml(tref.task_dir, run_cfg)
        st["run"] = run_cfg
        record_history(st, "admin.profile.use", f"profile={prof_name}")

    payload = {
        "scope": "task",
        "project": tref.project.key,
        "task_id": tref.task_id,
        "profile": prof_name,
        "executors": run_cfg["executors"],
        "run_file": str(run_file),
    }
    lines = [
        f"Switched task `{tref.task_id}` ({tref.project.key}) to profile `{prof_name}`",
        f"  primary:   {_fmt_executor(run_cfg['executors'].get('primary'))}",
        f"  secondary: {_fmt_executor(run_cfg['executors'].get('secondary'))}",
        f"  run file:  {run_file}",
    ]
    return _emit(payload, as_json=bool(getattr(args, "json", False)), lines=lines)
