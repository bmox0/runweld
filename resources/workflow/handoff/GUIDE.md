---
name: handoff
description: Persist `<task>/handoff.md` for seamless session switching across native terminals and clean handoff into autonomous Engine stages.
---

# Handoff

Runweld persists `<task>/handoff.md` alongside structured SQLite state so switching terminals, restarting your AI client, or handing work to the autonomous Runweld Engine never loses decisions, Q&A, or artifact paths.

## Automatic stage handoffs

When you approve a discovery or specification checkpoint from the terminal via `runweld approve [TASK_ID]`:

1. Runweld synthesizes settled Q&A, trade-offs saved with discovery answers and `runweld build decision` records from Build or Review, artifact paths, and open constraints into `<task>/handoff.md`.
2. A fresh client can recover the handoff through `runweld next [TASK_ID] --details --json`. The planner receives the saved handoff when drafting the spec or plan.

Pass `--no-handoff` to `runweld approve [TASK_ID]` only if you intentionally want to skip handoff synthesis.

## Manual or explicit handoff mid-stage

If a native AI conversation grows long or you plan to switch terminals or models mid-stage, write or refresh `<task>/handoff.md` explicitly:

```sh
runweld handoff [TASK_ID] --text "<settled state and next steps>" --summary "<one-line summary>"
runweld handoff [TASK_ID] --file <path> --summary "<one-line summary>"
runweld handoff [TASK_ID]   # synthesize from durable task state
```

## Resuming from a fresh terminal or agent

Every question, answer, decision, approval, artifact path, check outcome, and verdict lives in SQLite (`$RUNWELD_STATE_DIR/runweld.db`) and `<task_dir>/`. To resume any task from a fresh native session (or via `/runweld resume [ID]`):

```sh
runweld next <project>/<task_id> --details --json   # restores Q&A, decisions, handoff.md, actions
runweld run <project>/<task_id> --detach            # resume eligible autonomous execution
```

Check the current stage and status before the second command. A disconnected client can leave the daemon and workers running. If the step requires inspection, read `runweld task status [TASK_ID] --details` and check the logs and worktree before following its next action.

Use the strictly read-only observatory (`runweld ui`) anytime to inspect `handoff.md`, discovery history, and live stage status.
