# Distribution

About: CLI installation, updates, factory repositories, project onboarding, and built-in help.

## published-install

By default, the installer (`install.sh`) and CLI updater (`runweld update`) install an exact published stable release into `~/.local/lib/runweld/` and write the launcher to `~/.local/bin/runweld`. After a successful update, `runweld update` refreshes already-installed Runweld-managed `/runweld` skill targets (leaving unmanaged or uninstalled targets untouched) and restarts running `runweld ui` (on the same port) and execution daemon processes (leaving live `hc` workers running) unless `--no-restart` is passed; stopped daemons stay stopped. A local checkout installs with `./scripts/install-runweld`. Failed lookups or corrupted downloads leave any existing installation intact.
Why: Reproducible installs ensure operators and servers run the exact same CLI code, prompts, and guides.
Done: Install against a fixture release index containing an unpublished branch, a prerelease, and a stable release; verify both fresh install and `runweld update` select the stable release and preserve the prior install when a download fails.

## shared-resources

Every installed Runweld release ships its complete Python package (`src/runweld/`), workflow guides (`workflow/`), agent role cards (`agents/`), prompt templates (`prompts/`), the global skill (`skills/runweld/`) and shared references (`references/`) together as one immutable bundle. Target-project configuration and runtime state stay strictly outside the CLI package.
Why: Relocating or upgrading the CLI never loses guides, prompts, or role cards and never overwrites user factories or task state.
Done: Run an installed `runweld` binary from an unrelated working directory and verify `runweld help agents`, `runweld help guide <topic>`, `runweld help role <name>`, and prompt rendering resolve from that installed release.

## factory-knowledge

Factory directories (`factories_root`, default `~/.local/state/runweld/factories`, configurable via `runweld factory root <path>` or `$RUNWELD_FACTORIES_DIR`) hold portable configuration and institutional knowledge (`factory.toml`, `shared/lessons.md`, and `projects/<slug>/{project.toml,AGENTS.md,knowledge.md,lessons.md}`) outside target repositories. `runweld factory init` initializes configuration in the default or specified directory and initializes Git only with `--git` or `--remote`; `runweld factory clone` clones an existing remote factory repository; `runweld factory add` registers an existing local directory.
Why: Teams and multi-machine operators can version-control factory defaults, executor profiles, `AGENTS.md`, and lessons without polluting product repositories.
Done: Initialize a factory, onboard a repository with `runweld project onboard`, and confirm zero files are created or modified inside the target repository.
Done: Clone the factory on another path, bind a checkout with `runweld project link` (auto-matching by Git remote), and verify merged factory + project configuration resolves cleanly.

## zero-footprint-runtime

Machine-local runtime state lives under `$RUNWELD_STATE_DIR` (default `~/.local/state/runweld`): `runweld.db` (SQLite WAL), external task worktrees (`trees/`), dated task directories (`tasks/`), `0600` machine-local test credentials (`local/`), and UI daemon metadata (`daemon.json`). When a factory provides `projects/<slug>/AGENTS.md` and the target repository does not track one, Runweld symlinks it into the worktree and hides it via `.git/info/exclude`.
Why: Parallel tasks across multiple projects require concurrent local state without adding lockfiles or ignored boilerplate to product repos.
Done: Start tasks across two projects and verify worktrees live under `$RUNWELD_STATE_DIR/trees/`, state persists in `runweld.db`, `project secrets --init` creates a `0600` file under `local/`, and target repos have zero tracked or untracked Runweld files.

## task-artifacts-and-pruning

Each task keeps its spec, plan, summary, `run.toml`, handoff, briefs, logs, reports, and artifacts in one dated directory (`$RUNWELD_STATE_DIR/tasks/<factory>/<slug>/<date>-<id>/`) that survives worktree removal. Ephemeral `briefs/` and `logs/` directories on finished tasks can be pruned manually (`runweld prune [--days N] [--dry-run]`) or according to `[cleanup].retention_days` (default `30`, `0` disables).
Why: Evidence stays browsable after merge and worktree cleanup without growing unbounded on disk.
Done: Finish a task, remove its worktree, verify its artifacts remain readable in Runweld UI, and verify `runweld prune --dry-run` and `runweld prune --days 0` / `--days N` respect retention rules.

