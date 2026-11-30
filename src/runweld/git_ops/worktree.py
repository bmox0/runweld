"""Task worktree lifecycle, port allocation, and lazy setup execution."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
from typing import Any

from runweld.errors import RunweldError
from runweld.git_ops.verify import git, norm_rel
from runweld.state.store import TREES_REL, file_lock, list_task_dirs, load_state


def _port_bindable(port: int) -> bool:
    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            continue
        with sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((addr, port))
            except OSError as exc:
                if family == socket.AF_INET6 and exc.errno in (49, 99, 97, 47):
                    continue
                return False
    return True


def allocate_port(project: Path, *, preferred: int = 4100) -> int:
    """Allocate a port not used by any other active task and currently bindable."""
    with file_lock(project / ".runweld" / ".ports.lock"):
        used: set[int] = set()
        for _tid, tdir in list_task_dirs(project):
            try:
                st = load_state(tdir)
            except RunweldError:
                continue
            if st.get("status") == "active":
                p = (st.get("alloc") or {}).get("port")
                if isinstance(p, int):
                    used.add(p)
        for candidate in range(preferred, preferred + 500):
            if candidate not in used and _port_bindable(candidate):
                return candidate
        raise RunweldError("no-port", "could not find a free local port", "close unused local servers and retry")


def create_task_worktree(project: Path, task_id: str, base: str) -> tuple[str, Path]:
    branch = f"runweld/{task_id}"
    tree = project / TREES_REL / task_id
    if tree.exists():
        raise RunweldError("tree-exists", f"worktree path {tree} already exists", "choose a different task id")
    exists = git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", cwd=project, check=False).returncode == 0
    if exists:
        raise RunweldError("branch-exists", f"branch {branch!r} already exists", "choose a different task id or delete the old branch")
    tree.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "-b", branch, str(tree), base, cwd=project)
    return branch, tree


def _ignored_files(tree: Path) -> set[str]:
    out = git("status", "--ignored", "--porcelain=v1", "-uall", cwd=tree, check=False).stdout
    result: set[str] = set()
    for line in out.splitlines():
        if line.startswith("!! "):
            result.add(norm_rel(line[3:].strip('"')))
    return result


def run_task_setup(project: Path, task_dir: Path, state: dict[str, Any], *, preview: bool = False) -> dict[str, Any]:
    """Run or preview the configured runtime setup command inside the task worktree."""
    runtime = (state.get("run") or {}).get("runtime") or {}
    setup_cmd = (runtime.get("setup") or "").strip()
    need_port = bool(runtime.get("port", False))
    need_data = bool(runtime.get("data_dir", False))

    alloc = state.setdefault("alloc", {"port": None, "data_dir": None, "setup_done": False, "setup_files": []})
    tree = project / state["worktree"]
    if not tree.is_dir():
        raise RunweldError("tree-gone", f"worktree {tree} is missing", "restore the task worktree")

    port = alloc.get("port")
    if need_port and port is None and not preview:
        port = allocate_port(project)
        alloc["port"] = port

    data_dir_path = task_dir / "artifacts" / "data"
    if need_data and not preview:
        data_dir_path.mkdir(parents=True, exist_ok=True)
        alloc["data_dir"] = str(data_dir_path)

    env_vars = {
        "RUNWELD_SOURCE_CHECKOUT": str(project),
        "RUNWELD_TASK_PATH": str(task_dir),
        "RUNWELD_WORKTREE": str(tree),
        "RUNWELD_PORT": str(port) if port is not None else "",
        "RUNWELD_DATA_DIR": str(data_dir_path) if need_data else "",
    }

    info = {
        "setup_command": setup_cmd or None,
        "already_done": bool(alloc.get("setup_done")),
        "port": port,
        "data_dir": str(data_dir_path) if need_data else None,
        "env": env_vars,
    }
    if preview or alloc.get("setup_done"):
        return info

    if setup_cmd:
        before_ignored = _ignored_files(tree)
        full_env = {**os.environ, **env_vars}
        proc = subprocess.run(setup_cmd, shell=True, cwd=str(tree), env=full_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if proc.returncode != 0:
            raise RunweldError(
                "setup-failed",
                f"setup command exited {proc.returncode}:\n{proc.stdout.strip()}",
                "fix the setup issue and rerun `runweld task setup`",
            )
        after_ignored = _ignored_files(tree)
        created = sorted(after_ignored - before_ignored)
        alloc["setup_files"] = created
        info["output"] = proc.stdout

    alloc["setup_done"] = True
    info["already_done"] = True
    return info


DISPOSABLE_CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})
DISPOSABLE_CACHE_NAMES = frozenset({".DS_Store"})
DISPOSABLE_CACHE_SUFFIXES = (".pyc", ".pyo")


def _is_disposable_cache(rel: str) -> bool:
    parts = Path(rel).parts
    if any(p in DISPOSABLE_CACHE_DIRS for p in parts):
        return True
    name = parts[-1] if parts else ""
    return name in DISPOSABLE_CACHE_NAMES or name.endswith(DISPOSABLE_CACHE_SUFFIXES)


def cleanup_task_worktree(project: Path, task_dir: Path, state: dict[str, Any]) -> list[str]:
    """Remove setup-created files, disposable caches, data_dir, and worktree; return any unknown files blocking removal."""
    tree = project / state["worktree"]
    alloc = state.get("alloc") or {}
    setup_files = set(alloc.get("setup_files") or [])

    if tree.is_dir():
        ignored = _ignored_files(tree)
        disposable = {p for p in ignored if _is_disposable_cache(p)}
        unknown = sorted(ignored - setup_files - disposable)
        if unknown:
            return unknown
        for rel in sorted(setup_files | disposable, reverse=True):
            target = tree / rel
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists() or target.is_symlink():
                target.unlink(missing_ok=True)
        git("worktree", "remove", "--force", str(tree), cwd=project)

    data_dir = alloc.get("data_dir")
    if data_dir and Path(data_dir).is_dir():
        shutil.rmtree(data_dir, ignore_errors=True)
    return []
