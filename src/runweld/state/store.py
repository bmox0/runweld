"""Runweld persistence facade: SQLite WAL task state, atomic artifact I/O, and context resolution."""

from __future__ import annotations

import contextlib
from pathlib import Path
import re
import tomllib
from typing import Any, Iterator

from runweld import __version__
from runweld.core.io import (
    _open_direct_file as _open_direct_file,
    atomic_write_bytes as atomic_write_bytes,
    atomic_write_json as atomic_write_json,
    atomic_write_text,
    file_lock as file_lock,
    read_direct_bytes as read_direct_bytes,
    read_task_text,
    sha256_json,
    sha256_text as sha256_text,
    toml_str as _toml_str,
    toml_val as _toml_val,
)
from runweld.core.machine import require_active_task
from runweld.core.models import ProjectRef, TaskRef
from runweld.core.schema import (
    EXECUTOR_FIELDS,
    FINISH_MODES,
    NAMED_AGENT_ROLES,
    SCHEMA_VERSION,
    TASK_TIER_KEYS,
    task_tier_assignments,
    validate_env_files,
    validate_run_executors,
    validate_task_id,
    validate_workspace_mode,
)
from runweld.errors import RunweldError
from runweld.git_ops.verify import current_checkout_root, project_root
from runweld.state import db
from runweld.state.notifications import NOTIFICATION_RESOLUTION_ACTIONS, dismiss_task_notifications

TASK_RUN_FILENAME = "run.toml"
EPHEMERAL_TASK_DIRS = ("briefs", "logs")
_VERIFICATION_TEXT_FIELDS = ("setup", "action", "expected", "cleanup")
_VERIFICATION_LIST_FIELDS = ("interactions", "needs", "mocks")


def format_task_run_toml(cfg: dict[str, Any], *, release: str | None = None) -> str:
    """Format editable per-task `<task>/run.toml` (frozen into SQLite state on `plan approve`)."""
    rel = release or cfg.get("release") or __version__
    lines: list[str] = [
        "# Runweld per-task run configuration (editable until `runweld plan approve`)",
        f"schema_version = {SCHEMA_VERSION}",
        f"release = {_toml_val(str(rel))}",
    ]
    if "profile" in cfg:
        lines.append(f"profile = {_toml_val(cfg['profile'])}")
    lines.append("")
    for section, configs, keys in (
        ("tiers", cfg.get("tiers", {}), TASK_TIER_KEYS),
        ("executors", cfg.get("executors", {}), NAMED_AGENT_ROLES),
    ):
        for name in keys:
            if name not in configs:
                continue
            ec = configs[name]
            lines.append(f"[{section}.{name}]")
            for key in EXECUTOR_FIELDS:
                if key in ec:
                    lines.append(f"{key} = {_toml_val(ec[key])}")
            lines.append("")

    checks = cfg.get("checks", {})
    lines.append("[checks]")
    for key in ("phase", "full", "required"):
        lines.append(f"{key} = {_toml_val(list(checks.get(key, [])))}")
    if checks.get("build"):
        lines.append(f"build = {_toml_val(checks['build'])}")
    lines.append("")
    for table, entries in (
        ("requirements", cfg.get("requirements", {})),
        ("checks.phases", checks.get("phases", {})),
        ("checks.rationale", checks.get("rationale", {})),
    ):
        lines.append(f"[{table}]")
        for key, value in entries.items():
            lines.append(f"{_toml_str(key)} = {_toml_val(value)}")
        lines.append("")

    lines.append("[verification]")
    for key, case in cfg.get("verification", {}).items():
        lines.append(f"[verification.{_toml_str(key)}]")
        for field in (*_VERIFICATION_TEXT_FIELDS, *_VERIFICATION_LIST_FIELDS):
            lines.append(f"{field} = {_toml_val(case[field])}")
    lines.append("")

    runtime = cfg.get("runtime", {})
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

    finish = cfg.get("finish", {})
    lines.append("[finish]")
    lines.append(f"how = {_toml_val(finish.get('how', 'ff-only'))}")
    lines.append(f"target = {_toml_val(finish.get('target', 'main'))}")
    lines.append(f"delete_backups = {_toml_val(bool(finish.get('delete_backups', True)))}")
    lines.append(f"delete_branch = {_toml_val(bool(finish.get('delete_branch', True)))}")
    lines.append("")

    extra_run = cfg.get("run")
    if isinstance(extra_run, dict) and extra_run:
        lines.append("[run]")
        for k, v in extra_run.items():
            lines.append(f"{_toml_str(k)} = {_toml_val(v)}")
        lines.append("")

    return "\n".join(lines)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(map(_nonempty, value))


