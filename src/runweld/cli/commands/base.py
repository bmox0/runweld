"""Base command handlers: task, update."""

from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

from runweld import __version__
from runweld.core.schema import task_tier_assignments, validate_executor_pair, validate_run_executors
from runweld.engine.machine import (
    record_history,
    require_active_task,
    require_registered,
)
from runweld.engine.status import (
    active_workers_for_task,
    classify_task_status,
    last_worker_result,
    phase_display_status,
    queue_lines,
    resource_counts,
    sanitize_attempts_for_status,
    task_dashboard_url,
    task_runtime_diagnostics,
)
from runweld.engine.supervisor import run_supervised, stop_supervised, wait_for_run
from runweld.errors import RunweldError
from runweld.factory.config import (
    _merge_executors,
    load_effective_project_config,
)
from runweld.factory.detect import audit_project_checks, check_audit_lines
from runweld.factory.models import state_dir
from runweld.git_ops.verify import has_head_commit, resolve_commit
from runweld.guides.loader import package_repo_root
from runweld.state import db
from runweld.state.repos.resource_slots import slot_snapshot
from runweld.state.schema import (
    FINISH_MODES,
    NAMED_AGENT_ROLES,
    derive_task_title,
    effective_task_title,
    initial_task_state,
    require_nonempty,
    require_single_line,
    resolve_role_executor,
    today_utc,
    validate_task_id,
    validate_task_title,
    validate_workspace_mode,
)
from runweld.state.store import (
    effective_task_run,
    executor_selection,
    infer_task_from_cwd,
    list_project_tasks,
    load_state,
    mutate_state,
    read_task_run_toml,
    require_draft_run,
    require_task_workspace,
    resolve_project_ref,
    resolve_task_ref,
    task_worktree_path,
    write_task_run_toml,
)
from runweld.workflow.baseline import evaluate_task_baseline
from runweld.workflow.spec_plan import executor_selection_lines, run_contract_problems
from runweld.workflow.workspace import create_task_workspace, run_task_setup, task_setup_lock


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


def read_tier_flags(args: Any, *, error_code: str) -> dict[str, dict[str, str]] | None:
    pair = {}
    for tier in ("primary", "secondary"):
        entry = {}
        for field in ("provider", "model", "effort"):
            dest = tier if field == "model" else f"{tier}_{field}"
            value = getattr(args, dest, None)
            if value is not None:
                entry[field] = require_single_line(value, "--" + dest.replace("_", "-"))
        if entry:
            pair[tier] = entry
    if not pair:
        return None
    problems = validate_executor_pair(pair)
    if problems:
        raise RunweldError(
            error_code,
            "; ".join(problems),
            "pass --primary MODEL --primary-provider P and --secondary MODEL --secondary-provider P",
        )
    return pair


def apply_role_executor_flags(run_cfg: dict[str, Any], args: Any) -> None:
    executors = run_cfg["executors"]
    overrides = {}
    for role in NAMED_AGENT_ROLES:
        provider = getattr(args, f"{role}_provider", None)
        model = getattr(args, f"{role}_model", None)
        effort = getattr(args, f"{role}_effort", None)
        no_effort = bool(getattr(args, f"no_{role}_effort", False))
        if provider is None and model is None and effort is None and not no_effort:
            continue
        previous = executors.get(role, {})
        override = {}
        if provider is not None:
            provider = require_single_line(provider, f"--{role}-provider")
            scopes = ("full", "delta") if role == "reviewer" else ("full",)
            prior_providers = {
                resolve_role_executor(run_cfg, role, reviewer_scope=scope).get("provider") or previous.get("provider")
                for scope in scopes
            }
            if prior_providers == {provider}:
                executors[role] = {**previous, "provider": provider}
            elif model is None:
                raise RunweldError(
                    "bad-run-config",
                    f"--{role}-provider changes provider without setting model",
                    f"pass --{role}-model",
                )
            override["provider"] = provider
        if model is not None:
            override["model"] = require_single_line(model, f"--{role}-model")
        if effort is not None:
            override["effort"] = require_single_line(effort, f"--{role}-effort")
        elif no_effort or previous.get("effort") is False:
            override["effort"] = False
        overrides[role] = override
    run_cfg["executors"] = _merge_executors(executors, overrides)


