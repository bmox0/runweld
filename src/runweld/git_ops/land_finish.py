"""Hybrid land (backup + tree_id verification + revert) and local merge operations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from runweld.core.io import file_lock
from runweld.core.schema import utc_now
from runweld.errors import RunweldError
from runweld.git_ops.verify import (
    changed_files_range,
    current_branch,
    git,
    git_common_dir,
    head_sha,
    is_ancestor,
    norm_rel,
    require_clean_tree,
    require_on_branch,
    resolve_commit,
    tree_id,
)


def _fmt_paths(paths: list[str], *, limit: int = 8) -> str:
    shown = ", ".join(paths[:limit])
    extra = len(paths) - limit
    return f"{shown} (+{extra} more)" if extra > 0 else shown


def _probe_merge_conflicts(
    tree: Path,
    *,
    target_head: str,
    task_head: str,
    merge_base: str | None,
    overlapping_files: list[str],
) -> tuple[bool, list[str]]:
    """Run an in-memory merge-tree check without touching any working tree, branch, or index."""
    if merge_base is None:
        return True, []

    proc = git(
        "merge-tree",
        "--write-tree",
        "--name-only",
        "--no-messages",
        "-z",
        target_head,
        task_head,
        cwd=tree,
        check=False,
    )
    if proc.returncode == 0:
        return False, []
    if proc.returncode == 1:
        parts = proc.stdout.split("\0")
        # Element 0 is the toplevel tree OID; remaining non-empty entries are conflicted paths.
        conflicts = sorted({norm_rel(p) for p in parts[1:] if p.strip()})
        return True, conflicts

    # Fallback for older Git (< 2.38) that does not support `--write-tree`.
    legacy = git("merge-tree", merge_base, target_head, task_head, cwd=tree, check=False)
    if legacy.returncode == 0:
        out = legacy.stdout
        if "<<<<<<<" in out or "changed in both" in out or "added in both" in out or "removed in " in out:
            found: set[str] = set()
            for line in out.splitlines():
                stripped = line.strip()
                if stripped.startswith(("our ", "their ", "base ")):
                    tokens = stripped.split(None, 3)
                    if len(tokens) == 4 and tokens[3].strip():
                        found.add(norm_rel(tokens[3]))
            return True, sorted(found) if found else list(overlapping_files)
        return False, []

    # If merge-tree failed unexpectedly, fall back conservatively when files overlap.
    return bool(overlapping_files), list(overlapping_files)


def check_branch_divergence(
    project: Path,
    tree: Path,
    *,
    base: str,
    branch: str,
    target: str,
    how: str,
) -> dict[str, Any]:
    """Read-only inspection of divergence between task `HEAD` and live `refs/heads/<target>`.

    Never modifies working trees, branches, commits, or the Git index.
    """
    task_head = head_sha(tree)
    target_ref = f"refs/heads/{target}"
    target_exists = (
        git("show-ref", "--verify", "--quiet", target_ref, cwd=project, check=False).returncode == 0
    )
    if not target_exists:
        return {
            "target": target,
            "branch": branch,
            "how": how,
            "base": base,
            "task_head": task_head,
            "target_head": None,
            "merge_base": None,
            "target_exists": False,
            "diverged": False,
            "target_ahead_count": 0,
            "task_ahead_count": 0,
            "target_files": [],
            "task_files": [],
            "overlapping_files": [],
            "has_conflicts": False,
            "conflict_files": [],
            "can_integrate": True,
            "blocks": False,
            "warning": f"target branch `{target}` does not exist locally; skipping divergence check",
            "reason": None,
            "next_step": None,
        }

    target_head = resolve_commit(project, target_ref)

    if is_ancestor(tree, target_head, task_head):
        task_ahead = int(git("rev-list", "--count", f"{target_head}..{task_head}", cwd=tree).stdout.strip())
        return {
            "target": target,
            "branch": branch,
            "how": how,
            "base": base,
            "task_head": task_head,
            "target_head": target_head,
            "merge_base": target_head,
            "target_exists": True,
            "diverged": False,
            "target_ahead_count": 0,
            "task_ahead_count": task_ahead,
            "target_files": [],
            "task_files": [],
            "overlapping_files": [],
            "has_conflicts": False,
            "conflict_files": [],
            "can_integrate": True,
            "blocks": False,
            "warning": None,
            "reason": None,
            "next_step": None,
        }

    mb_proc = git("merge-base", target_head, task_head, cwd=tree, check=False)
    merge_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 and mb_proc.stdout.strip() else None
    target_ahead = int(git("rev-list", "--count", f"{task_head}..{target_head}", cwd=tree).stdout.strip())
    task_ahead = int(git("rev-list", "--count", f"{target_head}..{task_head}", cwd=tree).stdout.strip())

    if merge_base:
        target_files = changed_files_range(tree, merge_base, target_head)
        task_files = changed_files_range(tree, merge_base, task_head)
        overlapping_files = sorted(set(target_files) & set(task_files))
    else:
        target_files = []
        task_files = []
        overlapping_files = []

    has_conflicts, conflict_files = _probe_merge_conflicts(
        tree,
        target_head=target_head,
        task_head=task_head,
        merge_base=merge_base,
        overlapping_files=overlapping_files,
    )

    commits_label = f"{target_ahead} commit{'s' if target_ahead != 1 else ''}"
    mb_short = merge_base[:12] if merge_base else (base[:12] if base else "base")

    if how == "ff-only":
        can_integrate = False
        blocks = True
        warning: str | None = None
        parts = [
            f"target branch `{target}` moved ahead by {commits_label} ({target_head[:12]}) "
            f"since {mb_short}; fast-forward (`ff-only`) integration of `{branch}` is not possible"
        ]
        if conflict_files:
            parts.append(f"conflicting files: {_fmt_paths(conflict_files)}")
        elif has_conflicts:
            parts.append("merge conflicts detected")
        if overlapping_files and set(overlapping_files) != set(conflict_files):
            parts.append(f"overlapping files: {_fmt_paths(overlapping_files)}")
        elif not overlapping_files and target_files:
            parts.append(f"non-overlapping target changes ({len(target_files)} file(s))")
        reason: str | None = "; ".join(parts)
        next_step: str | None = (
            f"Sync `{branch}` onto `{target}` (rebase onto `{target}`), then re-run affected checks, review, and verification."
        )
    elif has_conflicts:
        can_integrate = False
        blocks = True
        warning = None
        parts = [
            f"target branch `{target}` moved ahead by {commits_label} ({target_head[:12]}) "
            f"and conflicts with `{branch}` under `{how}`"
        ]
        if conflict_files:
            parts.append(f"conflicting files: {_fmt_paths(conflict_files)}")
        if overlapping_files and set(overlapping_files) != set(conflict_files):
            parts.append(f"overlapping files: {_fmt_paths(overlapping_files)}")
        reason = "; ".join(parts)
        conflict_hint = _fmt_paths(conflict_files) if conflict_files else "the conflicting files"
        next_step = (
            f"Sync `{branch}` with `{target}` and resolve conflicts in {conflict_hint}, "
            "then re-run affected checks, review, and verification."
        )
    else:
        can_integrate = True
        blocks = False
        reason = None
        next_step = None
        warning = (
            f"target branch `{target}` moved ahead by {commits_label} ({target_head[:12]}); "
            f"clean `{how}` merge is still possible"
        )
        if overlapping_files:
            warning += f" (overlapping non-conflicting files: {_fmt_paths(overlapping_files)})"

    return {
        "target": target,
        "branch": branch,
        "how": how,
        "base": base,
        "task_head": task_head,
        "target_head": target_head,
        "merge_base": merge_base,
        "target_exists": True,
        "diverged": True,
        "target_ahead_count": target_ahead,
        "task_ahead_count": task_ahead,
        "target_files": target_files,
        "task_files": task_files,
        "overlapping_files": overlapping_files,
        "has_conflicts": has_conflicts,
        "conflict_files": conflict_files,
        "can_integrate": can_integrate,
        "blocks": blocks,
        "warning": warning,
        "reason": reason,
        "next_step": next_step,
    }


def next_backup_branch(project: Path, branch: str) -> str:
    n = 1
    while True:
        candidate = f"backup/{branch}-{n}"
        exists = git("show-ref", "--verify", "--quiet", f"refs/heads/{candidate}", cwd=project, check=False).returncode == 0
        if not exists:
            return candidate
        n += 1


def create_land_backup(project: Path, tree: Path, branch: str) -> dict[str, Any]:
    require_on_branch(tree, branch)
    require_clean_tree(tree)
    backup = next_backup_branch(project, branch)
    head = head_sha(tree)
    tid = tree_id(tree, "HEAD")
    git("branch", backup, head, cwd=tree)
    return {"branch": backup, "head": head, "tree_id": tid, "at": utc_now()}


def land_history_requires_summary(tree: Path, base: str, head: str) -> bool:
    return int(git("rev-list", "--count", f"{base}..{head}", cwd=tree).stdout) > 1


def verify_land_tree(tree: Path, branch: str, backup: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Verify HEAD tree matches backup tree after agent rewrites commits."""
    require_on_branch(tree, branch)
    require_clean_tree(tree)
    now_head = head_sha(tree)
    now_tid = tree_id(tree, "HEAD")
    matches = now_tid == backup["tree_id"]
    return matches, {
        "backup_branch": backup["branch"],
        "expected_tree_id": backup["tree_id"],
        "actual_tree_id": now_tid,
        "head": now_head,
        "at": utc_now(),
    }


