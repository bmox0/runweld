"""Base command handlers: onboard, task, admin."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from runweld import __version__
from runweld.engine.machine import record_history, require_active_task, require_onboarded
from runweld.errors import RunweldError
from runweld.git_ops.verify import (
    has_head_commit,
    require_project_root,
    resolve_commit,
)
from runweld.git_ops.worktree import create_task_worktree, run_task_setup
from runweld.state.schema import (
    EXECUTOR_ROLES,
    FINISH_MODES,
    initial_task_state,
    require_nonempty,
    require_single_line,
    today_utc,
    utc_now,
    validate_executors,
    validate_route,
    validate_task_id,
)
from runweld.state.store import (
    TASKS_REL,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    find_task_dir,
    list_task_dirs,
    load_state,
    mutate_state,
    read_project_config,
    read_project_lock,
    resolve_task_dir,
    write_project_config,
    write_project_lock,
)

AGENTS_BEGIN = "<!-- runweld:begin -->"
AGENTS_END = "<!-- runweld:end -->"
AGENTS_SNIPPET = f"""{AGENTS_BEGIN}

Start or resume work with `runweld next`.

{AGENTS_END}"""


def _emit(payload: dict[str, Any] | list[Any], *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


def _discover_checks(project: Path) -> dict[str, list[str]]:
    phase: list[str] = []
    full: list[str] = []
    if (project / "scripts" / "check").is_file():
        phase.append("scripts/check")
        full.append("scripts/check")
    if (project / "scripts" / "test").is_file():
        full.append("scripts/test")
    return {"phase": phase, "full": full, "required": list(full)}


def _ensure_gitignore(project: Path) -> bool:
    path = project / ".gitignore"
    entry = "/.runweld/"
    if path.exists():
        text = path.read_text(encoding="utf-8")
        if any(line.strip() in (entry, ".runweld/", ".runweld") for line in text.splitlines()):
            return False
        sep = "" if (not text or text.endswith("\n")) else "\n"
        atomic_write_text(path, text + sep + entry + "\n")
        return True
    atomic_write_text(path, entry + "\n")
    return True


def _ensure_agents_block(project: Path) -> bool:
    path = project / "AGENTS.md"
    if path.exists():
        text = path.read_text(encoding="utf-8")
        has_begin = AGENTS_BEGIN in text
        has_end = AGENTS_END in text
        if has_begin != has_end:
            raise RunweldError(
                "bad-agents-md",
                "AGENTS.md has an unmatched runweld marker",
                f"fix `{AGENTS_BEGIN}` / `{AGENTS_END}` markers in AGENTS.md",
            )
        if has_begin and has_end:
            return False
        sep = "\n\n" if text.strip() else ""
        atomic_write_text(path, text.rstrip() + sep + AGENTS_SNIPPET + "\n")
        return True
    atomic_write_text(path, AGENTS_SNIPPET + "\n")
    return True


def cmd_onboard_check(args: Any) -> int:
    project = require_project_root()
    lock = read_project_lock(project)
    cfg = read_project_config(project, required=False)
    discovered = _discover_checks(project)
    pending: list[str] = []
    if lock is None:
        pending.append("runweld.lock")
    if cfg is None:
        pending.extend(["executors.primary", "executors.secondary"])
    else:
        pending.extend(validate_executors(cfg.get("executors")))
    gi = project / ".gitignore"
    has_gi = gi.is_file() and any(l.strip() in ("/.runweld/", ".runweld/", ".runweld") for l in gi.read_text(encoding="utf-8").splitlines())
    if not has_gi:
        pending.append(".gitignore (/.runweld/)")
    ag = project / "AGENTS.md"
    has_ag = ag.is_file() and AGENTS_BEGIN in ag.read_text(encoding="utf-8")
    if not has_ag:
        pending.append("AGENTS.md marker")

    payload = {
        "project": str(project),
        "onboarded": len(pending) == 0,
        "pending": pending,
        "lock": lock,
        "config": cfg,
        "discovered_checks": discovered,
    }
    lines = [
        f"Project: {project}",
        f"Status: {'onboarded' if not pending else 'needs onboarding'}",
    ]
    if pending:
        lines.append("Pending: " + ", ".join(pending))
        lines.append("Run `runweld onboard apply --primary-provider P --primary-model M --secondary-provider P2 --secondary-model M2`")
    else:
        lines.append("Ready. Start a task with `runweld task start <id> --goal \"...\"`.")
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_onboard_apply(args: Any) -> int:
    project = require_project_root()
    existing = read_project_config(project, required=False) or {}
    discovered = _discover_checks(project)

    executors: dict[str, dict[str, Any]] = {}
    for role in EXECUTOR_ROLES:
        prev = (existing.get("executors") or {}).get(role, {})
        prov = getattr(args, f"{role}_provider", None) or prev.get("provider")
        model = getattr(args, f"{role}_model", None) or prev.get("model")
        eff = getattr(args, f"{role}_effort", None)
        no_eff = getattr(args, f"no_{role}_effort", False)
        entry: dict[str, Any] = {}
        if prov:
            entry["provider"] = require_single_line(prov, f"--{role}-provider")
        if model:
            entry["model"] = require_single_line(model, f"--{role}-model")
        if no_eff:
            pass
        elif eff:
            entry["effort"] = require_single_line(eff, f"--{role}-effort")
        elif prev.get("effort"):
            entry["effort"] = prev["effort"]
        executors[role] = entry

    problems = validate_executors(executors)
    if problems:
        raise RunweldError(
            "incomplete-executors",
            "; ".join(problems),
            "pass --primary-provider, --primary-model, --secondary-provider, and --secondary-model",
        )

    prev_checks = existing.get("checks") or {}
    phase_checks = args.phase_check if args.phase_check is not None else prev_checks.get("phase", discovered["phase"])
    full_checks = args.full_check if args.full_check is not None else prev_checks.get("full", discovered["full"])
    if args.no_required_checks:
        req_checks: list[str] = []
    elif args.required_check is not None:
        req_checks = list(args.required_check)
    else:
        req_checks = prev_checks.get("required", list(full_checks))

    prev_rt = existing.get("runtime") or {}
    runtime = {
        "setup": "" if args.no_setup else (args.setup if args.setup is not None else prev_rt.get("setup", "")),
        "port": args.port if args.port is not None else bool(prev_rt.get("port", False)),
        "data_dir": args.data_dir if args.data_dir is not None else bool(prev_rt.get("data_dir", False)),
        "dev": args.dev if args.dev is not None else prev_rt.get("dev", ""),
        "url": args.url if args.url is not None else prev_rt.get("url", ""),
    }

    prev_fin = existing.get("finish") or {}
    how = args.finish_how or prev_fin.get("how", "ff-only")
    if how not in FINISH_MODES:
        raise RunweldError("bad-finish-mode", f"invalid --finish-how {how!r}")
    finish = {
        "how": how,
        "target": args.finish_target or prev_fin.get("target", "main"),
        "delete_backups": args.delete_backups if args.delete_backups is not None else bool(prev_fin.get("delete_backups", False)),
    }

    route = validate_route(existing.get("route"))
    cfg = {
        "executors": executors,
        "checks": {
            "phase": list(phase_checks),
            "full": list(full_checks),
            "required": list(req_checks),
            **({"build": args.build} if args.build else ({"build": prev_checks["build"]} if prev_checks.get("build") else {})),
        },
        "runtime": runtime,
        "finish": finish,
        "route": route,
    }

    with file_lock(project / ".runweld" / "onboard.lock"):
        gi_changed = _ensure_gitignore(project)
        ag_changed = _ensure_agents_block(project)
        lock_path = write_project_lock(project, __version__)
        cfg_path = write_project_config(project, cfg)

    payload = {
        "project": str(project),
        "lock": str(lock_path),
        "config": str(cfg_path),
        "gitignore_updated": gi_changed,
        "agents_updated": ag_changed,
        "settings": cfg,
    }
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Onboarded {project} (Runweld {__version__})",
            f"  lock: {lock_path}",
            f"  config: {cfg_path}",
            f"  primary: {executors['primary']['provider']} / {executors['primary']['model']}",
            f"  secondary: {executors['secondary']['provider']} / {executors['secondary']['model']}",
        ],
    )


# ---------------------------------------------------------------------------
# task {start|list|status|setup|path|handoff|complete|cancel}
# ---------------------------------------------------------------------------

def cmd_task_start(args: Any) -> int:
    project = require_project_root()
    cfg = require_onboarded(project)
    if not has_head_commit(project):
        raise RunweldError("no-head", "repository has no commits yet", "create an initial commit before starting a task")

    task_id = validate_task_id(args.id)
    goal = require_nonempty(args.goal, "--goal")
    base_sha = resolve_commit(project, args.base or "HEAD")

    with file_lock(project / ".runweld" / "tasks.lock"):
        existing = find_task_dir(project, task_id)
        if existing is not None:
            raise RunweldError(
                "task-exists",
                f"task `{task_id}` already exists at {existing}",
                f"resume it with `runweld next {task_id}` or pick a new id",
            )

        run_cfg = json.loads(json.dumps(cfg))
        if args.finish_how:
            run_cfg["finish"]["how"] = args.finish_how
        if args.finish_target:
            run_cfg["finish"]["target"] = args.finish_target
        if args.delete_backups is not None:
            run_cfg["finish"]["delete_backups"] = args.delete_backups
        for role in EXECUTOR_ROLES:
            for field in ("provider", "model", "effort"):
                val = getattr(args, f"{role}_{field}", None)
                if val:
                    run_cfg["executors"][role][field] = require_single_line(val, f"--{role}-{field}")

        route = validate_route(run_cfg.get("route"))
        if args.grill_route:
            route["grill"] = args.grill_route
        if args.prototype_route:
            route["prototype"] = args.prototype_route
        route = validate_route(route)

        branch, tree = create_task_worktree(project, task_id, base_sha)
        folder = f"{today_utc()}-{task_id}"
        task_dir = project / TASKS_REL / folder
        (task_dir / "artifacts").mkdir(parents=True, exist_ok=True)
        (task_dir / "briefs").mkdir(parents=True, exist_ok=True)

        state = initial_task_state(
            task_id=task_id,
            folder=folder,
            goal=goal,
            bug=bool(args.bug),
            branch=branch,
            base=base_sha,
            worktree=str(tree.relative_to(project)),
            run_config=run_cfg,
            route=route,
        )
        atomic_write_json(task_dir / "state.json", state)

    payload = {
        "id": task_id,
        "folder": folder,
        "task_dir": str(task_dir),
        "worktree": str(tree),
        "branch": branch,
        "base": base_sha,
        "stage": state["stage"],
        "bug": state["bug"],
    }
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Started task `{task_id}` ({'bug' if state['bug'] else 'feature'})",
            f"  stage: {state['stage']}",
            f"  branch: {branch}",
            f"  worktree: {tree}",
            f"  task dir: {task_dir}",
            f"Next: run `runweld next {task_id}`",
        ],
    )


def cmd_task_list(args: Any) -> int:
    project = require_project_root()
    rows: list[dict[str, Any]] = []
    for tid, tdir in list_task_dirs(project):
        st = load_state(tdir)
        if not args.all and st.get("status") in ("completed", "cancelled", "merged") and not (st.get("finish") or {}).get("cleanup_pending"):
            continue
        rows.append(
            {
                "id": tid,
                "status": st["status"],
                "stage": st["stage"],
                "bug": st["bug"],
                "branch": st["branch"],
                "worktree": str(project / st["worktree"]),
                "goal": st["goal"],
            }
        )
    lines = [f"{r['id']:<24} {r['status']:<10} stage={r['stage']:<12} branch={r['branch']}" for r in rows]
    if not lines:
        lines = ["No active tasks. Start one with `runweld task start <id> --goal \"...\"`."]
    return _emit(rows, as_json=args.json, lines=lines)


def cmd_task_status(args: Any) -> int:
    project = require_project_root()
    tid, tdir = resolve_task_dir(project, args.id)
    st = load_state(tdir)
    lines = [
        f"Task: {tid} ({'bug' if st['bug'] else 'feature'})",
        f"Status: {st['status']} · Stage: {st['stage']}",
        f"Goal: {st['goal']}",
        f"Branch: {st['branch']} (base {st['base'][:12]})",
        f"Worktree: {project / st['worktree']}",
        f"Task dir: {tdir}",
    ]
    if st.get("outcome"):
        o = st["outcome"]
        lines.append(f"Outcome: {o['kind']} by {o['by']} — {o['reason']}")
    if args.details and st["plan"]["phases"]:
        lines.append("Phases:")
        for ph in st["plan"]["phases"]:
            lines.append(f"  P{ph['n']} [{ph['status']}]: {ph['title']}")
    return _emit(st, as_json=args.json, lines=lines)


def cmd_task_setup(args: Any) -> int:
    project = require_project_root()
    require_onboarded(project)
    tid, tdir = resolve_task_dir(project, args.id)
    if args.preview:
        st = load_state(tdir)
        require_active_task(st)
        info = run_task_setup(project, tdir, st, preview=True)
    else:
        with mutate_state(tdir) as st:
            require_active_task(st)
            info = run_task_setup(project, tdir, st, preview=False)
            record_history(st, "task.setup", f"port={info['port']}")
    lines = [
        f"Setup for `{tid}` ({'preview' if args.preview else 'applied'}):",
        f"  command: {info['setup_command'] or '(none)'}",
        f"  port: {info['port'] or '(none)'}",
        f"  data_dir: {info['data_dir'] or '(none)'}",
    ]
    return _emit(info, as_json=args.json, lines=lines)


def cmd_task_path(args: Any) -> int:
    project = require_project_root()
    if not args.id:
        base = project / ".runweld"
        target = base / args.area if args.area else base
        print(target)
        return 0
    _tid, tdir = resolve_task_dir(project, args.id)
    target = (tdir / "artifacts" / args.area) if args.area else tdir
    print(target)
    return 0


def cmd_task_handoff(args: Any) -> int:
    project = require_project_root()
    require_onboarded(project)
    tid, tdir = resolve_task_dir(project, args.id)
    st = load_state(tdir)
    require_active_task(st)
    tree = project / st["worktree"]
    payload = {
        "task_id": tid,
        "stage": st["stage"],
        "worktree": str(tree),
        "branch": st["branch"],
        "resume_command": f"runweld next {tid}",
    }
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Handoff ready for `{tid}` (stage: {st['stage']})",
            f"  cd {tree}",
            f"  runweld next {tid}",
        ],
    )


def cmd_task_close(args: Any, *, outcome_kind: str) -> int:
    project = require_project_root()
    tid, tdir = resolve_task_dir(project, args.id)
    by = require_single_line(args.by, "--by")
    reason = require_nonempty(args.reason, "--reason")

    with mutate_state(tdir) as st:
        if st["status"] == outcome_kind:
            outcome = st["outcome"]
        elif st["status"] != "active":
            raise RunweldError(
                "already-closed",
                f"task `{tid}` is already `{st['status']}`",
                "a closed or merged task cannot change outcome",
            )
        else:
            outcome = {
                "kind": outcome_kind,
                "stage": st["stage"],
                "by": by,
                "reason": reason,
                "at": utc_now(),
            }
            st["status"] = outcome_kind
            st["outcome"] = outcome
            record_history(st, f"task.{outcome_kind}", f"by {by}: {reason}")

    return _emit(
        {"id": tid, "status": outcome_kind, "outcome": outcome},
        as_json=args.json,
        lines=[f"Task `{tid}` marked `{outcome_kind}` at stage `{outcome['stage']}`."],
    )


# ---------------------------------------------------------------------------
# admin {update|run|executor}
# ---------------------------------------------------------------------------

def cmd_admin_update(args: Any) -> int:
    if args.target == "cli":
        install_sh = Path(__file__).resolve().parents[3] / "install.sh"
        if not install_sh.is_file():
            raise RunweldError("missing-installer", f"{install_sh} not found")
        proc = subprocess.run(["bash", str(install_sh)], check=False)
        return proc.returncode
    project = require_project_root()
    if read_project_lock(project) is None:
        raise RunweldError("not-onboarded", "runweld.lock is missing", "run `runweld onboard apply` first")
    target_version = args.version or __version__
    lock_path = write_project_lock(project, target_version)
    print(f"Updated {lock_path} to {target_version}")
    return 0


def cmd_admin_run(args: Any) -> int:
    project = require_project_root()
    if args.id:
        _tid, tdir = resolve_task_dir(project, args.id)
        st = load_state(tdir)
        cfg = st["run"]
        source = f"task:{st['id']}"
    else:
        cfg = require_onboarded(project)
        source = str(project / ".runweld" / "config.toml")

    problems = validate_executors(cfg.get("executors"))
    if (cfg.get("finish") or {}).get("how") not in FINISH_MODES:
        problems.append("invalid finish.how")
    if args.action == "check":
        if problems:
            raise RunweldError("bad-run-config", "; ".join(problems), "fix config via `runweld onboard apply`")
        print(f"Run config OK ({source})")
        return 0
    return _emit(
        {"source": source, "config": cfg},
        as_json=args.json,
        lines=[
            f"Run config ({source}):",
            f"  checks.phase: {cfg.get('checks', {}).get('phase', [])}",
            f"  checks.full: {cfg.get('checks', {}).get('full', [])}",
            f"  checks.required: {cfg.get('checks', {}).get('required', [])}",
            f"  finish: {cfg.get('finish', {})}",
            f"  runtime: {cfg.get('runtime', {})}",
        ],
    )


def cmd_admin_executor_show(args: Any) -> int:
    project = require_project_root()
    if args.id:
        _tid, tdir = resolve_task_dir(project, args.id)
        st = load_state(tdir)
        executors = st["run"]["executors"]
        source = f"task:{st['id']}"
    else:
        cfg = require_onboarded(project)
        executors = cfg["executors"]
        source = str(project / ".runweld" / "config.toml")

    lines = [f"Executors ({source}):"]
    for role in EXECUTOR_ROLES:
        ec = executors[role]
        parts = [ec["provider"], ec["model"]]
        if ec.get("effort"):
            parts.append(ec["effort"])
        lines.append(f"  {role}: {' / '.join(parts)}")
    return _emit({"source": source, "executors": executors}, as_json=args.json, lines=lines)
