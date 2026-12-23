# Distribution

About: CLI installation, updates, factory repositories, project onboarding, and built-in help.

## published-install

By default, the installer (`install.sh`) and CLI updater (`runweld update`) install an exact published stable release into `~/.local/lib/runweld/` and write the launcher to `~/.local/bin/runweld`. After a successful update, `runweld update` refreshes already-installed Runweld-managed `/runweld` skill targets (leaving unmanaged or uninstalled targets untouched) and restarts running `runweld ui` (on the same port) and execution daemon processes (leaving live `hc` workers running) unless `--no-restart` is passed; stopped daemons stay stopped. Local checkouts install via `./scripts/install-runweld`. Failed lookups or corrupted downloads leave any existing installation intact.
Why: Reproducible installs ensure operators and servers run the exact same CLI code, prompts, and guides without losing running work on upgrade.
Done: Install against a fixture release index containing an unpublished branch, a prerelease, and a stable release -> both fresh install and `runweld update` select the stable release and preserve the prior install when a download fails.

## shared-resources

Every installed Runweld release ships its CLI code, workflow guides, role cards, prompts, references, and bundled skills together as one immutable bundle. Target-project configuration and runtime state stay strictly outside the installation directory.
Why: Relocating or upgrading the CLI never loses guides, prompts, or role cards and never overwrites user factories or task state.
Done: Run an installed `runweld` binary from an unrelated working directory -> `runweld help agents`, `runweld help guide <topic>`, `runweld help role <name>`, and prompt rendering resolve cleanly from that installed release.

## factory-knowledge

Factory directories (default `~/.local/state/runweld/factories`, configurable via `runweld factory root <path>` or `$RUNWELD_FACTORIES_DIR`) hold portable configuration and institutional knowledge (`factory.toml`, shared lessons, and per-project `project.toml`, `AGENTS.md`, knowledge, and lessons) outside target repositories. `runweld factory init` initializes configuration in the target directory (creating a Git repo only with `--git` or `--remote`); `runweld factory clone` clones an existing remote factory repository; `runweld factory add` registers an existing local directory.
Why: Teams and multi-machine operators can version-control factory defaults, executor profiles, `AGENTS.md`, and lessons without polluting product repositories.
Done: Initialize a factory and onboard a repository with `runweld project onboard` -> zero files are created or modified inside the target repository.
Done: Clone the factory to another path and bind a checkout with `runweld project link` (auto-matching by Git remote) -> merged factory and project configuration resolves cleanly.

## zero-footprint-runtime

Machine-local runtime state — database state, external task worktrees, dated task directories, `0600` test credentials, and daemon metadata — lives under `$RUNWELD_STATE_DIR` (default `~/.local/state/runweld`). When a factory provides `AGENTS.md` for a project that does not track one, Runweld exposes it in the task worktree without leaving tracked or untracked files visible in Git status.
Why: Parallel tasks across multiple projects need concurrent local state without adding lockfiles or ignored boilerplate to product repositories.
Done: Start tasks across two projects -> worktrees live under `$RUNWELD_STATE_DIR/trees/`, `project secrets --init` creates a `0600` file under `$RUNWELD_STATE_DIR/local/`, and target repositories contain zero tracked or untracked Runweld files.

## task-artifacts-and-pruning

Each task keeps its spec, plan, summary, `run.toml`, handoff, briefs, logs, reports, and artifacts in one dated directory (`$RUNWELD_STATE_DIR/tasks/<factory>/<slug>/<date>-<id>/`) that survives worktree removal. Ephemeral `briefs/` and `logs/` directories on finished tasks can be pruned manually (`runweld prune [--days N] [--dry-run]`) or according to `[cleanup].retention_days` (default `30`, `0` disables).
Why: Evidence stays browsable after merge and worktree cleanup without growing unbounded on disk.
Done: Finish a task, remove its worktree, confirm its artifacts remain readable in Runweld UI, and verify `runweld prune --dry-run`, `--days 0`, and `--days N` honor retention rules.

## task-outcome

An operator may cancel an active task with `runweld task cancel --by ... --reason ...`. Cancellation preserves stage, outcome, branch, and evidence without launching an agent, refuses later workflow transitions, and omits the cancelled task from active suggestions. Successful completion is reserved for confirmed integration.
Why: A change abandoned before delivery must remain clearly distinguishable from shipped work.
Done: Cancel an active task -> its recorded stage, reason, branch, and evidence survive, no agent starts, further workflow transitions are refused, and active suggestions omit it.

## command-help

Keep both forms of command help (`runweld <cmd> --help` and `runweld help <cmd>`) identical throughout the command tree, including `resources show|set` and `daemon start|stop|status`. Retain agent help, guides, role cards, and actionable usage errors for invalid paths.
Why: Operators and agents depend on accurate, consistent help directly from the installed binary.
Done: Compare both help forms across the command tree, verify `runweld help agents`, all guides, and all role cards resolve, and confirm unknown paths exit with code 2 and a recovery hint.

## execution-host

Runweld requires local herdr-core (`hc`) for autonomous execution across both foreground and detached runs. When `hc` is installed and stopped, clean runs auto-start it before dispatch; tasks with an unresolved running worker reservation fail closed rather than starting a fresh server. A missing or unreachable host returns an actionable error before dispatch with no fallback to native panes or direct execution.

One persistent, exclusive local Runweld daemon per `$RUNWELD_STATE_DIR` manages execution independently of the UI (`runweld daemon start|stop|status`). Autonomous requests start it when needed and record authorized intent before dispatch; stopping or restarting the daemon or UI leaves live `hc` agents running.
Why: Operators need uniform supervision, isolation, and crash recovery guarantees for every autonomous launch.
Done: Request a run without `hc` available -> the CLI explains the missing dependency, launches no provider, and leaves the task resumable.
Done: Request a run while an unowned live worker occupies the same worktree -> no second worker starts and task evidence stays intact.
Done: Submit concurrent autonomous requests with the daemon stopped -> one daemon starts for the state directory, reports via `daemon status --json`, records intent before dispatch, and live `hc` agents survive stopping both the UI and the daemon.

## natural-orchestration-and-diagnostics

The bundled global `/runweld` (`$runweld`) skill provides a natural-language orchestration layer strictly over the public `runweld` CLI so operators can drive every factory workflow without memorizing CLI syntax or task IDs, keeping read-only queries side-effect-free and honoring every human checkpoint. Public JSON surfaces (`task list --json`, `next --json`, `task status --details --json`, and supervised `run`/`approve`/`skip`) expose creation and activity timestamps (preserving list order), sanitized attempt history, confirmed live worker handles, structured failure diagnostics, and the dashboard URL (when running) without leaking internal tokens or raw worker payloads.
Why: Everyday operators should be able to work in plain language through `/runweld` while all state, validation, and execution stay strictly in the CLI and Engine.
Done: Verify `task list --json` and `next --json` include creation, update, and attempt-aware activity timestamps without changing sort order; verify `task status --details --json` and `--detach` results expose sanitized attempts, confirmed active workers, diagnostics, and dashboard URL with zero internal-token leakage; and verify bundled `/runweld` skill commands resolve against the live CLI.
