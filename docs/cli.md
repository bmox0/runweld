# Runweld CLI Reference

Runweld uses a stage-first command tree (`runweld <command> [subcommand...] [flags]`) organized into **base commands** and **9 ordered workflow stages**.

Runweld stores its own configuration and task history outside target repositories.

- **CLI program (`runweld`)**: installed executable and built-in workflow guides, roles, prompts, and the `/runweld` skill.
- **Factory repositories (`factories_root`, default `~/.local/state/runweld/factories`, configurable via `runweld factory root <path>` or `$RUNWELD_FACTORIES_DIR`)**: portable folders (`<factories_root>/<name>/`) you can track in Git containing `factory.toml`, `shared/lessons.md`, and per-project `projects/<slug>/{project.toml,AGENTS.md,knowledge.md,lessons.md}`.
- **Machine-local runtime (`$RUNWELD_STATE_DIR`, default `~/.local/state/runweld`)**: SQLite WAL database (`runweld.db`), external task worktrees (`trees/`), task working files and artifacts (`tasks/`), `0600` machine-local test credentials (`local/`), and UI daemon metadata (`daemon.json`).
- **Target repositories**: contain only product code and product documentation (`docs/spec/`, `CONTEXT.md`, `docs/adr/`).

Inside a task worktree, both project and `TASK_ID` are detected from the working directory. Outside a worktree, pass `<project>/<task_id>` or `-p/--project <slug|factory/slug>` (and `-f/--factory <name>` when two factories share a slug). Most commands accept `--json` for machine-readable output.

---

## Base commands

### `help`

Uniform terminal help (`runweld help <path...>` equals `runweld <path...> --help`) plus built-in guides and role cards:

- `runweld help [PATH...]` — command tree and subcommand help
- `runweld help agents` — concise Runweld operating guide for external coding agents
- `runweld help guide` — list available topics. Use `runweld help guide <topic>` for the full guide. For example, `judge` includes landing, `human-gate` covers feedback rounds and `sessions` describes handoffs.
- `runweld help role <name>` — print a role card (`implementer`, `reviewer`, `judge`)

### `factory`

Manage factory knowledge folders (each optionally its own Git repository):

- `runweld factory root [PATH | --reset]` — inspect or configure the default directory for factories
- `runweld factory init <NAME> [PATH] [--git] [--remote URL] [--primary-provider P --primary-model M ...] [--secondary-provider P --secondary-model M ...]` — write `factory.toml`, create `projects/` and `shared/` directories, and register the factory (custom `PATH` is optional)
- `runweld factory clone <NAME> <URL> [PATH] [--branch REF]` — clone an existing factory repository and register it
- `runweld factory add <NAME> <PATH>` — register an existing local factory folder containing `factory.toml`
- `runweld factory list` — list registered factories
- `runweld factory show [NAME]` — show factory config, profiles, and defined projects
- `runweld factory remove <NAME> [--force]` — unregister a factory on this machine without deleting files (`--force` also unlinks its projects)

### `project`

Choose or create a factory first. For an unlinked checkout, `runweld project onboard --factory <name> --check --json` previews detected checks and pending setup. Specify the factory when several are registered.