# ---------------------------------------------------------------------------
# task {start|list|status|setup|path|config|executors|cancel}
# ---------------------------------------------------------------------------

def cmd_task_start(args: Any) -> int:
    pref = resolve_project_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        required=True,
    )
    assert pref is not None
    profile_override = getattr(args, "profile", None)
    tier_models = read_tier_flags(args, error_code="bad-run-config")
    if profile_override is not None and tier_models is not None:
        raise RunweldError("bad-run-config", "--profile cannot be combined with a one-off executor pair")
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
    raw_title = getattr(args, "title", None)
    title = validate_task_title(raw_title, field="--title") if raw_title is not None else derive_task_title(goal, fallback=task_id)
    base_sha = resolve_commit(pref.checkout, args.base or "HEAD")

    existing = db.get_task(pref.id, task_id)
    if existing is not None:
        raise RunweldError(
            "task-exists",
            f"task `{task_id}` already exists in {pref.key}",
            f"resume it with `runweld next {task_id}` or pick a new id",
        )

    project_run_defaults = {
        "executors": cfg.get("executors", {}),
        "finish": cfg["finish"],
        "runtime": {key: cfg["runtime"][key] for key in ("port", "data_dir")},
    }
    run_cfg = json.loads(json.dumps(cfg))
    project_requirements = {
        "capabilities": run_cfg.pop("capabilities", {}),
        "required": list(run_cfg["checks"]["required"]),
    }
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
    apply_role_executor_flags(run_cfg, args)
    exec_problems = validate_run_executors(run_cfg, allow_pending=True)
    if exec_problems:
        raise RunweldError(
            "bad-run-config",
            "; ".join(exec_problems),
            "choose --profile or a complete one-off pair, and check any role exceptions",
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
        title=title,
        bug=bool(args.bug),
        branch=branch,
        base=base_sha,
        worktree=str(tree),
        run_config=run_cfg,
        workspace=workspace_mode,
        original_branch=original_branch,
    )
    state["alloc"]["managed_files"] = managed_files
    state["project_requirements"] = project_requirements
    state["project_run_defaults"] = project_run_defaults
    tref = db.insert_task(pref, task_id=task_id, folder=folder, task_dir=task_dir, worktree=tree, state=state)
    selection = executor_selection(state, run_cfg)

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
        "title": state["title"],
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
        "executor_selection": selection,
        "assignments": selection["assignments"],
        **({"profile": run_cfg["profile"]} if run_cfg.get("profile") else {}),
        **({"run": run_res} if run_res is not None else {}),
    }
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Started task `{task_id}` in `{pref.key}` ({'bug' if state['bug'] else 'feature'})",
            f"  title: {state['title']}",
            f"  stage: {state['stage']}",
            f"  branch: {branch}",
            f"  worktree: {tree}",
            f"  task dir: {task_dir}",
            f"  run file: {run_file} (editable until `runweld plan approve`)",
            *(["  profile: " + run_cfg["profile"]] if run_cfg.get("profile") else []),
            *executor_selection_lines(selection),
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
    slots = slot_snapshot()
    rows: list[dict[str, Any]] = []
    for tref, st in visible:
        disp = classify_task_status(tref, st, slots=slots)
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
                "queue": disp["queue"],
                "resources": resource_counts(slots),
                "next_action": disp["next_action"],
                "stage": st["stage"],
                "bug": st["bug"],
                "branch": st["branch"],
                "worktree": str(task_worktree_path(tref, st)),
                "title": effective_task_title(st),
                "goal": st["goal"],
                "created_at": created_at,
                "updated_at": updated_at,
                "last_activity_at": last_activity_at,
            }
        )
    lines = []
    for row in rows:
        ident = f"{row['project']:<24} {row['id']:<20}" if pref is None else f"{row['id']:<24}"
        lines.append(f"{ident} {row['state']:<10} stage={row['stage']:<12} branch={row['branch']}")
        lines.extend(f"  {text}" for text in queue_lines(row["queue"], slots))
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
    slots = slot_snapshot()
    disp = classify_task_status(tref, st, attempts=attempts, slots=slots)
    phases = [
        {**phase, "display_status": phase_display_status(phase, disp["queue"])}
        for phase in st["plan"]["phases"]
    ]
    ts = db.task_activity_timestamps([tref.pk]).get(tref.pk, {})
    created_at = ts.get("created_at") or str(st.get("created_at") or "")
    updated_at = ts.get("updated_at") or created_at
    last_activity_at = ts.get("last_activity_at") or updated_at
    dashboard_url = task_dashboard_url(tref)
    active_workers = active_workers_for_task(tref, attempts=attempts)
    tree = task_worktree_path(tref, st)
    task_title = effective_task_title(st)
    lines = [
        f"Task: {tref.task_id} ({'bug' if st['bug'] else 'feature'}) · Project: {tref.project.key}",
        f"Title: {task_title}",
        f"Status: {st['status']} · State: {disp['label']} · Stage: {st['stage']}",
        f"Reason: {disp['reason']}",
        f"Goal: {st['goal']}",
        f"Branch: {st['branch']} (base {st['base'][:12]})",
        f"Worktree: {tree}",
        f"Task dir: {tref.task_dir}",
    ]
    lines.extend(queue_lines(disp["queue"], slots))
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
    baseline_eval: dict[str, Any] | None = None
    if st["plan"].get("baseline") or (st["stage"] in ("plan", "spec") and st["plan"].get("compiled_digest")):
        live_run, _, _ = effective_task_run(tref.task_dir, st)
        baseline_eval = evaluate_task_baseline(st, live_run, probe_tools=False)
        b_steps = baseline_eval.get("steps") or []
        b_counts: list[str] = []
        passed_n = sum(1 for s in b_steps if s.get("status") in ("passed", "not_applicable") and not s.get("stale"))
        failed_n = sum(1 for s in b_steps if s.get("status") in ("failed", "unavailable") and not s.get("accepted") and not s.get("stale"))
        accepted_n = len(baseline_eval.get("accepted_failures") or [])
        stale_n = sum(1 for s in b_steps if s.get("stale"))
        b_counts.append(f"{passed_n}/{len(b_steps)} ok")
        if failed_n:
            b_counts.append(f"{failed_n} failed")
        if accepted_n:
            b_counts.append(f"{accepted_n} accepted")
        if stale_n:
            b_counts.append(f"{stale_n} stale")
        b_base = (baseline_eval.get("base_sha") or st["base"])[:12]
        lines.append(f"Baseline: {baseline_eval['status']} (base {b_base}, {', '.join(b_counts)})")
        for s in b_steps:
            if s.get("log_path"):
                s_tag = "stale" if s.get("stale") else (f"{s['status']} (accepted)" if s.get("accepted") else s["status"])
                lines.append(f"  baseline log [{s_tag}] {s['id']}: {s['log_path']}")
        if baseline_eval.get("accepted_failures"):
            acc_ids = ", ".join(item["step"] for item in baseline_eval["accepted_failures"])
            lines.append(f"  accepted known failures: {acc_ids}")
    if disp.get("next_action"):
        lines.append(f"Next: {disp['next_action']}")
    if st.get("outcome"):
        o = st["outcome"]
        lines.append(f"Outcome: {o['kind']} by {o['by']} — {o['reason']}")
    payload: dict[str, Any] = {
        **st,
        "title": task_title,
        "plan": {**st["plan"], "phases": phases},
        "created_at": created_at,
        "updated_at": updated_at,
        "last_activity_at": last_activity_at,
        "display_status": disp,
        "resources": resource_counts(slots),
        "state": disp["state"],
        "dashboard_url": dashboard_url,
        "active_workers": active_workers,
        "last_worker_result": last_worker_result(tref, attempts),
        **({"baseline": baseline_eval} if baseline_eval is not None else {}),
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
        if phases:
            lines.append("Phases:")
            for ph in phases:
                lines.append(f"  P{ph['n']} [{ph['display_status']}]: {ph['title']}")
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


def cmd_task_title(args: Any) -> int:
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    require_registered(tref)
    new_title = validate_task_title(args.title, field="--title")
    with mutate_state(tref) as st:
        require_active_task(st)
        if st["stage"] not in ("clarify", "prototype", "plan"):
            raise RunweldError(
                "wrong-stage",
                f"task title can only be edited during clarify, prototype, or plan (current stage: `{st['stage']}`)",
                "refine the task title before approving the plan",
            )
        previous_title = effective_task_title(st)
        if st.get("title") != new_title:
            st["title"] = new_title
            record_history(st, "task.title", new_title)
        stage = st["stage"]
        goal = st["goal"]
    payload = {
        "project": tref.project.key,
        "id": tref.task_id,
        "stage": stage,
        "title": new_title,
        "previous_title": previous_title,
        "goal": goal,
    }
    return _emit(
        payload,
        as_json=args.json,
        lines=[f"Updated title for `{tref.task_id}`: {new_title}"],
    )


def cmd_task_setup(args: Any) -> int:
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    require_registered(tref)
    with nullcontext() if args.preview else task_setup_lock(tref):
        st_snap = load_state(tref)
        require_active_task(st_snap)
        run_cfg, _, _ = effective_task_run(tref.task_dir, st_snap)
        info = run_task_setup(tref, st_snap, preview=args.preview, run_cfg=run_cfg)
        if not args.preview:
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


def cmd_task_cancel(args: Any) -> int:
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

    from runweld.workflow.finish import cancel_task

    payload = cancel_task(tref, by=by, reason=reason)
    outcome = payload["outcome"]
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Task `{tref.task_id}` cancelled at stage `{outcome['stage']}`.",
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


def _resolve_optional_task_or_project(args: Any, *, check: bool = False) -> tuple[
    dict[str, Any], str, bool, dict[str, Any] | None, Path, dict[str, Any] | None,
]:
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
        if check and drifted:
            live, _ = read_task_run_toml(tref.task_dir, fallback=st["run"])
            require_task_workspace(st, live)
        selection = executor_selection(st, cfg)
        if selection["state"] == "changed" and selection["assignments"]:
            selection["select_command"] = (
                f"runweld task config select {tref.task_id} -p {tref.project.key} --revision {selection['revision']}"
            )
        return cfg, source, drifted, selection, task_worktree_path(tref, st), st

    pref = resolve_project_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        required=True,
    )
    assert pref is not None
    cfg = require_registered(pref)
    selection = None if validate_run_executors(cfg, allow_pending=True) else executor_selection({"run": cfg}, cfg)
    return cfg, str(pref.config_path), False, selection, pref.checkout, None


