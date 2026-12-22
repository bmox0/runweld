"""Task workspace orchestration: branch-conflict guard, SQLite port allocation, and supervised setup."""

from __future__ import annotations

import asyncio
from contextlib import AbstractContextManager, suppress
from functools import partial
import os
from pathlib import Path
import signal
import subprocess
import time
from typing import Any, Callable

from runweld.core.io import file_lock, sha256_json
from runweld.core.models import ProjectRef, TaskRef
from runweld.core.schema import validate_workspace_mode
from runweld.errors import RunweldError
from runweld.factory.config import read_local_secrets
from runweld.git_ops.worktree import (
    _PURE_JS_INSTALL_RE,
    _ignored_files,
    _port_bindable,
    clone_worktree_deps,
    create_task_workspace as _create_task_workspace_git,
)
from runweld.state import db


def task_setup_lock(task_ref: TaskRef) -> AbstractContextManager[None]:
    """Serialize workspace setup and its state writeback with plan approval."""
    return file_lock(task_ref.task_dir / ".setup.lock", blocking=False)


def allocate_port(*, preferred: int = 4100, task_pk: int | None = None) -> int:
    """Allocate a port not used by any active task across ALL projects and currently bindable."""
    return db.allocate_port_db(preferred=preferred, is_bindable=_port_bindable, task_pk=task_pk)


def create_task_workspace(
    project: ProjectRef,
    task_id: str,
    base: str,
    *,
    workspace: str = "worktree",
    env_files: list[str] | None = None,
) -> tuple[str, Path, list[str], str | None]:
    """Create a task workspace (external worktree or in-repo branch), checking SQLite for active branch-mode tasks."""
    mode = validate_workspace_mode(workspace)
    active_branch_task_id: str | None = None
    if mode == "branch":
        for existing_ref, existing_st in db.list_tasks(project_id=project.id):
            if existing_st.get("status") == "active" and existing_st.get("workspace") == "branch":
                active_branch_task_id = existing_ref.task_id
                break
    return _create_task_workspace_git(
        project,
        task_id,
        base,
        workspace=mode,
        env_files=env_files,
        active_branch_task_id=active_branch_task_id,
    )


async def run_supervised_task_setup(task_ref: TaskRef, state: dict[str, Any], cancel: asyncio.Event) -> None:
    setup = asyncio.create_task(asyncio.to_thread(run_task_setup, task_ref, state, cancelled=cancel.is_set))
    try:
        await asyncio.shield(setup)
    except asyncio.CancelledError:
        cancel.set()
        await asyncio.gather(setup, return_exceptions=True)
        raise
    if cancel.is_set():
        raise asyncio.CancelledError


