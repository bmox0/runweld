"""Task worktree lifecycle (external to target repo), SQLite port allocation, and lazy setup."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from functools import partial
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any, Callable

from runweld.errors import RunweldError
from runweld.factory.config import read_local_secrets
from runweld.factory.detect import find_node_modules_dirs
from runweld.factory.models import ProjectRef, TaskRef
from runweld.git_ops.verify import current_branch, git, git_common_dir, is_tracked_in_head, norm_rel, require_clean_tree
from runweld.state import db
from runweld.state.schema import validate_env_files, validate_workspace_mode

EXCLUDE_MARKER = "# runweld:managed-agents"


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


def allocate_port(*, preferred: int = 4100, task_pk: int | None = None) -> int:
    """Allocate a port not used by any active task across ALL projects and currently bindable."""
    return db.allocate_port_db(preferred=preferred, is_bindable=_port_bindable, task_pk=task_pk)


def _ensure_local_exclude(checkout: Path, entry: str) -> None:
    """Record an ignored pattern in `<git_common_dir>/info/exclude` (never touches `.gitignore`)."""
    exclude_path = git_common_dir(checkout) / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    lines = [line.strip() for line in existing.splitlines()]
    if entry in lines:
        return
    sep = "" if (not existing or existing.endswith("\n")) else "\n"
    addition = f"{EXCLUDE_MARKER}\n{entry}\n"
    exclude_path.write_text(existing + sep + addition, encoding="utf-8")


def _link_factory_agents_if_safe(project: ProjectRef, tree: Path) -> list[str]:
    """If factory has `projects/<slug>/AGENTS.md` and repo does NOT track `AGENTS.md`, symlink it invisibly."""
    src = project.agents_path
    if not src.is_file():
        return []
    if is_tracked_in_head(project.checkout, "AGENTS.md"):
        return []
    dest = tree / "AGENTS.md"
    if dest.exists() or dest.is_symlink():
        return []
    _ensure_local_exclude(project.checkout, "/AGENTS.md")
    dest.symlink_to(src.resolve())
    return ["AGENTS.md"]


def _copy_env_files(checkout: Path, tree: Path, env_files: list[str]) -> list[str]:
    """Copy configured untracked/ignored env files from source checkout into the task worktree."""
    copied: list[str] = []
    src_root = checkout.resolve()
    dst_root = tree.resolve()
    if src_root == dst_root:
        return copied
    for rel in validate_env_files(env_files):
        src = (src_root / rel)
        if src.is_symlink() or not src.is_file():
            continue
        try:
            src.resolve().relative_to(src_root)
        except ValueError:
            continue
        dst = dst_root / rel
        if dst.exists() or dst.is_symlink():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(norm_rel(rel))
    return copied


def create_task_workspace(
    project: ProjectRef,
    task_id: str,
    base: str,
    *,
    workspace: str = "worktree",
    env_files: list[str] | None = None,
) -> tuple[str, Path, list[str], str | None]:
    """Create a task workspace (external worktree or in-repo branch) and return (branch, tree, managed, original_branch)."""
    mode = validate_workspace_mode(workspace)
    branch = f"runweld/{task_id}"
    exists = git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", cwd=project.checkout, check=False).returncode == 0
    if exists:
        raise RunweldError(
            "branch-exists",
            f"branch {branch!r} already exists",
            "choose a different task id or delete the old branch",
        )

    if mode == "branch":
        for existing_ref, existing_st in db.list_tasks(project_id=project.id):
            if existing_st.get("status") == "active" and existing_st.get("workspace") == "branch":
                raise RunweldError(
                    "branch-workspace-busy",
                    f"active branch-mode task `{existing_ref.task_id}` already occupies {project.checkout}",
                    "finish/cancel it first or use `--workspace worktree` for parallel tasks",
                )
        require_clean_tree(project.checkout)
        orig_branch = current_branch(project.checkout)
        git("checkout", "-b", branch, base, cwd=project.checkout)
        return branch, project.checkout.resolve(), [], orig_branch

    tree = project.trees_root / task_id
    if tree.exists():
        raise RunweldError("tree-exists", f"worktree path {tree} already exists", "choose a different task id")
    tree.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "-b", branch, str(tree), base, cwd=project.checkout)
    managed = _link_factory_agents_if_safe(project, tree)
    if env_files:
        managed.extend(_copy_env_files(project.checkout, tree, list(env_files)))
    return branch, tree.resolve(), managed, None


def _ignored_files(tree: Path) -> set[str]:
    out = git("status", "--ignored=matching", "--porcelain=v1", "-unormal", cwd=tree, check=False).stdout
    result: set[str] = set()
    for line in out.splitlines():
        if line.startswith("!! "):
            rel = norm_rel(line[3:].strip('"').rstrip("/"))
            if rel:
                result.add(rel)
    return result


_JS_LOCKFILES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lock", "bun.lockb")
_PURE_JS_INSTALL_RE = re.compile(
    r"^\s*(?:npm\s+(?:ci|install|i)|pnpm\s+(?:install|i)|yarn(?:\s+install)?|bun\s+(?:install|i))"
    r"(?:\s+--[a-z0-9-]+(?:=\S+)?)*\s*$",
    re.IGNORECASE,
)


def _lockfiles_match(src_root: Path, dst_root: Path) -> bool:
    found_any = False
    for name in _JS_LOCKFILES:
        a = src_root / name
        b = dst_root / name
        if not a.is_file() and not b.is_file():
            continue
        if a.is_file() != b.is_file():
            return False
        found_any = True
        try:
            if a.read_bytes() != b.read_bytes():
                return False
        except OSError:
            return False
    return found_any


def clone_worktree_deps(
    checkout: Path, tree: Path, *, run_clone: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Copy-on-write clone `node_modules` from `checkout` into `tree` (APFS `cp -cR` on macOS, reflink on Linux)."""
    src_root = checkout.resolve()
    dst_root = tree.resolve()
    if src_root == dst_root or sys.platform == "win32":
        return {"cloned": [], "expected": 0, "all_cloned": False, "lockfiles_match": False}
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        return {"cloned": [], "expected": 0, "all_cloned": False, "lockfiles_match": False}

    rel_dirs = find_node_modules_dirs(src_root)
    if not rel_dirs:
        return {"cloned": [], "expected": 0, "all_cloned": False, "lockfiles_match": False}

    eligible_dirs = [rel for rel in rel_dirs if (dst_root / rel).parent.is_dir()]
    if not eligible_dirs:
        return {"cloned": [], "expected": 0, "all_cloned": False, "lockfiles_match": False}

    cloned: list[str] = []
    already_present = 0
    for rel in eligible_dirs:
        src = src_root / rel
        dst = dst_root / rel
        if dst.exists() or dst.is_symlink():
            already_present += 1
            continue
        cmd = ["cp", "-cR", str(src), str(dst)] if sys.platform == "darwin" else ["cp", "-R", "--reflink=auto", str(src), str(dst)]
        try:
            proc = run_clone(cmd) if run_clone is not None else subprocess.run(
                cmd, cwd=str(dst_root), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300,
            )
        except asyncio.CancelledError:
            shutil.rmtree(dst, ignore_errors=True)
            raise
        except (OSError, subprocess.TimeoutExpired):
            shutil.rmtree(dst, ignore_errors=True)
            continue
        if proc.returncode == 0:
            cloned.append(rel)
        else:
            shutil.rmtree(dst, ignore_errors=True)

    all_cloned = bool(eligible_dirs) and (len(cloned) + already_present == len(eligible_dirs))
    return {
        "cloned": cloned,
        "expected": len(eligible_dirs),
        "all_cloned": all_cloned,
        "lockfiles_match": all_cloned and _lockfiles_match(src_root, dst_root),
    }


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
                except subprocess.TimeoutExpired:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(argv, timeout)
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


