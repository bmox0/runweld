"""Factory & project TOML configuration, merging, lessons, and local secrets."""

from __future__ import annotations

import copy
import os
from pathlib import Path
import re
import tomllib
from typing import Any

from runweld.core.inbox import (
    INBOX_FORBIDDEN_SECRET_KEYS,
    read_host_inbox_config,
    validate_factory_inbox_policy,
    validate_project_inbox_override,
)
from runweld.core.io import (
    atomic_write_text as _atomic_write,
    toml_str as _toml_str,
    toml_val as _toml_val,
)
from runweld.core.models import SLUG_RE, FactoryRef, ProjectRef, validate_slug
from runweld.core.schema import (
    EXECUTOR_FIELDS,
    FINISH_MODES,
    NAMED_AGENT_ROLES,
    SCHEMA_VERSION,
    TASK_TIER_KEYS,
    utc_now,
    validate_env_files,
    validate_executor_pair,
    validate_executors,
    validate_workspace_mode,
)
from runweld.errors import RunweldError

DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_AUTO_ROUNDS = 1

_SECRET_KEY = re.compile(r"(?:SECRET|TOKEN|PASSWORD|PASS|PASSWD|PIN|CREDENTIALS?|API_KEY|PRIVATE_KEY|AUTHORIZATION)$", re.I)
_NUMERIC_SETTING = re.compile(r"(?:^|_)(?:COUNT|INDEX|PORT|LIMIT|SIZE|TIMEOUT|RETRIES|INTERVAL|PARALLELISM|WORKERS|THREADS)$", re.I)
_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_ENV_SWITCH_KEYS = {"CI", "FORCE_COLOR", "NO_COLOR", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED"}
_ENV_SWITCH_VALUES = {"0", "1", "true", "false", "yes", "no", "on", "off"}


def _reject_top_level_secrets(cfg: dict[str, Any], *, location: str) -> None:
    for key in cfg:
        if isinstance(key, str) and key.strip().lower() in INBOX_FORBIDDEN_SECRET_KEYS:
            raise RunweldError(
                "forbidden-inbox-secret",
                f"secret key {key!r} is forbidden in {location}",
                "store Inbox bearer tokens only in machine-local `$RUNWELD_STATE_DIR/local/<factory>/inbox.toml` via `runweld inbox configure --token-stdin`",
            )


def parse_factory_inbox(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Extract and validate portable `[inbox]` policy from a parsed factory config."""
    if not isinstance(cfg, dict):
        return validate_factory_inbox_policy(None)
    _reject_top_level_secrets(cfg, location="factory.toml")
    return validate_factory_inbox_policy(cfg.get("inbox"))


def parse_project_inbox(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Extract and validate optional `[inbox]` override from a parsed project config."""
    if not isinstance(cfg, dict):
        return {}
    _reject_top_level_secrets(cfg, location="project.toml")
    return validate_project_inbox_override(cfg.get("inbox"))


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
    """Validate the factory's named executor pairs."""
    if profiles is None:
        return {}
    if not isinstance(profiles, dict):
        raise RunweldError(
            "bad-profile-config",
            "[profiles] must be a TOML table",
            "define [profiles.<name>.primary] and [profiles.<name>.secondary] with provider and model",
        )
    for name, pair in profiles.items():
        if not isinstance(name, str) or not SLUG_RE.fullmatch(name):
            raise RunweldError("bad-profile", f"invalid profile {name!r} (expected lowercase slug string)")
        problems = validate_executor_pair(pair, section=f"profiles.{name}")
        if problems:
            raise RunweldError(
                "bad-profile-config",
                f"invalid executor profile {name!r}: {'; '.join(problems)}",
                f"configure [profiles.{name}.primary] and [profiles.{name}.secondary] with provider and model",
            )
    return profiles


def resolve_profile_executors(fcfg: dict[str, Any], profile_name: str | None) -> tuple[str | None, dict[str, Any]]:
    """Return the named factory pair or an unselected result."""
    if profile_name is None:
        return None, {}
    profiles = fcfg.get("profiles") or {}
    if profile_name not in profiles:
        raise RunweldError(
            "unknown-profile",
            f"executor profile {profile_name!r} not found in factory",
            f"available profiles: {', '.join(sorted(profiles)) or '(none)'} — add one with `runweld profile add`",
        )
    return profile_name, copy.deepcopy(profiles[profile_name])


def _factory_profiles(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    for key in ("executors", "default_profile", "profile", "tiers"):
        if key in cfg:
            raise RunweldError(
                "bad-factory-config",
                f"unexpected {key!r} in factory.toml",
                "define named executor pairs under [profiles] and select a profile in project.toml or on the task",
            )
    return validate_profiles(cfg.get("profiles"))


def _validate_project_executors(cfg: dict[str, Any]) -> None:
    for key in ("profiles", "default_profile", "tiers"):
        if key in cfg:
            raise RunweldError(
                "bad-project-config",
                f"unexpected {key!r} in project.toml",
                "select a factory preset with profile and define named role exceptions under [executors]",
            )
    if "profile" in cfg:
        profile = cfg["profile"]
        if not isinstance(profile, str) or not SLUG_RE.fullmatch(profile):
            raise RunweldError("bad-project-config", f"invalid project profile {profile!r} (expected lowercase slug string)")
    problems = validate_executors(cfg.get("executors", {}))
    if problems:
        raise RunweldError("bad-project-config", "; ".join(problems))


def parse_retention_days(cfg: dict[str, Any] | None) -> int:
    """Extract and validate `[cleanup].retention_days` (or top-level `retention_days`)."""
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


def format_factory_toml(cfg: dict[str, Any]) -> str:
    lines: list[str] = [
        "# Runweld factory configuration (git-tracked in factory repo)",
        f"schema_version = {SCHEMA_VERSION}",
        f"name = {_toml_val(str(cfg['name']))}",
    ]
    lines.append("")

    for name, pair in sorted(_factory_profiles(cfg).items()):
        for tier in TASK_TIER_KEYS:
            lines.append(f"[profiles.{name}.{tier}]")
            for key in EXECUTOR_FIELDS:
                if key in pair[tier]:
                    lines.append(f"{key} = {_toml_val(pair[tier][key])}")
            lines.append("")

    max_auto_rounds = parse_max_auto_rounds(cfg)
    lines.append("[pipeline]")
    lines.append(f"max_auto_rounds = {_toml_val(max_auto_rounds)}")
    lines.append("")

    retention_days = parse_retention_days(cfg)
    lines.append("[cleanup]")
    lines.append(f"retention_days = {_toml_val(retention_days)}")
    lines.append("")

    _reject_top_level_secrets(cfg, location="factory.toml")
    if "inbox" in cfg and cfg["inbox"] is not None:
        inbox = parse_factory_inbox(cfg)
        if cfg["inbox"] != {} or inbox["enabled"]:
            lines.append("[inbox]")
            lines.append(f"enabled = {_toml_val(bool(inbox['enabled']))}")
            if inbox.get("url"):
                lines.append(f"url = {_toml_val(str(inbox['url']))}")
            if inbox.get("recipient"):
                lines.append(f"recipient = {_toml_val(str(inbox['recipient']))}")
            lines.append(f"fields = {_toml_val(list(inbox['fields']))}")
            lines.append(f"attachments = {_toml_val(str(inbox['attachments']))}")
            lines.append("")

    return "\n".join(lines)


def _validate_project_checks(cfg: dict[str, Any]) -> None:
    checks = cfg.get("checks", {})
    if not isinstance(checks, dict):
        raise RunweldError("bad-project-config", "[checks] must be a table")
    for key in ("phase", "full", "required"):
        value = checks.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
            raise RunweldError("bad-project-config", f"[checks].{key} must be a list of non-empty strings")
    if "build" in checks and not isinstance(checks["build"], str):
        raise RunweldError("bad-project-config", "[checks].build must be a string")


def _validate_capabilities(cfg: dict[str, Any]) -> None:
    capabilities = cfg.get("capabilities", {})
    if not isinstance(capabilities, dict) or not all(
        isinstance(name, str) and name.strip() and isinstance(instructions, str) and instructions.strip()
        for name, instructions in capabilities.items()
    ):
        raise RunweldError("bad-project-config", "[capabilities] must map non-empty names to non-empty instructions")


def format_project_toml(cfg: dict[str, Any]) -> str:
    _validate_project_executors(cfg)
    _validate_project_checks(cfg)
    _validate_capabilities(cfg)
    lines: list[str] = [
        "# Runweld project configuration (git-tracked in factory repo)",
        f"schema_version = {SCHEMA_VERSION}",
        f"slug = {_toml_val(str(cfg['slug']))}",
    ]
    if cfg.get("remote"):
        lines.append(f"remote = {_toml_val(str(cfg['remote']))}")
    if "profile" in cfg:
        lines.append(f"profile = {_toml_val(cfg['profile'])}")
    lines.append("")

    executors = cfg.get("executors", {})
    for role in NAMED_AGENT_ROLES:
        if role not in executors:
            continue
        lines.append(f"[executors.{role}]")
        for key in EXECUTOR_FIELDS:
            if key in executors[role]:
                lines.append(f"{key} = {_toml_val(executors[role][key])}")
        lines.append("")

    checks = cfg.get("checks") or {}
    lines.append("[checks]")
    for key in ("phase", "full", "required"):
        lines.append(f"{key} = {_toml_val(list(checks.get(key, [])))}")
    if checks.get("build"):
        lines.append(f"build = {_toml_val(checks['build'])}")
    lines.append("")

    lines.append("[capabilities]")
    for name, instructions in cfg.get("capabilities", {}).items():
        lines.append(f"{_toml_str(name)} = {_toml_val(instructions)}")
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

    _reject_top_level_secrets(cfg, location="project.toml")
    if "inbox" in cfg and cfg["inbox"] is not None:
        proj_inbox = parse_project_inbox(cfg)
        if proj_inbox:
            lines.append("[inbox]")
            lines.append(f"enabled = {_toml_val(bool(proj_inbox['enabled']))}")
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
    data.pop("route", None)
    data["profiles"] = _factory_profiles(data)
    data["pipeline"] = {"max_auto_rounds": parse_max_auto_rounds(data)}
    data["cleanup"] = {"retention_days": parse_retention_days(data)}
    _reject_top_level_secrets(data, location="factory.toml")
    if "inbox" in data:
        data["inbox"] = parse_factory_inbox(data)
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
    data.pop("route", None)
    _validate_project_executors(data)
    _validate_project_checks(data)
    _validate_capabilities(data)
    _reject_top_level_secrets(data, location="project.toml")
    if "inbox" in data:
        proj_inbox = parse_project_inbox(data)
        if proj_inbox:
            data["inbox"] = proj_inbox
        else:
            data.pop("inbox", None)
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
    try:
        path.lstat()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise RunweldError("bad-local-secrets", f"cannot inspect {path}: {exc}") from None
    return _read_toml_file(
        path,
        code="bad-local-secrets",
        fix=f"fix TOML syntax in {path}",
    )


def env_value_is_secret(key: str, value: str, *, local: bool) -> bool:
    return bool(value and (
        _SECRET_KEY.search(key) or local
        and not (key in _ENV_SWITCH_KEYS and value.casefold() in _ENV_SWITCH_VALUES)
        and not (key == "FORCE_COLOR" and value in {"2", "3"})
        and not (_NUMERIC_SETTING.search(key) and _NUMBER.fullmatch(value))
    ))


def project_secret_values(project: ProjectRef) -> tuple[str, ...]:
    """Return unique machine-local and environment secret strings for a project (longest-first)."""
    values: set[str] = set()
    for key, value in os.environ.items():
        if isinstance(value, str) and len(value) >= 4 and env_value_is_secret(key, value, local=False):
            values.add(value)
    try:
        local = read_local_secrets(project)
    except (OSError, RunweldError, ValueError):
        local = {}
    env = local.get("env")
    if isinstance(env, dict):
        for key, value in env.items():
            if isinstance(value, str) and value and env_value_is_secret(str(key), value, local=True):
                values.add(value)
    accounts = local.get("accounts")
    if isinstance(accounts, dict):
        for value in accounts.values():
            if isinstance(value, str) and value.strip():
                cleaned = value.strip()
                values.add(cleaned)
                if " / " in cleaned:
                    for part in cleaned.split(" / "):
                        part_clean = part.strip()
                        if len(part_clean) >= 3:
                            values.add(part_clean)
    try:
        inbox_token = read_factory_inbox_secret(project.factory)
    except (OSError, RunweldError, ValueError):
        inbox_token = None
    if inbox_token:
        values.add(inbox_token)
    return tuple(sorted(values, key=len, reverse=True))


def redact_secret_text(project: ProjectRef, text: str) -> str:
    """Replace any project machine-local or secret environment values in `text` with `[redacted]`."""
    if not text:
        return text
    redacted = text
    for secret in project_secret_values(project):
        if secret in redacted:
            redacted = redacted.replace(secret, "[redacted]")
    return redacted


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


def _factory_inbox_explicit_enabled(factory: FactoryRef, fcfg: dict[str, Any] | None) -> bool | None:
    if fcfg is not None:
        raw_inbox = fcfg.get("inbox")
        if isinstance(raw_inbox, dict) and "enabled" in raw_inbox and isinstance(raw_inbox["enabled"], bool):
            return raw_inbox["enabled"]
        return None
    path = factory.config_path
    if not path.exists() or path.is_symlink() or not path.is_file():
        return None
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    raw_inbox = raw.get("inbox") if isinstance(raw, dict) else None
    if isinstance(raw_inbox, dict) and "enabled" in raw_inbox and isinstance(raw_inbox["enabled"], bool):
        return raw_inbox["enabled"]
    return None


def resolve_effective_inbox_policy(
    factory: FactoryRef,
    project: ProjectRef | None = None,
    *,
    fcfg: dict[str, Any] | None = None,
    pcfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve effective Inbox policy for a factory (and optional project opt-out).

    Precedence:
    1. Explicit `project.toml` `[inbox].enabled = false` -> disabled (`project_opted_out = True`).
    2. Explicit `factory.toml` `[inbox].enabled = false` -> disabled (`factory_opted_out = True`).
    3. Active machine-local host connection (`local/inbox.toml`) -> `mode = "host"`, default-ON across all factories.
    4. Legacy per-factory `[inbox]` in `factory.toml` -> `mode = "factory"`.
    5. Otherwise -> `mode = "none"`, `enabled = False`.
    """
    factory_cfg = read_factory_config(factory, required=False) if fcfg is None else fcfg
    factory_policy = parse_factory_inbox(factory_cfg)
    factory_explicit = _factory_inbox_explicit_enabled(factory, fcfg)
    factory_opted_out = factory_explicit is False

    if project is not None:
        project_cfg = read_project_file(project, required=False) if pcfg is None else pcfg
        project_override = parse_project_inbox(project_cfg)
    else:
        project_override = {}
    project_opted_out = project_override.get("enabled") is False

    host_cfg = read_host_inbox_config(strict=False)
    host_active = bool(
        host_cfg
        and host_cfg.get("enabled") is True
        and host_cfg.get("url")
        and host_cfg.get("host_id")
        and host_cfg.get("bearer_token")
    )

    if host_active:
        assert host_cfg is not None
        effective_enabled = not factory_opted_out and not project_opted_out
        return {
            "mode": "host",
            "enabled": effective_enabled,
            "factory_enabled": not factory_opted_out,
            "factory_opted_out": factory_opted_out,
            "project_opted_out": project_opted_out,
            "host_id": host_cfg["host_id"],
            "host_label": host_cfg["host_label"],
            "url": host_cfg["url"],
            "recipient": factory_policy["recipient"] or host_cfg["host_label"],
            "fields": list(factory_policy["fields"]),
            "attachments": factory_policy["attachments"],
        }

    if factory_policy["enabled"]:
        effective_enabled = not project_opted_out
        return {
            "mode": "factory",
            "enabled": effective_enabled,
            "factory_enabled": True,
            "factory_opted_out": False,
            "project_opted_out": project_opted_out,
            "host_id": None,
            "host_label": None,
            "url": factory_policy["url"],
            "recipient": factory_policy["recipient"],
            "fields": list(factory_policy["fields"]),
            "attachments": factory_policy["attachments"],
        }

    return {
        "mode": "none",
        "enabled": False,
        "factory_enabled": False,
        "factory_opted_out": factory_opted_out,
        "project_opted_out": project_opted_out,
        "host_id": None,
        "host_label": None,
        "url": factory_policy["url"],
        "recipient": factory_policy["recipient"],
        "fields": list(factory_policy["fields"]),
        "attachments": factory_policy["attachments"],
    }


def read_factory_inbox_secret(factory: FactoryRef) -> str | None:
    """Read the machine-local Inbox bearer token from `$RUNWELD_STATE_DIR/local/<factory>/inbox.toml`."""
    path = factory.local_inbox_path
    if not path.exists() and not path.is_symlink():
        return None
    data = _read_toml_file(
        path,
        code="bad-inbox-secret",
        fix=f"re-run `runweld inbox configure -f {factory.name} --token-stdin`",
    )
    raw = data.get("bearer_token")
    if raw is None and isinstance(data.get("auth"), dict):
        raw = data["auth"].get("bearer_token")
    if raw is None:
        return None
    if not isinstance(raw, str) or "\n" in raw or "\r" in raw or "\0" in raw:
        raise RunweldError(
            "bad-inbox-secret",
            f"invalid bearer_token in {path}",
            f"re-run `runweld inbox configure -f {factory.name} --token-stdin`",
        )
    cleaned = raw.strip()
    return cleaned or None


def write_factory_inbox_secret(factory: FactoryRef, bearer_token: str) -> Path:
    """Atomically write the machine-local Inbox bearer token with strict 0600 permissions."""
    if not isinstance(bearer_token, str) or not bearer_token.strip() or "\n" in bearer_token or "\r" in bearer_token or "\0" in bearer_token:
        raise RunweldError(
            "bad-inbox-secret",
            "Inbox bearer token must be a non-empty single-line string",
            "pass a valid single-line token via `--token-stdin` or `--token-env`",
        )
    cleaned = bearer_token.strip()
    lines = [
        f"# Machine-local Runweld Inbox bearer token for {factory.name} (mode 0600, never committed)",
        f"bearer_token = {_toml_str(cleaned)}",
        "",
    ]
    path = factory.local_inbox_path
    _atomic_write(path, "\n".join(lines), mode=0o600)
    return path


def clear_factory_inbox_secret(factory: FactoryRef) -> bool:
    """Remove the machine-local Inbox bearer token file if present."""
    path = factory.local_inbox_path
    if path.is_symlink() or path.exists():
        path.unlink()
        return True
    return False


def _merge_executors(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for role in dict.fromkeys((*base, *override)):
        raw_b = base.get(role)
        raw_o = override.get(role)
        if raw_b is None and raw_o is None:
            continue
        if (raw_b is not None and not isinstance(raw_b, dict)) or (raw_o is not None and not isinstance(raw_o, dict)):
            merged[role] = raw_o if raw_o is not None else raw_b
            continue
        b = dict(raw_b) if isinstance(raw_b, dict) else {}
        o = raw_o if isinstance(raw_o, dict) else {}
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
    tier_models: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Merge factory.toml defaults/profiles with projects/<slug>/project.toml and validate."""
    fcfg = read_factory_config(project.factory, required=required)
    pcfg = read_project_file(project, required=required)
    if fcfg is None or pcfg is None:
        return None

    if tier_models is None:
        requested_profile = profile_override if profile_override is not None else pcfg.get("profile")
        active_profile, tiers = resolve_profile_executors(fcfg, requested_profile)
    else:
        if profile_override is not None:
            raise RunweldError("incomplete-config", "select a profile or provide an executor pair")
        problems = validate_executor_pair(tier_models)
        if problems:
            raise RunweldError("incomplete-config", "; ".join(problems))
        active_profile = None
        tiers = copy.deepcopy(tier_models)

    checks = pcfg.get("checks") or {"phase": [], "full": [], "required": []}
    runtime = pcfg.get("runtime") or {"setup": "", "port": False, "data_dir": False}
    finish = pcfg.get("finish") or {
        "how": "ff-only",
        "target": "main",
        "delete_backups": True,
        "delete_branch": True,
    }

    problems: list[str] = []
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
        "executors": pcfg.get("executors", {}),
        "capabilities": pcfg.get("capabilities", {}),
        "checks": out_checks,
        "runtime": out_runtime,
        "finish": out_finish,
        "pipeline": dict(fcfg["pipeline"]),
    }
    if tiers:
        result["tiers"] = tiers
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
