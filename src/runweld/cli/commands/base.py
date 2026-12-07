"""Base command handlers: task, admin (Runweld v9 Global Factory)."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

from runweld import __version__
from runweld.engine.machine import (
    herdr_handoff_commands,
    record_history,
    require_active_task,
    require_registered,
)
from runweld.errors import RunweldError
from runweld.factory.config import load_project_knowledge
from runweld.factory.models import state_dir
from runweld.git_ops.verify import has_head_commit, resolve_commit
from runweld.git_ops.worktree import create_task_worktree, run_task_setup
from runweld.guides.loader import package_repo_root
from runweld.state import db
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
    TASK_RUN_FILENAME,
    atomic_write_text,
    effective_task_run,
    list_project_tasks,
    load_state,
    mutate_state,
    resolve_project_ref,
    resolve_task_ref,
    task_worktree_path,
    write_task_run_toml,
)


def _emit(payload: dict[str, Any] | list[Any], *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


def _fmt_executor(ec: dict[str, Any]) -> str:
    parts = [ec["provider"], ec["model"]]
    if ec.get("effort"):
        parts.append(ec["effort"])
    return " / ".join(parts)


# ---------------------------------------------------------------------------
# task {start|list|status|setup|path|handoff|complete|cancel}
# ---------------------------------------------------------------------------

def cmd_task_start(args: Any) -> int:
    pref = resolve_project_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        required=True,
    )
    assert pref is not None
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
    run_cfg["route"] = dict(route)

    branch, tree, managed_files = create_task_worktree(pref, task_id, base_sha)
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
        route=route,
    )
    state["alloc"]["managed_files"] = managed_files
    db.insert_task(pref, task_id=task_id, folder=folder, task_dir=task_dir, worktree=tree, state=state)

    payload = {
        "project": pref.key,
        "id": task_id,
        "folder": folder,
        "task_dir": str(task_dir),
        "run_file": str(run_file),
        "worktree": str(tree),
        "branch": branch,
        "base": base_sha,
        "stage": state["stage"],
        "bug": state["bug"],
        "managed_files": managed_files,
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
            f"  executors: primary={_fmt_executor(run_cfg['executors']['primary'])} · secondary={_fmt_executor(run_cfg['executors']['secondary'])}",
            f"Next: run `runweld next {task_id}`",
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
    rows: list[dict[str, Any]] = []
    for tref, st in items:
        if not args.all and st.get("status") in ("completed", "cancelled", "merged") and not (st.get("finish") or {}).get("cleanup_pending"):
            continue
        rows.append(
            {
                "project": tref.project.key,
                "id": tref.task_id,
                "status": st["status"],
                "stage": st["stage"],
                "bug": st["bug"],
                "branch": st["branch"],
                "worktree": str(task_worktree_path(tref, st)),
                "goal": st["goal"],
            }
        )
    if pref is None:
        lines = [f"{r['project']:<24} {r['id']:<20} {r['status']:<10} stage={r['stage']:<12} branch={r['branch']}" for r in rows]
    else:
        lines = [f"{r['id']:<24} {r['status']:<10} stage={r['stage']:<12} branch={r['branch']}" for r in rows]
    if not lines:
        lines = ["No active tasks. Start one with `runweld task start <id> --goal \"...\"`."]
    return _emit(rows, as_json=args.json, lines=lines)


def cmd_task_status(args: Any) -> int:
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    st = load_state(tref)
    tree = task_worktree_path(tref, st)
    lines = [
        f"Task: {tref.task_id} ({'bug' if st['bug'] else 'feature'}) · Project: {tref.project.key}",
        f"Status: {st['status']} · Stage: {st['stage']}",
        f"Goal: {st['goal']}",
        f"Branch: {st['branch']} (base {st['base'][:12]})",
        f"Worktree: {tree}",
        f"Task dir: {tref.task_dir}",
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
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    require_registered(tref.project)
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
    if not args.id and not getattr(args, "project", None):
        from runweld.state.store import infer_task_from_cwd

        inferred = infer_task_from_cwd()
        if inferred is not None:
            target = (inferred.task_dir / "artifacts" / args.area) if args.area else inferred.task_dir
            print(target)
            return 0
        base = state_dir()
        target = base / args.area if args.area else base
        print(target)
        return 0
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    target = (tref.task_dir / "artifacts" / args.area) if args.area else tref.task_dir
    print(target)
    return 0


def cmd_task_handoff(args: Any) -> int:
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    require_registered(tref.project)
    tid = tref.task_id
    tdir = tref.task_dir
    recording = any(
        [
            args.kind,
            args.workspace,
            args.pane,
            args.agent,
            args.note,
            getattr(args, "by", None),
            getattr(args, "words", None),
            getattr(args, "force", False),
        ]
    )

    if not recording:
        st = load_state(tref)
        require_active_task(st)
        run_cfg, _src, _drifted = effective_task_run(tdir, st)
        tree = task_worktree_path(tref, st)
        prim = _fmt_executor(run_cfg["executors"]["primary"])
        sec = _fmt_executor(run_cfg["executors"]["secondary"])
        herdr_ws = os.environ.get("HERDR_WORKSPACE_ID") or "$HERDR_WORKSPACE_ID"
        brief_path = tdir / "briefs" / "build-handoff.md"
        cmds = herdr_handoff_commands(tid, tree, brief_path, herdr_ws, run_cfg["executors"]["primary"])
        payload = {
            "project": tref.project.key,
            "task_id": tid,
            "stage": st["stage"],
            "worktree": str(tree),
            "branch": st["branch"],
            "run_file": str(tdir / TASK_RUN_FILENAME),
            "executors": run_cfg["executors"],
            "build_handoff": st.get("build_handoff"),
            "herdr_create_command": cmds["tab_create"],
            "record_command": cmds["record"],
            "herdr_agent_start_command": cmds["agent_start"],
            "herdr_agent_prompt_command": cmds["agent_prompt"],
            "resume_command": f"runweld next {tid}",
        }
        lines = [
            f"Handoff coordinates for `{tid}` ({tref.project.key}, stage: {st['stage']})",
            f"  worktree:     {tree} (branch {st['branch']})",
            f"  run file:     {tdir / TASK_RUN_FILENAME}",
            f"  primary:      {prim} (coordinator, first review, judge)",
            f"  secondary:    {sec} (implementer, fixes, verify, re-review)",
            f"  1. herdr tab: {cmds['tab_create']}",
            f"  2. record:    {cmds['record']}",
            f"  3. start:     {cmds['agent_start']}",
            f"  4. prompt:    {cmds['agent_prompt']}",
            f"  resume:       cd {tree} && runweld next {tid}",
        ]
        if st.get("build_handoff"):
            bh = st["build_handoff"]
            lines.append(
                f"  recorded:     kind={bh['kind']} workspace={bh.get('workspace') or '-'} pane={bh.get('pane') or '-'} agent={bh.get('agent') or '-'}"
            )
        return _emit(payload, as_json=args.json, lines=lines)

    kind = args.kind or ("herdr" if (args.workspace or args.pane) else None)
    if not kind:
        raise RunweldError(
            "missing-handoff-kind",
            "pass `--kind herdr|native|manual|local` when recording a build handoff",
            f"example: `runweld task handoff {tid} --kind herdr --workspace <WS> --pane <PANE>`",
        )
    workspace = require_single_line(args.workspace, "--workspace") if args.workspace else None
    pane = require_single_line(args.pane, "--pane") if args.pane else None
    agent = require_single_line(args.agent, "--agent") if args.agent else None
    note = require_nonempty(args.note, "--note") if args.note else None
    approved_by = require_single_line(args.by, "--by") if getattr(args, "by", None) else None
    approval_words = require_nonempty(args.words, "--words") if getattr(args, "words", None) else None
    herdr_ws = os.environ.get("HERDR_WORKSPACE_ID")
    force = bool(getattr(args, "force", False))

    if kind == "herdr":
        if not workspace or not pane:
            raise RunweldError(
                "incomplete-herdr-handoff",
                "`--kind herdr` requires both `--workspace ID` and `--pane ID`",
                "create a new tab with `herdr tab create ...` and pass its returned workspace and pane IDs",
            )
        cur_pane = os.environ.get("HERDR_PANE_ID")
        if cur_pane and pane == cur_pane:
            raise RunweldError(
                "same-herdr-pane",
                f"--pane `{pane}` is the current orchestrator pane (`HERDR_PANE_ID={cur_pane}`)",
                "open a fresh herdr tab for build, or obtain explicit human approval for `--kind local --by <Human> --words <Approval> --note \"...\"`",
            )
    elif kind == "local":
        if not approved_by or not approval_words:
            raise RunweldError(
                "local-approval-required",
                "`--kind local` requires explicit human approval (`--by <Human>` and `--words <Approval>`)",
                "open a fresh build tab (`herdr tab create ...`) instead, or ask the human before passing `--by` and `--words`",
            )
        if not note:
            raise RunweldError(
                "missing-local-note",
                "`--kind local` requires `--note TEXT` explaining why build stays in the current session",
                "pass `--note \"user requested same-session build\"` alongside `--by` and `--words`",
            )
    elif herdr_ws:
        if not approved_by or not approval_words:
            raise RunweldError(
                "herdr-override-approval-required",
                f"`--kind {kind}` inside herdr workspace `{herdr_ws}` requires explicit human approval (`--by <Human>` and `--words <Approval>`)",
                "open a fresh herdr build tab (`herdr tab create ...`) and record `--kind herdr`, or ask the human before overriding with `--by`, `--words`, and `--note`",
            )
        if not note:
            raise RunweldError(
                "missing-override-note",
                f"`--kind {kind}` inside herdr workspace `{herdr_ws}` requires `--note TEXT` explaining why a separate herdr tab is not used",
                "pass `--note \"<reason>\"` alongside `--by` and `--words`",
            )

    kn = load_project_knowledge(tref.project)
    with mutate_state(tref) as st:
        require_active_task(st)
        prev = st.get("build_handoff")
        if prev:
            same_herdr_target = (
                prev.get("kind") == "herdr"
                and kind == "herdr"
                and prev.get("workspace") == workspace
                and prev.get("pane") == pane
            )
            if not same_herdr_target and not force:
                raise RunweldError(
                    "handoff-exists",
                    f"build handoff is already recorded for `{tid}` (kind={prev.get('kind')}, pane={prev.get('pane') or '-'})",
                    f"pass `--force` only to replace a dead/closed build session (or pass the same `--workspace` and `--pane` to update `--agent`/`--note`)",
                )
            if same_herdr_target:
                agent = agent or prev.get("agent")
                note = note or prev.get("note")
        run_cfg, _src, _drifted = effective_task_run(tdir, st)
        tree = task_worktree_path(tref, st)
        handoff = {
            "kind": kind,
            "workspace": workspace,
            "pane": pane,
            "agent": agent,
            "note": note,
            "approved_by": approved_by,
            "approval_words": approval_words,
            "orchestrator_pane": os.environ.get("HERDR_PANE_ID"),
            "executors": run_cfg["executors"],
            "at": utc_now(),
        }
        st["build_handoff"] = handoff
        prim = _fmt_executor(run_cfg["executors"]["primary"])
        sec = _fmt_executor(run_cfg["executors"]["secondary"])
        brief_path = tdir / "briefs" / "build-handoff.md"
        brief_lines = [
            f"# Build Session Handoff — Task `{tid}` (`{tref.project.key}`)",
            "",
            f"- **Goal:** {st['goal']}",
            f"- **Handoff kind:** {kind}" + (f" (workspace `{workspace}`, pane `{pane}`)" if kind == "herdr" else ""),
            *(["- **Target agent/host:** " + agent] if agent else []),
            *(["- **Note:** " + note] if note else []),
            f"- **Worktree:** `{tree}` (branch `{st['branch']}`)",
            f"- **Run config:** `{tdir / TASK_RUN_FILENAME}`",
            f"- **Spec file:** `{tdir / 'spec.md'}`",
            f"- **Plan file:** `{tdir / 'plan.md'}`",
            f"- **Summary file:** `{tdir / 'summary.md'}`",
            *(["- **Project AGENTS.md:** `" + kn["agents_path"] + "`"] if kn["agents_path"] else []),
            *(["- **Project lessons:** `" + kn["lessons_path"] + "`"] if kn["lessons_path"] else []),
            *(["- **Shared lessons:** `" + kn["shared_lessons_path"] + "`"] if kn["shared_lessons_path"] else []),
            "",
            "## Mandatory Executors (from approved run.toml)",
            f"- **Primary (coordinator, first review, judge):** `{prim}`",
            f"- **Secondary (implementer, fixes, verify, re-review):** `{sec}`",
            "- Apply these exact provider/model/effort settings to every dispatch; never silently substitute defaults.",
            "",
            "## Start Commands (run inside the build session)",
            f"1. `cd {tree}`",
            f"2. `runweld build start {tid}`",
            f"3. `runweld next {tid} --details`",
            "",
            "Stop at `human-gate` after publishing the review page and report back to the orchestrator session.",
            "",
        ]
        atomic_write_text(brief_path, "\n".join(brief_lines))
        record_history(st, "task.handoff", f"kind={kind}" + (f" pane={pane}" if pane else ""))

    payload = {"project": tref.project.key, "task_id": tid, "build_handoff": handoff, "brief": str(brief_path)}
    out_lines = [
        f"Recorded `{kind}` build handoff for `{tid}`.",
        f"  brief:     {brief_path}",
        f"  primary:   {prim}",
        f"  secondary: {sec}",
    ]
    if kind == "herdr" and workspace and pane:
        cmds = herdr_handoff_commands(
            tid,
            tree,
            brief_path,
            workspace,
            run_cfg["executors"]["primary"],
            pane=pane,
            agent_name=agent,
        )
        out_lines.extend(
            [
                f"Launch the build coordinator in pane `{pane}` (do NOT run build/review/judge in this tab):",
                f"  start:     {cmds['agent_start']}",
                f"  prompt:    {cmds['agent_prompt']}",
            ]
        )
    else:
        out_lines.append(f"Next in the build session: `cd {tree} && runweld build start {tid} && runweld next {tid}`")
    return _emit(payload, as_json=args.json, lines=out_lines)


def cmd_task_close(args: Any, *, outcome_kind: str) -> int:
    tref = resolve_task_ref(
        factory_name=getattr(args, "factory", None),
        project_slug=getattr(args, "project", None),
        task_id=args.id,
    )
    by = require_single_line(args.by, "--by")
    reason = require_nonempty(args.reason, "--reason")

    with mutate_state(tref) as st:
        if st["status"] == outcome_kind:
            outcome = st["outcome"]
        elif st["status"] != "active":
            raise RunweldError(
                "already-closed",
                f"task `{tref.task_id}` is already `{st['status']}`",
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
        {"project": tref.project.key, "id": tref.task_id, "status": outcome_kind, "outcome": outcome},
        as_json=args.json,
        lines=[f"Task `{tref.task_id}` marked `{outcome_kind}` at stage `{outcome['stage']}`."],
    )


# ---------------------------------------------------------------------------
# admin {update|run|executor}
# ---------------------------------------------------------------------------

def cmd_admin_update(args: Any) -> int:
    install_sh = package_repo_root() / "install.sh"
    if not install_sh.is_file():
        raise RunweldError("missing-installer", f"{install_sh} not found")
    proc = subprocess.run(["bash", str(install_sh)], check=False)
    return proc.returncode


def cmd_admin_run(args: Any) -> int:
    drifted = False
    if args.id:
        tref = resolve_task_ref(
            factory_name=getattr(args, "factory", None),
            project_slug=getattr(args, "project", None),
            task_id=args.id,
        )
        st = load_state(tref)
        cfg, source, drifted = effective_task_run(tref.task_dir, st)
    else:
        pref = resolve_project_ref(
            factory_name=getattr(args, "factory", None),
            project_slug=getattr(args, "project", None),
            required=True,
        )
        assert pref is not None
        cfg = require_registered(pref)
        source = str(pref.config_path)

    problems = validate_executors(cfg.get("executors"))
    if (cfg.get("finish") or {}).get("how") not in FINISH_MODES:
        problems.append("invalid finish.how")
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
        print(msg)
        return 0
    lines = [
        f"Run config ({source}):",
        f"  executors.primary: {_fmt_executor(cfg['executors']['primary'])}",
        f"  executors.secondary: {_fmt_executor(cfg['executors']['secondary'])}",
        f"  checks.phase: {cfg.get('checks', {}).get('phase', [])}",
        f"  checks.full: {cfg.get('checks', {}).get('full', [])}",
        f"  checks.required: {cfg.get('checks', {}).get('required', [])}",
        f"  finish: {cfg.get('finish', {})}",
        f"  runtime: {cfg.get('runtime', {})}",
    ]
    if drifted:
        lines.append("  warning: run.toml modified since plan approval; rerun `runweld plan review` & `plan approve` to apply changes")
    return _emit(
        {"source": source, "drifted": drifted, "config": cfg},
        as_json=args.json,
        lines=lines,
    )


def cmd_admin_executor_show(args: Any) -> int:
    drifted = False
    if args.id:
        tref = resolve_task_ref(
            factory_name=getattr(args, "factory", None),
            project_slug=getattr(args, "project", None),
            task_id=args.id,
        )
        st = load_state(tref)
        cfg, source, drifted = effective_task_run(tref.task_dir, st)
        executors = cfg["executors"]
    else:
        pref = resolve_project_ref(
            factory_name=getattr(args, "factory", None),
            project_slug=getattr(args, "project", None),
            required=True,
        )
        assert pref is not None
        cfg = require_registered(pref)
        executors = cfg["executors"]
        source = str(pref.config_path)

    lines = [f"Executors ({source}):"]
    for role in EXECUTOR_ROLES:
        lines.append(f"  {role}: {_fmt_executor(executors[role])}")
    if drifted:
        lines.append("  warning: run.toml modified since plan approval; re-approve plan to apply")
    return _emit({"source": source, "drifted": drifted, "executors": executors}, as_json=args.json, lines=lines)