def _positive_id(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[1-9][0-9]*", value))


def _run_requirement_problems(data: dict[str, Any], checks: dict[str, Any]) -> list[str]:
    problems = []
    for name, table, check_key, check_value in (
        ("requirements", data.get("requirements", {}), _nonempty, _nonempty),
        ("checks.phases", checks.get("phases", {}), _positive_id, _string_list),
        ("checks.rationale", checks.get("rationale", {}), _positive_id, _nonempty),
    ):
        if not isinstance(table, dict) or not all(check_key(key) and check_value(val) for key, val in table.items()):
            problems.append(f"[{name}] must map valid names or phase IDs to non-empty strings or command lists")

    verification = data.get("verification", {})
    if not isinstance(verification, dict):
        return [*problems, "[verification] must be a table"]
    for case_id, case in verification.items():
        if not _positive_id(case_id) or not isinstance(case, dict):
            problems.append("[verification] must map positive case IDs to tables")
            continue
        for field, check_value, expected in (
            *((field, _nonempty, "a non-empty string") for field in _VERIFICATION_TEXT_FIELDS),
            *((field, _string_list, "a list of non-empty strings") for field in _VERIFICATION_LIST_FIELDS),
        ):
            if not check_value(case.get(field)):
                problems.append(f'[verification."{case_id}"].{field} must be {expected}')
        if case.keys() - set(_VERIFICATION_TEXT_FIELDS + _VERIFICATION_LIST_FIELDS):
            problems.append(f'[verification."{case_id}"] contains unknown fields')
    return problems


def _normalize_run_dict(data: dict[str, Any], *, allow_pending: bool = True) -> dict[str, Any]:
    problems = validate_run_executors(data, allow_pending=allow_pending)
    finish = data.get("finish")
    if not isinstance(finish, dict) or finish.get("how", "ff-only") not in FINISH_MODES:
        problems.append("invalid [finish].how (expected ff-only|no-ff|merge-request)")
    elif not isinstance(finish.get("target", "main"), str) or not str(finish.get("target", "main")).strip():
        problems.append("invalid [finish].target")

    checks = data.get("checks", {})
    if not isinstance(checks, dict):
        problems.append("[checks] must be a table")
    else:
        for key in ("phase", "full", "required"):
            val = checks.get(key, [])
            if not _string_list(val):
                problems.append(f"[checks].{key} must be a list of non-empty strings")
        if "build" in checks and not isinstance(checks["build"], str):
            problems.append("[checks].build must be a string")
        problems.extend(_run_requirement_problems(data, checks))

    runtime = data.get("runtime", {})
    if not isinstance(runtime, dict):
        problems.append("[runtime] must be a table")

    if problems:
        raise RunweldError(
            "bad-run-config",
            "; ".join(problems),
            "fix the task's `run.toml` before proceeding",
        )
    assert isinstance(finish, dict) and isinstance(checks, dict) and isinstance(runtime, dict)

    workspace_mode = validate_workspace_mode(runtime.get("workspace"))
    env_files = validate_env_files(runtime.get("env_files"))
    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "release": str(data.get("release") or __version__),
        **({"profile": data["profile"]} if "profile" in data else {}),
        "executors": data.get("executors", {}),
        **({"tiers": data["tiers"]} if "tiers" in data else {}),
        "checks": {
            "phase": list(checks.get("phase", [])),
            "full": list(checks.get("full", [])),
            "required": list(checks.get("required", [])),
            "phases": checks.get("phases", {}),
            "rationale": checks.get("rationale", {}),
            **({"build": checks["build"]} if checks.get("build") else {}),
        },
        "requirements": data.get("requirements", {}),
        "verification": data.get("verification", {}),
        "runtime": {
            "setup": str(runtime.get("setup", "")),
            "port": bool(runtime.get("port", False)),
            "data_dir": bool(runtime.get("data_dir", False)),
            "workspace": workspace_mode,
            "env_files": env_files,
            **({"dev": str(runtime["dev"])} if runtime.get("dev") else {}),
            **({"url": str(runtime["url"])} if runtime.get("url") else {}),
            **({"e2e": str(runtime["e2e"])} if runtime.get("e2e") else {}),
        },
        "finish": {
            "how": finish.get("how", "ff-only"),
            "target": str(finish.get("target", "main")).strip(),
            "delete_backups": bool(finish.get("delete_backups", True)),
            "delete_branch": bool(finish.get("delete_branch", True)),
        },
    }
    if isinstance(data.get("run"), dict) and data["run"]:
        out["run"] = dict(data["run"])
    return out