- `runweld project onboard [--factory F] [--slug S] [--check] [--phase-check CMD ...] [--full-check CMD ...] [--required-check CMD ... | --no-required-checks] [--build CMD] [--port | --no-port] [--data-dir | --no-data-dir] [--workspace worktree|branch] [--env-file PATH ... | --no-env-files] [--dev CMD] [--url URL] [--e2e CMD] [--setup CMD | --no-setup] [--finish-how MODE] [--finish-target BRANCH] [--delete-backups | --no-delete-backups] [--delete-branch | --no-delete-branch] [executor flags]` — preview (`--check`) or onboard the current Git checkout into a factory without modifying the target repository (symlinks `<factory>/projects/<slug>/AGENTS.md` to `<repo>/AGENTS.md` when present)
- `runweld project link [--factory F] [--slug S]` — bind a local checkout to an existing `project.toml` (auto-matches by `git remote` or directory name)
- `runweld project unlink [PROJECT] [-f F]` — remove the local machine link while keeping factory files
- `runweld project list [-f F]` — list linked projects
- `runweld project show [PROJECT] [-f F]` — show merged factory + project configuration and knowledge paths
- `runweld project schema [--json]` — print authoritative schema, field semantics (`checks.build`, `runtime.e2e`, `env_files`, APFS CoW), `RUNWELD_*` env vars, inheritance rules, and built-in CDP browser driver commands
- `runweld project validate [PROJECT] [-f F] [--json]` — validate effective project configuration, `AGENTS.md` symlink health, `env_files`, `RUNWELD_PORT`/`RUNWELD_DATA_DIR` references, and finish settings
- `runweld project secrets [PROJECT] [-f F] [--init]` — inspect or create the `0600` machine-local test credentials file (`$RUNWELD_STATE_DIR/local/<factory>/<slug>.toml`)
- `runweld project lesson add [PROJECT] [-f F] --text TEXT [--role ROLE] [--shared]` — append a lesson to project or factory `lessons.md`
- `runweld project lesson list [PROJECT] [-f F]` — show project and shared lessons

### `next`

Deterministic workflow router across every stage (including Clarify and Prototype):

- `runweld next [TASK_ID] [-p PROJECT] [-f FACTORY] [--details] [--json]` — inside a worktree or with a task reference, shows canonical state, current stage, resolved executors, permitted next actions, and (with `--details`) full durable context (`goal`, `discovery` Q&A, recorded `decisions`, `handoff_md`, `dashboard_url`), factory knowledge, and the current stage guide. Outside a repo, summarizes active tasks across all factories.

### `task`

Create and manage isolated tasks:

- `runweld task start <TASK_ID> --goal TEXT [-p PROJECT] [--bug] [--base REF] [--workspace worktree|branch] [--profile NAME] [--auto [--detach] [--via auto|herdr|process]] [--finish-how MODE] [--finish-target BRANCH] [--delete-backups | --no-delete-backups] [--delete-branch | --no-delete-branch] [--runner-bin NAME=PATH ...] [executor flags]` — create a task branch (`runweld/<id>`), external worktree (or in-place branch with `--workspace branch`), task directory, and editable `<task>/run.toml`
- `runweld task list [-p PROJECT] [--all] [--all-projects]` — list tasks grouped by canonical state (project-scoped inside a repo, global outside)
- `runweld task status [TASK_ID] [--details]` — show canonical state, stage, approvals, phases, cycles, verdicts, live Herdr terminal or worker PID, and reports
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

Strictly **read-only** loopback-only (`127.0.0.1`) global observatory dashboard daemon across all factories and projects:

- `runweld ui [--port N] [--no-open]` — start the daemon if needed and open the read-only observatory in your browser
- `runweld ui start [--port N]` — start the background daemon (default port `7340`)
- `runweld ui stop` — stop the observatory daemon
- `runweld ui status` — inspect daemon URL, PID, and project/task counts
- `runweld ui serve [--port N]` — run the read-only HTTP server in the foreground (`--port 0` picks an ephemeral port)
- `runweld ui open [TASK_ID] [--port N] [--no-open]` — open the observatory focused on a specific task

### `run`

Autonomous execution engine:

- `runweld run [TASK_ID] [--detach] [--via auto|herdr|process] [--grant-round] [--clear-blocker] [--max-parallel N] [--runner-bin NAME=PATH ...]` — autonomously drive a task through `spec` drafting, `plan` compilation, parallel `build` phases, full checks, code review, deferred E2E verification, bounded fixes, judge verdicts, feedback rounds, and commit landing until the next human checkpoint (or a judge product question / auto-round cap). Acquires an exclusive cross-process SQLite lease and tracks live worker PIDs/PGIDs and Herdr terminal names so concurrent runs never collide.
  - `--detach` — launch detached instead of holding the current terminal foreground.
  - `--via auto|herdr|process` — detached runtime backend (`auto` uses native `herdr` or `herdr-core` `hc` when installed and running for live Herdr tabs/panes, falling back to a detached `start_new_session` background process).
  - `--grant-round` — explicitly grant `+1` extra auto-round when paused at `[pipeline].max_auto_rounds` (requires human consent).
  - `--clear-blocker` — explicitly clear a non-round build blocker and resume.