def _run_setup_process(
    task_ref: TaskRef, argv: list[str], *, env: dict[str, str] | None = None,
    cancelled: Callable[[], bool], timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    if cancelled():
        raise asyncio.CancelledError
    lease = db.get_task_lease(task_ref.pk)
    if lease is None or lease["owner_pid"] != os.getpid():
        raise RunweldError("setup-lease-missing", "the supervisor no longer owns the setup lease")
    # Wait for the lease to hold the process group before setup can write.
    gate = 'IFS= read -r start || exit 1; exec "$@" </dev/null'
    with subprocess.Popen(
        ["/bin/sh", "-c", gate, "runweld-setup", *argv],
        cwd=task_ref.worktree, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True,
    ) as proc:
        token = db.process_start_token(proc.pid)
        if not token:
            assert proc.stdin is not None
            proc.stdin.close()
            raise RunweldError("setup-process-unconfirmed", "could not identify the setup process")
        registered = False
        completed = False
        try:
            db.update_task_lease_worker(task_ref.pk, worker_pid=proc.pid, worker_pgid=proc.pid, worker_start_token=token)
            registered = True
            start: str | None = "start\n"
            deadline = time.monotonic() + timeout if timeout is not None else None
            while not cancelled():
                try:
                    out, _ = proc.communicate(start, timeout=0.1)
                except subprocess.TimeoutExpired as exc:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(argv, timeout) from exc
                    start = None
                else:
                    completed = True
                    return subprocess.CompletedProcess(argv, proc.returncode, out)
            raise asyncio.CancelledError
        finally:
            if not completed or cancelled():
                proc.poll()
                if db.pgid_matches(proc.pid, proc.pid, token):
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            if registered:
                db.update_task_lease_worker(task_ref.pk, worker_pid=None, worker_pgid=None)


def _setup_inputs(run_cfg: dict[str, Any]) -> tuple[str, bool, bool]:
    runtime = run_cfg.get("runtime") or {}
    return (runtime.get("setup") or "").strip(), bool(runtime.get("port")), bool(runtime.get("data_dir"))


def task_setup_complete(state: dict[str, Any], run_cfg: dict[str, Any]) -> bool:
    alloc = state["alloc"]
    if not alloc.get("setup_done"):
        return False
    revision = alloc.get("setup_revision") or sha256_json(_setup_inputs(state.get("run") or {}))
    return revision == sha256_json(_setup_inputs(run_cfg))


def run_task_setup(
    task_ref: TaskRef, state: dict[str, Any], *, preview: bool = False,
    cancelled: Callable[[], bool] | None = None,
    run_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run or preview the configured runtime setup command inside the external task worktree."""
    if cancelled is not None and cancelled():
        raise asyncio.CancelledError
    if run_cfg is None:
        run_cfg = state.get("run") or {}
    runtime = run_cfg.get("runtime") or {}
    setup_inputs = _setup_inputs(run_cfg)
    setup_cmd, need_port, need_data = setup_inputs
    workspace_mode = str(state.get("workspace") or runtime.get("workspace") or "worktree")

    alloc = state.setdefault(
        "alloc",
        {"port": None, "data_dir": None, "setup_done": False, "setup_files": [], "managed_files": []},
    )
    tree = task_ref.worktree
    if not tree.is_dir():
        raise RunweldError("tree-gone", f"worktree {tree} is missing", "restore the task worktree")

    already_done = task_setup_complete(state, run_cfg)
    port = alloc.get("port") if need_port else None
    if need_port and port is None and not preview:
        port = allocate_port(task_pk=task_ref.pk)
    if not preview:
        alloc["port"] = port

    data_dir_path = task_ref.task_dir / "artifacts" / "data"
    if need_data and not preview:
        data_dir_path.mkdir(parents=True, exist_ok=True)
        alloc["data_dir"] = str(data_dir_path)

    env_vars = {
        "RUNWELD_SOURCE_CHECKOUT": str(task_ref.project.checkout),
        "RUNWELD_FACTORY_PATH": str(task_ref.project.factory.root),
        "RUNWELD_PROJECT_KEY": task_ref.project.key,
        "RUNWELD_TASK_PATH": str(task_ref.task_dir),
        "RUNWELD_WORKTREE": str(tree),
        "RUNWELD_PORT": str(port) if port is not None else "",
        "RUNWELD_DATA_DIR": str(data_dir_path) if need_data else "",
    }
    secrets = read_local_secrets(task_ref.project)
    local_env = secrets.get("env") if isinstance(secrets.get("env"), dict) else {}
    local_env_keys = sorted(str(k) for k in local_env.keys())

    info: dict[str, Any] = {
        "setup_command": setup_cmd or None,
        "already_done": already_done,
        "port": port,
        "data_dir": str(data_dir_path) if need_data else None,
        "env": env_vars,
        "local_secret_env_keys": local_env_keys,
    }
    if preview or already_done:
        return info
    if cancelled is not None and cancelled():
        raise asyncio.CancelledError

    before_ignored = _ignored_files(tree)
    dep_clone: dict[str, Any] = {"cloned": [], "expected": 0, "all_cloned": False, "lockfiles_match": False}
    if workspace_mode == "worktree" and task_ref.project.checkout.resolve() != tree.resolve():
        run_clone = partial(_run_setup_process, task_ref, cancelled=cancelled, timeout=300) if cancelled is not None else None
        dep_clone = clone_worktree_deps(task_ref.project.checkout, tree, run_clone=run_clone)
        if dep_clone["cloned"]:
            alloc["cloned_deps"] = list(dep_clone["cloned"])
            info["cloned_deps"] = list(dep_clone["cloned"])

    skip_pure_install = bool(
        dep_clone["all_cloned"]
        and dep_clone["lockfiles_match"]
        and setup_cmd
        and _PURE_JS_INSTALL_RE.match(setup_cmd)
    )
    if skip_pure_install:
        info["setup_skipped_reason"] = "dependencies CoW-cloned from checkout and lockfiles match"
    elif setup_cmd:
        non_empty_local_env = {str(k): str(v) for k, v in local_env.items() if str(v) != ""}
        full_env = {**os.environ, **non_empty_local_env, **env_vars}
        if cancelled is None:
            proc = subprocess.run(
                setup_cmd, shell=True, cwd=str(tree), env=full_env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
        else:
            proc = _run_setup_process(task_ref, ["/bin/sh", "-c", setup_cmd], env=full_env, cancelled=cancelled)
            if cancelled():
                raise asyncio.CancelledError
        if proc.returncode != 0:
            raise RunweldError(
                "setup-failed",
                f"setup command exited {proc.returncode}:\n{proc.stdout.strip()}",
                "fix the setup issue and rerun `runweld task setup`",
            )
        info["output"] = proc.stdout

    created = _ignored_files(tree) - before_ignored
    if created:
        alloc["setup_files"] = sorted(created.union(alloc.get("setup_files") or ()))

    alloc["setup_done"] = True
    alloc["setup_revision"] = sha256_json(setup_inputs)
    info["already_done"] = True
    return info