def write_task_run_toml(task_dir: Path, run_cfg: dict[str, Any]) -> Path:
    cfg = _normalize_run_dict({"finish": {}, **run_cfg})
    path = task_dir / TASK_RUN_FILENAME
    atomic_write_text(path, format_task_run_toml(cfg))
    return path


def require_draft_run(state: dict[str, Any]) -> None:
    require_active_task(state)
    if (state.get("plan") or {}).get("approved") or state.get("stage") not in ("clarify", "prototype", "spec", "plan"):
        raise RunweldError("frozen-run-config", "task executor settings can only be changed in a draft")


def read_task_run_toml(
    task_dir: Path,
    *,
    fallback: dict[str, Any] | None = None,
    direct: bool = False,
    allow_pending: bool = True,
) -> tuple[dict[str, Any], Path | None]:
    """Read and validate `<task>/run.toml` if present, or fall back to state['run']."""
    path = task_dir / TASK_RUN_FILENAME
    if not path.exists():
        if fallback is not None:
            return _normalize_run_dict(fallback, allow_pending=allow_pending), None
        raise RunweldError("missing-run-toml", f"{path} does not exist", "start the task via `runweld task start`")
    if path.is_symlink() or not path.is_file():
        raise RunweldError("bad-run-config", f"{path} must be a regular file", "replace it with a valid TOML file")
    try:
        raw = tomllib.loads(read_task_text(path, direct=direct))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise RunweldError("bad-run-config", f"cannot parse {path}: {exc}", f"fix TOML syntax in {path}") from None
    return _normalize_run_dict(raw, allow_pending=allow_pending), path


def require_task_workspace(state: dict[str, Any], run_cfg: dict[str, Any]) -> None:
    inherited = (state.get("run") or {}).get("runtime") or {}
    fixed = {
        "workspace": state.get("workspace") or inherited.get("workspace", "worktree"),
        "env_files": inherited.get("env_files", []),
    }
    changed = [f"[runtime].{key} is fixed at task start" for key, value in fixed.items() if run_cfg["runtime"][key] != value]
    if changed:
        raise RunweldError("bad-run-config", "; ".join(changed), "restore these settings in the task's `run.toml`")


def effective_task_run(task_dir: Path, state: dict[str, Any], *, direct: bool = False) -> tuple[dict[str, Any], str, bool]:
    """Return (run_cfg, source, drifted_since_approval).

    Before `plan approve`, `<task>/run.toml` is live and editable.
    After `plan approve`, `state['run']` is the frozen approved snapshot and edits to
    `run.toml` are reported as `drifted=True` until re-approved.
    """
    approved = (state.get("plan") or {}).get("approved")
    closed = state.get("status") != "active"
    run_path = task_dir / TASK_RUN_FILENAME
    if not approved and not closed:
        cfg, used_path = read_task_run_toml(task_dir, fallback=state.get("run"), direct=direct)
        require_task_workspace(state, cfg)
        src = str(used_path) if used_path else f"task:{state['id']}"
        return cfg, src, False

    frozen = _normalize_run_dict(state["run"], allow_pending=not approved)
    drifted = False
    if approved and run_path.is_file():
        try:
            live, _ = read_task_run_toml(task_dir, direct=direct)
            drifted = sha256_json(live) != sha256_json(frozen)
        except RunweldError:
            drifted = True
    label = f"task:{state['id']} (approved)" if approved else f"task:{state['id']} ({state.get('status')})"
    return frozen, label, drifted