def run_task_setup(
    task_ref: TaskRef, state: dict[str, Any], *, preview: bool = False,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run or preview the configured runtime setup command inside the external task worktree."""
    if cancelled is not None and cancelled():
        raise asyncio.CancelledError
    runtime = (state.get("run") or {}).get("runtime") or {}
    setup_cmd = (runtime.get("setup") or "").strip()
    need_port = bool(runtime.get("port", False))
    need_data = bool(runtime.get("data_dir", False))
    workspace_mode = str(state.get("workspace") or runtime.get("workspace") or "worktree")

    alloc = state.setdefault(
        "alloc",
        {"port": None, "data_dir": None, "setup_done": False, "setup_files": [], "managed_files": []},
    )
    tree = task_ref.worktree
    if not tree.is_dir():
        raise RunweldError("tree-gone", f"worktree {tree} is missing", "restore the task worktree")

    port = alloc.get("port")
    if need_port and port is None and not preview:
        port = allocate_port(task_pk=task_ref.pk)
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
        "already_done": bool(alloc.get("setup_done")),
        "port": port,
        "data_dir": str(data_dir_path) if need_data else None,
        "env": env_vars,
        "local_secret_env_keys": local_env_keys,
    }
    if preview or alloc.get("setup_done"):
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

    after_ignored = _ignored_files(tree)
    created = sorted(after_ignored - before_ignored)
    if created:
        alloc["setup_files"] = created

    alloc["setup_done"] = True
    info["already_done"] = True
    return info


DISPOSABLE_CACHE_DIRS = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        ".pnpm-store",
        "dist",
        "out",
        "build",
        "coverage",
        ".turbo",
        ".vite",
        ".cache",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".parcel-cache",
        "DerivedData",
        ".gradle",
        "target",
    }
)
DISPOSABLE_CACHE_NAMES = frozenset({".DS_Store"})
DISPOSABLE_CACHE_SUFFIXES = (".pyc", ".pyo", ".tsbuildinfo")


def _is_disposable_cache(rel: str) -> bool:
    parts = Path(rel).parts
    if any(p in DISPOSABLE_CACHE_DIRS for p in parts):
        return True
    name = parts[-1] if parts else ""
    return name in DISPOSABLE_CACHE_NAMES or name.endswith(DISPOSABLE_CACHE_SUFFIXES)


def _is_covered_by(rel: str, roots: set[str]) -> bool:
    norm = norm_rel(rel)
    if not norm or not roots:
        return False
    if norm in roots:
        return True
    parts = norm.split("/")
    for idx in range(1, len(parts)):
        if "/".join(parts[:idx]) in roots:
            return True
    return False


def _dir_leaf_unknowns(tree: Path, rel_dir: str, known_roots: set[str]) -> list[str] | None:
    """Backward-compat check when older tasks recorded leaf files inside an ignored directory."""
    target = tree / rel_dir
    if target.is_symlink() or not target.is_dir():
        return None
    prefix = rel_dir + "/"
    if not any(r.startswith(prefix) for r in known_roots):
        return None
    extra_unknown: list[str] = []
    for root_str, dirnames, filenames in os.walk(target, followlinks=False):
        root_path = Path(root_str)
        kept_dirs: list[str] = []
        for dname in dirnames:
            dpath = root_path / dname
            drel = norm_rel(str(dpath.relative_to(tree)))
            if _is_covered_by(drel, known_roots) or _is_disposable_cache(drel):
                continue
            if dpath.is_symlink():
                extra_unknown.append(drel)
            else:
                kept_dirs.append(dname)
        dirnames[:] = kept_dirs
        for fname in filenames:
            fpath = root_path / fname
            frel = norm_rel(str(fpath.relative_to(tree)))
            if not (_is_covered_by(frel, known_roots) or _is_disposable_cache(frel)):
                extra_unknown.append(frel)
    return extra_unknown


def cleanup_task_worktree(task_ref: TaskRef, state: dict[str, Any]) -> list[str]:
    """Remove managed/setup files, disposable caches, data_dir, and external worktree; return unknown blockers."""
    tree = task_ref.worktree
    alloc = state.get("alloc") or {}
    setup_files = {norm_rel(p) for p in (alloc.get("setup_files") or []) if isinstance(p, str) and norm_rel(p)}
    managed_files = {norm_rel(p) for p in (alloc.get("managed_files") or []) if isinstance(p, str) and norm_rel(p)}
    is_branch_mode = (
        state.get("workspace") == "branch"
        or tree.resolve() == task_ref.project.checkout.resolve()
    )

    if is_branch_mode:
        if tree.is_dir() and current_branch(tree) == state.get("branch"):
            target = state.get("original_branch") or ((state.get("run") or {}).get("finish") or {}).get("target") or "main"
            if git("show-ref", "--verify", "--quiet", f"refs/heads/{target}", cwd=tree, check=False).returncode == 0:
                git("checkout", target, cwd=tree, check=False)
    elif tree.is_dir():
        known_roots = setup_files | managed_files
        ignored = _ignored_files(tree)
        removable_ignored: set[str] = set()
        unknown_list: list[str] = []
        for rel in sorted(ignored):
            if _is_covered_by(rel, known_roots) or _is_disposable_cache(rel):
                removable_ignored.add(rel)
                continue
            leaf_unknowns = _dir_leaf_unknowns(tree, rel, known_roots)
            if leaf_unknowns is not None:
                if leaf_unknowns:
                    unknown_list.extend(leaf_unknowns)
                else:
                    removable_ignored.add(rel)
                continue
            unknown_list.append(rel)
        unknown = sorted(set(unknown_list))
        if unknown:
            return unknown
        for rel in sorted(known_roots | removable_ignored, reverse=True):
            target = tree / rel
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists() or target.is_symlink():
                target.unlink(missing_ok=True)
        git("worktree", "remove", "--force", str(tree), cwd=task_ref.project.checkout)

    data_dir = alloc.get("data_dir")
    if data_dir and Path(data_dir).is_dir():
        shutil.rmtree(data_dir, ignore_errors=True)
    return []
