"""Task worktree lifecycle (external to target repo), SQLite port allocation, and lazy setup."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
from typing import Any

from runweld.errors import RunweldError
from runweld.factory.config import read_local_secrets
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


def create_task_worktree(project: ProjectRef, task_id: str, base: str) -> tuple[str, Path, list[str]]:
    """Create a task worktree outside the target repo under `$RUNWELD_STATE_DIR/trees/<factory>/<slug>/<id>`."""
    branch, tree, managed, _orig = create_task_workspace(project, task_id, base, workspace="worktree")
    return branch, tree, managed


def _ignored_files(tree: Path) -> set[str]:
    out = git("status", "--ignored=matching", "--porcelain=v1", "-unormal", cwd=tree, check=False).stdout
    result: set[str] = set()
    for line in out.splitlines():
        if line.startswith("!! "):
            rel = norm_rel(line[3:].strip('"').rstrip("/"))
            if rel:
                result.add(rel)
    return result


def run_task_setup(task_ref: TaskRef, state: dict[str, Any], *, preview: bool = False) -> dict[str, Any]:
    """Run or preview the configured runtime setup command inside the external task worktree."""
    runtime = (state.get("run") or {}).get("runtime") or {}
    setup_cmd = (runtime.get("setup") or "").strip()
    need_port = bool(runtime.get("port", False))
    need_data = bool(runtime.get("data_dir", False))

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

    info = {
        "setup_command": setup_cmd or None,
        "already_done": bool(alloc.get("setup_done")),
        "port": port,
        "data_dir": str(data_dir_path) if need_data else None,
        "env": env_vars,
        "local_secret_env_keys": local_env_keys,
    }
    if preview or alloc.get("setup_done"):
        return info

    if setup_cmd:
        before_ignored = _ignored_files(tree)
        full_env = {**os.environ, **{str(k): str(v) for k, v in local_env.items()}, **env_vars}
        proc = subprocess.run(
            setup_cmd,
            shell=True,
            cwd=str(tree),
            env=full_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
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
