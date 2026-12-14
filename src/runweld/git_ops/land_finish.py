"""Hybrid land (backup + tree_id verification + revert) and local merge operations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from runweld.errors import RunweldError
from runweld.git_ops.verify import (
    current_branch,
    git,
    git_common_dir,
    head_sha,
    require_clean_tree,
    require_on_branch,
    tree_id,
)
from runweld.state.schema import utc_now
from runweld.state.store import file_lock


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
            raise RunweldError("no-target-branch", f"target branch {target!r} does not exist", f"create or specify an existing target branch")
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
