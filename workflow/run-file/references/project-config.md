# Checkout configuration

Initialize a git-backed factory repository with `runweld factory init <name> <path>`.
Its `factory.toml` stores default `[executors.primary]` and `[executors.secondary]`
roles (`provider`, `model`, optional `effort`) and default `[route]` settings.

Run `runweld project onboard --check` inside a Git checkout to preview checks and
executor defaults without writing files or running commands. Apply with:

```sh
runweld project onboard --factory work --no-setup
```

On another machine, run `runweld project link --factory work` to bind the checkout
to an existing `projects/<slug>/project.toml` (auto-matched by `git remote`).

Target repositories stay zero-footprint: Runweld never creates `runweld.lock`,
`.runweld/`, or edits `.gitignore`. Project config, `AGENTS.md`, and `lessons.md`
live in `<factory>/projects/<slug>/`. Machine-local test credentials live in
`$RUNWELD_STATE_DIR/local/<factory>/<slug>.toml` (mode `0600`, never committed)
via `runweld project secrets --init`.

See [worktree setup](../../../references/WORKFLOW-PATHS.md) for the bootstrap environment.
