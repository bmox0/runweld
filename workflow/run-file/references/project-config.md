# Factory installation and project onboarding

Target repos stay zero-footprint: never write Runweld files, `.runweld/`, or `.gitignore` edits inside them.

## Storage model
- **Runtime (`$RUNWELD_STATE_DIR`, default `~/.local/state/runweld`)**: `runweld.db`, `trees/`, local `tasks/`, `0600` `local/` secrets. Never committed.
- **Factories (`factories_root`, default `~/.local/state/runweld/factories` or `$RUNWELD_FACTORIES_DIR`)**: portable `<factories_root>/<name>/` folders (`factory.toml`, `shared/lessons.md`, `projects/<slug>/{project.toml,AGENTS.md,lessons.md}`), each optionally its own Git repo with zero machine-local paths.

## Installing or setting up a factory
1. Inspect or set the unified root:
   ```sh
   runweld factory root [PATH | --reset]
   ```
2. Ask the human whether to **clone** an existing factory or **create** a new one:
   - Clone (reproducible laptop/server setup):
     ```sh
     runweld factory clone work git@github.com:org/work-factory.git
     ```
   - Create new (after `runweld tools check` and executor confirmation):
     ```sh
     runweld factory init personal --primary-provider P --primary-model M --secondary-provider P2 --secondary-model M2
     ```
   - Existing clone outside `factories_root`: `runweld factory add <name> <path>`.
3. Link or onboard repos:
   - Schema, env vars (`RUNWELD_PORT`, `RUNWELD_DATA_DIR`), and `checks.build`/`runtime.e2e`: `runweld project schema --json`.
   - Existing project: `runweld project link --factory <name>`.
   - New repo: `runweld project onboard --check`, confirm, run `runweld project onboard --factory <name>`, then `runweld project validate --json`.
4. Symlink `AGENTS.md`, add `knowledge.md`, lessons (`runweld project lesson add`), optional `0600` secrets (`runweld project secrets --init`), and watch in `runweld ui`.

See [worktree paths](../../../references/WORKFLOW-PATHS.md).
