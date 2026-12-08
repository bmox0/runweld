"""CLI commands for autonomous execution (`runweld run`) and CLI runner inspection (`runweld tools`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from runweld.engine.machine import require_registered
from runweld.engine.runner import TaskOrchestrator
from runweld.errors import RunweldError
from runweld.runners import DEFAULT_REGISTRY, test_runner_connection
from runweld.state.store import resolve_task_ref


def _emit(payload: Any, *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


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
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    require_registered(tref.project)
    overrides: dict[str, str] = {}
    for item in getattr(args, "runner_bin", None) or []:
        if "=" not in item:
            raise RunweldError("bad-runner-bin", f"expected NAME=PATH, got {item!r}")
        k, v = item.split("=", 1)
        overrides[k.strip().lower()] = v.strip()

    orch = TaskOrchestrator(
        binary_overrides=overrides,
        max_parallel_phases=getattr(args, "max_parallel", 3) or 3,
    )
    if not args.json:
        def _log(ev: dict[str, Any]) -> None:
            et = ev.get("type")
            if et == "attempt.started":
                a = ev["attempt"]
                print(f"▶ {a['stage']}/{a['subkey'] or '-'} ({a['role']}: {a['provider']}/{a['model']})", flush=True)
            elif et == "attempt.finished":
                a = ev["attempt"]
                print(f"■ {a['stage']}/{a['subkey'] or '-'} [{a['status']}] {a.get('summary') or a.get('error') or ''}", flush=True)
        orch.subscribe(_log)

    res = asyncio.run(orch.drive_task(tref))
    lines = [
        f"Run finished for `{tref.task_id}`: outcome={res['outcome']} · stage={res['stage']} · status={res['status']}",
        *(["  error: " + res["error"]] if res.get("error") else []),
    ]
    _emit(res, as_json=args.json, lines=lines)
    return 0 if res["ok"] else 1
