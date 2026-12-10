"""Runweld v9 persistence facade: SQLite WAL task state, atomic artifact I/O, and context resolution."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import tomllib
from typing import Any, Iterator

from runweld import __version__
from runweld.errors import RunweldError
from runweld.factory.models import ProjectRef, TaskRef
from runweld.git_ops.verify import current_checkout_root, project_root
from runweld.state import db
from runweld.state.schema import (
    ALL_EXECUTOR_KEYS,
    EXECUTOR_ROLES,
    FINISH_MODES,
    SCHEMA_VERSION,
    validate_env_files,
    validate_executors,
    validate_task_id,
    validate_workspace_mode,
)

TASK_RUN_FILENAME = "run.toml"
EPHEMERAL_TASK_DIRS = ("briefs", "logs")


def cleanup_ephemeral_task_files(task_dir: Path) -> list[str]:
    """Remove ephemeral per-task directories (`briefs/`, `logs/`) without touching permanent artifacts."""
    removed: list[str] = []
    for name in EPHEMERAL_TASK_DIRS:
        target = task_dir / name
        if target.is_symlink():
            target.unlink()
            removed.append(name)
        elif target.is_dir():
            shutil.rmtree(target, ignore_errors=False)
            removed.append(name)
    return removed


def _open_direct_file(name: str, flags: int) -> int:
    path = Path(name)
    if not path.is_absolute() or not path.name or ".." in path.parts:
        raise FileNotFoundError(name)
    directories = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.anchor, directories)
    try:
        # Each lookup stays anchored to the directory already opened without following links.
        for part in path.parts[1:-1]:
            child = os.open(part, directories, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FileNotFoundError(name)
        except BaseException:
            os.close(fd)
            raise
        return fd
    finally:
        os.close(parent)


def read_direct_bytes(path: Path) -> bytes:
    with open(path, "rb", opener=_open_direct_file) as file:
        return file.read()


def read_task_text(path: Path, *, direct: bool = False) -> str:
    with open(path, encoding="utf-8", opener=_open_direct_file if direct else None) as file:
        return file.read()


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
    atomic_write_text(path, raw)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_json(obj: Any) -> str:
    return sha256_text(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


@contextlib.contextmanager
def file_lock(lock_path: Path, *, blocking: bool = True) -> Iterator[None]:
    """Process-level advisory file lock (used for target-repo Git integration merges)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as handle:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle.fileno(), flags)
        except BlockingIOError:
            raise RunweldError(
                "locked",
                f"another Runweld command holds {lock_path}",
                "wait for the other command to finish and retry",
            ) from None
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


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


def format_task_run_toml(cfg: dict[str, Any], *, release: str | None = None) -> str:
    """Format editable per-task `<task>/run.toml` (frozen into SQLite state on `plan approve`)."""
    rel = release or cfg.get("release") or __version__
    lines: list[str] = [
        "# Runweld v9 per-task run configuration (editable until `runweld plan approve`)",
        f"schema_version = {SCHEMA_VERSION}",
        f"release = {_toml_val(str(rel))}",
    ]
    raw_profile = cfg.get("profile")
    if isinstance(raw_profile, str) and raw_profile.strip():
        lines.append(f"profile = {_toml_val(raw_profile.strip())}")
    lines.append("")
    for role in ALL_EXECUTOR_KEYS:
        ec = cfg.get("executors", {}).get(role)
        if not isinstance(ec, dict) or not ec:
            continue
        lines.append(f"[executors.{role}]")
        for key in ("provider", "model", "effort"):
            if key in ec and ec[key] is not None:
                lines.append(f"{key} = {_toml_val(ec[key])}")
        lines.append("")

    checks = cfg.get("checks", {})
    lines.append("[checks]")
    for key in ("phase", "full", "required"):
        lines.append(f"{key} = {_toml_val(list(checks.get(key, [])))}")
    if checks.get("build"):
        lines.append(f"build = {_toml_val(checks['build'])}")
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
            lines.append(f"{k} = {_toml_val(v)}")
        lines.append("")

    return "\n".join(lines)


