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

- `runweld task start <TASK_ID> --goal TEXT [-p PROJECT] [--bug] [--base REF] [--workspace worktree|branch] [--profile NAME] [--auto [--detach]] [--finish-how MODE] [--finish-target BRANCH] [--delete-backups | --no-delete-backups] [--delete-branch | --no-delete-branch] [--runner-bin NAME=PATH ...] [executor flags]` — create a task branch (`runweld/<id>`), external worktree (or in-place branch with `--workspace branch`), task directory, and editable `<task>/run.toml`
- `runweld task list [-p PROJECT] [--all] [--all-projects]` — list tasks grouped by canonical state (project-scoped inside a repo, global outside)
- `runweld task status [TASK_ID] [--details]` — show canonical state, stage, approvals, phases, cycles, verdicts, attempts, live worker terminals, reports, and available failure details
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

### `daemon`

One execution daemon coordinates all authorized autonomous runs in each `RUNWELD_STATE_DIR`. Autonomous requests record run intent and start the daemon automatically. The read-only UI has its own lifecycle.

- `runweld daemon start [--json]` — start the local coordinator. At startup and periodically, it reconciles active tasks with run intent, adopts confirmed live workers and applies eligible saved results once. It skips tasks that were never requested, were explicitly stopped, need a human decision or are complete.
- `runweld daemon stop [--json]` — stop coordination while live `hc` workers keep running. Start the daemon again to reconcile eligible work across all tasks.
- `runweld daemon status [--json]` — inspect the local coordinator, its log path and pending notifications, even when the UI is closed. Use `runweld task status [TASK_ID] --details` to inspect an individual task.

### `run`

