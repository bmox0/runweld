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
   - Cloned factory: check `runweld factory show <name>`, then run `runweld project link --factory <name>` inside each checkout.
   - New repo: preview with `runweld project onboard --check`, confirm with the human, then run `runweld project onboard --factory <name>`.
4. Store rules in `<factory>/projects/<slug>/AGENTS.md`, lessons via `runweld project lesson add --text "..."`, local test accounts via `runweld project secrets --init`, and open `runweld ui`.

See [worktree paths](../../../references/WORKFLOW-PATHS.md).
