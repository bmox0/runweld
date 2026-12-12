# Runweld v9 CLI Reference

Runweld v9 uses a **Global Factory** model with a strict **stage-first tree** (`runweld <base|stage> <action> [subaction]`) covering **16 top-level commands** (7 base commands + 9 ordered workflow stages) and **zero footprint in target repositories** (no `runweld.lock`, no `.runweld/`, no `.gitignore` edits).

- **Unified portable factories** (`factories_root`, default `~/.local/state/runweld/factories`, configurable via `runweld factory root <path>` or `$RUNWELD_FACTORIES_DIR`): each factory lives in `<factories_root>/<name>/` (optionally its own Git repository) storing `factory.toml`, `shared/lessons.md`, and per-project `projects/<slug>/{project.toml,AGENTS.md,lessons.md}`.
- **Machine-local runtime** (`$RUNWELD_STATE_DIR`, default `~/.local/state/runweld`): stores `runweld.db` (SQLite WAL), external task worktrees (`trees/`), task working files (`tasks/`), machine-local test credentials (`local/`), and UI daemon metadata (`daemon.json`).
- **Target repositories**: remain clean; only product code and product documentation (`docs/spec/`, `CONTEXT.md`, `docs/adr/`) live there.

Inside a task worktree, both project and `TASK_ID` are auto-detected from `cwd`. From anywhere else, pass `-p/--project <slug|factory/slug>` (and optional `-f/--factory <name>`).

## Base commands (7)

- `runweld help [PATH...]` — uniform terminal help (`help <cmd> [sub]` == `<cmd> [sub] --help`), `help agents`, `help guide <topic>`, `help role <implementer|reviewer|judge>`
- `runweld factory root|init|clone|add|list|show|remove` — configure the unified factories directory, initialize or clone git-backed factory knowledge repositories, or inspect/unregister them
- `runweld project onboard|link|unlink|list|show|secrets|lesson` — onboard or link Git checkouts into a factory (zero files written to target repo), manage `0600` local test credentials (`secrets`), and record institutional lessons (`lesson add|list`)
- `runweld next [TASK_ID] [-p PROJECT] [--details] [--json]` — progressive-disclosure router showing current stage, effective executors, ready parallel actions, factory knowledge (`AGENTS.md`, `lessons.md`), and verbatim stage instructions; outside a repo, summarizes active work globally
- `runweld task start|list|status|setup|path|handoff|complete|cancel` — manage isolated tasks, external worktrees, per-task `run.toml`, herdr/session build handoff, and early closure
- `runweld admin update cli | run {show|check} | executor show` — CLI updates, config validation, and executor inspection
- `runweld ui [start|stop|status|serve|open] [--port N] [--no-open]` — global multi-project read-only dashboard daemon (`127.0.0.1:7340`)

## Ordered workflow stages (9)

1. **`grill`**: `start | save | done | skip | guide` and bug branch `grill bug {start|save|done|guide}` (no `skip`, requires `--command` and `--artifact`)
2. **`prototype`**: `start | save | done | skip | guide` (`done` requires an existing `--artifact`)
3. **`spec`** *(OpenSpec: what & why)*: `list | show | start | check | approve | apply | guide` — separate `<task>/spec.md` approved before planning; `apply` writes `docs/spec/` inside the target repo during `review`
4. **`plan`** *(how)*: `start | compile | review | approve | base | guide` — mandatory (no `plan skip`); `plan approve` immediately opens `build`
5. **`build`**: `start | phase {start|brief|report|done} | owner | grant | decision | round {start|brief|report|done} | guide`
6. **`review`**: `start | checks record | brief | finding | complete | verify {brief|result|browser} | fix {start|brief|report|done} | guide`
7. **`judge`**: `brief | answer | verdict {pass|round|question|evidence-owed} | land {backup|verify|accept-diff|revert} | guide`
8. **`human-gate`**: `page {write|show} | note {add|edit|drop} | accept | guide`
9. **`finish`**: `apply | link | confirm | cleanup | guide`

## Start or resume a task

- Inspect or set the unified factories directory: `runweld factory root [PATH | --reset]`
- Initialize a factory (default `<factories_root>/<name>`): `runweld factory init work --primary-provider ... --primary-model ... --secondary-provider ... --secondary-model ...`
- Clone an existing factory on a new machine/server: `runweld factory clone work <git-url>`
- Onboard or link a repo (zero files written to repo): `runweld project onboard --factory work` (or `runweld project link --factory work`)
- Start a task: `runweld task start <id> --goal "<goal>" [--bug]`
- List active tasks (project-scoped in a repo, global outside): `runweld task list [--all] [--all-projects]`
- Inspect what is due next: `runweld next [TASK_ID] [--details] [--json]`
- Open the global dashboard: `runweld ui`

## Global desktop dashboard daemon

Run `runweld ui` to start (or connect to) the single loopback daemon on `127.0.0.1:7340` and open Runweld UI. Manage it with `runweld ui start`, `runweld ui status`, `runweld ui stop`, `runweld ui open [TASK_ID]`, or run it in the foreground with `runweld ui serve --port <N>`.

The dashboard reads `runweld.db` across all factories and projects without mutating state or repositories, surfaces **Needs Human** items globally, preserves English UI controls alongside verbatim project-authored artifacts, sandboxes HTML previews, and supports commit patch inspection and download (plus Ghostty Git editor launch on macOS).

## Workflow actions

`runweld next [TASK_ID] --json` returns deterministic routing state:
- `scope: "task"` — includes `project`, `id`, `status`, `stage`, `task_dir`, `worktree`, `branch`, `executors`, `actions`, `knowledge`, and `guide` (with `--details`)
- `scope: "project"` — active task inventory or onboarding prompt for the current repository
- `scope: "global"` — active tasks across all registered factories and projects when invoked outside a repository

## Update the CLI

- Update to the latest published stable release: `runweld admin update cli`
- Install from a local Runweld source checkout: `./scripts/install-runweld`
