---
name: handoff
description: Generate `<task>/handoff.md` and reset planner session context cleanly between stages or long interactive sessions.
---

# Handoff

Runweld manages context handoffs automatically so interactive sessions stay focused and fast without carrying stale chat history across stages.

## Automatic stage handoffs

When you approve a discovery or specification stage via `runweld approve [TASK_ID]` (or `/approve` in `runweld session`), Runweld:

1. Synthesizes settled decisions, artifact paths, and open constraints from the current stage into `<task>/handoff.md`.
2. Clears the active planner session ID so the next stage starts in a fresh context seeded with `<task>/handoff.md` plus structured task state.

Pass `--no-handoff` to `runweld approve` only if you intentionally want to skip handoff synthesis.

## Manual handoff mid-stage

If a planning session grows long or you want to reset context cleanly before continuing:

```sh
runweld handoff [TASK_ID]
```

Or run `/handoff` inside `runweld session [TASK_ID]`, or click **Handoff** in `runweld ui`.

## Resuming from a fresh terminal or agent

Every approval, artifact path, check outcome, and verdict lives in SQLite (`$RUNWELD_STATE_DIR/runweld.db`) and `<task_dir>/`. To resume any task from a fresh terminal or external agent:

```sh
runweld next <project>/<task_id> --details   # or inside the worktree: runweld next --details
runweld session <project>/<task_id>          # continue interactive planning
runweld run <project>/<task_id>              # continue autonomous build -> review -> judge -> land
```
