# Runweld CLI Reference

Runweld uses a stage-first command tree (`runweld <command> [subcommand...] [flags]`) with **24 top-level commands**: **15 base commands** and **9 ordered workflow stages**.

Runweld keeps a strict three-layer storage boundary with **zero footprint in target repositories**:

- **CLI program (`runweld`)**: installed executable and built-in workflow guides, roles, and prompts.
- **Factory repositories (`factories_root`, default `~/.local/state/runweld/factories`, configurable via `runweld factory root <path>` or `$RUNWELD_FACTORIES_DIR`)**: portable folders (`<factories_root>/<name>/`) you can track in Git containing `factory.toml`, `shared/lessons.md`, and per-project `projects/<slug>/{project.toml,AGENTS.md,lessons.md}`.
- **Machine-local runtime (`$RUNWELD_STATE_DIR`, default `~/.local/state/runweld`)**: SQLite WAL database (`runweld.db`), external task worktrees (`trees/`), task working files and artifacts (`tasks/`), `0600` machine-local test credentials (`local/`), and UI daemon metadata (`daemon.json`).
- **Target repositories**: contain only product code and product documentation (`docs/spec/`, `CONTEXT.md`, `docs/adr/`).

Inside a task worktree, both project and `TASK_ID` are detected from the working directory. Outside a worktree, pass `<project>/<task_id>` or `-p/--project <slug|factory/slug>` (and `-f/--factory <name>` when two factories share a slug). Most commands accept `--json` for machine-readable output.

---

## Base commands (15)

### `help`

Uniform terminal help (`runweld help <path...>` equals `runweld <path...> --help`) plus built-in guides and role cards:

- `runweld help [PATH...]` — command tree and subcommand help
- `runweld help agents` — concise Runweld operating guide for external coding agents
- `runweld help guide <topic>` — print a workflow guide (`install`, `factory`, `run-file`, `grill`, `bug`, `prototype`, `spec`, `plan`, `build`, `review`, `verify`, `judge`, `land`, `human-gate`, `finish`, `browser-test`, `handoff`, `tdd`, `domain-modeling`, `epic`, `retro`, `writing-guides`)
- `runweld help role <name>` — print a role card (`implementer`, `reviewer`, `judge`)

### `factory`

Manage factory knowledge folders (each optionally its own Git repository):

- `runweld factory root [PATH | --reset]` — inspect or configure the default directory for factories
- `runweld factory init <NAME> [PATH] [--primary-provider P --primary-model M ...] [--secondary-provider P --secondary-model M ...]` — write `factory.toml`, create `projects/` and `shared/` directories, and register the factory (does not run `git init`; custom `PATH` is optional)
- `runweld factory clone <NAME> <URL> [PATH] [--branch REF]` — clone an existing factory repository and register it
- `runweld factory add <NAME> <PATH>` — register an existing local factory folder containing `factory.toml`
- `runweld factory list` — list registered factories
- `runweld factory show [NAME]` — show factory config, profiles, and defined projects
- `runweld factory remove <NAME> [--force]` — unregister a factory on this machine without deleting files (`--force` also unlinks its projects)

### `project`

Onboard, link, and manage repositories inside a factory:

- `runweld project onboard [--factory F] [--slug S] [--check] [--phase-check CMD ...] [--full-check CMD ...] [--required-check CMD ... | --no-required-checks] [--build CMD] [--port | --no-port] [--data-dir | --no-data-dir] [--dev CMD] [--url URL] [--setup CMD | --no-setup] [--finish-how MODE] [--finish-target BRANCH] [--delete-backups | --no-delete-backups] [--delete-branch | --no-delete-branch] [executor flags]` — preview (`--check`) or onboard the current Git checkout into a factory without modifying the target repository
- `runweld project link [--factory F] [--slug S]` — bind a local checkout to an existing `project.toml` (auto-matches by `git remote` or directory name)
- `runweld project unlink [PROJECT] [-f F]` — remove the local machine link while keeping factory files
- `runweld project list [-f F]` — list linked projects
- `runweld project show [PROJECT] [-f F]` — show merged factory + project configuration and knowledge paths
- `runweld project secrets [PROJECT] [-f F] [--init]` — inspect or create the `0600` machine-local test credentials file (`$RUNWELD_STATE_DIR/local/<factory>/<slug>.toml`)
- `runweld project lesson add [PROJECT] [-f F] --text TEXT [--role ROLE] [--shared]` — append a lesson to project or factory `lessons.md`
- `runweld project lesson list [PROJECT] [-f F]` — show project and shared lessons