### `stop`

Gracefully stop a live running task without cancelling it:

- `runweld stop [TASK_ID] [--json]` — stops only the specified task's live execution processes and Herdr terminal (leaving sibling tasks untouched), cleans stale attempt records, and transitions the task to `Idle` so it can be resumed cleanly later with `runweld run [TASK_ID] --detach`.

### `tools`

Probe installed runners, discover real models, and verify connectivity (`agy`, `codex`, `opencode`, and Herdr `herdr` / `hc`):

- `runweld tools` / `runweld tools check` — discover `git`, installed CLI runner binaries and versions, and Herdr (`herdr` / `hc`) daemon availability
- `runweld tools models <provider> [--refresh] [--json]` — query and list real available models and supported reasoning efforts for a runner (`--refresh` bypasses cached results)
- `runweld tools test <provider> [--model M] [--effort E]` — execute a minimal read-only connection check against a runner

### `skills`

Install and manage the global thin `/runweld` skill for native AI coding terminals:

- `runweld skills install [--json]` — install or update the global `/runweld` skill (`SKILL.md`) for supported native AI clients
- `runweld skills status [--json]` — report installed skill locations and sync status
- `runweld skills uninstall [--json]` — remove installed `/runweld` skill entries

### `approve`

Unified checkpoint approval with automatic handoff and optional detached Engine advance:

- `runweld approve [TASK_ID] [--by WHO] [--words TEXT] [--revision REV] [--none] [--reason TEXT] [--artifact PATH] [--command CMD] [--run | --no-auto] [--detach] [--via auto|herdr|process] [--no-handoff] [--max-parallel N] [--runner-bin NAME=PATH ...]` — approves the current human checkpoint (`clarify`, `prototype`, `spec`, `plan`, or `human-gate`). On discovery and spec transitions, automatically writes durable `<task>/handoff.md` (unless `--no-handoff`). With `--detach`, hands off the next autonomous stage (`spec`, `plan`, or `build -> review -> judge -> land`) directly to the Engine in Herdr. Pass `--revision` to bind `plan` or `human-gate` approval to the exact displayed revision.

### `skip`

Skip an optional discovery stage:

- `runweld skip [TASK_ID] [--by WHO] [--words TEXT] [--reason TEXT] [--no-auto] [--detach] [--via auto|herdr|process] [--max-parallel N] [--runner-bin NAME=PATH ...]` — skips feature `clarify` or `prototype` with explicit human confirmation (bug tasks cannot skip `clarify bug`, and `plan` can never be skipped). Skipping `prototype` with `--detach` immediately launches the Engine in Herdr to draft `spec.md`.

### `handoff`

Persist durable stage context for session switching and Engine handoff:

- `runweld handoff [TASK_ID] [--text TEXT | --file PATH] [--summary TEXT]` — writes or refreshes `<task>/handoff.md` summarizing settled Q&A, decisions, constraints, and artifacts. Pass `--text` or `--file` (plus optional `--summary`) to record an explicit handoff directly from a native AI terminal, or omit them to synthesize from durable task state.

### `prune`

Clean up expired ephemeral task artifacts:

- `runweld prune [--days N] [--dry-run]` — remove expired ephemeral `briefs/` and `logs/` directories from finished tasks (defaults to `[cleanup].retention_days`, 30 days; `0` disables).

### `update`

Update the installed CLI:

- `runweld update [--prefix DIR] [--no-restart]` — install the latest published stable Runweld release and automatically restart a running `runweld ui` daemon on the same port (pass `--no-restart` to keep the running daemon untouched).

---

## Canonical task states (6)

Both the CLI (`runweld task list`, `runweld task status`, `runweld next`) and the read-only `runweld ui` observatory classify every task into exactly one of **6 canonical states** (strict priority order):