def _normalize_run_dict(data: dict[str, Any]) -> dict[str, Any]:
    problems = validate_executors(data.get("executors"))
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
            if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
                problems.append(f"[checks].{key} must be a list of non-empty strings")

    runtime = data.get("runtime", {})
    if not isinstance(runtime, dict):
        problems.append("[runtime] must be a table")

    raw_profile = data.get("profile")
    profile_val: str | None = None
    if raw_profile is not None:
        if not isinstance(raw_profile, str) or "\n" in raw_profile or "\r" in raw_profile or "\0" in raw_profile:
            problems.append("invalid profile (expected single-line string)")
        elif raw_profile.strip():
            profile_val = raw_profile.strip()

    if problems:
        raise RunweldError(
            "bad-run-config",
            "; ".join(problems),
            "fix the task's `run.toml` before proceeding",
        )

    workspace_mode = validate_workspace_mode(runtime.get("workspace")) if isinstance(runtime, dict) else "worktree"
    env_files = validate_env_files(runtime.get("env_files")) if isinstance(runtime, dict) else []
    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "release": str(data.get("release") or __version__),
        **({"profile": profile_val} if profile_val is not None else {}),
        "executors": data["executors"],
        "checks": {
            "phase": list(checks.get("phase", [])),
            "full": list(checks.get("full", [])),
            "required": list(checks.get("required", [])),
            **({"build": checks["build"]} if checks.get("build") else {}),
        },
        "runtime": {
            "setup": str(runtime.get("setup", "")),
            "port": bool(runtime.get("port", False)),
            "data_dir": bool(runtime.get("data_dir", False)),
            "workspace": workspace_mode,
            "env_files": env_files,
            **({"dev": str(runtime["dev"])} if runtime.get("dev") else {}),
            **({"url": str(runtime["url"])} if runtime.get("url") else {}),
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
    path = task_dir / TASK_RUN_FILENAME
    atomic_write_text(path, format_task_run_toml(run_cfg))
    return path


def read_task_run_toml(
    task_dir: Path,
    *,
    fallback: dict[str, Any] | None = None,
    direct: bool = False,
) -> tuple[dict[str, Any], Path | None]:
    """Read and validate `<task>/run.toml` if present, or fall back to state['run']."""
    path = task_dir / TASK_RUN_FILENAME
    if not path.exists():
        if fallback is not None:
            return _normalize_run_dict(fallback), None
        raise RunweldError("missing-run-toml", f"{path} does not exist", "start the task via `runweld task start`")
    if path.is_symlink() or not path.is_file():
        raise RunweldError("bad-run-config", f"{path} must be a regular file", "replace it with a valid TOML file")
    try:
        raw = tomllib.loads(read_task_text(path, direct=direct))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RunweldError("bad-run-config", f"cannot parse {path}: {exc}", f"fix TOML syntax in {path}") from None
    return _normalize_run_dict(raw), path


def effective_task_run(task_dir: Path, state: dict[str, Any], *, direct: bool = False) -> tuple[dict[str, Any], str, bool]:
    """Return (run_cfg, source, drifted_since_approval).

    Before `plan approve`, `<task>/run.toml` is live and editable.
    After `plan approve`, `state['run']` is the frozen approved snapshot and edits to
    `run.toml` are reported as `drifted=True` until re-approved.
    """
    approved = (state.get("plan") or {}).get("approved")
    run_path = task_dir / TASK_RUN_FILENAME
    if not approved:
        cfg, used_path = read_task_run_toml(task_dir, fallback=state.get("run"), direct=direct)
        src = str(used_path) if used_path else f"task:{state['id']}"
        return cfg, src, False

    frozen = _normalize_run_dict(state["run"])
    drifted = False
    if run_path.is_file():
        try:
            live, _ = read_task_run_toml(task_dir, direct=direct)
            drifted = sha256_json(live) != sha256_json(frozen)
        except RunweldError:
            drifted = True
    return frozen, f"task:{state['id']} (approved)", drifted


# ---------------------------------------------------------------------------
# v9 Factory / Project / Task Context Resolution & SQLite State Facade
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
            hint = f"run `runweld project list` or `runweld project onboard`"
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
        yield state


def task_worktree_path(task_ref: TaskRef, state: dict[str, Any] | None = None) -> Path:
    if state and state.get("worktree"):
        raw = Path(str(state["worktree"]))
        return raw if raw.is_absolute() else (task_ref.project.checkout / raw).resolve()
    return task_ref.worktree