def executor_selection(state: dict[str, Any], run_cfg: dict[str, Any]) -> dict[str, Any]:
    """Compare the effective executor inputs to the task's accepted selection."""
    accepted = state.get("run") or {}
    inputs = {key: run_cfg.get(key) for key in ("profile", "tiers")}
    inputs["executors"] = run_cfg.get("executors", {})
    assignments = task_tier_assignments(run_cfg)
    previous_fields = {"profile": accepted.get("profile")}
    current_fields = {"profile": inputs["profile"]}
    for section, keys in (("tiers", TASK_TIER_KEYS), ("executors", NAMED_AGENT_ROLES)):
        for key in keys:
            field = f"{section}.{key}"
            previous_fields[field] = (accepted.get(section) or {}).get(key)
            current_fields[field] = (inputs[section] or {}).get(key)

    changes = []
    status = "pending"
    if assignments or accepted.get("tiers"):
        changes = [
            {"field": field, "before": previous_fields[field], "after": value}
            for field, value in current_fields.items()
            if previous_fields[field] != value
        ]
        status = "changed" if changes else "selected"
    return {
        "state": status,
        "revision": sha256_json(inputs),
        "assignments": assignments,
        "changes": changes,
    }


# ---------------------------------------------------------------------------
# Factory / Project / Task Context Resolution & SQLite State Facade
# ---------------------------------------------------------------------------

def _split_project_selector(project_arg: str, factory_arg: str | None) -> tuple[str | None, str]:
    if "/" in project_arg:
        f_part, slug = project_arg.split("/", 1)
        if factory_arg and factory_arg != f_part:
            raise RunweldError(
                "conflicting-factory",
                f"--factory {factory_arg!r} conflicts with project selector {project_arg!r}",
                "omit `--factory` or pass matching factory name",
            )
        return f_part, slug
    return factory_arg, project_arg


def infer_task_from_cwd(cwd: Path | None = None) -> TaskRef | None:
    """If cwd is inside a registered task worktree, return its TaskRef from SQLite."""
    here = (cwd or Path.cwd()).resolve()
    try:
        wt_root = current_checkout_root(here)
    except RunweldError:
        wt_root = None
    if wt_root is not None:
        found = db.get_task_by_worktree(wt_root)
        if found is not None:
            tref, st = found
            is_branch_checkout = tref.worktree.resolve() == tref.project.checkout.resolve()
            if not is_branch_checkout or st.get("status") == "active":
                return tref
    # Fallback: walk ancestor match against known worktrees if .git is temporarily unavailable.
    for task_ref, st in db.list_tasks():
        if task_ref.worktree.resolve() == task_ref.project.checkout.resolve() and st.get("status") != "active":
            continue
        try:
            here.relative_to(task_ref.worktree.resolve())
            return task_ref
        except ValueError:
            continue
    return None


def resolve_project_ref(
    cwd: Path | None = None,
    *,
    factory_name: str | None = None,
    project_slug: str | None = None,
    required: bool = True,
) -> ProjectRef | None:
    """Resolve a registered ProjectRef from explicit flags or the current Git checkout/worktree."""
    if project_slug:
        f_name, slug = _split_project_selector(project_slug, factory_name)
        matches = db.find_projects_by_slug(slug, factory_name=f_name)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            keys = ", ".join(p.key for p in matches)
            raise RunweldError(
                "ambiguous-project",
                f"project slug {slug!r} matches multiple factories: {keys}",
                "pass `--factory <name>` or `--project <factory>/<slug>`",
            )
        if required:
            hint = "run `runweld project list` or `runweld project onboard`"
            raise RunweldError("no-project", f"project {project_slug!r} is not linked on this machine", hint)
        return None

    here = (cwd or Path.cwd()).resolve()
    inferred_task = infer_task_from_cwd(here)
    if inferred_task is not None:
        if factory_name and inferred_task.project.factory.name != factory_name:
            raise RunweldError(
                "wrong-factory",
                f"current worktree belongs to factory {inferred_task.project.factory.name!r}, not {factory_name!r}",
                "omit `--factory` or pass `-p <factory>/<slug>`",
            )
        return inferred_task.project

    root = project_root(here)
    if root is not None:
        proj = db.get_project_by_checkout(root)
        if proj is not None:
            if factory_name and proj.factory.name != factory_name:
                raise RunweldError(
                    "wrong-factory",
                    f"checkout {root} belongs to factory {proj.factory.name!r}, not {factory_name!r}",
                    "omit `--factory` or pass `-p <factory>/<slug>`",
                )
            return proj
        if required:
            raise RunweldError(
                "not-onboarded",
                f"repository {root} is not linked to any Runweld factory",
                "run `runweld project onboard --factory <name>` or `runweld project link`",
            )
        return None

    if required:
        raise RunweldError(
            "no-project",
            "current directory is not inside a linked Runweld repository",
            "cd into a linked repository or pass `--project <slug>`",
        )
    return None


