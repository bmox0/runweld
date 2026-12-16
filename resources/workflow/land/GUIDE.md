---
name: land
description: Prepare reviewable commits after judgment, record the landing against the judged backup, then verify the tree for Human Gate.
---

# Hybrid Land

Read shared `AGENTS.md` and [SESSIONS.md](../../references/SESSIONS.md).

Landing runs at the end of Stage 6 (`judge`) after a `pass` verdict (or a stopped verdict under the consecutive judge-round guard) so the human reviews clean, logical commits at Stage 7 (`human-gate`).

A pause at `max_auto_rounds` requires a human decision before proceeding. See [Judge](../build/references/judge.md).

## How hybrid land works

1. **Backup (CLI):** `runweld judge land backup [TASK_ID]` requires a clean worktree on the task branch matching the passed judge verdict HEAD, creates `backup/<branch>-N`, and records the exact Git `tree_id`.
2. **Prepare history (`lander`).** Aim for a single reviewable commit with the same tree. Keep a clean single commit as it stands. Explain any split or retained multi-commit history. Draft `<task>/guide.md` and the merge/PR message if required.
3. **Record landing (CLI).** Run `runweld judge land record [TASK_ID] --head <sha>` on the clean task branch. Add `--summary` for multiple commits. The record binds the judged backup and current HEAD. Moving HEAD invalidates it.
4. **Verify tree identity (CLI).** With a matching landing record and clean worktree, `runweld judge land verify [TASK_ID]` checks `HEAD^{tree} == backup^{tree}`:
   - If identical, Runweld records land verification and opens Stage 7 (`human-gate`).
   - For an explicitly accepted tree difference, record the reason with `runweld judge land accept-diff [TASK_ID] --note "<reason>"`. This also requires the landing record and the reason appears at Human Gate.
   - Otherwise, restore the exact verified backup cleanly with `runweld judge land revert [TASK_ID]` (requires a clean worktree unless `--force` is passed explicitly).

## Commands

```sh
runweld judge land backup [TASK_ID]
runweld judge land record [TASK_ID] --head <sha> [--summary "<reason>"] [--backup <ref>]
runweld judge land verify [TASK_ID]
runweld judge land accept-diff [TASK_ID] --note "<reason>"
runweld judge land revert [TASK_ID] [--force]
```

The Engine records the validated lander result before verifying the tree and publishing `<task>/guide.md`. On a tree mismatch, autonomous landing attempts a revert only if the worktree is clean and HEAD matches the lander result. Inspect the blocker and backup before resuming interrupted landing.
