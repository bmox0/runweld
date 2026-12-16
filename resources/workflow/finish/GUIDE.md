---
name: finish
description: Integrate an accepted task branch via local merge or PR/MR, clean up the external worktree and branches, and write the final task report.
---

# Finish

Read shared `AGENTS.md` and [SESSIONS.md](../../references/SESSIONS.md).

Stage 9 (`finish`) opens only after explicit human acceptance (`runweld human-gate accept`). Every finish command verifies that the worktree is clean and HEAD still matches the accepted commit.

## Local merge (`ff-only` or `no-ff`)

```sh
runweld finish apply [TASK_ID]
```

- Merges `<branch>` into `<target>` according to `[finish].how` in the frozen run config (using the approved merge message from `<task>/guide.md` for `no-ff`).
- If the merge conflicts (`merge-conflict`), start a feedback round (`runweld build round start [TASK_ID] --conflict "<details>"`), resolve cleanly, re-verify, and re-accept.
- Removes the external task worktree, deletes recorded backup branches (when `delete_backups = true`, default), deletes the merged local task branch (when `delete_branch = true`, default), writes `<task>/report.md`, and prunes expired ephemeral files from older tasks.

## Pull / Merge request (`merge-request`)

1. Run `runweld finish apply [TASK_ID]` to confirm readiness and print branch/target details.
2. Push the branch and open the PR/MR targeting `[finish].target` using your forge tool or Git remote.
3. Link the PR/MR URL: `runweld finish link <PR_URL> [TASK_ID]`.
4. After the PR/MR is merged, record completion and run cleanup: `runweld finish confirm [TASK_ID]`.

## Pending cleanup

If unrecognized ignored files exist in the worktree, Runweld preserves them and records `cleanup_pending`. Remove or relocate them manually, then finish cleanup with:

```sh
runweld finish cleanup [TASK_ID]
```

## Final report

Confirmed closure writes `<task>/report.md` and initializes `<task>/final-report.json`. Confirmed merges and `task complete` queue asynchronous `reporter` generation without blocking closure; `task cancel` publishes a deterministic ready report. Inspect or retry reports offline and independently of cleanup:

```sh
runweld finish report schema --json
runweld finish report check [TASK_ID]
runweld finish report [TASK_ID]
```

After finish, capture lasting engineering lessons via `runweld project lesson add --text "..."` (see `runweld help guide retro`).
