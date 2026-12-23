"""Read-only Git queries, branch/cleanliness checks, and territory verification."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

from runweld.core.io import sha256_text
from runweld.errors import RunweldError

GIT_REPO_ENV_VARS: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_CEILING_DIRECTORIES",
)


def _clean_git_env(cwd: Path | None) -> dict[str, str] | None:
    if cwd is None or not any(k in os.environ for k in GIT_REPO_ENV_VARS):
        return None
    env = dict(os.environ)
    for k in GIT_REPO_ENV_VARS:
        env.pop(k, None)
    return env


def git(*args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        env=_clean_git_env(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise RunweldError("git-error", f"git {' '.join(args)} failed: {detail}")
    return proc


def project_root(cwd: Path | None = None) -> Path | None:
    """Return the main repository checkout root even when invoked from a linked worktree."""
    proc = git("worktree", "list", "--porcelain", cwd=cwd, check=False)
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            if line.startswith("worktree "):
                return Path(line.removeprefix("worktree ").strip()).resolve()
    top = git("rev-parse", "--show-toplevel", cwd=cwd, check=False)
    if top.returncode != 0:
        return None
    return Path(top.stdout.strip()).resolve()


def require_project_root(cwd: Path | None = None) -> Path:
    root = project_root(cwd)
    if root is None:
        raise RunweldError(
            "no-repo",
            "current directory is not inside a Git repository",
            "run this command inside a Git checkout or run `git init`",
        )
    return root


def current_checkout_root(cwd: Path | None = None) -> Path:
    """Return the active Git working tree root (a task worktree if inside one, else main checkout)."""
    top = git("rev-parse", "--show-toplevel", cwd=cwd, check=False)
    if top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip()).resolve()
    return require_project_root(cwd)


def git_common_dir(project: Path) -> Path:
    out = git("rev-parse", "--git-common-dir", cwd=project).stdout.strip()
    p = Path(out)
    return p if p.is_absolute() else (project / p).resolve()


def has_head_commit(project: Path) -> bool:
    return git("rev-parse", "--verify", "HEAD^{commit}", cwd=project, check=False).returncode == 0


def git_remote_url(project: Path, remote: str = "origin") -> str:
    proc = git("remote", "get-url", remote, cwd=project, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def is_tracked_in_head(project: Path, relpath: str) -> bool:
    proc = git("ls-files", "--error-unmatch", relpath, cwd=project, check=False)
    return proc.returncode == 0


def resolve_commit(repo: Path, ref: str) -> str:
    proc = git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=repo, check=False)
    if proc.returncode != 0:
        raise RunweldError("bad-ref", f"commit {ref!r} does not exist", "pass a valid Git commit or branch")
    return proc.stdout.strip()


def head_sha(tree: Path) -> str:
    return resolve_commit(tree, "HEAD")


def tree_id(tree: Path, rev: str = "HEAD") -> str:
    proc = git("rev-parse", "--verify", f"{rev}^{{tree}}", cwd=tree, check=False)
    if proc.returncode != 0:
        raise RunweldError("bad-ref", f"cannot resolve tree for {rev!r}")
    return proc.stdout.strip()


def current_branch(tree: Path) -> str | None:
    proc = git("symbolic-ref", "--short", "-q", "HEAD", cwd=tree, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def require_on_branch(tree: Path, expected_branch: str) -> None:
    if not tree.is_dir():
        raise RunweldError("tree-gone", f"task worktree {tree} does not exist", "restore the worktree or recreate it")
    proc = git("symbolic-ref", "--short", "-q", "HEAD", cwd=tree, check=False)
    if proc.returncode == 0:
        actual = proc.stdout.strip()
        if actual == expected_branch:
            return
    else:
        stderr = (proc.stderr or "").strip()
        if stderr:
            raise RunweldError(
                "git-error",
                f"cannot determine Git branch in worktree {tree}: {stderr}",
                f"inspect `{tree}` with `git status` and ensure Git can access the worktree",
            )
        head_proc = git("rev-parse", "--short", "--verify", "HEAD", cwd=tree, check=False)
        if head_proc.returncode != 0:
            detail = (head_proc.stderr or head_proc.stdout).strip() or f"exit {head_proc.returncode}"
            raise RunweldError(
                "git-error",
                f"cannot inspect HEAD in worktree {tree}: {detail}",
                f"inspect `{tree}` with `git status` and restore the worktree if needed",
            )
        actual = f"detached HEAD at {head_proc.stdout.strip()}"
    raise RunweldError(
        "wrong-branch",
        f"worktree {tree} is on branch {actual!r}, expected {expected_branch!r}",
        f"checkout `{expected_branch}` in `{tree}`",
    )


def status_porcelain(tree: Path) -> list[str]:
    out = git("status", "--porcelain=v1", "-uall", cwd=tree).stdout
    return [line for line in out.splitlines() if line.strip()]


def dirty_paths(tree: Path) -> list[str]:
    paths: list[str] = []
    for line in status_porcelain(tree):
        raw = line[3:]
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1]
        paths.append(norm_rel(raw.strip('"')))
    return paths


def tracked_dirty_paths(tree: Path) -> list[str]:
    """Return tracked/staged modified paths in `tree`, ignoring untracked files."""
    out = git("status", "--porcelain=v1", "--untracked-files=no", cwd=tree).stdout
    paths: list[str] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        raw = line[3:]
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1]
        paths.append(norm_rel(raw.strip('"')))
    return paths


def tracked_worktree_fingerprint(tree: Path) -> tuple[str, str, str]:
    """Return `(head_sha, diff_head_hash, diff_cached_hash)` covering tracked & staged content only."""
    head = head_sha(tree)
    diff_head = git("diff", "HEAD", cwd=tree).stdout
    diff_cached = git("diff", "--cached", cwd=tree).stdout
    return (head, sha256_text(diff_head), sha256_text(diff_cached))


def require_clean_tree(tree: Path) -> None:
    dirty = dirty_paths(tree)
    if dirty:
        sample = ", ".join(dirty[:5])
        raise RunweldError(
            "dirty-tree",
            f"worktree {tree} has uncommitted changes ({sample})",
            "commit or stash changes before continuing",
        )


def is_ancestor(tree: Path, older: str, newer: str = "HEAD") -> bool:
    return git("merge-base", "--is-ancestor", older, newer, cwd=tree, check=False).returncode == 0


def commit_is_after_base(tree: Path, base: str, commit: str) -> bool:
    sha = resolve_commit(tree, commit)
    base_sha = resolve_commit(tree, base)
    if sha == base_sha:
        return False
    return is_ancestor(tree, base_sha, sha) and is_ancestor(tree, sha, "HEAD")


def changed_files_in_commit(tree: Path, commit: str) -> list[str]:
    # `-m` ensures merge commits report all changed files too.
    out = git("diff-tree", "--no-commit-id", "--name-only", "-r", "-m", commit, cwd=tree).stdout
    return sorted({norm_rel(line) for line in out.splitlines() if line.strip()})


def changed_files_range(tree: Path, base: str, head: str = "HEAD") -> list[str]:
    out = git("diff", "--name-only", f"{base}..{head}", cwd=tree).stdout
    return sorted({norm_rel(line) for line in out.splitlines() if line.strip()})


def diff_range(tree: Path, base: str, head: str = "HEAD") -> str:
    """Return the unified diff for `base..head` without color or external diff drivers."""
    return git("diff", "--no-color", "--no-ext-diff", "-U3", f"{base}..{head}", cwd=tree).stdout


def norm_rel(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/")


def path_inside_roots(path: str, roots: list[str]) -> bool:
    p = norm_rel(path)
    for raw in roots:
        r = norm_rel(raw)
        if not r or r == ".":
            return True
        if p == r or p.startswith(r + "/"):
            return True
    return False


def paths_overlap(a: str, b: str) -> bool:
    return path_inside_roots(a, [b]) or path_inside_roots(b, [a])
