---
name: land
description: Hybrid branch landing after a passed judge verdict — CLI creates a verified backup branch, lander shapes clean reviewable commits, and CLI proves the Git tree is identical.
---

# Hybrid Land

Read shared `AGENTS.md` and [SESSIONS.md](../../references/SESSIONS.md).

Landing runs at the end of Stage 7 (`judge`) after a `pass` verdict (or when the consecutive round cap stops further rounds) so the human reviews clean, logical commits at Stage 8 (`human-gate`).

## How hybrid land works

1. **Backup (CLI):** `runweld judge land backup [TASK_ID]` requires a clean worktree on the task branch matching the passed judge verdict HEAD, creates `backup/<branch>-N`, and records the exact Git `tree_id`.
2. **Shape commits (`lander`):** starting from the clean backup, reorganize working commits into small, self-contained, reviewable commits (see `runweld help guide commit-work`) without altering a single byte of the final repository tree, and draft the human review guide (`<task>/guide.md`) plus merge/PR message if required. Never push or switch branches.
3. **Verify tree identity (CLI):** `runweld judge land verify [TASK_ID]` requires a clean worktree and checks `HEAD^{tree} == backup^{tree}`:
   - If identical, Runweld records land verification and opens Stage 8 (`human-gate`).
   - If a commit hook legitimately modified formatting and the difference is verified acceptable, record it explicitly with `runweld judge land accept-diff [TASK_ID] --note "<reason>"`.
   - Otherwise, restore the exact verified backup cleanly with `runweld judge land revert [TASK_ID]` (requires a clean worktree unless `--force` is passed explicitly).

## Commands

```sh
runweld judge land backup [TASK_ID]
runweld judge land verify [TASK_ID]
runweld judge land accept-diff [TASK_ID] --note "<reason>"
runweld judge land revert [TASK_ID] [--force]
```

In autonomous runs (`runweld run`), the engine executes `backup`, dispatches the `lander` role, runs `verify`, and publishes `<task>/guide.md` automatically. If `verify` fails on a clean tree, the engine reverts to backup; if the tree is dirty, it stops without discarding uncommitted files.
