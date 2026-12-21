"""CLI handlers for `runweld factory` and `runweld project` commands."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

from runweld import __version__
from runweld.cli.commands.base import apply_role_executor_flags
from runweld.core.schema import format_tier_assignment, task_tier_assignments, validate_run_executors
from runweld.errors import RunweldError
from runweld.factory import config as factory_config
from runweld.factory.config import (
    DEFAULT_RETENTION_DAYS,
    append_lesson,
    ensure_local_secrets_file,
    list_factory_project_configs,
    load_effective_project_config,
    load_project_knowledge,
    read_factory_config,
    read_project_file,
    write_factory_config,
    write_project_file,
)
from runweld.factory.detect import audit_project_checks, check_audit_lines, detect_repo_facts, ensure_agents_symlink
from runweld.factory.models import FactoryRef, ProjectRef, validate_slug
from runweld.git_ops.verify import git_remote_url, project_root, require_project_root
from runweld.state import db
from runweld.state.schema import (
    FINISH_MODES,
    NAMED_AGENT_ROLES,
    SCHEMA_VERSION,
    WORKSPACE_MODES,
    require_nonempty,
    require_single_line,
    validate_env_files,
    validate_workspace_mode,
)
from runweld.state.store import resolve_project_ref


def _emit(payload: dict[str, Any] | list[Any], *, as_json: bool, lines: list[str]) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for line in lines:
            print(line)
    return 0


def _fmt_executor_lines(cfg: dict[str, Any], *, prefix: str = "  ") -> list[str]:
    assignments = task_tier_assignments(cfg)
    if not assignments:
        return [f"{prefix}Executor profile selection pending"]
    return [f"{prefix}{format_tier_assignment(row)}" for row in assignments]


def _default_slug_for_checkout(checkout: Path) -> str:
    raw = checkout.name.lower()
    cleaned = "".join(ch if (ch.isalnum() or ch == "-") else "-" for ch in raw).strip("-")
    while "--" in cleaned:
        cleaned = cleaned.replace("--", "-")
    return validate_slug(cleaned or "project", "project")


def _resolve_target_factory(factory_name: str | None) -> FactoryRef:
    if factory_name:
        f = db.get_factory(factory_name)
        if f is None:
            raise RunweldError(
                "no-factory",
                f"factory {factory_name!r} is not registered",
                f"run `runweld factory init {factory_name} <path>` or `runweld factory list`",
            )
        return f
    all_factories = db.list_factories()
    if len(all_factories) == 1:
        return all_factories[0]
    if not all_factories:
        raise RunweldError(
            "no-factories",
            "no Runweld factories are registered on this machine",
            "run `runweld factory init <name>` or `runweld factory clone <name> <git-url>` first",
        )
    names = ", ".join(f.name for f in all_factories)
    raise RunweldError(
        "ambiguous-factory",
        f"multiple factories are registered ({names}); specify which one to use",
        "pass `--factory <name>`",
    )


# ---------------------------------------------------------------------------
# factory {root|init|clone|add|list|show|remove}
# ---------------------------------------------------------------------------

def cmd_factory_root(args: Any) -> int:
    if getattr(args, "reset", False):
        updated = db.set_factories_root(None)
        froot, source = db.get_factories_root()
        payload = {
            "factories_root": str(froot),
            "source": source,
            "reset": True,
            "configured": str(updated),
        }
        lines = [f"Reset factories root to default: {froot} ({source})"]
        return _emit(payload, as_json=args.json, lines=lines)
    if getattr(args, "path", None):
        updated = db.set_factories_root(Path(args.path))
        froot, source = db.get_factories_root()
        payload = {
            "factories_root": str(froot),
            "source": source,
            "configured": str(updated),
        }
        lines = [f"Set factories root: {updated}"]
        if source == "env":
            lines.append(f"Note: $RUNWELD_FACTORIES_DIR overrides this setting ({froot}).")
        return _emit(payload, as_json=args.json, lines=lines)
    froot, source = db.get_factories_root()
    payload = {
        "factories_root": str(froot),
        "source": source,
        "exists": froot.is_dir(),
    }
    return _emit(payload, as_json=args.json, lines=[f"Factories root: {froot} ({source})"])


def _init_factory_git(root: Path, *, remote: str | None = None) -> dict[str, Any]:
    """Initialize a Git repo inside a factory directory, optionally setting `origin` and making an initial commit."""
    if not (root / ".git").exists():
        proc = subprocess.run(
            ["git", "init", "-b", "main"],
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if proc.returncode != 0:
            proc = subprocess.run(
                ["git", "init"],
                cwd=str(root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip() or f"git init exited {proc.returncode}"
                raise RunweldError("git-init-failed", f"failed to initialize Git in {root}: {detail}")

    remote_url: str | None = None
    if remote:
        remote_url = require_single_line(require_nonempty(remote, "--remote"), "--remote")
        check = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        cmd = ["git", "remote", "set-url", "origin", remote_url] if check.returncode == 0 else ["git", "remote", "add", "origin", remote_url]
        rproc = subprocess.run(cmd, cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if rproc.returncode != 0:
            detail = (rproc.stderr or rproc.stdout or "").strip() or f"git remote exited {rproc.returncode}"
            raise RunweldError("git-remote-failed", f"failed to configure Git remote `origin`: {detail}")

    subprocess.run(["git", "add", "-A"], cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    has_head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=str(root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True).returncode == 0
    committed = False
    if not has_head:
        cproc = subprocess.run(
            ["git", "commit", "-m", "chore: initialize Runweld factory"],
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        committed = cproc.returncode == 0
    return {"initialized": True, "committed": committed, "remote": remote_url}


def cmd_factory_init(args: Any) -> int:
    name = validate_slug(args.name, "factory")
    if getattr(args, "path", None):
        root = Path(args.path).expanduser().resolve()
    else:
        froot, _ = db.get_factories_root()
        root = (froot / name).resolve()
    fref = FactoryRef(name=name, root=root)

    existing_cfg = read_factory_config(fref, required=False) or {}
    cleanup = existing_cfg.get("cleanup") or {"retention_days": DEFAULT_RETENTION_DAYS}

    cfg: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "cleanup": cleanup,
    }
    if existing_cfg.get("profiles"):
        cfg["profiles"] = existing_cfg["profiles"]
    if existing_cfg.get("pipeline"):
        cfg["pipeline"] = existing_cfg["pipeline"]
    if existing_cfg.get("inbox"):
        cfg["inbox"] = existing_cfg["inbox"]
    cfg_path = write_factory_config(fref, cfg)

    remote_arg = getattr(args, "remote", None)
    git_flag = bool(getattr(args, "git", False)) or bool(remote_arg and str(remote_arg).strip())
    git_info: dict[str, Any] | None = None
    if git_flag:
        git_info = _init_factory_git(root, remote=str(remote_arg).strip() if remote_arg else None)

    registered = db.register_factory(name, root)

    payload: dict[str, Any] = {
        "name": registered.name,
        "path": str(registered.root),
        "config": str(cfg_path),
        "settings": cfg,
    }
    if git_info is not None:
        payload["git"] = git_info
    lines = [
        f"Initialized factory `{registered.name}` at {registered.root}",
        f"  config:   {cfg_path}",
        f"  projects: {registered.projects_dir}",
        f"  shared:   {registered.shared_dir}",
    ]
    if git_info is not None:
        r_note = f" (origin={git_info['remote']})" if git_info.get("remote") else ""
        lines.append(f"  git:      initialized{r_note}")
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_factory_clone(args: Any) -> int:
    name = validate_slug(args.name, "factory")
    url = require_single_line(require_nonempty(args.url, "url"), "url")
    if db.get_factory(name) is not None:
        raise RunweldError(
            "factory-exists",
            f"factory {name!r} is already registered",
            f"use a different name or run `runweld factory remove {name}` first",
        )
    if getattr(args, "path", None):
        target = Path(args.path).expanduser().resolve()
    else:
        froot, _ = db.get_factories_root()
        target = (froot / name).resolve()

    existed_before = target.exists()
    if existed_before:
        if target.is_dir() and any(target.iterdir()):
            if (target / "factory.toml").is_file():
                raise RunweldError(
                    "factory-dir-exists",
                    f"directory {target} already contains a factory.toml",
                    f"register the existing checkout with `runweld factory add {name} {target}`",
                )
            raise RunweldError(
                "factory-dir-not-empty",
                f"target directory {target} already exists and is not empty",
                "choose an empty destination path or remove the existing directory",
            )
        if not target.is_dir():
            raise RunweldError(
                "bad-factory-path",
                f"target path {target} exists and is not a directory",
                "choose a directory path under your factories root",
            )

    target.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "clone"]
    branch = getattr(args, "branch", None)
    if branch:
        cmd.extend(["--branch", require_single_line(branch, "--branch")])
    cmd.extend([url, str(target)])
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        if not existed_before and target.exists():
            shutil.rmtree(target, ignore_errors=True)
        detail = (proc.stderr or proc.stdout or "").strip() or f"git clone exited {proc.returncode}"
        raise RunweldError("git-clone-failed", f"failed to clone factory {name!r}: {detail}", "check the Git URL, credentials, and branch")

    fref = FactoryRef(name=name, root=target)
    try:
        cfg = read_factory_config(fref, required=True)
    except RunweldError:
        if not existed_before and target.exists():
            shutil.rmtree(target, ignore_errors=True)
        raise RunweldError(
            "missing-factory-config",
            f"cloned repository from {url!r} does not contain factory.toml",
            f"clone a Runweld factory repo or initialize a new one with `runweld factory init {name}`",
        ) from None

    registered = db.register_factory(name, target)
    defined = list_factory_project_configs(registered)
    defined_summary = [
        {"slug": d.get("slug", ""), "remote": d.get("remote", "")}
        for d in defined
        if d.get("slug")
    ]
    payload = {
        "name": registered.name,
        "path": str(registered.root),
        "url": url,
        "config": str(registered.config_path),
        "settings": cfg,
        "defined_projects": defined_summary,
    }
    lines = [
        f"Cloned and registered factory `{registered.name}` -> {registered.root}",
        f"  config:  {registered.config_path}",
    ]
    if defined_summary:
        lines.append("  defined: " + ", ".join(p["slug"] for p in defined_summary))
        lines.append(f"  next:    cd <repo-checkout> && runweld project link --factory {registered.name}")
    else:
        lines.append(f"  next:    cd <repo-checkout> && runweld project onboard --factory {registered.name}")
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_factory_add(args: Any) -> int:
    name = validate_slug(args.name, "factory")
    root = Path(args.path).expanduser().resolve()
    if not root.is_dir():
        raise RunweldError("missing-factory-dir", f"directory {root} does not exist", f"clone the factory repo or run `runweld factory init {name} {root}`")
    fref = FactoryRef(name=name, root=root)
    cfg = read_factory_config(fref, required=True)
    registered = db.register_factory(name, root)
    payload = {"name": registered.name, "path": str(registered.root), "config": str(registered.config_path), "settings": cfg}
    return _emit(
        payload,
        as_json=args.json,
        lines=[f"Registered factory `{registered.name}` -> {registered.root}"],
    )


def cmd_factory_list(args: Any) -> int:
    factories = db.list_factories()
    rows = []
    for f in factories:
        linked = db.list_projects(factory_name=f.name)
        known = list_factory_project_configs(f)
        rows.append(
            {
                "name": f.name,
                "path": str(f.root),
                "exists": f.root.is_dir(),
                "linked_projects": len(linked),
                "defined_projects": len(known),
            }
        )
    lines = [
        f"{r['name']:<16} linked={r['linked_projects']} defined={r['defined_projects']}  {r['path']}"
        + ("" if r["exists"] else " [MISSING]")
        for r in rows
    ]
    if not lines:
        lines = ["No factories registered. Run `runweld factory init <name>` or `runweld factory clone <name> <git-url>`."]
    return _emit(rows, as_json=args.json, lines=lines)


def cmd_factory_show(args: Any) -> int:
    fref = _resolve_target_factory(args.name)
    cfg = read_factory_config(fref, required=False)
    linked = db.list_projects(factory_name=fref.name)
    defined = list_factory_project_configs(fref)
    payload = {
        "name": fref.name,
        "path": str(fref.root),
        "config": cfg,
        "shared_lessons": str(fref.shared_lessons_path) if fref.shared_lessons_path.is_file() else None,
        "linked_projects": [{"slug": p.slug, "checkout": str(p.checkout), "remote": p.remote_url} for p in linked],
        "defined_projects": [d["slug"] for d in defined],
    }
    lines = [
        f"Factory: {fref.name}",
        f"Path:    {fref.root}",
        f"Linked:  {len(linked)} project(s)",
        f"Defined: {', '.join(d['slug'] for d in defined) or '(none)'}",
    ]
    if cfg and cfg.get("profiles"):
        pnames = ", ".join(sorted(cfg["profiles"]))
        lines.append(f"Profiles: {pnames}")
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_factory_remove(args: Any) -> int:
    removed = db.remove_factory(args.name, force=bool(args.force))
    if not removed:
        raise RunweldError("no-factory", f"factory {args.name!r} is not registered", "run `runweld factory list`")
    payload = {"name": args.name, "removed": True}
    return _emit(
        payload,
        as_json=args.json,
        lines=[f"Unregistered factory `{args.name}` (repository files on disk were not deleted)."],
    )


# ---------------------------------------------------------------------------
# project {onboard|link|unlink|list|show|secrets|lesson}
# ---------------------------------------------------------------------------

def cmd_project_onboard(args: Any) -> int:
    checkout = require_project_root()
    existing_link = db.get_project_by_checkout(checkout)
    fref = existing_link.factory if (existing_link and not args.factory) else _resolve_target_factory(args.factory)
    slug = validate_slug(args.slug, "project") if args.slug else (existing_link.slug if existing_link else _default_slug_for_checkout(checkout))
    remote = git_remote_url(checkout)
    facts = detect_repo_facts(checkout)
    discovered = {"phase": list(facts["phase"]), "full": list(facts["full"]), "required": list(facts["required"])}

    temp_ref = ProjectRef(id=existing_link.id if existing_link else 0, factory=fref, slug=slug, checkout=checkout, remote_url=remote)
    fcfg = read_factory_config(fref, required=True)
    assert fcfg is not None
    existing_pcfg = read_project_file(temp_ref, required=False) or {}

    profile = require_single_line(args.profile, "--profile") if args.profile is not None else existing_pcfg.get("profile")
    profile, tiers = factory_config.resolve_profile_executors(fcfg, profile)
    executor_cfg = {
        **({"profile": profile, "tiers": tiers} if profile else {}),
        "executors": dict(existing_pcfg.get("executors") or {}),
    }
    apply_role_executor_flags(executor_cfg, args)
    problems = validate_run_executors(executor_cfg, allow_pending=True)

    capabilities = dict(existing_pcfg.get("capabilities", {}))
    for item in args.capability or []:
        name, _, instructions = item.partition("=")
        if not name.strip() or not instructions.strip():
            raise RunweldError("bad-project-config", "--capability expects NAME=INSTRUCTIONS with a non-empty name and instructions")
        capabilities[name.strip()] = instructions

    prev_checks = existing_pcfg.get("checks") or {}
    phase_checks = args.phase_check if args.phase_check is not None else prev_checks.get("phase", discovered["phase"])
    full_checks = args.full_check if args.full_check is not None else prev_checks.get("full", discovered["full"])
    if args.no_required_checks:
        req_checks: list[str] = []
    elif args.required_check is not None:
        req_checks = list(args.required_check)
    else:
        req_checks = prev_checks.get("required", [])

    prev_rt = existing_pcfg.get("runtime") or {}
    if getattr(args, "no_env_files", False):
        env_files: list[str] = []
    elif getattr(args, "env_file", None) is not None:
        env_files = validate_env_files(args.env_file)
    else:
        env_files = validate_env_files(prev_rt.get("env_files", facts.get("env_files", [])))
    workspace_mode = (
        validate_workspace_mode(args.workspace)
        if getattr(args, "workspace", None) is not None
        else validate_workspace_mode(prev_rt.get("workspace", "worktree"))
    )
    e2e_val = (
        str(args.e2e).strip()
        if getattr(args, "e2e", None) is not None
        else str(prev_rt.get("e2e") or "").strip()
    )
    runtime = {
        "setup": "" if args.no_setup else (args.setup if args.setup is not None else prev_rt.get("setup", facts.get("setup", ""))),
        "port": args.port if args.port is not None else bool(prev_rt.get("port", False)),
        "data_dir": args.data_dir if args.data_dir is not None else bool(prev_rt.get("data_dir", False)),
        "workspace": workspace_mode,
        "env_files": env_files,
        "dev": args.dev if args.dev is not None else prev_rt.get("dev", facts.get("dev", "")),
        "url": args.url if args.url is not None else prev_rt.get("url", ""),
        **({"e2e": e2e_val} if e2e_val else {}),
    }

    prev_fin = existing_pcfg.get("finish") or {}
    how = args.finish_how or prev_fin.get("how", "ff-only")
    if how not in FINISH_MODES:
        raise RunweldError("bad-finish-mode", f"invalid --finish-how {how!r}")
    finish = {
        "how": how,
        "target": args.finish_target or prev_fin.get("target", facts.get("default_branch", "main")),
        "delete_backups": args.delete_backups if args.delete_backups is not None else bool(prev_fin.get("delete_backups", True)),
        "delete_branch": args.delete_branch if args.delete_branch is not None else bool(prev_fin.get("delete_branch", True)),
    }

    pcfg: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "slug": slug,
        "remote": remote or existing_pcfg.get("remote", ""),
        **({"profile": profile} if profile else {}),
        "executors": executor_cfg["executors"],
        "capabilities": capabilities,
        "checks": {
            "phase": list(phase_checks),
            "full": list(full_checks),
            "required": list(req_checks),
            **({"build": args.build} if args.build else ({"build": prev_checks["build"]} if prev_checks.get("build") else {})),
        },
        "runtime": runtime,
        "finish": finish,
        **({"inbox": existing_pcfg["inbox"]} if existing_pcfg.get("inbox") else {}),
    }

    factory_config._validate_project_checks(pcfg)
    audit = audit_project_checks(checkout, pcfg["checks"], baseline=facts)
    discovered["required"] = [item["command"] for item in audit if item["declared_required"]]
    if not existing_pcfg and args.required_check is None and not args.no_required_checks:
        pcfg["checks"]["required"] = discovered["required"]
        for item in audit:
            if item["declared_required"]:
                item["selected"].append("required")

    if args.check:
        pending: list[str] = []
        if existing_link is None:
            pending.append("local checkout link")
        if not temp_ref.config_path.is_file():
            pending.append(f"projects/{slug}/project.toml")
        if not profile:
            pending.append("executor profile selection")
        pending.extend(problems)
        payload = {
            "factory": fref.name,
            "slug": slug,
            "key": f"{fref.name}/{slug}",
            "checkout": str(checkout),
            "remote": remote,
            "onboarded": len(pending) == 0,
            "pending": pending,
            "config_path": str(temp_ref.config_path),
            "discovered_checks": discovered,
            "settings": {**pcfg, **executor_cfg},
            "check_audit": audit,
        }
        lines = [
            f"Project:  {fref.name}/{slug}",
            f"Checkout: {checkout}",
            f"Config:   {temp_ref.config_path}",
            f"Status:   {'onboarded' if not pending else 'needs onboarding'}",
        ]
        if pending:
            lines.append("Pending:  " + ", ".join(pending))
        lines.extend(_capability_lines(capabilities))
        lines.extend(check_audit_lines(audit))
        return _emit(payload, as_json=args.json, lines=lines)

    if problems:
        raise RunweldError("incomplete-executors", "; ".join(problems), "check role exceptions and the selected --profile")

    pref = db.register_project(fref.name, slug, checkout, remote_url=pcfg["remote"])
    cfg_path = write_project_file(pref, pcfg)
    ensure_agents_symlink(pref, force=False)
    effective = load_effective_project_config(pref, required=True)
    assert effective is not None

    payload = {
        "key": pref.key,
        "factory": fref.name,
        "slug": slug,
        "checkout": str(checkout),
        "config": str(cfg_path),
        "target_repo_modified": False,
        "settings": effective,
        "discovered_checks": discovered,
        "check_audit": audit,
    }
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Onboarded {pref.key} (CLI {__version__}, zero files written to target repo)",
            f"  checkout:  {checkout}",
            f"  config:    {cfg_path}",
            *_fmt_executor_lines(effective, prefix="  "),
            *_capability_lines(capabilities),
            *check_audit_lines(audit),
        ],
    )


def cmd_project_link(args: Any) -> int:
    checkout = require_project_root()
    remote = git_remote_url(checkout)
    fref = _resolve_target_factory(args.factory)
    defined = list_factory_project_configs(fref)

    slug = args.slug
    if not slug:
        if remote:
            by_remote = [d["slug"] for d in defined if (d.get("remote") or "").strip() == remote]
            if len(by_remote) == 1:
                slug = by_remote[0]
        if not slug:
            candidate = _default_slug_for_checkout(checkout)
            if any(d["slug"] == candidate for d in defined):
                slug = candidate
    if not slug:
        raise RunweldError(
            "project-not-found-in-factory",
            f"could not auto-match {checkout} to any `project.toml` in factory `{fref.name}`",
            f"pass `--slug <slug>` or run `runweld project onboard --factory {fref.name}`",
        )
    slug = validate_slug(slug, "project")
    cfg_path = fref.projects_dir / slug / "project.toml"
    if not cfg_path.is_file():
        raise RunweldError(
            "missing-project-config",
            f"{cfg_path} does not exist in factory `{fref.name}`",
            f"run `runweld project onboard --factory {fref.name} --slug {slug}` to create it",
        )
    pref = db.register_project(fref.name, slug, checkout, remote_url=remote)
    if pref.agents_path.is_symlink() or not pref.agents_path.exists():
        ensure_agents_symlink(pref, force=False)
    effective = load_effective_project_config(pref, required=True)
    payload = {"key": pref.key, "checkout": str(checkout), "config": str(cfg_path), "settings": effective}
    return _emit(
        payload,
        as_json=args.json,
        lines=[f"Linked {checkout} -> {pref.key} ({cfg_path})"],
    )


def cmd_project_unlink(args: Any) -> int:
    pref = resolve_project_ref(factory_name=args.factory, project_slug=args.slug, required=True)
    assert pref is not None
    db.unlink_project(pref.id)
    payload = {"key": pref.key, "checkout": str(pref.checkout), "unlinked": True}
    return _emit(
        payload,
        as_json=args.json,
        lines=[f"Unlinked {pref.key} ({pref.checkout}); factory config files were not deleted."],
    )


def cmd_project_list(args: Any) -> int:
    projects = db.list_projects(factory_name=args.factory)
    rows = []
    for p in projects:
        tasks = db.list_tasks(project_id=p.id)
        active = sum(1 for _t, s in tasks if s.get("status") == "active")
        rows.append(
            {
                "key": p.key,
                "factory": p.factory.name,
                "slug": p.slug,
                "checkout": str(p.checkout),
                "checkout_exists": p.checkout.is_dir(),
                "config_exists": p.config_path.is_file(),
                "active_tasks": active,
                "total_tasks": len(tasks),
            }
        )
    lines = [
        f"{r['key']:<28} active={r['active_tasks']}  {r['checkout']}"
        + ("" if r["checkout_exists"] else " [MISSING]")
        for r in rows
    ]
    if not lines:
        lines = ["No linked projects. Run `runweld project onboard` inside a Git repository."]
    return _emit(rows, as_json=args.json, lines=lines)


def _capability_lines(capabilities: dict[str, str]) -> list[str]:
    return ["Available project capabilities", *(f"  {name} = {instructions}" for name, instructions in capabilities.items())] if capabilities else []


def cmd_project_show(args: Any) -> int:
    pref = resolve_project_ref(factory_name=args.factory, project_slug=args.slug, required=True)
    assert pref is not None
    effective = load_effective_project_config(pref, required=False)
    knowledge = load_project_knowledge(pref)
    audit = audit_project_checks(pref.checkout, (effective or {}).get("checks", {}))
    payload = {
        "key": pref.key,
        "factory": pref.factory.name,
        "slug": pref.slug,
        "checkout": str(pref.checkout),
        "remote": pref.remote_url,
        "config_path": str(pref.config_path),
        "settings": effective,
        "check_audit": audit,
        "knowledge": {
            "agents_path": knowledge["agents_path"],
            "lessons_path": knowledge["lessons_path"],
            "shared_lessons_path": knowledge["shared_lessons_path"],
            "local_secrets_path": knowledge["local_secrets_path"],
            "local_secret_env_keys": knowledge["local_secret_env_keys"],
            "local_secret_account_keys": knowledge["local_secret_account_keys"],
        },
    }
    lines = [
        f"Project:  {pref.key}",
        f"Checkout: {pref.checkout}",
        f"Config:   {pref.config_path}",
        f"AGENTS:   {knowledge['agents_path'] or '(none)'}",
        f"Lessons:  {knowledge['lessons_path'] or '(none)'}",
        f"Secrets:  {knowledge['local_secrets_path'] or '(not created)'}",
    ]
    if effective:
        if effective.get("profile"):
            lines.append(f"Profile:  {effective['profile']}")
        problems = validate_run_executors(effective, allow_pending=True)
        lines.extend(problems or _fmt_executor_lines(effective, prefix=""))
        lines.extend(_capability_lines(effective["capabilities"]))
    lines.extend(check_audit_lines(audit))
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_project_secrets(args: Any) -> int:
    pref = resolve_project_ref(factory_name=args.factory, project_slug=args.slug, required=True)
    assert pref is not None
    if args.init:
        path = ensure_local_secrets_file(pref)
    else:
        path = pref.local_secrets_path
    kn = load_project_knowledge(pref)
    payload = {
        "project": pref.key,
        "path": str(path),
        "exists": path.is_file(),
        "env_keys": kn["local_secret_env_keys"],
        "account_keys": kn["local_secret_account_keys"],
    }
    lines = [
        f"Local secrets for {pref.key} (never committed): {path}",
        f"  exists:   {path.is_file()}",
        f"  env keys: {', '.join(kn['local_secret_env_keys']) or '(none)'}",
        f"  accounts: {', '.join(kn['local_secret_account_keys']) or '(none)'}",
    ]
    if not path.is_file():
        lines.append("Run with `--init` to create a 0600 template file.")
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_project_lesson_add(args: Any) -> int:
    text = require_nonempty(args.text, "--text")
    role = require_single_line(args.role or "all", "--role")
    if args.shared:
        if args.slug or project_root() is not None:
            pref = resolve_project_ref(factory_name=args.factory, project_slug=args.slug, required=False)
            fref = pref.factory if pref else _resolve_target_factory(args.factory)
        else:
            fref = _resolve_target_factory(args.factory)
        path = append_lesson(fref.shared_lessons_path, text=text, role=role)
        scope = f"{fref.name} (shared)"
    else:
        pref = resolve_project_ref(factory_name=args.factory, project_slug=args.slug, required=True)
        assert pref is not None
        path = append_lesson(pref.lessons_path, text=text, role=role)
        scope = pref.key
    payload = {"scope": scope, "role": role, "text": text, "path": str(path)}
    return _emit(payload, as_json=args.json, lines=[f"Recorded lesson for {scope} ({role}) -> {path}"])


def cmd_project_lesson_list(args: Any) -> int:
    pref = resolve_project_ref(factory_name=args.factory, project_slug=args.slug, required=True)
    assert pref is not None
    kn = load_project_knowledge(pref)
    payload = {
        "project": pref.key,
        "lessons_path": kn["lessons_path"],
        "lessons": kn["lessons_md"] or "",
        "shared_lessons_path": kn["shared_lessons_path"],
        "shared_lessons": kn["shared_lessons_md"] or "",
    }
    lines: list[str] = []
    if kn["shared_lessons_md"]:
        lines.append(f"=== Shared lessons ({kn['shared_lessons_path']}) ===")
        lines.append(kn["shared_lessons_md"])
    if kn["lessons_md"]:
        lines.append(f"=== Project lessons ({kn['lessons_path']}) ===")
        lines.append(kn["lessons_md"])
    if not lines:
        lines = [f"No lessons recorded yet for {pref.key}."]
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_project_schema(args: Any) -> int:
    """Emit the authoritative configuration schema, env vars, inheritance, and field semantics."""
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "runweld_version": __version__,
        "inheritance": [
            "1. <factory>/factory.toml: [profiles.<name>.primary], [profiles.<name>.secondary], [pipeline], [cleanup]",
            "2. <factory>/projects/<slug>/project.toml: project overrides for [executors.*], profile, [capabilities], [checks], [runtime], [finish]",
            "3. <task>/run.toml: per-task copy generated by `runweld task start` (editable until `runweld plan approve` freezes it into SQLite)",
        ],
        "files": {
            "factory.toml": {
                "location": "<factories_root>/<factory>/factory.toml",
                "fields": {
                    "schema_version": "integer (9)",
                    "name": "lowercase factory slug",
                    "profiles.<name>.primary": "{provider, model, effort?} for Planner, Judge and Reviewer Full",
                    "profiles.<name>.secondary": "{provider, model, effort?} for the remaining assignments",
                    "pipeline.max_auto_rounds": "integer >= 0 (default 1); cap on automatic judge-requested fix rounds",
                    "cleanup.retention_days": "integer >= 0 (default 30); ephemeral artifact retention",
                },
            },
            "run.toml": {
                "location": "<task>/run.toml",
                "fields": {
                    "requirements": "name to non-empty instructions for dependencies selected or added for this task",
                    "checks.phases": "phase ID to list of phase-local check commands",
                    "checks.rationale": "phase ID to explanation for custom local checks and touched dependencies",
                    'verification."<case-id>"': {
                        "setup": "non-empty setup instructions including test data",
                        "action": "non-empty action instructions",
                        "expected": "non-empty description of the expected effect",
                        "cleanup": "non-empty cleanup instructions",
                        "interactions": "ordered list of interaction instructions",
                        "needs": "list of task requirement names",
                        "mocks": "list of permitted mocks",
                    },
                },
            },
            "project.toml": {
                "location": "<factories_root>/<factory>/projects/<slug>/project.toml",
                "cli_command": "runweld project onboard",
                "fields": {
                    "profile": "optional profile name from factory.toml",
                    "executors.<role>": f"optional explicit role exceptions ({', '.join(NAMED_AGENT_ROLES)})",
                },
                "sections": {
                    "capabilities": {
                        "type": "table of non-empty name to non-empty instruction strings",
                        "flag": "--capability NAME=INSTRUCTIONS (repeatable)",
                        "semantics": "Optional project recipes. A draft selects what it needs under [requirements].",
                    },
                    "checks": {
                        "phase": {
                            "type": "list[str]",
                            "flag": "--phase-check CMD (repeatable)",
                            "semantics": "Candidate commands from which to select scoped checks for individual build phases.",
                        },
                        "full": {
                            "type": "list[str]",
                            "flag": "--full-check CMD (repeatable)",
                            "semantics": "Full verification commands run automatically by the Engine during Stage 5 (`review`).",
                        },
                        "required": {
                            "type": "list[str]",
                            "flag": "--required-check CMD (repeatable) | --no-required-checks",
                            "semantics": "Subset of commands that MUST exit 0 on current HEAD before Stage 6 (`judge`) can pass.",
                        },
                        "build": {
                            "type": "str (optional)",
                            "flag": "--build CMD",
                            "semantics": "Informational build command surfaced to agents and the dashboard. NOT executed automatically as a review gate unless also listed in `checks.full` / `checks.required`.",
                        },
                    },
                    "runtime": {
                        "setup": {
                            "type": "str",
                            "flag": "--setup CMD | --no-setup",
                            "semantics": "Command run once when initializing a task worktree (`runweld task setup`). On macOS APFS, matching JS lockfiles automatically CoW-clone (`cp -cR`) all `node_modules` dirs from the source checkout and skip pure JS installs (`npm`/`pnpm`/`yarn`/`bun install`).",
                        },
                        "port": {
                            "type": "bool (default false)",
                            "flag": "--port | --no-port",
                            "semantics": "Allocate a unique loopback TCP port per task and inject it as `RUNWELD_PORT`.",
                        },
                        "data_dir": {
                            "type": "bool (default false)",
                            "flag": "--data-dir | --no-data-dir",
                            "semantics": "Allocate an isolated per-task directory `<task_dir>/data` and inject it as `RUNWELD_DATA_DIR`.",
                        },
                        "workspace": {
                            "type": f"enum ({'|'.join(WORKSPACE_MODES)}, default 'worktree')",
                            "flag": "--workspace MODE",
                            "semantics": "`worktree` creates an isolated Git worktree under `$RUNWELD_STATE_DIR/trees/`; `branch` works in-place on a task branch.",
                        },
                        "env_files": {
                            "type": "list[str] (repo-relative paths, no '..' or leading '/')",
                            "flag": "--env-file PATH (repeatable) | --no-env-files",
                            "semantics": "Untracked env files (e.g. `.env`, `.env.local`) copied directly from the source checkout into each isolated task worktree during worktree setup.",
                        },
                        "dev": {
                            "type": "str (optional)",
                            "flag": "--dev CMD",
                            "semantics": "Isolated dev server or app launch command (e.g. Electron with `--user-data-dir=\"${RUNWELD_DATA_DIR:?}\" --remote-debugging-port=\"${RUNWELD_PORT:?}\"`). Passed to verifier/agent briefs.",
                        },
                        "url": {
                            "type": "str (optional)",
                            "flag": "--url URL",
                            "semantics": "App URL when serving HTTP (may reference `${RUNWELD_PORT}`; leave empty for non-HTTP/Electron apps).",
                        },
                        "e2e": {
                            "type": "str (optional)",
                            "flag": "--e2e CMD",
                            "semantics": "E2E/UI verification command or procedure propagated from `project.toml` -> `<task>/run.toml` -> Verifier brief (e.g. `runweld review verify browser attach \"${RUNWELD_PORT:?}\"`).",
                        },
                    },
                    "finish": {
                        "how": {
                            "type": f"enum ({'|'.join(FINISH_MODES)}, default 'ff-only')",
                            "flag": "--finish-how MODE",
                            "semantics": "Integration strategy applied by `runweld finish apply` after Human Gate acceptance.",
                        },
                        "target": {
                            "type": "str (default 'main')",
                            "flag": "--finish-target BRANCH",
                            "semantics": "Target integration branch.",
                        },
                        "delete_backups": {
                            "type": "bool (default true)",
                            "flag": "--delete-backups | --no-delete-backups",
                            "semantics": "Delete `runweld/backup/*` branches after merge cleanup.",
                        },
                        "delete_branch": {
                            "type": "bool (default true)",
                            "flag": "--delete-branch | --no-delete-branch",
                            "semantics": "Delete merged `runweld/<task_id>` branch after cleanup.",
                        },
                    },
                },
            },
            "knowledge_and_secrets": {
                "AGENTS.md": "<factory>/projects/<slug>/AGENTS.md — symlinked to <repo>/AGENTS.md when present in target repo.",
                "knowledge.md": "<factory>/projects/<slug>/knowledge.md — discovered architecture, doc pointers, and verification gotchas not in AGENTS.md.",
                "lessons.md": "<factory>/projects/<slug>/lessons.md & <factory>/shared/lessons.md — institutional lessons appended via `runweld project lesson add`.",
                "local_secrets": "$RUNWELD_STATE_DIR/local/<factory>/<slug>.toml (0600, never committed). Empty values are ignored and never override outer `os.environ`. Values are never exposed to `runweld ui`.",
            },
        },
        "env_vars": {
            "RUNWELD_PORT": "Allocated loopback TCP port when `runtime.port = true` (empty string otherwise).",
            "RUNWELD_DATA_DIR": "Isolated per-task data directory `<task_dir>/data` when `runtime.data_dir = true` (empty string otherwise).",
            "RUNWELD_TASK_PATH": "Absolute path to `<task_dir>` (`run.toml`, `spec.md`, `plan.md`, `artifacts/`, `logs/`).",
            "RUNWELD_WORKTREE": "Absolute path to the task Git worktree.",
            "RUNWELD_PROJECT_KEY": "Canonical `<factory>/<slug>` key.",
            "RUNWELD_TASK_ID": "Task slug (injected in agent attempts).",
            "RUNWELD_SOURCE_CHECKOUT": "Original repository checkout path (injected in `runtime.setup`).",
            "RUNWELD_FACTORY_PATH": "Factory root directory path (injected in `runtime.setup`).",
        },
        "browser_driver": {
            "command": "runweld review verify browser",
            "help": "runweld review verify browser help",
            "web_app": (
                'runweld review verify browser up "http://127.0.0.1:${RUNWELD_PORT:?}" && '
                'runweld review verify browser wait "main" && '
                "runweld review verify browser shot web && runweld review verify browser down"
            ),
            "electron_cdp": (
                'runweld review verify browser attach "${RUNWELD_PORT:?}" && '
                'runweld review verify browser pages && runweld review verify browser wait "#app" && '
                "runweld review verify browser shot electron && runweld review verify browser down"
            ),
            "note": "Always prefer Runweld's built-in `runweld review verify browser` driver over external `tab` binaries.",
        },
    }
    lines = [
        f"Runweld Project Configuration Schema {SCHEMA_VERSION} (CLI {__version__})",
        "",
        "Inheritance: factory.toml -> project.toml -> <task>/run.toml (frozen on `plan approve`)",
        "",
        "[capabilities]",
        "  NAME      (--capability NAME=INSTRUCTIONS) optional recipes selected in task [requirements]",
        "",
        "[checks]",
        "  phase     (--phase-check)     candidate checks for individual build phases",
        "  full      (--full-check)      full review commands run automatically by Engine",
        "  required  (--required-check)  mandatory exit-0 gates before judge pass",
        "  build     (--build)           informational build command (add to full/required to gate review)",
        "",
        "[runtime]",
        "  setup     (--setup|--no-setup)      worktree setup (APFS CoW clones node_modules when lockfiles match)",
        "  port      (--port|--no-port)        allocates loopback port -> RUNWELD_PORT",
        "  data_dir  (--data-dir|--no-data-dir) allocates <task>/data -> RUNWELD_DATA_DIR",
        f"  workspace (--workspace)             {'|'.join(WORKSPACE_MODES)} (default: worktree)",
        "  env_files (--env-file|--no-env-files) untracked repo-relative files copied into worktrees",
        "  dev       (--dev)                   isolated dev server / Electron launch command",
        "  url       (--url)                   HTTP URL (leave empty for non-HTTP / Electron apps)",
        "  e2e       (--e2e)                   E2E command propagated to run.toml & Verifier brief",
        "",
        "[finish]",
        f"  how            (--finish-how)       {'|'.join(FINISH_MODES)} (default: ff-only)",
        "  target         (--finish-target)    target branch (default: main)",
        "  delete_backups (--delete-backups)   delete backup branches after merge",
        "  delete_branch  (--delete-branch)    delete merged task branch after cleanup",
        "",
        "Task draft tables",
        "  [requirements]        selected dependency names and instructions",
        '  [checks.phases]       phase IDs such as "1" mapped to command lists',
        '  [checks.rationale]    phase IDs mapped to scope and dependency explanations',
        '  [verification."N"]   setup, action, expected, cleanup, interactions, needs, mocks for Done case N',
        "",
        "Injected env vars: RUNWELD_PORT, RUNWELD_DATA_DIR, RUNWELD_TASK_PATH, RUNWELD_WORKTREE,",
        "                   RUNWELD_PROJECT_KEY, RUNWELD_TASK_ID, RUNWELD_SOURCE_CHECKOUT, RUNWELD_FACTORY_PATH",
        "Built-in browser/Electron CDP driver: `runweld review verify browser help` (attach <port>, up <url>, pages, wait, shot, down)",
        "Tip: pass `--json` for full machine-readable schema.",
    ]
    return _emit(payload, as_json=args.json, lines=lines)


def cmd_project_validate(args: Any) -> int:
    """Validate effective project configuration, knowledge links, env_files, and runtime semantics."""
    pref = resolve_project_ref(factory_name=args.factory, project_slug=args.slug, required=True)
    assert pref is not None
    errors: list[str] = []
    warnings: list[str] = []

    if not pref.checkout.is_dir():
        errors.append(f"linked checkout directory does not exist: {pref.checkout}")
    if not pref.config_path.is_file():
        errors.append(f"missing project.toml: {pref.config_path}")

    effective: dict[str, Any] | None = None
    try:
        effective = load_effective_project_config(pref, required=True)
    except RunweldError as exc:
        errors.append(f"{exc.code}: {exc.message}")

    kn = load_project_knowledge(pref)
    if pref.agents_path.is_symlink() and not pref.agents_path.exists():
        errors.append(f"broken AGENTS.md symlink: {pref.agents_path} -> {kn.get('agents_target')}")
    elif kn.get("repo_agents_exists") and not kn.get("agents_symlink"):
        warnings.append(
            f"{pref.agents_path} is not a symlink to {pref.checkout / 'AGENTS.md'} (a symlink avoids stale copies)"
        )
    if not kn.get("knowledge_path"):
        warnings.append(f"optional {pref.knowledge_path} not created yet (useful for architecture & verification gotchas)")

    if effective is not None:
        errors.extend(validate_run_executors(effective, allow_pending=True))

        checks = effective.get("checks") or {}
        if not checks.get("phase") and not checks.get("full") and not checks.get("required"):
            warnings.append("no checks configured under [checks] (phase/full/required are all empty)")
        if checks.get("build") and checks["build"] not in (checks.get("full") or []) and checks["build"] not in (checks.get("required") or []):
            warnings.append(
                "[checks].build is informational only; add it to [checks].full / [checks].required if review must run it"
            )

        rt = effective.get("runtime") or {}
        try:
            validate_workspace_mode(rt.get("workspace"))
        except RunweldError as exc:
            errors.append(exc.message)
        try:
            env_files = validate_env_files(rt.get("env_files") or [])
        except RunweldError as exc:
            errors.append(exc.message)
            env_files = []
        for rel in env_files:
            if pref.checkout.is_dir() and not (pref.checkout / rel).exists():
                warnings.append(f"[runtime].env_files entry {rel!r} does not exist in {pref.checkout}")
        dev_cmd = str(rt.get("dev") or "")
        e2e_cmd = str(rt.get("e2e") or "")
        if ("RUNWELD_PORT" in dev_cmd or "RUNWELD_PORT" in e2e_cmd) and not rt.get("port"):
            errors.append("command references RUNWELD_PORT but [runtime].port is false")
        if ("RUNWELD_DATA_DIR" in dev_cmd or "RUNWELD_DATA_DIR" in e2e_cmd) and not rt.get("data_dir"):
            errors.append("command references RUNWELD_DATA_DIR but [runtime].data_dir is false")

        fin = effective.get("finish") or {}
        if fin.get("how") not in FINISH_MODES:
            errors.append(f"invalid [finish].how {fin.get('how')!r}")
        if not str(fin.get("target") or "").strip():
            errors.append("missing [finish].target branch")

    audit = audit_project_checks(pref.checkout, (effective or {}).get("checks", {}))
    ok = len(errors) == 0
    payload = {
        "ok": ok,
        "project": pref.key,
        "checkout": str(pref.checkout),
        "config_path": str(pref.config_path),
        "errors": errors,
        "warnings": warnings,
        "effective": effective,
        "check_audit": audit,
    }
    lines = [
        f"Validation {'PASSED' if ok else 'FAILED'} for {pref.key} ({pref.config_path})",
        *(f"  ERROR: {e}" for e in errors),
        *(f"  WARN:  {w}" for w in warnings),
    ]
    if ok and not warnings:
        lines.append("  All checks, runtime settings, env_files, and knowledge links look clean.")
    lines.extend(_capability_lines((effective or {}).get("capabilities", {})))
    lines.extend(check_audit_lines(audit))
    _emit(payload, as_json=args.json, lines=lines)
    return 0 if ok else 1
