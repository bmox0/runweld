---
name: run-file
description: Configure a task's run.toml — executors, profiles, checks, runtime setup, and finish integration settings before plan approval freezes them.
---

# Run file

Read shared `AGENTS.md` and [SESSIONS.md](../../references/SESSIONS.md).

`<task>/run.toml` records the approved executors, checks, runtime environment, and integration mode for a task. See [example.run.toml](references/example.run.toml) for all supported fields.

1. **Locate.** `runweld task start` creates `<task>/run.toml` in the [task directory](../../references/WORKFLOW-PATHS.md) from your [factory and project configuration](references/project-config.md).
2. **Inspect executors and profiles.** Run `runweld task executors [TASK_ID]` or `runweld task config show [TASK_ID]`. Select a named preset at task start (`--profile <name>`) or switch profiles with `runweld profile use <name> [TASK_ID]`.
3. **Set checks and runtime.** Configure `[checks]` (`phase`, `full`, `required`, optional `build`) and `[runtime]` (`setup`, `dev`, `url`, `e2e`, `workspace`, `env_files`, `port`, `data_dir`). Keep every mandatory check listed in `[checks].required`. Run `runweld project schema --json` for exact field semantics and `RUNWELD_*` env vars.
4. **Keep secrets machine-local.** Never put credentials into `factory.toml`, `project.toml`, or `run.toml`. Store local test accounts and environment variables with `runweld project secrets --init` (`0600` under `$RUNWELD_STATE_DIR/local/`).
5. **Agree the finish mode.** Set `[finish]` (`how = "ff-only" | "no-ff" | "merge-request"`, `target`, `delete_backups`, `delete_branch`).
6. **Validate.** Run `runweld task config check [TASK_ID]` until it passes cleanly.

`runweld plan review [TASK_ID]` hashes `<task>/run.toml` together with `spec.md`, `plan.md`, and `summary.md`. `runweld plan approve [TASK_ID] --revision <rev> --by <name> --words "<approval>"` freezes the validated `run.toml` snapshot into task state and opens `build`. Subsequent edits to `run.toml` are flagged as drifted until re-approved.
