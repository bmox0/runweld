"""v9 CLI handlers for `runweld factory` and `runweld project` commands."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

from runweld import __version__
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
from runweld.factory.models import FactoryRef, ProjectRef, validate_slug
from runweld.git_ops.verify import git_remote_url, project_root, require_project_root
from runweld.state import db
from runweld.state.schema import (
    EXECUTOR_ROLES,
    FINISH_MODES,
    SCHEMA_VERSION,
    require_nonempty,
    require_single_line,
    validate_executors,
)
from runweld.state.store import resolve_project_ref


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


def _discover_checks(checkout: Path) -> dict[str, list[str]]:
    phase: list[str] = []
    full: list[str] = []
    if (checkout / "scripts" / "check").is_file():
        phase.append("scripts/check")
        full.append("scripts/check")
    if (checkout / "scripts" / "test").is_file():
        full.append("scripts/test")
    return {"phase": phase, "full": full, "required": list(full)}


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


def _extract_executors(args: Any, prev: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    prev_map = prev or {}
    out: dict[str, dict[str, Any]] = {}
    for role in EXECUTOR_ROLES:
        p = prev_map.get(role) if isinstance(prev_map.get(role), dict) else {}
        prov = getattr(args, f"{role}_provider", None) or p.get("provider")
        model = getattr(args, f"{role}_model", None) or p.get("model")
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
        elif p.get("effort"):
            entry["effort"] = p["effort"]
        if entry:
            out[role] = entry
    return out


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


def cmd_factory_init(args: Any) -> int:
    name = validate_slug(args.name, "factory")
    if getattr(args, "path", None):
        root = Path(args.path).expanduser().resolve()
    else:
        froot, _ = db.get_factories_root()
        root = (froot / name).resolve()
    fref = FactoryRef(name=name, root=root)

    existing_cfg = read_factory_config(fref, required=False) or {}
    executors = _extract_executors(args, existing_cfg.get("executors"))
    cleanup = existing_cfg.get("cleanup") or {"retention_days": DEFAULT_RETENTION_DAYS}

    cfg: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "name": name,
        "executors": executors,
        "cleanup": cleanup,
    }
    if existing_cfg.get("profiles"):
        cfg["profiles"] = existing_cfg["profiles"]
    if existing_cfg.get("default_profile"):
        cfg["default_profile"] = existing_cfg["default_profile"]
    if existing_cfg.get("pipeline"):
        cfg["pipeline"] = existing_cfg["pipeline"]
    cfg_path = write_factory_config(fref, cfg)
    registered = db.register_factory(name, root)

    payload = {
        "name": registered.name,
        "path": str(registered.root),
        "config": str(cfg_path),
        "settings": cfg,
    }
    lines = [
        f"Initialized factory `{registered.name}` at {registered.root}",
        f"  config:   {cfg_path}",
        f"  projects: {registered.projects_dir}",
        f"  shared:   {registered.shared_dir}",
    ]
    if executors.get("primary") and executors.get("secondary"):
        lines.append(
            f"  defaults: primary={_fmt_executor(executors['primary'])} · secondary={_fmt_executor(executors['secondary'])}"
        )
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
        pnames = ", ".join(
            f"{k}*" if k == cfg.get("default_profile") else k
            for k in sorted(cfg["profiles"])
        )
        lines.append(f"Profiles:{' '}{pnames}")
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
    discovered = _discover_checks(checkout)

    temp_ref = ProjectRef(id=existing_link.id if existing_link else 0, factory=fref, slug=slug, checkout=checkout, remote_url=remote)
    fcfg = read_factory_config(fref, required=True)
    assert fcfg is not None
    existing_pcfg = read_project_file(temp_ref, required=False) or {}

    base_factory_execs = dict(fcfg.get("executors") or {})
    active_profile = existing_pcfg.get("profile") or fcfg.get("default_profile")
    if active_profile:
        try:
            _, prof_execs = factory_config.resolve_profile_executors(fcfg, active_profile)
            base_factory_execs = {**base_factory_execs, **prof_execs}
        except RunweldError:
            pass

    if args.check:
        merged_execs = {**base_factory_execs, **(existing_pcfg.get("executors") or {})}
        pending: list[str] = []
        if existing_link is None:
            pending.append("local checkout link")
        if not temp_ref.config_path.is_file():
            pending.append(f"projects/{slug}/project.toml")
        pending.extend(validate_executors(merged_execs))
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
        }
        lines = [
            f"Project:  {fref.name}/{slug}",
            f"Checkout: {checkout}",
            f"Config:   {temp_ref.config_path}",
            f"Status:   {'onboarded' if not pending else 'needs onboarding'}",
        ]
        if pending:
            lines.append("Pending:  " + ", ".join(pending))
        return _emit(payload, as_json=args.json, lines=lines)

    explicit_execs = _extract_executors(args, existing_pcfg.get("executors"))
    # Merge with factory defaults to validate completeness
    merged_execs: dict[str, Any] = {}
    for role in EXECUTOR_ROLES:
        base_r = base_factory_execs.get(role) or {}
        over_r = explicit_execs.get(role) or {}
        comb = {**base_r, **over_r}
        if comb:
            merged_execs[role] = comb
    problems = validate_executors(merged_execs)
    if problems:
        raise RunweldError(
            "incomplete-executors",
            "; ".join(problems),
            "set default executors in `factory.toml` or pass --primary-provider/--primary-model/--secondary-provider/--secondary-model",
        )

    prev_checks = existing_pcfg.get("checks") or {}
    phase_checks = args.phase_check if args.phase_check is not None else prev_checks.get("phase", discovered["phase"])
    full_checks = args.full_check if args.full_check is not None else prev_checks.get("full", discovered["full"])
    if args.no_required_checks:
        req_checks: list[str] = []
    elif args.required_check is not None:
        req_checks = list(args.required_check)
    else:
        req_checks = prev_checks.get("required", list(full_checks))

    prev_rt = existing_pcfg.get("runtime") or {}
    runtime = {
        "setup": "" if args.no_setup else (args.setup if args.setup is not None else prev_rt.get("setup", "")),
        "port": args.port if args.port is not None else bool(prev_rt.get("port", False)),
        "data_dir": args.data_dir if args.data_dir is not None else bool(prev_rt.get("data_dir", False)),
        "dev": args.dev if args.dev is not None else prev_rt.get("dev", ""),
        "url": args.url if args.url is not None else prev_rt.get("url", ""),
    }

    prev_fin = existing_pcfg.get("finish") or {}
    how = args.finish_how or prev_fin.get("how", "ff-only")
    if how not in FINISH_MODES:
        raise RunweldError("bad-finish-mode", f"invalid --finish-how {how!r}")
    finish = {
        "how": how,
        "target": args.finish_target or prev_fin.get("target", "main"),
        "delete_backups": args.delete_backups if args.delete_backups is not None else bool(prev_fin.get("delete_backups", True)),
        "delete_branch": args.delete_branch if args.delete_branch is not None else bool(prev_fin.get("delete_branch", True)),
    }

    pcfg: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "slug": slug,
        "remote": remote or existing_pcfg.get("remote", ""),
        **({"profile": existing_pcfg["profile"]} if existing_pcfg.get("profile") else {}),
        "executors": explicit_execs,
        "checks": {
            "phase": list(phase_checks),
            "full": list(full_checks),
            "required": list(req_checks),
            **({"build": args.build} if args.build else ({"build": prev_checks["build"]} if prev_checks.get("build") else {})),
        },
        "runtime": runtime,
        "finish": finish,
    }

    pref = db.register_project(fref.name, slug, checkout, remote_url=pcfg["remote"])
    cfg_path = write_project_file(pref, pcfg)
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
    }
    return _emit(
        payload,
        as_json=args.json,
        lines=[
            f"Onboarded {pref.key} (Runweld {__version__}, zero files written to target repo)",
            f"  checkout:  {checkout}",
            f"  config:    {cfg_path}",
            f"  primary:   {_fmt_executor(effective['executors']['primary'])}",
            f"  secondary: {_fmt_executor(effective['executors']['secondary'])}",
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


def cmd_project_show(args: Any) -> int:
    pref = resolve_project_ref(factory_name=args.factory, project_slug=args.slug, required=True)
    assert pref is not None
    effective = load_effective_project_config(pref, required=False)
    knowledge = load_project_knowledge(pref)
    payload = {
        "key": pref.key,
        "factory": pref.factory.name,
        "slug": pref.slug,
        "checkout": str(pref.checkout),
        "remote": pref.remote_url,
        "config_path": str(pref.config_path),
        "settings": effective,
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
        lines.append(f"Primary:  {_fmt_executor(effective['executors']['primary'])}")
        lines.append(f"Secondary:{' '}{_fmt_executor(effective['executors']['secondary'])}")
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
