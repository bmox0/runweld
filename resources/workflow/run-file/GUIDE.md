---
name: run-file
description: Configure a task's run.toml — executors, profiles, checks, runtime setup, and finish integration settings before plan approval freezes them.
---

# Run file

Read shared `AGENTS.md` and [SESSIONS.md](../../references/SESSIONS.md).

`task start` creates `<task>/run.toml` from [factory and project settings](references/project-config.md). See [task paths](../../references/WORKFLOW-PATHS.md) and [example.run.toml](references/example.run.toml).

## Select executors before dispatch

Use a factory preset through `task start --profile NAME` or `runweld profile use NAME [TASK_ID]`. A project can reference a factory preset. If neither scope makes a choice, inspect `executor_selection` in `runweld next [TASK_ID] --json`. The calling chat can choose the sole valid option with its known provider. Ask once when there is no reliable match, and keep the chat's current model.

## Two models for one task

```sh
runweld task start rich-push --goal 'Push rich content' \
  --primary gpt-6.3-astra --primary-provider codex --primary-effort high \
  --secondary gpt-6.2-sol --secondary-provider codex --secondary-effort high
runweld task executors rich-push
```

Both providers and models are required. Show all resolved assignments before dispatch, including both Reviewer modes. Task role exceptions override project exceptions. Restore inheritance with `runweld task config reset rich-push --role reviewer`.

## Review changes

Show manual executor changes with `runweld task config show`. Select the reviewed revision with `runweld task config select [TASK_ID] --revision REV` or approve the reviewed plan revision.

- **Configure** `[checks]`, `[requirements]`, `[runtime]`, `[[skills]]`, and `[finish]` using `runweld project schema --json`. Follow the [run contract](references/run-contract.md) for task-scoped requirements, stage-specific Build+Review skills, and optional `[checks.phases]` hints.
- **Store credentials locally** with `runweld project secrets --init` (`0600` under `$RUNWELD_STATE_DIR/local/`).
- **Validate** with `runweld task config check [TASK_ID]`.

`plan review` binds the candidate settings to its revision. `plan approve` freezes them and opens Build.
