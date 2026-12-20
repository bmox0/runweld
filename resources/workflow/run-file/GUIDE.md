---
name: run-file
description: Configure a task's run.toml — executors, profiles, checks, runtime setup, and finish integration settings before plan approval freezes them.
---

# Run file

Read shared `AGENTS.md` and [SESSIONS.md](../../references/SESSIONS.md).

`task start` creates `<task>/run.toml` from [factory and project settings](references/project-config.md). See [task paths](../../references/WORKFLOW-PATHS.md) and [example.run.toml](references/example.run.toml).

1. **Inspect** with `runweld task config show [TASK_ID]` and `runweld task executors [TASK_ID]`.
2. **Configure** `[checks]`, `[runtime]`, and `[finish]` using `runweld project schema --json`. List all mandatory checks in `[checks].required`.
3. **Store credentials locally** with `runweld project secrets --init` (`0600` under `$RUNWELD_STATE_DIR/local/`).
4. **Validate** with `runweld task config check [TASK_ID]`.

Select a named preset with `task start --profile NAME` or `runweld profile use NAME [TASK_ID]` on a draft.

## Two models for one task

```sh
runweld task start rich-push --goal 'Push rich content' --primary gpt-6.3-astra --secondary gpt-6.2-sol
runweld task executors rich-push
```

Provide both models together. They share a provider and optional effort from the effective default or `--provider` and `--effort`. The pair replaces factory or preset assignments and conflicts with an explicit `--profile` or `--model`. Project overrides apply next, then task overrides.

Primary covers Planner, Judge and Reviewer Full. Secondary covers the remaining assignments, including Reviewer Delta. See the [review range rules](../review/GUIDE.md).

Edit the draft `[tiers]` table to change its base. A Reviewer override covers both modes. `runweld task config reset rich-push --role reviewer` restores tier inheritance for Reviewer alone.

`plan review` previews and binds the candidate settings to its revision. `plan approve` freezes them and opens Build. `task executors` and the dashboard show the effective assignments and flag drift. Profile switches and resets require a draft.