### `next`

Deterministic workflow router:

- `runweld next [TASK_ID] [-p PROJECT] [-f FACTORY] [--details] [--json]` — inside a worktree or with a task reference, shows current stage, resolved executors, permitted next actions, and (with `--details`) factory knowledge plus the current stage guide. Outside a repo, summarizes active tasks across all factories.

### `task`

Create and manage isolated tasks:

- `runweld task start <TASK_ID> --goal TEXT [-p PROJECT] [--bug] [--base REF] [--workspace worktree|branch] [--profile NAME] [--finish-how MODE] [--finish-target BRANCH] [--delete-backups | --no-delete-backups] [--delete-branch | --no-delete-branch] [executor flags]` — create a task branch (`runweld/<id>`), external worktree (or in-place branch with `--workspace branch`), task directory, and editable `<task>/run.toml`
- `runweld task list [-p PROJECT] [--all] [--all-projects]` — list active tasks (project-scoped inside a repo, global outside)
- `runweld task status [TASK_ID] [--details]` — show task stage, approvals, phases, cycles, verdicts, and reports
- `runweld task setup [TASK_ID] [--preview]` — preview or run `[runtime].setup` in the task worktree with allocated `RUNWELD_PORT` / `RUNWELD_DATA_DIR`
- `runweld task path [TASK_ID] [AREA]` — print the task directory or `<task_dir>/artifacts/<AREA>` (inside a worktree, `runweld task path <AREA>` resolves the current task automatically)
- `runweld task config show [TASK_ID]` — print effective task (or project) run configuration (`<task>/run.toml` or `project.toml`)
- `runweld task config check [TASK_ID]` — validate task (or project) run configuration
- `runweld task executors [TASK_ID]` — print resolved primary, secondary, and per-role executors for a task (or project)
- `runweld task complete [TASK_ID] --by WHO --reason TEXT` — close a task early as `completed` at its current stage
- `runweld task cancel [TASK_ID] --by WHO --reason TEXT` — close a task early as `cancelled` at its current stage

### `profile`

Manage named executor profiles in `factory.toml`:

- `runweld profile list [-p PROJECT] [-f FACTORY]` — list executor profiles defined in `factory.toml`
- `runweld profile add <NAME> [-f FACTORY] --primary-provider P --primary-model M [--primary-effort E] --secondary-provider P --secondary-model M [--secondary-effort E] [--default]` — add or update a named executor profile
- `runweld profile use <NAME> [TASK_ID] [-p [PROJECT]] [-f [FACTORY]]` — apply a profile to a task (default), project (`--project`), or factory default (`--factory`)

### `ui`

Interactive loopback-only (`127.0.0.1`) global dashboard daemon across all factories and projects:

- `runweld ui [--port N] [--no-open]` — start the daemon if needed and open Runweld UI
- `runweld ui start [--port N]` — start the background daemon (default port `7340`)
- `runweld ui stop` — cleanly shut down active background runs and stop the daemon
- `runweld ui status` — inspect daemon URL, PID, and project/task counts
- `runweld ui serve [--port N]` — run the HTTP server in the foreground (`--port 0` picks an ephemeral port)
- `runweld ui open [TASK_ID] [--port N] [--no-open]` — open the UI focused on a specific task

### `run`

Autonomous execution engine:

- `runweld run [TASK_ID] [--max-parallel N] [--runner-bin NAME=PATH ...]` — autonomously drive an approved task from `build` through parallel phase implementation, full checks, code review, deferred E2E verification, bounded fixes, judge verdicts, feedback rounds, and commit landing until it pauses at `human-gate` (or stops on a judge product question). Acquires an exclusive cross-process task lease and tracks live worker PIDs/PGIDs in SQLite so concurrent invocations cannot collide in the same worktree.

### `tools`

Probe and test built-in CLI agent runners (`agy`, `codex`, `opencode`):

- `runweld tools` / `runweld tools check` — discover `git` and installed runner binaries and versions
- `runweld tools test <provider> [--model M] [--effort E]` — execute a minimal read-only connection check against a runner

### `session`

Interactive single-window task conversation:

