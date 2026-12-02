"""Atomic state persistence, per-task locking, and project/task discovery."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import tomllib
from typing import Any, Iterator

from runweld import __version__
from runweld.errors import RunweldError
from runweld.state.schema import (
    DATED_FOLDER_RE,
    EXECUTOR_ROLES,
    FINISH_MODES,
    SCHEMA_VERSION,
    validate_executors,
    validate_route,
    validate_task_id,
)

LOCK_FILENAME = "runweld.lock"
RUNWELD_DIR = ".runweld"
CONFIG_REL = Path(RUNWELD_DIR) / "config.toml"
TASKS_REL = Path(RUNWELD_DIR) / "tasks"
TREES_REL = Path(RUNWELD_DIR) / "trees"
TASK_RUN_FILENAME = "run.toml"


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


def format_config_toml(cfg: dict[str, Any]) -> str:
    lines: list[str] = [
        "# Runweld v8 local checkout configuration (gitignored)",
        f"schema_version = {SCHEMA_VERSION}",
        "",
    ]
    for role in EXECUTOR_ROLES:
        ec = cfg.get("executors", {}).get(role, {})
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

    route = cfg.get("route", {"grill": "ask", "prototype": "ask"})
    lines.append("[route]")
    lines.append(f"grill = {_toml_val(route.get('grill', 'ask'))}")
    lines.append(f"prototype = {_toml_val(route.get('prototype', 'ask'))}")
    lines.append("")
    return "\n".join(lines)


def format_task_run_toml(cfg: dict[str, Any], *, release: str | None = None) -> str:
    """Format editable per-task `<task>/run.toml` (frozen into state.json on `plan approve`)."""
    rel = release or cfg.get("release") or __version__
    lines: list[str] = [
        "# Runweld v8 per-task run configuration (editable until `runweld plan approve`)",
        f"schema_version = {SCHEMA_VERSION}",
        f"release = {_toml_val(str(rel))}",
        "",
    ]
    for role in EXECUTOR_ROLES:
        ec = cfg.get("executors", {}).get(role, {})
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

    route = cfg.get("route", {"grill": "ask", "prototype": "ask"})
    lines.append("[route]")
    lines.append(f"grill = {_toml_val(route.get('grill', 'ask'))}")
    lines.append(f"prototype = {_toml_val(route.get('prototype', 'ask'))}")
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

    if problems:
        raise RunweldError(
            "bad-run-config",
            "; ".join(problems),
            "fix the task's `run.toml` before proceeding",
        )

    out: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "release": str(data.get("release") or __version__),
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
            **({"dev": str(runtime["dev"])} if runtime.get("dev") else {}),
            **({"url": str(runtime["url"])} if runtime.get("url") else {}),
        },
        "finish": {
            "how": finish.get("how", "ff-only"),
            "target": str(finish.get("target", "main")).strip(),
            "delete_backups": bool(finish.get("delete_backups", True)),
            "delete_branch": bool(finish.get("delete_branch", True)),
        },
        "route": validate_route(data.get("route")),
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


def read_project_lock(project: Path) -> dict[str, Any] | None:
    path = project / LOCK_FILENAME
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise RunweldError("bad-lock", f"{path} must be a regular file", "fix or recreate runweld.lock via `runweld onboard apply`")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RunweldError("bad-lock", f"cannot parse {path}: {exc}", "repair runweld.lock or rerun `runweld onboard apply`") from None
    return data


def write_project_lock(project: Path, version: str = __version__) -> Path:
    path = project / LOCK_FILENAME
    text = (
        "# Pinned Runweld project lock\n"
        f"lock_version = {SCHEMA_VERSION}\n"
        f"version = {_toml_str(version)}\n"
    )
    atomic_write_text(path, text)
    return path


def read_project_config(project: Path, *, required: bool = True) -> dict[str, Any] | None:
    path = project / CONFIG_REL
    if not path.exists():
        if required:
            raise RunweldError(
                "not-onboarded",
                f"{path} is missing",
                "run `runweld onboard check` then `runweld onboard apply`",
            )
        return None
    if path.is_symlink() or not path.is_file():
        raise RunweldError("bad-config", f"{path} must be a regular file", "remove the invalid file and run `runweld onboard apply`")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RunweldError("bad-config", f"cannot parse {path}: {exc}", "fix .runweld/config.toml or rerun `runweld onboard apply`") from None

    problems = validate_executors(data.get("executors"))
    finish = data.get("finish", {})
    if not isinstance(finish, dict) or finish.get("how", "ff-only") not in FINISH_MODES:
        problems.append("invalid [finish].how (expected ff-only|no-ff|merge-request)")
    if problems and required:
        raise RunweldError(
            "incomplete-config",
            "; ".join(problems),
            "run `runweld onboard apply` with the missing settings",
        )
    data["route"] = validate_route(data.get("route"))
    data.setdefault("checks", {"phase": [], "full": [], "required": []})
    data.setdefault("runtime", {"setup": "", "port": False, "data_dir": False})
    fin = data.setdefault("finish", {"how": "ff-only", "target": "main", "delete_backups": True, "delete_branch": True})
    if isinstance(fin, dict):
        fin.setdefault("delete_backups", True)
        fin.setdefault("delete_branch", True)
    return data


def write_project_config(project: Path, cfg: dict[str, Any]) -> Path:
    path = project / CONFIG_REL
    atomic_write_text(path, format_config_toml(cfg))
    return path


def list_task_dirs(project: Path) -> list[tuple[str, Path]]:
    """Return sorted (task_id, task_dir) pairs under .runweld/tasks/."""
    base = project / TASKS_REL
    if not base.is_dir():
        return []
    found: list[tuple[str, Path]] = []
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        m = DATED_FOLDER_RE.match(entry.name)
        if not m:
            continue
        if (entry / "state.json").is_file():
            found.append((m.group(1), entry))
    return found


def find_task_dir(project: Path, task_id: str) -> Path | None:
    validate_task_id(task_id)
    for tid, path in list_task_dirs(project):
        if tid == task_id:
            return path
    return None


def infer_task_from_cwd(project: Path, cwd: Path | None = None) -> str | None:
    """If cwd is inside .runweld/trees/<task_id>[/...], return <task_id>."""
    here = (cwd or Path.cwd()).resolve()
    trees = (project / TREES_REL).resolve()
    try:
        rel = here.relative_to(trees)
    except ValueError:
        return None
    if not rel.parts:
        return None
    candidate = rel.parts[0]
    if find_task_dir(project, candidate) is not None:
        return candidate
    return None


def resolve_task_dir(project: Path, task_id: str | None, cwd: Path | None = None) -> tuple[str, Path]:
    """Resolve an explicit task_id or auto-detect from cwd inside a task worktree."""
    if task_id:
        tdir = find_task_dir(project, task_id)
        if tdir is None:
            raise RunweldError(
                "no-task",
                f"no task named {task_id!r}",
                "run `runweld task list` or `runweld task start <id> --goal \"...\"`",
            )
        return task_id, tdir
    inferred = infer_task_from_cwd(project, cwd)
    if inferred is not None:
        tdir = find_task_dir(project, inferred)
        if tdir is not None:
            return inferred, tdir
    raise RunweldError(
        "no-task-selected",
        "no task specified and current directory is not inside a task worktree",
        "pass TASK_ID or run this command from inside `.runweld/trees/<id>`",
    )


def load_state(task_dir: Path, *, direct: bool = False) -> dict[str, Any]:
    path = task_dir / "state.json"
    if not path.is_file():
        raise RunweldError("missing-state", f"{path} does not exist", "check the task directory")
    try:
        data = json.loads(read_task_text(path, direct=direct))
    except (OSError, json.JSONDecodeError) as exc:
        raise RunweldError("corrupt-state", f"cannot read {path}: {exc}", "restore state.json") from None
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise RunweldError(
            "bad-state-version",
            f"unsupported state schema in {path} (expected {SCHEMA_VERSION})",
            "this CLI is Runweld v8",
        )
    return data


@contextlib.contextmanager
def mutate_state(task_dir: Path) -> Iterator[dict[str, Any]]:
    """Lock state.lock, load state.json, yield dict, and atomically save on clean exit."""
    with file_lock(task_dir / "state.lock"):
        state = load_state(task_dir)
        yield state
        atomic_write_json(task_dir / "state.json", state)