def resolve_task_ref(
    cwd: Path | None = None,
    *,
    factory_name: str | None = None,
    project_slug: str | None = None,
    task_id: str | None = None,
) -> TaskRef:
    """Resolve a concrete TaskRef from explicit `<task_id>` (or `<slug>/<task_id>`) or cwd worktree."""
    eff_project = project_slug
    eff_task = task_id
    if eff_task and "/" in eff_task and not eff_project:
        # Support `<slug>/<task_id>` or `<factory>/<slug>/<task_id>` shorthand.
        parts = eff_task.split("/")
        if len(parts) == 2:
            eff_project, eff_task = parts[0], parts[1]
        elif len(parts) == 3:
            factory_name = factory_name or parts[0]
            eff_project, eff_task = parts[1], parts[2]

    if eff_task:
        validate_task_id(eff_task)
        proj = resolve_project_ref(cwd, factory_name=factory_name, project_slug=eff_project, required=True)
        assert proj is not None
        found = db.get_task(proj.id, eff_task)
        if found is None:
            raise RunweldError(
                "no-task",
                f"no task named {eff_task!r} in {proj.key}",
                f"run `runweld task list -p {proj.key}` or `runweld task start {eff_task} --goal \"...\"`",
            )
        return found[0]

    inferred = infer_task_from_cwd(cwd)
    if inferred is not None:
        if factory_name and inferred.project.factory.name != factory_name:
            raise RunweldError(
                "wrong-factory",
                f"current worktree belongs to factory {inferred.project.factory.name!r}, not {factory_name!r}",
            )
        if eff_project:
            f_sel, slug_sel = _split_project_selector(eff_project, factory_name)
            if inferred.project.slug != slug_sel or (f_sel and inferred.project.factory.name != f_sel):
                raise RunweldError(
                    "no-task-selected",
                    f"no task specified for project {eff_project!r}",
                    f"pass TASK_ID or run `runweld task list -p {eff_project}`",
                )
        return inferred

    raise RunweldError(
        "no-task-selected",
        "no task specified and current directory is not inside a task worktree",
        "pass TASK_ID (or `-p <project> TASK_ID`) or run this command inside a task worktree",
    )


def list_project_tasks(
    project: ProjectRef | None = None,
    *,
    factory_name: str | None = None,
) -> list[tuple[TaskRef, dict[str, Any]]]:
    if project is not None:
        return db.list_tasks(project_id=project.id)
    return db.list_tasks(factory_name=factory_name)


def load_state(task_ref: TaskRef) -> dict[str, Any]:
    return db.load_task_state(task_ref.pk)


@contextlib.contextmanager
def mutate_state(task_ref: TaskRef) -> Iterator[dict[str, Any]]:
    with db.mutate_task_state(task_ref.pk) as state:
        prev_stage = state.get("stage")
        prev_history_len = len(state.get("history") or [])
        yield state
        new_status = str(state.get("status") or "active")
        new_stage = state.get("stage")
        new_events = list((state.get("history") or [])[prev_history_len:])
    with contextlib.suppress(OSError):
        if new_status != "active":
            dismiss_task_notifications(task_ref, include_coordinator=True, reason=f"task_{new_status}")
        elif new_stage != prev_stage:
            dismiss_task_notifications(task_ref, include_coordinator=False, reason="stage_advanced")
        elif any(isinstance(ev, dict) and ev.get("action") in NOTIFICATION_RESOLUTION_ACTIONS for ev in new_events):
            dismiss_task_notifications(task_ref, include_coordinator=False, reason="checkpoint_resolved")


def task_worktree_path(task_ref: TaskRef, state: dict[str, Any] | None = None) -> Path:
    if state and state.get("worktree"):
        raw = Path(str(state["worktree"]))
        return raw if raw.is_absolute() else (task_ref.project.checkout / raw).resolve()
    return task_ref.worktree