1. **`Cancelled`** (`cancelled`) — archived cancelled task (`runweld task cancel`).
2. **`Completed`** (`completed`) — completed early (`runweld task complete`) or cleanly merged into the target branch.
3. **`Waiting on you`** (`waiting`) — active task paused at an explicit human decision or approval checkpoint.
4. **`Running`** (`running`) — active task with a verified live lease, Herdr terminal, or worker process.
5. **`Blocked`** (`blocked`) — non-running task halted by an active blocker, failed mandatory check, failed attempt, or pending finish cleanup.
6. **`Idle`** (`idle`) — active task with no live worker, no pending human decision, and no blocker (including tasks stopped via `runweld stop` and ready to resume via `runweld run --detach`).

---

## Ordered workflow stages (9)

The state machine enforces strict ordering: `clarify` → `prototype` → `spec` → `plan` → `build` → `review` → `judge` → `human-gate` → `finish`.

### 1. `clarify` (Feature interview or bug reproduction)

- Feature tasks:
  - `runweld clarify start [TASK_ID]`
  - `runweld clarify save [TASK_ID] [--result TEXT] [--context TEXT] [--option TEXT ...] [--question TEXT ...] [--answer TEXT] [--clear-questions]` — record open questions with optional Markdown `--context` and repeatable `--option` choices, persist answered Q&A in one step (`--question "..." --answer "..."`), or archive cleared questions (`--clear-questions --answer "..."`, preserving stored `context` and `options`)
  - `runweld clarify done [TASK_ID] --result TEXT --by WHO --words TEXT`
  - `runweld clarify skip [TASK_ID] --by WHO --words TEXT [--reason TEXT]`
  - `runweld clarify guide`
- Bug tasks (`task start --bug`, cannot skip):
  - `runweld clarify bug start [TASK_ID]`
  - `runweld clarify bug save [TASK_ID] [--result TEXT] [--context TEXT] [--option TEXT ...] [--question TEXT ...] [--answer TEXT] [--clear-questions]`
  - `runweld clarify bug done [TASK_ID] --result TEXT --command CMD --artifact PATH --by WHO --words TEXT`
  - `runweld clarify bug guide`

### 2. `prototype` (Optional throwaway variant)

- `runweld prototype start [TASK_ID]`
- `runweld prototype save [TASK_ID] [--result TEXT] [--artifact PATH] [--context TEXT] [--option TEXT ...] [--question TEXT ...] [--answer TEXT] [--clear-questions]`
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
- `runweld build decision [TASK_ID] --question Q --from SRC --answer A --why W --cost C [--context TEXT] [--words TEXT] [--phase N] [--by WHO]` — during Build or Review, record a reversible decision with optional problem/evidence `--context` and verbatim human `--words` (rejects bare yes/no `--answer` lacking `--context` and substantive `--why` with `underspecified-decision`)
- `runweld build round start [TASK_ID] [--conflict TEXT] [--run [--detach] [--via auto|herdr|process] [--runner-bin NAME=PATH ...]]`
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
- `runweld review verify browser [ARGS...]` — run the [Chromium browser driver](../workflow/browser-test/GUIDE.md). Use `runweld review verify browser help` to list commands
- `runweld review fix start|brief|report|done [TASK_ID]` — run a bounded fix cycle for open defects, open conventions (written project rule violations), failed checks, and failed Done cases
- `runweld review guide`

### 7. `judge` (Fresh primary verdict & hybrid land)

- `runweld judge brief [TASK_ID] [--note TEXT]`
- `runweld judge answer [TASK_ID] --text TEXT [--run [--detach] [--via auto|herdr|process] [--runner-bin NAME=PATH ...]]` — record the human's answer to a pending judge product question and optionally resume execution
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
- `runweld human-gate note add [TASK_ID] --text TEXT --cause bug|off-plan|proto-mismatch|clarify-miss|proto-miss|feel-ui|code-taste|task`
- `runweld human-gate note edit <N> [TASK_ID] [--text TEXT] [--cause bug|off-plan|proto-mismatch|clarify-miss|proto-miss|feel-ui|code-taste|task] [--source TAG]`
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
# 1. Install the global /runweld skill and check installed runners & real models
runweld skills install
runweld tools check
runweld tools models codex

