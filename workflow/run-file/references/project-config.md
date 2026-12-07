# Factory and project setup

Target repositories stay zero-footprint: never create `runweld.lock`, `.runweld/`,
or edit `.gitignore` in a product repo.

1. **Create or register a factory repo** (one per context, e.g. `work`, `personal`):
   ```sh
   runweld factory init personal ~/repos/personal-factory \
     --primary-provider anthropic --primary-model claude-opus-4 \
     --secondary-provider anthropic --secondary-model claude-sonnet-4
   ```
   On another machine, clone the factory repo and run `runweld factory add personal ~/repos/personal-factory`.

2. **Onboard a repository** from its Git checkout:
   - Run `runweld project onboard --check` (read-only) and show the human the discovered checks and executor defaults.
   - After confirmation, apply without touching the target repo:
     ```sh
     runweld project onboard --factory personal --finish-how ff-only --finish-target main
     ```
   - On another machine where `projects/<slug>/project.toml` already exists, run `runweld project link --factory personal` (auto-matches by `git remote`).

3. **Project knowledge and local credentials:**
   - Put long-lived agent rules in `<factory>/projects/<slug>/AGENTS.md` (auto-symlinked invisibly in task worktrees when untracked) and lessons via `runweld project lesson add --text "..."`.
   - Keep machine-local test accounts in `runweld project secrets --init` (`0600`, never committed).

See [worktree paths](../../../references/WORKFLOW-PATHS.md) for runtime layout.