- `runweld session [TASK_ID] [-m MESSAGE] [--max-parallel N] [--runner-bin NAME=PATH ...]` — start an interactive REPL (or send one message with `-m`) that routes discovery/planning turns to the `planner` role and execution/review/delivery questions to the `manager` role. Supports built-in REPL commands (`/status`, `/approve`, `/skip`, `/run`, `/handoff`, `/quit`).

### `approve`

Unified checkpoint approval with automatic context handoff:

- `runweld approve [TASK_ID] [--by WHO] [--words TEXT] [--revision REV] [--none] [--reason TEXT] [--artifact PATH] [--command CMD] [--run] [--no-handoff] [--max-parallel N] [--runner-bin NAME=PATH ...]` — approves the current human checkpoint (`grill`, `prototype`, `spec`, `plan`, or `human-gate`). On discovery and spec transitions (`grill`, `prototype`, `spec`), automatically generates `<task>/handoff.md` and resets planner context (unless `--no-handoff`); on `plan`, clears planner session state and with `--run` immediately drives autonomous execution. Pass `--revision` to bind `plan` or `human-gate` approval to the exact displayed revision.

### `skip`

Skip an optional discovery stage:

- `runweld skip [TASK_ID] [--by WHO] [--words TEXT] [--reason TEXT]` — skips feature `grill` or `prototype` (bug tasks cannot skip `grill bug`, and `plan` can never be skipped).

### `handoff`

Refresh planner context explicitly:

- `runweld handoff [TASK_ID] [--runner-bin NAME=PATH ...]` — generates `<task>/handoff.md` summarizing settled decisions and artifacts and clears the planner session ID so the next turn starts with fresh context.

### `prune`

Clean up expired ephemeral task artifacts:

- `runweld prune [--days N] [--dry-run]` — remove expired ephemeral `briefs/` and `logs/` directories from finished tasks (defaults to `[cleanup].retention_days`, 30 days; `0` disables).

### `update`

Update the installed CLI:

- `runweld update [--prefix DIR] [--no-restart]` — install the latest published stable Runweld release and automatically restart a running `runweld ui` daemon on the same port (pass `--no-restart` to keep the running daemon untouched).

---

## Ordered workflow stages (9)

The state machine enforces strict ordering: `grill` → `prototype` → `spec` → `plan` → `build` → `review` → `judge` → `human-gate` → `finish`.

### 1. `grill` (Feature interview or bug reproduction)

- Feature tasks:
  - `runweld grill start [TASK_ID]`
  - `runweld grill save [TASK_ID] [--result TEXT] [--question TEXT ...] [--clear-questions [--answer TEXT]]`
  - `runweld grill done [TASK_ID] --result TEXT --by WHO --words TEXT`
  - `runweld grill skip [TASK_ID] --by WHO --words TEXT [--reason TEXT]`
  - `runweld grill guide`
- Bug tasks (`task start --bug`, cannot skip):
  - `runweld grill bug start [TASK_ID]`
  - `runweld grill bug save [TASK_ID] [--result TEXT] [--question TEXT ...] [--clear-questions [--answer TEXT]]`
  - `runweld grill bug done [TASK_ID] --result TEXT --command CMD --artifact PATH --by WHO --words TEXT`
  - `runweld grill bug guide`

### 2. `prototype` (Optional throwaway variant)

- `runweld prototype start [TASK_ID]`
- `runweld prototype save [TASK_ID] [--result TEXT] [--artifact PATH] [--question TEXT ...] [--clear-questions [--answer TEXT]]`
- `runweld prototype done [TASK_ID] --result TEXT [--artifact PATH] --by WHO --words TEXT`
- `runweld prototype skip [TASK_ID] --by WHO --words TEXT [--reason TEXT]`
- `runweld prototype guide`

### 3. `spec` (OpenSpec *what & why*)

- `runweld spec list [-p PROJECT]` — list all product rules in `docs/spec/`
- `runweld spec show <AREA#RULE> [-p PROJECT]` — inspect one rule and its archive history
- `runweld spec start [TASK_ID]` — create `<task>/spec.md` draft
- `runweld spec check [TASK_ID] [--base REF]` — validate `<task>/spec.md` against `docs/spec/`
- `runweld spec approve [TASK_ID] --by WHO --words TEXT [--digest SHA256] [--none --reason TEXT]` — approve `<task>/spec.md` (or confirm no rule changes) and open `plan`
- `runweld spec apply [TASK_ID]` — write approved rules to `docs/spec/` and archive the spec (invoked in `review`)
- `runweld spec guide`

