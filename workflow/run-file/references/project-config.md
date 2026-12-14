# Factory installation and project onboarding

Keep Runweld files outside target repositories.

## Storage model
- **Runtime (`$RUNWELD_STATE_DIR`, default `~/.local/state/runweld`)**: `runweld.db`, `trees/`, local `tasks/`, `0600` `local/` secrets. Never committed.
- **Factories (`factories_root`, default `~/.local/state/runweld/factories` or `$RUNWELD_FACTORIES_DIR`)**: portable `<factories_root>/<name>/` folders (`factory.toml`, `shared/lessons.md`, `projects/<slug>/{project.toml,AGENTS.md,lessons.md}`), each optionally its own Git repo with zero machine-local paths.

## Installing or setting up a factory
Install [herdr-core (`hc`)](https://herdr.dev/core/) for autonomous execution. Run `hc server start`, then `runweld tools check`.

1. Set or inspect the factory root.
   ```sh
   runweld factory root [PATH | --reset]
   ```
2. Ask the human whether to **clone** an existing factory or **create** a new one:
   - Clone:
     ```sh
     runweld factory clone work git@github.com:org/work-factory.git
     ```
   - Create after confirming executors.
     ```sh
     runweld factory init personal --primary-provider P --primary-model M --secondary-provider P2 --secondary-model M2
     ```
   - Existing clone outside `factories_root`: `runweld factory add <name> <path>`.
3. Link or onboard repos:
   - For configuration fields and environment variables, run `runweld project schema --json`.
   - Existing project: `runweld project link --factory <name>`.
   - New repo: `runweld project onboard --factory <name> --check --json`, confirm, run `runweld project onboard --factory <name>`, then `runweld project validate --json`.
4. Symlink `AGENTS.md`, add `knowledge.md`, lessons (`runweld project lesson add`), optional `0600` secrets (`runweld project secrets --init`), and watch in `runweld ui`.

See [worktree paths](../../../references/WORKFLOW-PATHS.md).