## task-outcome

An operator can close any active task early at its current stage with `runweld task complete` or `runweld task cancel` (`--by` and `--reason`). Closed tasks preserve their stage, outcome, branch, and evidence, refuse subsequent workflow transitions, and drop out of active task suggestions.
Why: Tasks occasionally conclude during discovery or prototyping or are cancelled before merge, and their records must remain intact without staying active.
Done: Close one task as `completed` at `prototype` and another as `cancelled` at `plan`; verify `task status` preserves their stage and outcome, `next` omits them from active work, and workflow commands refuse to advance them.

## command-help

`runweld help [PATH...]` and `runweld <PATH...> --help` produce identical help across all 26 top-level commands (17 base commands including `daemon` and 9 ordered stages), alongside `runweld help agents`, `runweld help guide <topic>`, and `runweld help role <name>`. Unknown command paths return a structured usage error naming the valid parent help command.
Why: Both humans and fresh agents need authoritative, discoverable command syntax and workflow guides directly from the installed binary.
Done: Compare both help forms across the command tree, including `daemon start|stop|status`. Verify that `runweld help agents`, all guides and all role cards resolve. Confirm unknown paths return exit code 2 with a recovery hint.

## execution-host

Runweld requires local herdr-core (`hc`) for autonomous execution. Both foreground and detached requests use it. When `hc` is installed and stopped, clean runs auto-start it before dispatch; tasks with an unresolved running worker reservation fail closed rather than starting a fresh server. A missing or unreachable host produces an actionable error before dispatch. There is no fallback to native Herdr panes or direct execution.

One persistent local Runweld daemon per `RUNWELD_STATE_DIR` holds an exclusive `flock` independently of the UI. `runweld daemon start|stop|status` manages its lifecycle. Any autonomous request starts it when needed and records authorized run intent before dispatch. Stopping or restarting the daemon leaves live `hc` agents running.
Why: Operators need the same supervision and recovery guarantees for every launch.
Done: With only `herdr` available, request a run. Verify the CLI explains the missing dependency, starts no provider and leaves the task resumable.
Done: Request a run while a live worker without assignment metadata owns the same worktree. Verify that no second worker starts and that the task and its evidence remain intact.
Done: Submit concurrent autonomous requests with the daemon stopped. Verify one daemon starts for the state directory, reports through `daemon status --json`, and dispatches each task only after recording its intent. Stop the UI and then the daemon. Confirm the live `hc` agents survive both stops.

## natural-orchestration-and-diagnostics

The bundled global `/runweld` (`$runweld`) skill (`skills/runweld/SKILL.md`) provides a self-contained orchestration layer on top of the public `runweld` CLI so an operator can drive every factory capability in plain language without memorizing CLI syntax or task IDs, while keeping read-only queries strictly side-effect-free and honoring all human checkpoints. To support semantic/temporal task lookup and failure investigation through the public CLI without reading internal state, `runweld task list --json` and `runweld next --json` expose `created_at`, `updated_at`, and `last_activity_at` (including attempt activity) while preserving list order; `runweld task status --details --json` exposes sanitized recent and active `attempts`, confirmed `active_workers[]` (with verified live `hc` terminal addresses), structured `diagnostics` (`needs_inspection`, `inspection`, runtime outcome), and `dashboard_url` (or `null` when UI is stopped) without leaking internal tokens or raw worker payloads; and supervised execution results (`run`, `approve`, `skip`) include `dashboard_url` and already-confirmed `active_workers[]`.
Why: Everyday operators should only need to invoke `/runweld` or `$runweld` from a fresh terminal session while keeping state, validation, and execution strictly in the Engine and CLI.
Done: Verify `task list --json` and `next --json` include `created_at`, `updated_at`, and attempt-aware `last_activity_at` without changing sort order; verify `task status --details --json` exposes sanitized attempts, parallel confirmed `active_workers[]`, `diagnostics`, and `dashboard_url` with zero internal-token leakage; verify `--detach` results expose `dashboard_url` (running and stopped UI) and `active_workers[]`; and verify `skills/runweld/SKILL.md` commands resolve against the live CLI.
