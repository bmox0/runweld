"""Factory & project TOML configuration, merging, lessons, and local secrets."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tomllib
from typing import Any

from runweld.errors import RunweldError
from runweld.factory.models import FactoryRef, ProjectRef, validate_slug
from runweld.state.schema import (
    ALL_EXECUTOR_KEYS,
    FINISH_MODES,
    NAMED_AGENT_ROLES,
    SCHEMA_VERSION,
    utc_now,
    validate_env_files,
    validate_executors,
    validate_workspace_mode,
)

DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_AUTO_ROUNDS = 1


def parse_max_auto_rounds(cfg: dict[str, Any] | None) -> int:
    """Extract and validate `[pipeline].max_auto_rounds`."""
    if not isinstance(cfg, dict):
        return DEFAULT_MAX_AUTO_ROUNDS
    pipeline = cfg.get("pipeline")
    raw: Any = None
    if isinstance(pipeline, dict) and "max_auto_rounds" in pipeline:
        raw = pipeline.get("max_auto_rounds")
    elif pipeline is not None and not isinstance(pipeline, dict):
        raise RunweldError(
            "bad-pipeline-config",
            "[pipeline] must be a TOML table",
            "set `[pipeline]` with `max_auto_rounds = 1` in factory.toml",
        )

    if raw is None:
        return DEFAULT_MAX_AUTO_ROUNDS
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise RunweldError(
            "bad-pipeline-config",
            f"invalid max_auto_rounds {raw!r} (expected integer >= 0)",
            "set `[pipeline].max_auto_rounds` to a non-negative integer",
        )
    return raw


def validate_profiles(profiles: Any) -> dict[str, dict[str, Any]]:
    """Validate and normalize `[profiles.<name>]` executor catalog entries."""
    if profiles is None or profiles == {}:
        return {}
    if not isinstance(profiles, dict):
        raise RunweldError(
            "bad-profile-config",
            "[profiles] must be a TOML table",
            "define named executor profiles under `[profiles.<name>.primary]` and `[profiles.<name>.secondary]`",
        )
    normalized: dict[str, dict[str, Any]] = {}
    for name, exec_cfg in profiles.items():
        if not isinstance(name, str):
            raise RunweldError(
                "bad-profile",
                f"invalid profile {name!r} (expected lowercase slug string)",
                "use a lowercase slug like `codex` or `claude-pro` for profile",
            )
        validate_slug(name, "profile")
        problems = validate_executors(exec_cfg)
        if problems:
            raise RunweldError(
                "bad-profile-config",
                f"invalid executor profile {name!r}: {'; '.join(problems)}",
                f"configure `[profiles.{name}.primary]` and `[profiles.{name}.secondary]` with provider and model",
            )
        assert isinstance(exec_cfg, dict)
        norm_execs: dict[str, dict[str, Any]] = {}
        for role in ALL_EXECUTOR_KEYS:
            ec = exec_cfg.get(role)
            if isinstance(ec, dict):
                cleaned = {k: ec[k] for k in ("provider", "model", "effort") if k in ec and ec[k] is not None}
                if cleaned:
                    norm_execs[role] = cleaned
        normalized[name] = norm_execs
    return normalized


def resolve_profile_executors(fcfg: dict[str, Any], profile_name: str | None) -> tuple[str | None, dict[str, Any]]:
    """Resolve `(active_profile, executors)` from factory profiles or legacy top-level `[executors]`."""
    profiles = fcfg.get("profiles") or {}
    if profile_name is not None:
        if profile_name not in profiles:
            raise RunweldError(
                "unknown-profile",
                f"executor profile {profile_name!r} not found in factory",
                f"available profiles: {', '.join(sorted(profiles)) or '(none)'} — add one with `runweld profile add`",
            )
        return profile_name, copy.deepcopy(profiles[profile_name])

    default_profile = fcfg.get("default_profile")
    if isinstance(default_profile, str) and default_profile and default_profile in profiles:
        return default_profile, copy.deepcopy(profiles[default_profile])

    return None, copy.deepcopy(fcfg.get("executors") or {})


def parse_retention_days(cfg: dict[str, Any] | None) -> int:
    """Extract and validate `[cleanup].retention_days` (or legacy top-level `retention_days`)."""
    if not isinstance(cfg, dict):
        return DEFAULT_RETENTION_DAYS
    cleanup = cfg.get("cleanup")
    raw: Any = None
    if isinstance(cleanup, dict) and "retention_days" in cleanup:
        raw = cleanup.get("retention_days")
    elif cleanup is not None and not isinstance(cleanup, dict):
        raise RunweldError(
            "bad-cleanup-config",
            "[cleanup] must be a TOML table",
            "set `[cleanup]` with `retention_days = 30` in factory.toml",
        )
    elif "retention_days" in cfg:
        raw = cfg.get("retention_days")

    if raw is None:
        return DEFAULT_RETENTION_DAYS
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise RunweldError(
            "bad-cleanup-config",
            f"invalid retention_days {raw!r} (expected integer >= 0)",
            "set `[cleanup].retention_days` to a non-negative integer (0 disables automatic pruning)",
        )
    return raw


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_val(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_val(x) for x in value) + "]"
    raise TypeError(f"unsupported TOML value: {value!r}")


def _atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    import contextlib
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def format_factory_toml(cfg: dict[str, Any]) -> str:
    lines: list[str] = [
        "# Runweld v9 factory configuration (git-tracked in factory repo)",
        f"schema_version = {SCHEMA_VERSION}",
        f"name = {_toml_val(str(cfg['name']))}",
    ]
    if cfg.get("default_profile"):
        lines.append(f"default_profile = {_toml_val(str(cfg['default_profile']))}")
    lines.append("")

    executors = cfg.get("executors") or {}
    for role in ALL_EXECUTOR_KEYS:
        ec = executors.get(role)
        if isinstance(ec, dict) and ec:
            lines.append(f"[executors.{role}]")
            for key in ("provider", "model", "effort"):
                if key in ec and ec[key] is not None:
                    lines.append(f"{key} = {_toml_val(ec[key])}")
            lines.append("")

    profiles = cfg.get("profiles") or {}
    if isinstance(profiles, dict) and profiles:
        for pname in sorted(profiles):
            pexecs = profiles[pname]
            if not isinstance(pexecs, dict):
                continue
            for role in ALL_EXECUTOR_KEYS:
                ec = pexecs.get(role)
                if isinstance(ec, dict) and ec:
                    lines.append(f"[profiles.{pname}.{role}]")
                    for key in ("provider", "model", "effort"):
                        if key in ec and ec[key] is not None:
                            lines.append(f"{key} = {_toml_val(ec[key])}")
                    lines.append("")

    max_auto_rounds = parse_max_auto_rounds(cfg)
    lines.append("[pipeline]")
    lines.append(f"max_auto_rounds = {_toml_val(max_auto_rounds)}")
    lines.append("")

    retention_days = parse_retention_days(cfg)
    lines.append("[cleanup]")
    lines.append(f"retention_days = {_toml_val(retention_days)}")
    lines.append("")
    return "\n".join(lines)


def format_project_toml(cfg: dict[str, Any]) -> str:
    lines: list[str] = [
        "# Runweld v9 project configuration (git-tracked in factory repo)",
        f"schema_version = {SCHEMA_VERSION}",
        f"slug = {_toml_val(str(cfg['slug']))}",
    ]
    if cfg.get("remote"):
        lines.append(f"remote = {_toml_val(str(cfg['remote']))}")
    if cfg.get("profile"):
        lines.append(f"profile = {_toml_val(str(cfg['profile']))}")
    lines.append("")

    executors = cfg.get("executors") or {}
    for role in ALL_EXECUTOR_KEYS:
        ec = executors.get(role)
        if isinstance(ec, dict) and ec:
            lines.append(f"[executors.{role}]")
            for key in ("provider", "model", "effort"):
                if key in ec and ec[key] is not None:
                    lines.append(f"{key} = {_toml_val(ec[key])}")
            lines.append("")

    checks = cfg.get("checks") or {}
    lines.append("[checks]")
    for key in ("phase", "full", "required"):
        lines.append(f"{key} = {_toml_val(list(checks.get(key, [])))}")
    if checks.get("build"):
        lines.append(f"build = {_toml_val(checks['build'])}")
    lines.append("")

    runtime = cfg.get("runtime") or {}
    lines.append("[runtime]")
    lines.append(f"setup = {_toml_val(runtime.get('setup', ''))}")
    lines.append(f"port = {_toml_val(bool(runtime.get('port', False)))}")
    lines.append(f"data_dir = {_toml_val(bool(runtime.get('data_dir', False)))}")
    if runtime.get("workspace") and runtime.get("workspace") != "worktree":
        lines.append(f"workspace = {_toml_val(str(runtime['workspace']))}")
    if runtime.get("env_files"):
        lines.append(f"env_files = {_toml_val(list(runtime['env_files']))}")
    if runtime.get("dev"):
        lines.append(f"dev = {_toml_val(runtime['dev'])}")
    if runtime.get("url"):
        lines.append(f"url = {_toml_val(runtime['url'])}")
    if runtime.get("e2e"):
        lines.append(f"e2e = {_toml_val(runtime['e2e'])}")
    lines.append("")

    finish = cfg.get("finish") or {}
    lines.append("[finish]")
    lines.append(f"how = {_toml_val(finish.get('how', 'ff-only'))}")
    lines.append(f"target = {_toml_val(finish.get('target', 'main'))}")
    lines.append(f"delete_backups = {_toml_val(bool(finish.get('delete_backups', True)))}")
    lines.append(f"delete_branch = {_toml_val(bool(finish.get('delete_branch', True)))}")
    lines.append("")

    return "\n".join(lines)


def _read_toml_file(path: Path, *, code: str, fix: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise RunweldError(code, f"{path} must be a regular file", fix)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RunweldError(code, f"cannot parse {path}: {exc}", fix) from None
    if not isinstance(data, dict):
        raise RunweldError(code, f"{path} must decode to a TOML table", fix)
    return data


def read_factory_config(factory: FactoryRef, *, required: bool = True) -> dict[str, Any] | None:
    path = factory.config_path
    if not path.exists():
        if required:
            raise RunweldError(
                "missing-factory-config",
                f"{path} is missing",
                f"run `runweld factory init {factory.name} {factory.root}` or restore factory.toml",
            )
        return None
    data = _read_toml_file(
        path,
        code="bad-factory-config",
        fix=f"fix TOML syntax in {path}",
    )
    data.setdefault("schema_version", SCHEMA_VERSION)
    data.setdefault("name", factory.name)
    data.setdefault("executors", {})
    data.pop("route", None)  # Silently ignore legacy route table if present.
    data["profiles"] = validate_profiles(data.get("profiles"))
    raw_default = data.get("default_profile")
    if raw_default is None or raw_default == "":
        default_profile: str | None = None
    elif isinstance(raw_default, str):
        validate_slug(raw_default, "profile")
        if raw_default not in data["profiles"]:
            raise RunweldError(
                "unknown-profile",
                f"default_profile {raw_default!r} not found in factory",
                f"available profiles: {', '.join(sorted(data['profiles'])) or '(none)'} — add one with `runweld profile add`",
            )
        default_profile = raw_default
    else:
        raise RunweldError(
            "bad-factory-config",
            f"invalid default_profile {raw_default!r} (expected profile slug string)",
            f"fix `default_profile` in {path}",
        )
    data["default_profile"] = default_profile
    data["pipeline"] = {"max_auto_rounds": parse_max_auto_rounds(data)}
    data["cleanup"] = {"retention_days": parse_retention_days(data)}
    return data


def factory_max_auto_rounds(factory: FactoryRef) -> int:
    """Return validated max automatic judge->fix rounds for a factory (default 1)."""
    cfg = read_factory_config(factory, required=False)
    if cfg is None:
        return DEFAULT_MAX_AUTO_ROUNDS
    return parse_max_auto_rounds(cfg)


def factory_retention_days(factory: FactoryRef) -> int:
    """Return validated ephemeral-file retention TTL (days) for a factory (default 30; 0 disables)."""
    cfg = read_factory_config(factory, required=False)
    if cfg is None:
        return DEFAULT_RETENTION_DAYS
    return parse_retention_days(cfg)


def write_factory_config(factory: FactoryRef, cfg: dict[str, Any]) -> Path:
    validate_slug(str(cfg.get("name", factory.name)), "factory")
    path = factory.config_path
    _atomic_write(path, format_factory_toml(cfg))
    factory.projects_dir.mkdir(parents=True, exist_ok=True)
    factory.shared_dir.mkdir(parents=True, exist_ok=True)
    return path


def read_project_file(project: ProjectRef, *, required: bool = True) -> dict[str, Any] | None:
    path = project.config_path
    if not path.exists():
        if required:
            raise RunweldError(
                "missing-project-config",
                f"{path} is missing",
                f"run `runweld project onboard --factory {project.factory.name} --slug {project.slug}`",
            )
        return None
    data = _read_toml_file(
        path,
        code="bad-project-config",
        fix=f"fix TOML syntax in {path}",
    )
    data.pop("route", None)  # Silently ignore legacy route table if present.
    raw_profile = data.get("profile")
    if raw_profile is None or raw_profile == "":
        data.pop("profile", None)
    elif isinstance(raw_profile, str):
        data["profile"] = validate_slug(raw_profile, "profile")
    else:
        raise RunweldError(
            "bad-project-config",
            f"invalid project profile {raw_profile!r} (expected profile slug string)",
            f"fix `profile` in {path}",
        )
    return data


def write_project_file(project: ProjectRef, cfg: dict[str, Any]) -> Path:
    validate_slug(str(cfg.get("slug", project.slug)), "project")
    path = project.config_path
    _atomic_write(path, format_project_toml(cfg))
    return path


def list_factory_project_configs(factory: FactoryRef) -> list[dict[str, Any]]:
    """Return parsed project.toml entries present in `<factory>/projects/*/project.toml`."""
    if not factory.projects_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in sorted(factory.projects_dir.iterdir()):
        if not entry.is_dir():
            continue
        cfg_path = entry / "project.toml"
        if not cfg_path.is_file():
            continue
        try:
            data = _read_toml_file(cfg_path, code="bad-project-config", fix=f"fix {cfg_path}")
        except RunweldError:
            continue
        data.setdefault("slug", entry.name)
        data["_path"] = str(cfg_path)
        items.append(data)
    return items


def read_local_secrets(project: ProjectRef) -> dict[str, Any]:
    """Read optional machine-local secrets/env overrides (`0600`, never committed)."""
    path = project.local_secrets_path
    if not path.exists():
        return {}
    return _read_toml_file(
        path,
        code="bad-local-secrets",
        fix=f"fix TOML syntax in {path}",
    )


def ensure_local_secrets_file(project: ProjectRef) -> Path:
    path = project.local_secrets_path
    if not path.exists():
        template = (
            f"# Machine-local test credentials & overrides for {project.key} (mode 0600, never committed)\n"
            "[env]\n"
            "# TEST_USER = \"dev@example.com\"\n"
            "# TEST_PASS = \"secret\"\n"
            "\n"
            "[accounts]\n"
            "# admin = \"dev@example.com / secret\"\n"
            "\n"
            "[notes]\n"
            "# text = \"Local dev notes or staging URLs\"\n"
        )
        _atomic_write(path, template, mode=0o600)
    return path


def write_local_secrets(
    project: ProjectRef,
    *,
    env: dict[str, str] | None = None,
    accounts: dict[str, str] | None = None,
    notes: dict[str, str] | None = None,
) -> Path:
    """Atomically write machine-local secrets/env overrides with strict 0600 permissions."""
    existing = read_local_secrets(project)
    out_env = dict(existing.get("env") or {}) if env is None else {str(k): str(v) for k, v in env.items()}
    out_accounts = (
        dict(existing.get("accounts") or {}) if accounts is None else {str(k): str(v) for k, v in accounts.items()}
    )
    out_notes = dict(existing.get("notes") or {}) if notes is None else {str(k): str(v) for k, v in notes.items()}

    lines = [
        f"# Machine-local test credentials & overrides for {project.key} (mode 0600, never committed)",
        "[env]",
    ]
    for k in sorted(out_env):
        lines.append(f"{_toml_str(k)} = {_toml_str(str(out_env[k]))}")
    lines.append("")
    lines.append("[accounts]")
    for k in sorted(out_accounts):
        lines.append(f"{_toml_str(k)} = {_toml_str(str(out_accounts[k]))}")
    lines.append("")
    lines.append("[notes]")
    for k in sorted(out_notes):
        lines.append(f"{_toml_str(k)} = {_toml_str(str(out_notes[k]))}")
    lines.append("")

    path = project.local_secrets_path
    _atomic_write(path, "\n".join(lines), mode=0o600)
    return path


def _merge_executors(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for role in ALL_EXECUTOR_KEYS:
        b = dict(base.get(role)) if isinstance(base.get(role), dict) else {}
        o = override.get(role) if isinstance(override.get(role), dict) else {}
        if o.get("provider") and o.get("provider") != b.get("provider"):
            if not o.get("model"):
                b.pop("model", None)
            if "effort" not in o or o["effort"] is None:
                b.pop("effort", None)
        combined = {**b, **{k: v for k, v in o.items() if v is not None}}
        if combined:
            merged[role] = combined
    return merged


def load_effective_project_config(
    project: ProjectRef,
    *,
    required: bool = True,
    profile_override: str | None = None,
) -> dict[str, Any] | None:
    """Merge factory.toml defaults/profiles with projects/<slug>/project.toml and validate."""
    fcfg = read_factory_config(project.factory, required=required)
    pcfg = read_project_file(project, required=required)
    if fcfg is None or pcfg is None:
        return None

    requested_profile = profile_override or pcfg.get("profile") or fcfg.get("default_profile")
    active_profile, base_execs = resolve_profile_executors(fcfg, requested_profile)

    proj_execs = pcfg.get("executors") or {}
    if profile_override:
        proj_overlay = {role: proj_execs[role] for role in NAMED_AGENT_ROLES if role in proj_execs}
    else:
        proj_overlay = proj_execs
    executors = _merge_executors(base_execs, proj_overlay)

    checks = pcfg.get("checks") or {"phase": [], "full": [], "required": []}
    runtime = pcfg.get("runtime") or {"setup": "", "port": False, "data_dir": False}
    finish = pcfg.get("finish") or {
        "how": "ff-only",
        "target": "main",
        "delete_backups": True,
        "delete_branch": True,
    }

    problems = validate_executors(executors)
    if not isinstance(finish, dict) or finish.get("how", "ff-only") not in FINISH_MODES:
        problems.append("invalid [finish].how (expected ff-only|no-ff|merge-request)")
    if not isinstance(checks, dict):
        problems.append("[checks] must be a table")
    if not isinstance(runtime, dict):
        problems.append("[runtime] must be a table")
    if problems and required:
        raise RunweldError(
            "incomplete-config",
            "; ".join(problems),
            f"update {project.config_path} or {project.factory.config_path} (or rerun `runweld project onboard`)",
        )

    out_finish = dict(finish)
    out_finish.setdefault("how", "ff-only")
    out_finish.setdefault("target", "main")
    out_finish.setdefault("delete_backups", True)
    out_finish.setdefault("delete_branch", True)

    out_checks = {
        "phase": list(checks.get("phase", [])),
        "full": list(checks.get("full", [])),
        "required": list(checks.get("required", [])),
        **({"build": checks["build"]} if checks.get("build") else {}),
    }
    workspace_mode = validate_workspace_mode(runtime.get("workspace")) if isinstance(runtime, dict) else "worktree"
    env_files = validate_env_files(runtime.get("env_files")) if isinstance(runtime, dict) else []
    out_runtime = {
        "setup": str(runtime.get("setup", "")),
        "port": bool(runtime.get("port", False)),
        "data_dir": bool(runtime.get("data_dir", False)),
        "workspace": workspace_mode,
        "env_files": env_files,
        **({"dev": str(runtime["dev"])} if runtime.get("dev") else {}),
        **({"url": str(runtime["url"])} if runtime.get("url") else {}),
        **({"e2e": str(runtime["e2e"])} if runtime.get("e2e") else {}),
    }

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "factory": project.factory.name,
        "slug": project.slug,
        "remote": str(pcfg.get("remote") or project.remote_url or ""),
        "executors": executors,
        "checks": out_checks,
        "runtime": out_runtime,
        "finish": out_finish,
        "pipeline": dict(fcfg["pipeline"]),
    }
    if active_profile is not None:
        result["profile"] = active_profile
    return result


def _read_optional_md(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def load_project_knowledge(project: ProjectRef) -> dict[str, Any]:
    """Load project AGENTS.md (file or repo symlink), knowledge.md, lessons.md, shared factory lessons, and local secrets summary."""
    secrets = read_local_secrets(project)
    env_keys = sorted(secrets.get("env", {}).keys()) if isinstance(secrets.get("env"), dict) else []
    account_keys = sorted(secrets.get("accounts", {}).keys()) if isinstance(secrets.get("accounts"), dict) else []
    agents_is_symlink = project.agents_path.is_symlink()
    agents_target = None
    if agents_is_symlink:
        try:
            agents_target = str(os.readlink(project.agents_path))
        except OSError:
            agents_target = None
    repo_agents_exists = (project.checkout / "AGENTS.md").is_file()
    return {
        "agents_path": str(project.agents_path) if project.agents_path.is_file() else None,
        "agents_md": _read_optional_md(project.agents_path),
        "agents_symlink": agents_is_symlink,
        "agents_target": agents_target,
        "repo_agents_exists": repo_agents_exists,
        "knowledge_path": str(project.knowledge_path) if project.knowledge_path.is_file() else None,
        "knowledge_md": _read_optional_md(project.knowledge_path),
        "lessons_path": str(project.lessons_path) if project.lessons_path.is_file() else None,
        "lessons_md": _read_optional_md(project.lessons_path),
        "shared_lessons_path": (
            str(project.factory.shared_lessons_path) if project.factory.shared_lessons_path.is_file() else None
        ),
        "shared_lessons_md": _read_optional_md(project.factory.shared_lessons_path),
        "local_secrets_path": str(project.local_secrets_path) if project.local_secrets_path.is_file() else None,
        "local_secret_env_keys": env_keys,
        "local_secret_account_keys": account_keys,
    }


def append_lesson(path: Path, *, text: str, role: str = "all") -> Path:
    """Append a timestamped institutional lesson entry to a factory or project lessons.md file."""
    clean = text.strip()
    if not clean:
        raise RunweldError("bad-lesson", "lesson text must be non-empty", "pass `--text \"...\"`")
    existing = ""
    if path.is_file():
        existing = path.read_text(encoding="utf-8")
    else:
        header = "# Lessons\n\nInstitutional lessons recorded for coding agents.\n\n"
        existing = header
    entry = f"- [{utc_now()[:10]}] ({role}) {clean}\n"
    sep = "" if existing.endswith("\n") or not existing else "\n"
    _atomic_write(path, existing + sep + entry)
    return path