def cmd_task_config(args: Any) -> int:
    cfg, source, drifted, selection, checkout, state = _resolve_optional_task_or_project(
        args, check=args.action == "check",
    )
    problems = validate_run_executors(cfg, allow_pending=True)
    if (cfg.get("finish") or {}).get("how") not in FINISH_MODES:
        problems.append("invalid finish.how")
    if args.action == "check" and problems:
        raise RunweldError(
            "bad-run-config",
            "; ".join(problems),
            "fix config via `runweld project onboard` or edit `<task>/run.toml`",
        )
    contract_problems = []
    if state is None:
        project_requirements = {"capabilities": cfg.get("capabilities", {}), "required": cfg["checks"]["required"]}
    else:
        project_requirements = state.get("project_requirements", {})
        plan = state["plan"]
        if state["status"] == "active" and not plan.get("approved"):
            contract_problems = run_contract_problems(checkout, state, cfg, plan if plan.get("compiled_digest") else None)
    if args.action == "check" and contract_problems:
        raise RunweldError(
            "incomplete-run-contract",
            "resolve the run settings:\n  - " + "\n  - ".join(contract_problems),
            "update the task's `run.toml`",
        )
    audit = audit_project_checks(checkout, cfg["checks"])
    payload = {"source": source, "drifted": drifted, "config": cfg, "check_audit": audit,
               "project_requirements": project_requirements, "contract_problems": contract_problems}
    if selection is not None:
        payload["executor_selection"] = selection
        if selection["assignments"]:
            payload["assignments"] = selection["assignments"]
    requirement_lines = [
        f"  Project capabilities = {project_requirements.get('capabilities', {})}",
        f"  Mandatory project checks = {project_requirements.get('required', [])}",
        f"  Selected requirements = {cfg.get('requirements', {})}",
    ]
    if args.action == "check":
        msg = f"Run config OK ({source})"
        if drifted:
            msg += " — warning: run.toml modified since plan approval; rerun `runweld plan review` to re-approve"
        return _emit(
            {"ok": True, **payload},
            as_json=args.json,
            lines=[msg, *requirement_lines, *check_audit_lines(audit)],
        )
    lines = [f"Run config ({source}):"]
    if problems:
        lines.extend(f"  {problem}" for problem in problems)
    elif selection is not None:
        lines.extend(executor_selection_lines(selection))
        if select_command := selection.get("select_command"):
            lines.append(f"  Accept reviewed executors: `{select_command}`")
    lines.extend([
        *requirement_lines,
        *check_audit_lines(audit),
        f"  Phase rationale = {cfg['checks'].get('rationale', {})}",
        f"  Verification = {cfg.get('verification', {})}",
        f"  finish: {cfg.get('finish', {})}",
        f"  runtime: {cfg.get('runtime', {})}",
    ])
    if contract_problems:
        lines.append("Run contract problems:")
        lines.extend(f"  - {problem}" for problem in contract_problems)
    if drifted:
        lines.append("  warning: run.toml modified since plan approval; rerun `runweld plan review` & `plan approve` to apply changes")
    return _emit(
        payload,
        as_json=args.json,
        lines=lines,
    )