# 2. Initialize a factory (default: ~/.local/state/runweld/factories/personal)
runweld factory init personal \
  --primary-provider codex --primary-model gpt-5.4 \
  --secondary-provider codex --secondary-model gpt-5.4-mini

# 3. Onboard a Git repository (writes nothing to the target repo)
cd ~/src/reports
runweld project onboard --factory personal --check --json
runweld project onboard --factory personal
runweld project validate --json

# 4. Start a task (or run `/runweld Search reports by title` in your native AI terminal)
runweld task start report-search --goal "Search reports by title"
runweld next report-search --details --json

# 5. Save a decision after discussing it with the user
runweld clarify start report-search
runweld clarify save report-search --question "Which fields?" --answer "Title only" --result "Search report titles"
```

Record each approval only when the human has given it. The following example assumes Alex confirmed the scope and declined a prototype.

```sh
runweld approve report-search --by "Alex" --words "Search titles only"
runweld skip report-search --by "Alex" --words "Skip the prototype" --detach
runweld ui
```

The Engine drafts the spec and pauses. After reviewing it, approve with `runweld approve report-search --detach` to draft the plan. Inspect `runweld plan review report-search`, then use `runweld approve report-search --revision <rev> --detach` with the reviewed revision to start Build.

For a fresh session, start with `runweld next report-search --details --json`. To interrupt live execution, use `runweld stop report-search`. Resume an idle run with `runweld run report-search --detach`.

From outside the repository, address tasks by `<project>/<task_id>` or `-p <project>`:

```sh
runweld task list --all
runweld next reports/report-search --details --json
runweld run report-search -p personal/reports --detach
runweld stop report-search -p personal/reports
runweld ui open reports/report-search
```

## Runweld UI

Run `runweld ui` to start (or open) the strictly **read-only** loopback-only HTTP observatory (`127.0.0.1:7340`) serving all factories and projects stored in `$RUNWELD_STATE_DIR/runweld.db`:

- **Strictly read-only (`GET`/`HEAD` only):** zero mutation endpoints, zero browser chat panels, and zero browser onboarding or settings forms — every approval, stop, config edit, and merge happens explicitly in your terminal.
- **Overview & live status:** All Projects groups repositories by factory. Filter projects by Waiting, Running, Blocked or Idle. Inside a project, Completed and Cancelled also have filters and share the Archive section. The dashboard polls with ETags and shows live Herdr information.
- **Terminal decisions.** Copy a command from the status strip. For Plan and Human Gate, confirm the revision, replace the name placeholder and supply the human’s words before executing it. Stopping the UI daemon leaves workers running.
- **Inspection & evidence:** SVG phase dependency graph, discovery Q&A and recorded decisions, `handoff.md`, sandboxed HTML prototype previews, unified and side-by-side commit diffs with `.patch` download, review guides, E2E screenshots, and redacted local-secret key status (never secret values).

## Workflow actions

`runweld next [TASK_ID] --details --json` returns deterministic routing state and full session-switch context:

- `scope: "task"` — includes `project`, `id`, `status`, `state`, `display_status`, `stage`, `task_dir`, `worktree`, `branch`, `executors`, `actions`, durable `context` (`goal`, `discovery` Q&A, `decisions`, `handoff_md`, `dashboard_url`), `knowledge`, and `guide` (when `--details` is set).
- `scope: "project"` — active tasks or onboarding guidance for the current repository.
- `scope: "global"` — active tasks across all factories and projects when invoked outside a repository.

## Update the CLI

Version 10.1 renamed Grill to Clarify without a command alias. Refresh the installed skill with `runweld skills install` after updating. See the [10.1 upgrade notes](releases/10.1.0.md) before resuming older tasks.

- Update to the latest published stable release (and restart a running `runweld ui` daemon): `runweld update`
- Install from a local Runweld source checkout: `./scripts/install-runweld`
