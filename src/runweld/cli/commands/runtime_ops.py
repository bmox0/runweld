"""CLI commands for autonomous execution (`runweld run`), headless sessions (`session`/`approve`/`skip`/`handoff`), and CLI runner inspection (`runweld tools`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from runweld.engine.machine import require_registered
from runweld.engine.runner import TaskOrchestrator
from runweld.errors import RunweldError
from runweld.factory.config import DEFAULT_RETENTION_DAYS, factory_retention_days
from runweld.factory.models import TaskRef
from runweld.runners import DEFAULT_REGISTRY, test_runner_connection
from runweld.state import db
from runweld.state.store import load_state, resolve_project_ref, resolve_task_ref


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