def cmd_task_config_select(args: Any) -> int:
    tref = resolve_task_ref(factory_name=args.factory, project_slug=args.project, task_id=args.id)
    with mutate_state(tref) as st:
        require_draft_run(st)
        cfg, _ = read_task_run_toml(tref.task_dir, fallback=st["run"], allow_pending=False)
        selection = executor_selection(st, cfg)
        if args.revision != selection["revision"]:
            raise RunweldError(
                "selection-stale",
                "executor selection changed since review",
                f"run `runweld task config show {tref.task_id} -p {tref.project.key}` and use the current executor revision",
            )
        if selection["state"] == "changed":
            st["run"].pop("profile", None)
            st["run"].update({key: cfg[key] for key in ("profile", "tiers", "executors") if key in cfg})
            record_history(st, "task.config.select", f"revision={selection['revision']}")
        selected = executor_selection(st, cfg)
    return _emit(
        {"id": tref.task_id, "executor_selection": selected},
        as_json=args.json,
        lines=[f"Selected executors for `{tref.task_id}`", *executor_selection_lines(selected)],
    )


def cmd_task_config_reset(args: Any) -> int:
    tref = resolve_task_ref(factory_name=args.factory, project_slug=args.project, task_id=args.id)
    with mutate_state(tref) as st:
        require_draft_run(st)
        cfg, _ = read_task_run_toml(tref.task_dir, fallback=st.get("run"))
        removed = args.role in cfg["executors"]
        if removed:
            del cfg["executors"][args.role]
            write_task_run_toml(tref.task_dir, cfg)
            st["run"]["executors"].pop(args.role, None)
            record_history(st, "task.config.reset", f"role={args.role}")
    message = f"`{args.role}` inherits its tier on `{tref.task_id}`" if cfg.get("tiers") else f"Reset `{args.role}` exception on `{tref.task_id}`"
    return _emit(
        {"id": tref.task_id, "role": args.role, "reset": removed, "assignments": task_tier_assignments(cfg)},
        as_json=args.json,
        lines=[message],
    )


def cmd_task_executors(args: Any) -> int:
    cfg, source, drifted, selection, _, _ = _resolve_optional_task_or_project(args)
    if selection is None:
        raise RunweldError("bad-run-config", "; ".join(validate_run_executors(cfg, allow_pending=True)))
    executors = cfg["executors"]

    resolved_roles = {role: resolve_role_executor(cfg, role) for role in NAMED_AGENT_ROLES}
    assignments = selection["assignments"]
    lines = [f"Executors ({source}):"]
    if cfg.get("profile"):
        lines.append(f"  profile: {cfg['profile']}")
    lines.extend(executor_selection_lines(selection))
    if drifted:
        lines.append("  warning: run.toml modified since plan approval; re-approve plan to apply")
    return _emit(
        {
            "source": source,
            "drifted": drifted,
            "profile": cfg.get("profile"),
            "executors": executors,
            "executor_selection": selection,
            "roles": resolved_roles,
            **({"tiers": cfg["tiers"], "assignments": assignments} if assignments else {}),
        },
        as_json=args.json,
        lines=lines,
    )
