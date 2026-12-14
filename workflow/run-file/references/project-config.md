# Factory installation and project onboarding

Install [herdr-core (`hc`)](https://herdr.dev/core/), run `hc server start` and check for `hc` status `OK` with `runweld tools check`. Foreground and detached autonomous runs require local `hc`. One execution daemon starts automatically per `RUNWELD_STATE_DIR`.

Before upgrading from 10.x, inspect `runweld task list --all-projects`. Let live runs finish or explicitly stop them. Remove `--via` from older scripts. Refresh the client skill with `runweld skills install`.

## Set up a factory

1. Inspect `runweld factory root`. Portable factory folders contain `factory.toml`, shared lessons and project settings. Keep local credentials and task state outside Git.
2. Choose a factory with the human.
   - Clone with `runweld factory clone work git@github.com:org/work-factory.git`.
   - Register an existing clone with `runweld factory add <name> <path>`.
   - Confirm executors via `runweld tools models <provider>`, then use `runweld factory init personal --primary-provider P --primary-model M --secondary-provider P2 --secondary-model M2`.
3. Inside the checkout, use `runweld project link --factory <name>` for existing projects. Otherwise preview `runweld project onboard --factory <name> --check --json`, confirm settings, then onboard without `--check`.
4. Check the factory's `AGENTS.md` link, add `knowledge.md` and lessons, and use `runweld project secrets --init` for machine-local credentials if needed. Run `runweld project validate --json`. Inspect `runweld project schema --json` and [worktree paths](../../../references/WORKFLOW-PATHS.md).