def revert_land_backup(tree: Path, branch: str, backup: dict[str, Any], *, force: bool = False) -> str:
    require_on_branch(tree, branch)
    if not force:
        require_clean_tree(tree)
    git("reset", "--hard", backup["branch"], cwd=tree)
    return head_sha(tree)


def delete_task_backups(project: Path, backups: list[dict[str, Any]]) -> list[str]:
    deleted: list[str] = []
    for item in backups:
        b = item.get("branch")
        if not b:
            continue
        if git("show-ref", "--verify", "--quiet", f"refs/heads/{b}", cwd=project, check=False).returncode == 0:
            git("branch", "-D", b, cwd=project)
            deleted.append(b)
    return deleted


def delete_merged_branch(project: Path, branch: str) -> bool:
    """Safely delete a fully merged local task branch (`git branch -d`) once its worktree is gone."""
    if not branch:
        return False
    if git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", cwd=project, check=False).returncode != 0:
        return False
    if current_branch(project) == branch:
        return False
    proc = git("branch", "-d", branch, cwd=project, check=False)
    return proc.returncode == 0


def local_merge(
    project: Path,
    *,
    branch: str,
    target: str,
    how: str,
    message: str | None = None,
) -> dict[str, Any]:
    """Perform ff-only or no-ff merge into target branch under repository integration lock."""
    if how not in ("ff-only", "no-ff"):
        raise RunweldError("bad-finish-mode", f"local_merge called for mode {how!r}")
    if how == "no-ff" and not (message and message.strip()):
        raise RunweldError("no-message", "no-ff finish requires a merge message on the human-gate page", "re-run `runweld human-gate page write --message ...`")

    lock_file = git_common_dir(project) / "runweld-integration.lock"
    with file_lock(lock_file):
        # Verify target branch exists
        if git("show-ref", "--verify", "--quiet", f"refs/heads/{target}", cwd=project, check=False).returncode != 0:
            raise RunweldError("no-target-branch", f"target branch {target!r} does not exist", "create or specify an existing target branch")
        require_clean_tree(project)
        prev_branch = current_branch(project)
        if prev_branch != target:
            git("checkout", target, cwd=project)
        if how == "ff-only":
            proc = git("merge", "--ff-only", branch, cwd=project, check=False)
        else:
            proc = git("merge", "--no-ff", "-m", message.strip(), branch, cwd=project, check=False)
        if proc.returncode != 0:
            git("merge", "--abort", cwd=project, check=False)
            detail = (proc.stderr or proc.stdout).strip()
            raise RunweldError(
                "merge-conflict",
                f"could not merge `{branch}` into `{target}` ({how}): {detail}",
                f"run `runweld build round start --conflict \"{detail[:80]}\"` to rebase and re-verify",
            )
        merged_head = head_sha(project)
        return {"target": target, "how": how, "merged_head": merged_head}