Autonomous execution requires a running local herdr-core (`hc`). Install it, run `hc server start`, and confirm it is reachable with `runweld tools check`. Both foreground and detached requests use the same host. Runweld 11 removes `--via` and the native Herdr and direct process execution backends. A missing or unreachable host blocks dispatch. [Official herdr-core installation](https://herdr.dev/core/)

- `runweld run [TASK_ID] [--detach] [--grant-round] [--clear-blocker] [--max-parallel N] [--runner-bin NAME=PATH ...]` — drive drafting, build, review, judge and landing until the next checkpoint or blocker. The daemon preserves exclusive worktree ownership. Each agent attempt has its own `hc` terminal, grouped by task.
  - `--detach` — return after a confirmed start or immediate outcome. Without it, the client waits for the outcome. Closing the client leaves supervised work running.
  - `--grant-round` — with human consent, grant one additional judge round when paused at the round limit.
  - `--clear-blocker` — explicitly clear a non-round build blocker after resolving its cause. For an interrupted run that requires inspection, review the run or attempt log and worktree before using this flag to acknowledge the uncertain outcome and resume.

Use `hc ls` to find a worker terminal and `hc attach --observe <terminal>` to watch it. Press `Ctrl+\` to detach from the terminal. Runweld removes verified finished terminals after applying their successful results. A rejected result on an active task requires an applied matching repair. Failed and stopped terminals on closed tasks become eligible when no attempts are running and no results are pending.

Use `runweld next [TASK_ID] --details`, `runweld task status [TASK_ID] --details`, or the dashboard to inspect the task. Blocked runs show the failed step, cause, log location and next action. The run log is `<task>/logs/run.log`, alongside the attempt logs. Runweld records notifications durably and retries delivery through native Herdr. When native delivery is unavailable, including on `hc`-only installations, read pending notifications with `runweld daemon status`.

If a launch is unconfirmed, check status and logs before submitting again. Worker or provider stalls and commits without validated results can leave uncertain effects. Inspect the evidence and follow the reported next action before dispatching more work.

### `stop`

- `runweld stop [TASK_ID] [--json]` — stop only the selected task's run and workers. A confirmed stop records an `Idle` state with the stop reason and prevents automatic recovery of that run. Resume explicitly with `runweld run [TASK_ID] --detach` when ready.

### `tools`

Probe installed runners, discover real models, and verify connectivity:

- `runweld tools` / `runweld tools check` — discover `git`, installed CLI runner binaries and versions, and local `hc` availability
- `runweld tools models <provider> [--refresh] [--json]` — query and list real available models and supported reasoning efforts for a runner (`--refresh` bypasses cached results)
- `runweld tools test <provider> [--model M] [--effort E]` — execute a minimal read-only connection check against a runner

### `skills`

Install and manage the global thin `/runweld` skill for native AI coding terminals:

- `runweld skills install [--json]` — install or update the global `/runweld` skill (`SKILL.md`) for supported native AI clients
- `runweld skills status [--json]` — report installed skill locations and sync status
- `runweld skills uninstall [--json]` — remove installed `/runweld` skill entries

### `approve`

Unified checkpoint approval with automatic handoff and optional detached Engine advance:

- `runweld approve [TASK_ID] [--by WHO] [--words TEXT] [--revision REV] [--none] [--reason TEXT] [--artifact PATH] [--command CMD] [--run | --no-auto] [--detach] [--no-handoff] [--max-parallel N] [--runner-bin NAME=PATH ...]` — approves the current human checkpoint (`clarify`, `prototype`, `spec`, `plan`, or `human-gate`). On discovery and spec transitions, automatically writes durable `<task>/handoff.md` (unless `--no-handoff`). With `--detach`, submits the next autonomous stage to the daemon. Pass `--revision` to bind `plan` or `human-gate` approval to the exact displayed revision.

### `skip`

Skip an optional discovery stage:

- `runweld skip [TASK_ID] [--by WHO] [--words TEXT] [--reason TEXT] [--no-auto] [--detach] [--max-parallel N] [--runner-bin NAME=PATH ...]` — skips feature `clarify` or `prototype` with explicit human confirmation (bug tasks cannot skip `clarify bug`, and `plan` can never be skipped). Skipping `prototype` with `--detach` immediately launches the supervised Engine to draft `spec.md`.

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
4. **`Running`** (`running`) — active task with a verified live supervisor or worker.
5. **`Blocked`** (`blocked`) — non-running task halted by an Engine error, uncertain attempt, failed mandatory check, or pending finish cleanup.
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
- `runweld build round start [TASK_ID] [--conflict TEXT] [--run [--detach] [--runner-bin NAME=PATH ...]]`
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
- `runweld judge answer [TASK_ID] --text TEXT [--run [--detach] [--runner-bin NAME=PATH ...]]` — record the human's answer to a pending judge product question and optionally resume execution
- `runweld judge verdict pass [TASK_ID] --report TEXT [--predicted pass|round] [--engine NAME] [--decide ID ACTION REASON ...] [--evidence-note TEXT]`
- `runweld judge verdict round [TASK_ID] --report TEXT --note TEXT CAUSE ... [--question TEXT] [--predicted pass|round] [--engine NAME] [--decide ID ACTION REASON ...] [--evidence-note TEXT]`
- `runweld judge verdict question [TASK_ID] --report TEXT --question TEXT [--predicted pass|round] [--engine NAME] [--decide ID ACTION REASON ...] [--evidence-note TEXT]`
- `runweld judge verdict evidence-owed [TASK_ID] --owed reviewer|verify [--case N ...] --report TEXT`
- `runweld judge land backup [TASK_ID]` — require a clean tree, create `backup/<branch>-N`, and record the checked tree hash
- `runweld judge land record [TASK_ID] --head SHA [--summary TEXT] [--backup REF] [--json]` — record prepared history for the judged backup and clean task-branch HEAD. Supply `--summary` when retaining or deliberately splitting multiple commits. A clean single commit can be recorded as it stands.
- `runweld judge land verify [TASK_ID]` — require a landing record for the current backup and HEAD, verify `HEAD^{tree} == backup^{tree}`, and open `human-gate`
- `runweld judge land accept-diff [TASK_ID] --note TEXT` — require the same landing record and accept an intentional tree difference with a note visible at Human Gate
- `runweld judge land revert [TASK_ID] [--force]` — reset branch to `backup/<branch>-N` (refuses a dirty tree unless `--force` is passed)
- `runweld judge guide`

If the human chooses manual review at the round limit, record that direction with `runweld judge verdict pass [TASK_ID] --report TEXT` and continue to landing. The checked revision and evidence guards still apply. Outstanding judge items are shown at Human Gate, where acceptance still requires the human's approval.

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

From a fresh client, start with `runweld next report-search --details --json`. Resume an eligible idle run with `runweld run report-search --detach`.

Provider session reuse is automatic and scoped to the task. A phase starts with its own session and can resume it for a compatible retry after a grant or result correction. Sequential review fixes and feedback rounds can reuse a separate session. Reviewers and judges start fresh and read-only on every assignment. Reuse depends on the provider, executor and permissions, and each attempt receives its current brief. See [Sessions and Executors](../references/SESSIONS.md).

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
- **Overview & live status:** All Projects groups repositories by factory. Filter projects by Waiting, Running, Blocked or Idle. Inside a project, Completed and Cancelled also have filters and share the Archive section. The dashboard polls with ETags and shows live execution and blocker details.
- **Terminal decisions.** Copy a command from the status strip. For Plan and Human Gate, confirm the revision, replace the name placeholder and supply the human’s words before executing it. Stopping the UI daemon leaves workers running.
- **Inspection & evidence:** SVG phase dependency graph, discovery Q&A and recorded decisions, `handoff.md`, sandboxed HTML prototype previews, unified and side-by-side commit diffs with `.patch` download, review guides, E2E screenshots, and redacted local-secret key status (never secret values).

## Workflow actions

`runweld next [TASK_ID] --details --json` returns deterministic routing state and full session-switch context:

- `scope: "task"` — includes `project`, `id`, `status`, `state`, `display_status`, `stage`, `task_dir`, `worktree`, `branch`, `executors`, `actions`, durable `context` (`goal`, `discovery` Q&A, `decisions`, `handoff_md`, `dashboard_url`), `knowledge`, and `guide` (when `--details` is set).
- `scope: "project"` — active tasks or onboarding guidance for the current repository.
- `scope: "global"` — active tasks across all factories and projects when invoked outside a repository.

## Update the CLI

Before upgrading from 10.x, check for live tasks with `runweld task list --all`. Let each live run finish or explicitly stop it with `runweld stop <project>/<task_id>` and confirm the stop. Keep the existing task state, worktrees, frozen settings and evidence. Live legacy workers block new execution on the same worktree. Inspect interrupted legacy attempts with uncertain effects before resuming them.

Install and start local `hc`, remove `--via` from scripts and refresh the global skill with `runweld skills install` after updating. Start with `runweld next [TASK_ID] --details` when returning to an existing task. See the [10.1 upgrade notes](releases/10.1.0.md) when upgrading from an earlier version.

- Update to the latest published stable release (and restart a running `runweld ui` daemon): `runweld update`
- Install from a local Runweld source checkout: `./scripts/install-runweld`