### 4. `plan` (Implementation *how* — mandatory)

- `runweld plan start [TASK_ID]` — create `<task>/plan.md` draft
- `runweld plan compile [TASK_ID]` — parse and validate phases, territories, dependencies, gate level, and Done cases
- `runweld plan review [TASK_ID]` — validate `<task>/summary.md` (<= 350 words) and print the revision hash binding `spec` digest + `plan.md` + `summary.md` + `run.toml`
- `runweld plan approve [TASK_ID] --revision REV --by WHO --words TEXT [--acceptor WHO --authority TEXT]` — freeze `run.toml` and open `build`
- `runweld plan base <REF> [TASK_ID] [--note TEXT]` — update the task's base commit
- `runweld plan guide`

### 5. `build` (Parallel phases & feedback rounds)

- `runweld build start [TASK_ID]` — run worktree setup if configured and list ready phases
- `runweld build phase start <N> [TASK_ID] [--note TEXT]`
- `runweld build phase brief <N> [TASK_ID] [--note TEXT]`
- `runweld build phase report <N> [TASK_ID] --became TEXT --commit SHA ... [--check CMD OUTCOME ...] [--interfaces TEXT]`
- `runweld build phase done <N> [TASK_ID]` — verify commits, territory/grants, clean paths, and configured phase checks
- `runweld build owner <PATH> [TASK_ID]` — show which phase owns a path
- `runweld build grant <N> <PATH> [TASK_ID]` — grant an additional path to an active phase
- `runweld build decision [TASK_ID] --question Q --from SRC --answer A --why W --cost C [--phase N] [--by WHO]`
- `runweld build round start [TASK_ID] [--conflict TEXT]`
- `runweld build round brief [TASK_ID]`
- `runweld build round report [TASK_ID] --became TEXT [--commit SHA ...]`
- `runweld build round done [TASK_ID]` — close the round and open a fresh review cycle
- `runweld build guide`

### 6. `review` (Checks, code review, E2E verification, fixes)

- `runweld review start [TASK_ID] [--note TEXT]` — apply approved spec to `docs/spec/`, compute gate level (`small` promotes to `normal` if changed paths escape phase territories outside `docs/spec/`), and open a review cycle
- `runweld review checks record [TASK_ID] --cmd CMD --exit CODE [--head SHA] [--log PATH]` — record a check command outcome bound to HEAD
- `runweld review brief [TASK_ID]` — write reviewer brief with assigned commit range
- `runweld review finding [TASK_ID] --assignment A --range R --kind defect|convention|observation|unjudged --text TEXT [--where FILE:LINE] [--source SRC] [--again ID]`
- `runweld review complete [TASK_ID] --assignment A --range R` — attest review coverage for the exact range
- `runweld review verify brief [TASK_ID] [--cases 1,2]`
- `runweld review verify result [TASK_ID] --cycle N --head SHA --case N --outcome passed|failed|not-reached [--capture PATH] [--detail TEXT] [--width PX]`
- `runweld review verify browser [ARGS...]` — run the Chromium CDP browser automation helper (`workflow/browser-test/tab.mjs`)
- `runweld review fix start|brief|report|done [TASK_ID]` — run a bounded fix cycle for open defects, failed checks, and failed Done cases
- `runweld review guide`

### 7. `judge` (Fresh primary verdict & hybrid land)

- `runweld judge brief [TASK_ID] [--note TEXT]`
- `runweld judge answer [TASK_ID] --text TEXT` — record the human's answer to a pending judge product question
- `runweld judge verdict pass [TASK_ID] --report TEXT [--predicted pass|round] [--engine NAME] [--decide ID ACTION REASON ...] [--evidence-note TEXT]`
- `runweld judge verdict round [TASK_ID] --report TEXT --note TEXT CAUSE ... [--question TEXT] [--predicted pass|round] [--engine NAME] [--decide ID ACTION REASON ...] [--evidence-note TEXT]`
- `runweld judge verdict question [TASK_ID] --report TEXT --question TEXT [--predicted pass|round] [--engine NAME] [--decide ID ACTION REASON ...] [--evidence-note TEXT]`
- `runweld judge verdict evidence-owed [TASK_ID] --owed reviewer|verify [--case N ...] --report TEXT`
- `runweld judge land backup [TASK_ID]` — require a clean tree, create `backup/<branch>-N`, and record the checked tree hash
- `runweld judge land verify [TASK_ID]` — verify `HEAD^{tree} == backup^{tree}` and open `human-gate`
- `runweld judge land accept-diff [TASK_ID] --note TEXT` — accept an intentional hook-modified tree diff with a visible note
- `runweld judge land revert [TASK_ID] [--force]` — reset branch to `backup/<branch>-N` (refuses a dirty tree unless `--force` is passed)
- `runweld judge guide`

