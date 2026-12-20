"""Base command handlers: task, update."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

from runweld import __version__
from runweld.core.schema import format_tier_assignment, task_tier_assignments, validate_run_executors
from runweld.engine.machine import (
    record_history,
    require_active_task,
    require_registered,
)
from runweld.engine.status import (
    active_workers_for_task,
    classify_task_status,
    last_worker_result,
    sanitize_attempts_for_status,
    task_dashboard_url,
    task_runtime_diagnostics,
)
from runweld.engine.supervisor import run_supervised, stop_supervised, wait_for_run
from runweld.errors import RunweldError
from runweld.factory.config import (
    factory_retention_days,
    load_effective_project_config,
)
from runweld.factory.models import state_dir
from runweld.git_ops.verify import has_head_commit, resolve_commit
from runweld.guides.loader import package_repo_root
from runweld.state import db
from runweld.state.schema import (
    DEFAULT_EXECUTOR_KEY,
    FINISH_MODES,
    NAMED_AGENT_ROLES,
    initial_task_state,
    is_legacy_executors,
    require_nonempty,
    require_single_line,
    resolve_role_executor,
    today_utc,
    utc_now,
    validate_task_id,
    validate_workspace_mode,
)
from runweld.state.store import (
    TASK_RUN_FILENAME,
    effective_task_run,
    infer_task_from_cwd,
    list_project_tasks,
    load_state,
    mutate_state,
    read_task_run_toml,
    require_draft_run,
    resolve_project_ref,
    resolve_task_ref,
    task_worktree_path,
    write_task_run_toml,
)
from runweld.workflow.workspace import create_task_workspace, run_task_setup


def _emit(payload: dict[str, Any] | list[Any], *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


def _fmt_executor(ec: dict[str, Any] | None) -> str:
    if not isinstance(ec, dict):
        return "(unset)"
    parts = [str(ec[k]) for k in ("provider", "model", "effort") if ec.get(k)]
    return " / ".join(parts) if parts else "(unset)"


def _format_executors_summary(run_cfg: dict[str, Any]) -> str:
    if tiers := run_cfg.get("tiers"):
        return f"{tiers['provider']} · Primary {tiers['primary']} · Secondary {tiers['secondary']}"
    executors = (run_cfg or {}).get("executors") or {}
    parts: list[str] = []
    if isinstance(executors.get(DEFAULT_EXECUTOR_KEY), dict) and executors[DEFAULT_EXECUTOR_KEY]:
        parts.append(f"default={_fmt_executor(executors[DEFAULT_EXECUTOR_KEY])}")
    for role in NAMED_AGENT_ROLES:
        if role in executors and isinstance(executors[role], dict) and executors[role]:
            parts.append(f"{role}={_fmt_executor(resolve_role_executor(run_cfg, role))}")
    if not parts:
        parts = [f"{role}={_fmt_executor(resolve_role_executor(run_cfg, role))}" for role in NAMED_AGENT_ROLES]
    return " · ".join(parts)


def _apply_cli_executor_overrides(run_cfg: dict[str, Any], args: Any) -> None:
    out = run_cfg["executors"]
    tiers = run_cfg.get("tiers")
    d_prov = getattr(args, "provider", None)
    d_model = getattr(args, "model", None)
    d_eff = getattr(args, "effort", None)
    d_no_eff = bool(getattr(args, "no_effort", False))
    if d_prov is not None or d_model is not None or d_eff is not None or d_no_eff:
        cur = tiers if tiers is not None else dict(out.get(DEFAULT_EXECUTOR_KEY) or {})
        if d_prov is not None:
            clean_prov = require_single_line(d_prov, "--provider")
            if clean_prov != cur.get("provider"):
                if d_model is None:
                    cur.pop("model", None)
                if d_eff is None:
                    cur.pop("effort", None)
            cur["provider"] = clean_prov
        if d_model is not None:
            cur["model"] = require_single_line(d_model, "--model")
        if d_no_eff:
            cur.pop("effort", None)
        elif d_eff is not None:
            cur["effort"] = require_single_line(d_eff, "--effort")
        if cur and tiers is None:
            out[DEFAULT_EXECUTOR_KEY] = cur
    # Apply explicit per-role overrides
    for role in NAMED_AGENT_ROLES:
        r_prov = getattr(args, f"{role}_provider", None)
        r_model = getattr(args, f"{role}_model", None)
        r_eff = getattr(args, f"{role}_effort", None)
        r_no_eff = bool(getattr(args, f"no_{role}_effort", False))
        if r_prov is None and r_model is None and r_eff is None and not r_no_eff:
            continue
        raw = out.get(role)
        if raw is not None and not isinstance(raw, dict):
            raise RunweldError("bad-run-config", f"[executors.{role}] must be a table")
        cur = dict(raw or {})
        if r_prov is not None:
            clean_prov = require_single_line(r_prov, f"--{role}-provider")
            inherited_provider = cur.get("provider") or (tiers or {}).get("provider")
            if clean_prov != inherited_provider:
                if tiers is not None and r_model is None:
                    raise RunweldError(
                        "bad-run-config",
                        f"--{role}-provider changes provider without setting model",
                        f"pass --{role}-model",
                    )
                if r_model is None:
                    cur.pop("model", None)
                if r_eff is None and cur.get("effort") is not False:
                    cur.pop("effort", None)
            cur["provider"] = clean_prov
        if r_model is not None:
            cur["model"] = require_single_line(r_model, f"--{role}-model")
        if r_no_eff:
            cur["effort"] = False
        elif r_eff is not None:
            cur["effort"] = require_single_line(r_eff, f"--{role}-effort")
        out[role] = cur


# ---------------------------------------------------------------------------
# task {start|list|status|setup|path|config|executors|complete|cancel}
# ---------------------------------------------------------------------------

def cmd_task_start(args: Any) -> int:
    pref = resolve_project_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        required=True,
    )
    assert pref is not None
    profile_override = getattr(args, "profile", None)
    primary, secondary = getattr(args, "primary", None), getattr(args, "secondary", None)
    tier_models = None
    if primary is not None or secondary is not None:
        if primary is None or secondary is None:
            raise RunweldError("bad-run-config", "--primary and --secondary must be supplied together")
        if profile_override is not None or getattr(args, "model", None) is not None:
            raise RunweldError("bad-run-config", "--primary and --secondary cannot be combined with --profile or --model")
        tier_models = (require_single_line(primary, "--primary"), require_single_line(secondary, "--secondary"))
    if profile_override is not None:
        profile_override = require_single_line(profile_override, "--profile")
    if profile_override is not None or tier_models is not None:
        if not pref.factory.root.is_dir():
            raise RunweldError(
                "missing-factory",
                f"factory directory {pref.factory.root} does not exist",
                f"restore {pref.factory.root} or update factory registration",
            )
        if not pref.checkout.is_dir():
            raise RunweldError(
                "missing-checkout",
                f"project checkout {pref.checkout} does not exist",
                f"restore {pref.checkout} or re-link with `runweld project link`",
            )
        cfg = load_effective_project_config(pref, required=True, profile_override=profile_override, tier_models=tier_models)
        assert cfg is not None
    else:
        cfg = require_registered(pref)
    if not has_head_commit(pref.checkout):
        raise RunweldError(
            "no-head",
            "repository has no commits yet",
            "create an initial commit before starting a task",
        )

    task_id = validate_task_id(args.id)
    goal = require_nonempty(args.goal, "--goal")
    base_sha = resolve_commit(pref.checkout, args.base or "HEAD")

    existing = db.get_task(pref.id, task_id)
    if existing is not None:
        raise RunweldError(
            "task-exists",
            f"task `{task_id}` already exists in {pref.key}",
            f"resume it with `runweld next {task_id}` or pick a new id",
        )

    run_cfg = json.loads(json.dumps(cfg))
    run_cfg["release"] = __version__
    run_cfg.setdefault("finish", {}).setdefault("delete_backups", True)
    run_cfg["finish"].setdefault("delete_branch", True)
    if args.finish_how:
        run_cfg["finish"]["how"] = args.finish_how
    if args.finish_target:
        run_cfg["finish"]["target"] = args.finish_target
    if args.delete_backups is not None:
        run_cfg["finish"]["delete_backups"] = args.delete_backups
    if args.delete_branch is not None:
        run_cfg["finish"]["delete_branch"] = args.delete_branch
    _apply_cli_executor_overrides(run_cfg, args)
    exec_problems = validate_run_executors(run_cfg)
    if exec_problems:
        raise RunweldError(
            "bad-run-config",
            "; ".join(exec_problems),
            "pass valid --provider/--model or --<role>-provider/--<role>-model flags",
        )
    run_cfg.pop("route", None)

    runtime_cfg = run_cfg.setdefault("runtime", {})
    workspace_mode = validate_workspace_mode(getattr(args, "workspace", None) or runtime_cfg.get("workspace"))
    runtime_cfg["workspace"] = workspace_mode
    env_files = list(runtime_cfg.get("env_files") or [])

    branch, tree, managed_files, original_branch = create_task_workspace(
        pref,
        task_id,
        base_sha,
        workspace=workspace_mode,
        env_files=env_files,
    )
    folder = f"{today_utc()}-{task_id}"
    task_dir = (pref.tasks_root / folder).resolve()
    (task_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    (task_dir / "briefs").mkdir(parents=True, exist_ok=True)

    run_file = write_task_run_toml(task_dir, run_cfg)
    state = initial_task_state(
        task_id=task_id,
        folder=folder,
        goal=goal,
        bug=bool(args.bug),
        branch=branch,
        base=base_sha,
        worktree=str(tree),
        run_config=run_cfg,
        workspace=workspace_mode,
        original_branch=original_branch,
    )
    state["alloc"]["managed_files"] = managed_files
    tref = db.insert_task(pref, task_id=task_id, folder=folder, task_dir=task_dir, worktree=tree, state=state)

    run_res: dict[str, Any] | None = None
    if getattr(args, "auto", False):
        runner_bins: dict[str, str] = {}
        for item in getattr(args, "runner_bin", None) or []:
            if "=" not in item:
                raise RunweldError("bad-runner-bin", f"expected NAME=PATH, got {item!r}")
            k, v = item.split("=", 1)
            runner_bins[k.strip().lower()] = v.strip()
        run_res = run_supervised(tref, detach=bool(getattr(args, "detach", False)), runner_bins=runner_bins)
        state = load_state(tref)

    payload = {
        "project": pref.key,
        "id": task_id,
        "folder": folder,
        "task_dir": str(task_dir),
        "run_file": str(run_file),
        "worktree": str(tree),
        "workspace": workspace_mode,
        "branch": branch,
        "base": base_sha,
        "stage": state["stage"],
        "bug": state["bug"],
        "managed_files": managed_files,
        **({"profile": run_cfg["profile"]} if run_cfg.get("profile") else {}),
        **({"run": run_res} if run_res is not None else {}),
    }
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Started task `{task_id}` in `{pref.key}` ({'bug' if state['bug'] else 'feature'})",
            f"  stage: {state['stage']}",
            f"  branch: {branch}",
            f"  worktree: {tree}",
            f"  task dir: {task_dir}",
            f"  run file: {run_file} (editable until `runweld plan approve`)",
            *(["  profile: " + run_cfg["profile"]] if run_cfg.get("profile") else []),
            f"  executors: {_format_executors_summary(run_cfg)}",
            *(
                [
                    f"  auto-run: outcome={run_res.get('outcome')} · state={run_res.get('state') or run_res.get('status')}",
                    *(["  next: " + run_res["next_action"]] if run_res.get("next_action") else []),
                ]
                if isinstance(run_res, dict)
                else [f"Next: run `runweld next {task_id}`"]
            ),
        ],
    )


def cmd_task_list(args: Any) -> int:
    factory_arg = getattr(args, "factory", None)
    project_arg = getattr(args, "project", None)
    all_projects = bool(getattr(args, "all_projects", False))

    pref = None
    if not all_projects:
        pref = resolve_project_ref(
            factory_name=factory_arg,
            project_slug=project_arg,
            required=bool(project_arg),
        )

    items = list_project_tasks(pref, factory_name=factory_arg if pref is None else None)
    visible = [
        (tref, st)
        for tref, st in items
        if args.all or st.get("status") not in ("completed", "cancelled", "merged") or (st.get("finish") or {}).get("cleanup_pending")
    ]
    ts_map = db.task_activity_timestamps([tref.pk for tref, _ in visible])
    rows: list[dict[str, Any]] = []
    for tref, st in visible:
        disp = classify_task_status(tref, st)
        ts = ts_map.get(tref.pk, {})
        created_at = ts.get("created_at") or str(st.get("created_at") or "")
        updated_at = ts.get("updated_at") or created_at
        last_activity_at = ts.get("last_activity_at") or updated_at
        rows.append(
            {
                "project": tref.project.key,
                "id": tref.task_id,
                "status": st["status"],
                "state": disp["state"],
                "state_label": disp["label"],
                "reason": disp["reason"],
                "next_action": disp["next_action"],
                "stage": st["stage"],
                "bug": st["bug"],
                "branch": st["branch"],
                "worktree": str(task_worktree_path(tref, st)),
                "goal": st["goal"],
                "created_at": created_at,
                "updated_at": updated_at,
                "last_activity_at": last_activity_at,
            }
        )
    if pref is None:
        lines = [f"{r['project']:<24} {r['id']:<20} {r['state']:<10} stage={r['stage']:<12} branch={r['branch']}" for r in rows]
    else:
        lines = [f"{r['id']:<24} {r['state']:<10} stage={r['stage']:<12} branch={r['branch']}" for r in rows]
    if not lines:
        lines = ["No active tasks. Start one with `runweld task start <id> --goal \"...\"`."]
    return _emit(rows, as_json=args.json, lines=lines)


def cmd_task_status(args: Any) -> int:
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    if getattr(args, "wait", None):
        receipt = wait_for_run(tref, args.wait)
        _emit(receipt, as_json=args.json, lines=[json.dumps(receipt, ensure_ascii=False, indent=2)])
        return 0 if receipt["ok"] else 1
    st = load_state(tref)
    attempts = db.list_attempts(tref.pk)
    disp = classify_task_status(tref, st, attempts=attempts)
    ts = db.task_activity_timestamps([tref.pk]).get(tref.pk, {})
    created_at = ts.get("created_at") or str(st.get("created_at") or "")
    updated_at = ts.get("updated_at") or created_at
    last_activity_at = ts.get("last_activity_at") or updated_at
    dashboard_url = task_dashboard_url(tref)
    active_workers = active_workers_for_task(tref, attempts=attempts)
    tree = task_worktree_path(tref, st)
    lines = [
        f"Task: {tref.task_id} ({'bug' if st['bug'] else 'feature'}) · Project: {tref.project.key}",
        f"Status: {st['status']} · State: {disp['label']} · Stage: {st['stage']}",
        f"Reason: {disp['reason']}",
        f"Goal: {st['goal']}",
        f"Branch: {st['branch']} (base {st['base'][:12]})",
        f"Worktree: {tree}",
        f"Task dir: {tref.task_dir}",
    ]
    if dashboard_url:
        lines.append(f"Dashboard: {dashboard_url}")
    if active_workers:
        lines.append("Active workers:")
        for w in active_workers:
            label = f"{w['stage']}/{w['subkey']}" if w.get("subkey") else w["stage"]
            term = f" [hc: {w['terminal']}]" if w.get("terminal") else ""
            model = f" ({w['model']})" if w.get("model") else ""
            lines.append(f"  #{w['attempt_id']} {label} [{w['role']}]{model}{term}")
    if disp.get("log_path"):
        lines.append(f"Run log: {disp['log_path']}")
    if disp.get("next_action"):
        lines.append(f"Next: {disp['next_action']}")
    if st.get("outcome"):
        o = st["outcome"]
        lines.append(f"Outcome: {o['kind']} by {o['by']} — {o['reason']}")
    payload: dict[str, Any] = {
        **st,
        "created_at": created_at,
        "updated_at": updated_at,
        "last_activity_at": last_activity_at,
        "display_status": disp,
        "state": disp["state"],
        "dashboard_url": dashboard_url,
        "active_workers": active_workers,
        "last_worker_result": last_worker_result(tref, attempts),
    }
    if payload["last_worker_result"]:
        lines.append("Last worker: " + json.dumps(payload["last_worker_result"], ensure_ascii=False))
    if args.details:
        sanitized_attempts = sanitize_attempts_for_status(tref, attempts, active_workers=active_workers)
        diagnostics = task_runtime_diagnostics(tref, st, disp=disp, attempts=attempts)
        payload["attempts"] = sanitized_attempts
        payload["diagnostics"] = diagnostics
        if diagnostics.get("needs_inspection") and isinstance(diagnostics.get("inspection"), dict):
            lines.append(f"Needs inspection: {diagnostics['inspection'].get('error') or 'Inspect logs and worktree'}")
        if st["plan"]["phases"]:
            lines.append("Phases:")
            for ph in st["plan"]["phases"]:
                lines.append(f"  P{ph['n']} [{ph['status']}]: {ph['title']}")
        if sanitized_attempts:
            lines.append("Recent attempts:")
            for att in sanitized_attempts[-10:]:
                label = f"{att['stage']}/{att['subkey']}" if att.get("subkey") else att["stage"]
                term = f" [hc: {att['terminal']}]" if att.get("terminal") else ""
                applied_tag = " applied" if att.get("applied") else ""
                detail = att.get("error") or att.get("summary") or ""
                detail_tag = f" — {detail}" if detail else ""
                lines.append(f"  #{att['id']} {label} [{att['status']}{applied_tag}]{term}{detail_tag}")
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_task_setup(args: Any) -> int:
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    require_registered(tref)
    st_snap = load_state(tref)
    require_active_task(st_snap)
    if args.preview:
        info = run_task_setup(tref, st_snap, preview=True)
    else:
        # Run setup (and atomic DB port allocation) outside `mutate_state` to avoid
        # nested `BEGIN IMMEDIATE` locks and avoid holding the write lock across shell commands.
        info = run_task_setup(tref, st_snap, preview=False)
        with mutate_state(tref) as st:
            require_active_task(st)
            st["alloc"] = st_snap["alloc"]
            record_history(st, "task.setup", f"port={info['port']}")
    lines = [
        f"Setup for `{tref.task_id}` ({'preview' if args.preview else 'applied'}):",
        f"  command: {info['setup_command'] or '(none)'}",
        f"  port: {info['port'] or '(none)'}",
        f"  data_dir: {info['data_dir'] or '(none)'}",
    ]
    return _emit(info, as_json=args.json, lines=lines)


def cmd_task_path(args: Any) -> int:
    from runweld.state.store import infer_task_from_cwd

    if not args.id and not getattr(args, "project", None):
        inferred = infer_task_from_cwd()
        if inferred is not None:
            target = (inferred.task_dir / "artifacts" / args.area) if args.area else inferred.task_dir
            print(target)
            return 0
        base = state_dir()
        target = base / args.area if args.area else base
        print(target)
        return 0

    if args.id and not args.area and not getattr(args, "project", None) and not getattr(args, "factory", None):
        inferred = infer_task_from_cwd()
        if inferred is not None and "/" not in args.id and db.get_task(inferred.project.id, args.id) is None:
            print(inferred.task_dir / "artifacts" / args.id)
            return 0

    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    target = (tref.task_dir / "artifacts" / args.area) if args.area else tref.task_dir
    print(target)
    return 0


def cmd_task_close(args: Any, *, outcome_kind: str) -> int:
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    by = require_single_line(args.by, "--by")
    reason = require_nonempty(args.reason, "--reason")
    stopped = stop_supervised(tref)
    if stopped["still_alive"]:
        raise RunweldError("stop-unconfirmed", "could not confirm that the task's execution stopped")

    from runweld.workflow.finish import close_task_early

    payload = close_task_early(tref, outcome_kind=outcome_kind, by=by, reason=reason)
    fr = payload.get("final_report") if isinstance(payload.get("final_report"), dict) else {}
    if fr.get("status") == "pending" and fr.get("generation_id"):
        from runweld.engine.supervisor import wake_final_report_daemon

        wake_final_report_daemon(tref, generation_id=str(fr["generation_id"]))
    outcome = payload["outcome"]
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Task `{tref.task_id}` marked `{outcome_kind}` at stage `{outcome['stage']}`.",
            f"Report: {payload['report']}",
        ],
    )


# ---------------------------------------------------------------------------
# update, task config, task executors
# ---------------------------------------------------------------------------

def cmd_update(args: Any) -> int:
    install_sh = package_repo_root() / "install.sh"
    if not install_sh.is_file():
        raise RunweldError("missing-installer", f"{install_sh} not found")

    no_restart = bool(getattr(args, "no_restart", False))
    ui_was_running = False
    ui_port: int | None = None
    exec_daemon_was_running = False
    if not no_restart:
        try:
            from runweld.ui.daemon import daemon_status as ui_daemon_status

            st = ui_daemon_status()
            if st.get("running"):
                ui_was_running = True
                ui_port = int(st["port"]) if st.get("port") else None
        except (OSError, RunweldError, ValueError):
            ui_was_running = False
        try:
            from runweld.engine.supervisor import daemon_status as exec_daemon_status

            exec_daemon_was_running = bool(exec_daemon_status().get("running"))
        except (OSError, RunweldError, ValueError):
            exec_daemon_was_running = False

    managed_skills: list[str] = []
    try:
        from runweld.cli.commands.skills import list_installed_managed_targets

        managed_skills = list_installed_managed_targets()
    except (OSError, RunweldError, ValueError):
        managed_skills = []

    prefix_arg = getattr(args, "prefix", None)
    cmd = ["bash", str(install_sh)]
    if prefix_arg:
        cmd.extend(["--prefix", str(prefix_arg)])
    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        return proc.returncode

    prefix_dir = Path(prefix_arg).expanduser().resolve() if prefix_arg else (Path.home() / ".local")
    launcher = prefix_dir / "bin" / "runweld"
    exe = str(launcher) if launcher.is_file() else (shutil.which("runweld") or str(launcher))

    if managed_skills:
        skills_cmd = [exe, "skills", "install"]
        for target in managed_skills:
            skills_cmd.extend(["--target", target])
        sproc = subprocess.run(skills_cmd, check=False)
        if sproc.returncode != 0:
            return sproc.returncode

    if ui_was_running and not no_restart:
        from runweld.ui.daemon import stop_daemon as stop_ui_daemon

        stop_ui_daemon()
        restart_cmd = [exe, "ui", "start"]
        if ui_port:
            restart_cmd.extend(["--port", str(ui_port)])
        rproc = subprocess.run(restart_cmd, check=False)
        if rproc.returncode != 0:
            return rproc.returncode

    if exec_daemon_was_running and not no_restart:
        from runweld.engine.supervisor import stop_daemon as stop_exec_daemon

        stopped = stop_exec_daemon()
        if isinstance(stopped, dict) and stopped.get("running"):
            raise RunweldError(
                "daemon-stop-failed",
                "The running execution daemon did not stop during `runweld update`",
                "run `runweld daemon stop` and then `runweld daemon start` manually",
            )
        dproc = subprocess.run([exe, "daemon", "start"], check=False)
        if dproc.returncode != 0:
            return dproc.returncode

    return 0


def _resolve_optional_task_or_project(args: Any) -> tuple[dict[str, Any], str, bool]:
    tref = None
    if args.id:
        tref = resolve_task_ref(
            factory_name=getattr(args, "factory", None),
            project_slug=getattr(args, "project", None),
            task_id=args.id,
        )
    elif not getattr(args, "factory", None) and not getattr(args, "project", None):
        tref = infer_task_from_cwd()

    if tref is not None:
        st = load_state(tref)
        cfg, source, drifted = effective_task_run(tref.task_dir, st)
        return cfg, source, drifted

    pref = resolve_project_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        required=True,
    )
    assert pref is not None
    cfg = require_registered(pref)
    return cfg, str(pref.config_path), False


def cmd_task_config(args: Any) -> int:
    cfg, source, drifted = _resolve_optional_task_or_project(args)

    executors = cfg.get("executors") or {}
    if "tiers" not in cfg and is_legacy_executors(executors) and any(
        tag in source for tag in ("(approved)", "(completed)", "(cancelled)", "(merged)")
    ):
        problems: list[str] = []
    else:
        problems = validate_run_executors(cfg)
    if (cfg.get("finish") or {}).get("how") not in FINISH_MODES:
        problems.append("invalid finish.how")
    assignments = task_tier_assignments(cfg)
    payload = {"source": source, "drifted": drifted, "config": cfg}
    if assignments:
        payload["assignments"] = assignments
    if args.action == "check":
        if problems:
            raise RunweldError(
                "bad-run-config",
                "; ".join(problems),
                "fix config via `runweld project onboard` or edit `<task>/run.toml`",
            )
        msg = f"Run config OK ({source})"
        if drifted:
            msg += " — warning: run.toml modified since plan approval; rerun `runweld plan review` to re-approve"
        return _emit(
            {"ok": True, **payload},
            as_json=args.json,
            lines=[msg],
        )
    lines = [f"Run config ({source}):"]
    if assignments:
        lines.extend(f"  {format_tier_assignment(row)}" for row in assignments)
    else:
        if isinstance(executors.get(DEFAULT_EXECUTOR_KEY), dict) and executors[DEFAULT_EXECUTOR_KEY]:
            lines.append(f"  executors.default: {_fmt_executor(executors[DEFAULT_EXECUTOR_KEY])}")
        for role in NAMED_AGENT_ROLES:
            if role in executors and isinstance(executors[role], dict) and executors[role]:
                lines.append(f"  executors.{role}: {_fmt_executor(resolve_role_executor(cfg, role))}")
    lines.extend([
        f"  checks.phase: {cfg.get('checks', {}).get('phase', [])}",
        f"  checks.full: {cfg.get('checks', {}).get('full', [])}",
        f"  checks.required: {cfg.get('checks', {}).get('required', [])}",
        f"  finish: {cfg.get('finish', {})}",
        f"  runtime: {cfg.get('runtime', {})}",
    ])
    if drifted:
        lines.append("  warning: run.toml modified since plan approval; rerun `runweld plan review` & `plan approve` to apply changes")
    return _emit(
        payload,
        as_json=args.json,
        lines=lines,
    )


def cmd_task_config_reset(args: Any) -> int:
    tref = resolve_task_ref(factory_name=args.factory, project_slug=args.project, task_id=args.id)
    with mutate_state(tref) as st:
        require_draft_run(st)
        cfg, _ = read_task_run_toml(tref.task_dir, fallback=st.get("run"))
        if "tiers" not in cfg:
            raise RunweldError("not-tiered", "role reset requires a tiered draft task")
        removed = args.role in cfg["executors"]
        if removed:
            del cfg["executors"][args.role]
            write_task_run_toml(tref.task_dir, cfg)
            st["run"] = cfg
            record_history(st, "task.config.reset", f"role={args.role}")
    message = f"`{args.role}` inherits its tier on `{tref.task_id}`"
    return _emit(
        {"id": tref.task_id, "role": args.role, "reset": removed, "assignments": task_tier_assignments(cfg)},
        as_json=args.json,
        lines=[message],
    )


def cmd_task_executors(args: Any) -> int:
    cfg, source, drifted = _resolve_optional_task_or_project(args)
    executors = cfg["executors"]

    resolved_roles = {role: resolve_role_executor(cfg, role) for role in NAMED_AGENT_ROLES}
    assignments = task_tier_assignments(cfg)
    lines = [f"Executors ({source}):"]
    if cfg.get("profile"):
        lines.append(f"  profile: {cfg['profile']}")
    if assignments:
        lines.extend(f"  {format_tier_assignment(row)}" for row in assignments)
    else:
        default_ec = executors.get(DEFAULT_EXECUTOR_KEY)
        if isinstance(default_ec, dict) and default_ec:
            lines.append(f"  default: {_fmt_executor(default_ec)}")
        elif is_legacy_executors(executors):
            lines.append("  default: (legacy frozen snapshot)")
        for role in NAMED_AGENT_ROLES:
            suffix = " (override)" if (role in executors and isinstance(default_ec, dict) and default_ec) else ""
            lines.append(f"  {role}: {_fmt_executor(resolved_roles[role])}{suffix}")
    if drifted:
        lines.append("  warning: run.toml modified since plan approval; re-approve plan to apply")
    return _emit(
        {
            "source": source,
            "drifted": drifted,
            "profile": cfg.get("profile"),
            "executors": executors,
            "roles": resolved_roles,
            **({"tiers": cfg["tiers"], "assignments": assignments} if assignments else {}),
        },
        as_json=args.json,
        lines=lines,
    )
