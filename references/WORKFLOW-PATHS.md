# Worktrees and workflow paths

- Start with `runweld task start ID --goal TEXT` before discovery.
  Add `--bug` when a red reproduction is required.
  Use its branch, base, external worktree, and task directory as printed.
  Use `runweld next [ID]`, omitting the ID inside its worktree.
- Read and modify project source and product specs (`docs/spec/`, `CONTEXT.md`,
  `docs/adr/`) inside the task worktree under `$RUNWELD_STATE_DIR/trees/<factory>/<slug>/<id>`.
  Task drafts (`spec.md`, `plan.md`, `summary.md`, `run.toml`), briefs, and
  artifacts live under `$RUNWELD_STATE_DIR/tasks/<factory>/<slug>/<date>-<id>/`.
- Put task scratch files, captures, reproductions, and prototypes under
  `runweld task path ID [CATEGORY]`. Run `runweld task path [CATEGORY]` without an
  ID inside a worktree to resolve the current task's path. Create directories
  when writing. Put lasting product rules in the target repo and operational
  knowledge (`AGENTS.md`, `lessons.md`) in the factory repository.
- The first build phase prepares the approved environment.
  `runweld task setup [ID] --preview` shows the command and allocated resources
  without running it; run without `--preview` to prepare or retry.
  `[runtime].setup` runs in the task worktree with `RUNWELD_SOURCE_CHECKOUT`,
  `RUNWELD_FACTORY_PATH`, `RUNWELD_PROJECT_KEY`, `RUNWELD_TASK_PATH`,
  `RUNWELD_WORKTREE`, any allocated `RUNWELD_PORT` or `RUNWELD_DATA_DIR`, and
  optional machine-local env entries from `local/<factory>/<slug>.toml`.
- Finish preserves task history in SQLite (`runweld.db`). If integration
  succeeds and cleanup refuses a worktree with unknown ignored files, move or
  delete them and rerun `runweld finish cleanup [ID]`.