### 8. `human-gate` (Acceptance page, notes, acceptance)

- `runweld human-gate page write [TASK_ID] (--guide TEXT | --guide-file PATH) [--message TITLE]` — publish the review guide and compute its page revision hash
- `runweld human-gate page show [TASK_ID]`
- `runweld human-gate note add [TASK_ID] --text TEXT --cause bug|off-plan|proto-mismatch|grill-miss|proto-miss|feel-ui|code-taste|task`
- `runweld human-gate note edit <N> [TASK_ID] [--text TEXT] [--cause bug|off-plan|proto-mismatch|grill-miss|proto-miss|feel-ui|code-taste|task] [--source TAG]`
- `runweld human-gate note drop <N> [TASK_ID]`
- `runweld human-gate accept [TASK_ID] --by WHO --words TEXT [--page-revision REV]` — bind human acceptance to the current landed commit and acceptance page revision, opening `finish`
- `runweld human-gate guide`

### 9. `finish` (Integration & cleanup)

- `runweld finish apply [TASK_ID]` — execute local `ff-only` or `no-ff` merge and cleanup, or display PR/MR push instructions for `merge-request`
- `runweld finish link <URL> [TASK_ID]` — record an opened external PR/MR URL
- `runweld finish confirm [TASK_ID]` — confirm external PR/MR merge and perform cleanup
- `runweld finish cleanup [TASK_ID]` — retry worktree cleanup after resolving preserved unknown ignored files
- `runweld finish guide`

---

## Start or resume a task

```sh
# 1. Verify installed CLI runners
runweld tools check

# 2. Initialize a factory (default: ~/.local/state/runweld/factories/personal)
runweld factory init personal \
  --primary-provider codex --primary-model gpt-5.4 \
  --secondary-provider codex --secondary-model gpt-5.4-mini

# 3. Onboard a Git repository (writes nothing to the target repo)
cd ~/src/reports
runweld project onboard --factory personal

# 4. Start a task and work via UI, interactive session, or autonomous runner
runweld task start report-search --goal "Search reports by title"
runweld session report-search        # interactive discovery, spec & plan
runweld approve report-search --run  # approve plan and run build -> review -> judge -> land
runweld ui                           # monitor, chat, approve, and inspect diffs
```

From outside the repository, address tasks by `<project>/<task_id>` or `-p <project>`:

```sh
runweld task list
runweld next reports/report-search --details
runweld run report-search -p personal/reports
runweld ui open reports/report-search
```

## Runweld UI

Run `runweld ui` to start (or open) the loopback-only HTTP daemon (`127.0.0.1:7340`) serving all factories and projects stored in `$RUNWELD_STATE_DIR/runweld.db`:

- **Overview & navigation**: global Needs Human banner, factory/project/task breadcrumbs, and live status polling with ETag caching.
- **Interactive controls**: start/stop autonomous runs, create tasks, onboard/link repositories, edit factory/project settings and executor profiles, and approve checkpoints (every UI mutation is protected by a CSRF token and binds plan/acceptance approvals to the exact displayed revision).
- **Agent chat**: chat directly with the `planner` (Stages 1–4) or `manager` (Stages 5–9) from the browser.
- **Inspection**: interactive SVG phase dependency graph, stage artifacts with sandboxed HTML prototype previews, unified and side-by-side commit diff viewer, and `.patch` download.

## Workflow actions

`runweld next [TASK_ID] --json` returns deterministic routing state:

- `scope: "task"` — includes `project`, `id`, `status`, `stage`, `task_dir`, `worktree`, `branch`, `executors`, `actions`, `knowledge`, and `guide` (when `--details` is set).
- `scope: "project"` — active tasks or onboarding guidance for the current repository.
- `scope: "global"` — active tasks across all factories and projects when invoked outside a repository.

## Update the CLI

- Update to the latest published stable release (and restart a running `runweld ui` daemon): `runweld update`
- Install from a local Runweld source checkout: `./scripts/install-runweld`
