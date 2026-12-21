# Factory installation and project onboarding

Install [herdr-core (`hc`)](https://herdr.dev/core/). Clean autonomous runs auto-start local `hc` when installed (or run `hc server start` and check `runweld tools check`). Foreground and detached runs require local `hc`, and one execution daemon starts automatically per `RUNWELD_STATE_DIR`.

Use `runweld skills install` to refresh the agent guide and `runweld daemon status` to inspect the execution daemon.

## Set up a factory

1. Inspect `runweld factory root`. Portable factory folders contain `factory.toml`, shared lessons and project settings. Keep local credentials and task state outside Git.
2. Choose a factory with the human.
   - Clone with `runweld factory clone work git@github.com:org/work-factory.git`.
   - Register an existing clone with `runweld factory add <name> <path>`.
   - Create with `runweld factory init personal`. Confirm models via `runweld tools models <provider>` and add a preset using `runweld profile add <preset> --factory personal --primary M --primary-provider P --secondary M2 --secondary-provider P2`.
3. In the checkout, link existing projects with `runweld project link --factory <name>`. For new projects, preview `runweld project onboard --factory <name> --check --json`. Confirm the [catalog](run-contract.md), then onboard with an optional `--profile <preset>`.
4. Check the factory’s `AGENTS.md` link, add knowledge and lessons, and use `runweld project secrets --init` for machine-local credentials if needed. Run `runweld project validate --json`. Inspect `runweld project schema --json` and [worktree paths](../../../references/WORKFLOW-PATHS.md).
