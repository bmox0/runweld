# Runweld CLI Reference

Runweld uses a stage-first command tree (`runweld <command> [subcommand...] [flags]`) organized into **base commands**, **OpenSpec helpers**, and **8 ordered workflow stages**.

Runweld stores its own configuration and task history outside target repositories.

- **CLI program (`runweld`)**: installed executable and built-in workflow guides, roles, prompts, and the `/runweld` skill.
- **Factory repositories (`factories_root`, default `~/.local/state/runweld/factories`, configurable via `runweld factory root <path>` or `$RUNWELD_FACTORIES_DIR`)**: portable folders (`<factories_root>/<name>/`) you can track in Git containing `factory.toml`, `shared/lessons.md`, and per-project `projects/<slug>/{project.toml,AGENTS.md,knowledge.md,lessons.md}`.
- **Machine-local runtime (`$RUNWELD_STATE_DIR`, default `~/.local/state/runweld`)**: SQLite WAL database (`runweld.db`), external task worktrees (`trees/`), task working files and artifacts (`tasks/`), `0600` machine-local test credentials (`local/`), UI daemon metadata (`daemon.json`), and execution daemon metadata and log (`run-daemon.json`, `run-daemon.log`).
- **Target repositories**: contain only product code and product documentation (`docs/spec/`, `CONTEXT.md`, `docs/adr/`).

Inside a task worktree, both project and `TASK_ID` are detected from the working directory. Outside a worktree, pass `<project>/<task_id>` or `-p/--project <slug|factory/slug>` (and `-f/--factory <name>` when two factories share a slug). Most commands accept `--json` for machine-readable output.

---

## Base commands

### `help`

Uniform terminal help (`runweld help <path...>` equals `runweld <path...> --help`) plus built-in guides and role cards:

- `runweld help [PATH...]` — command tree and subcommand help
- `runweld help agents` — concise Runweld operating guide for external coding agents
- `runweld help guide` — list available topics. Use `runweld help guide <topic>` for the full guide. For example, `judge` includes landing, `human-gate` covers feedback rounds and `sessions` describes handoffs.
- `runweld help role` — list available roles. Use `runweld help role <name>` to print a role card (`implementer`, `judge`, `prototyper`, `reviewer`, `scout`)

### `factory`

Manage factory knowledge folders (each optionally its own Git repository):

- `runweld factory root [PATH | --reset]` — inspect or configure the default directory for factories
- `runweld factory init <NAME> [PATH] [--git] [--remote URL]` — write `factory.toml`, create `projects/` and `shared/` directories, and register the factory (custom `PATH` is optional)
- `runweld factory clone <NAME> <URL> [PATH] [--branch REF]` — clone an existing factory repository and register it
- `runweld factory add <NAME> <PATH>` — register an existing local factory folder containing `factory.toml`
- `runweld factory list` — list registered factories
- `runweld factory show [NAME]` — show factory config, profiles, and defined projects
- `runweld factory remove <NAME> [--force]` — unregister a factory on this machine without deleting files (`--force` also unlinks its projects)

### `project`

Choose or create a factory first. For an unlinked checkout, `runweld project onboard --factory <name> --check --json` previews settings, pending setup and the check audit, including sources and scope. Inspect a linked checkout with `runweld project show --json`. Neither inspection executes checks. Specify the factory when several are registered.

- `runweld project onboard [--factory F] [--slug S] [--profile NAME] [--check] [--capability NAME=INSTRUCTIONS ...] [--phase-check CMD ...] [--full-check CMD ...] [--required-check CMD ... | --no-required-checks] [--build CMD] [--port | --no-port] [--data-dir | --no-data-dir] [--workspace worktree|branch] [--env-file PATH ... | --no-env-files] [--dev CMD] [--url URL] [--e2e CMD] [--setup CMD | --no-setup] [--finish-how MODE] [--finish-target BRANCH] [--delete-backups | --no-delete-backups] [--delete-branch | --no-delete-branch] [role exception flags]` — preview (`--check`) or onboard the current Git checkout into a factory without modifying the target repository (symlinks `<factory>/projects/<slug>/AGENTS.md` to `<repo>/AGENTS.md` when present)
- `runweld project link [--factory F] [--slug S]` — bind a local checkout to an existing `project.toml` (auto-matches by `git remote` or directory name)
- `runweld project unlink [PROJECT] [-f F]` — remove the local machine link while keeping factory files
- `runweld project list [-f F]` — list linked projects
- `runweld project show [PROJECT] [-f F]` — show settings, capabilities, check audit and knowledge paths
- `runweld project schema [--json]` — print authoritative schema, field semantics (`checks.build`, `runtime.e2e`, `env_files`, APFS CoW), `RUNWELD_*` env vars, inheritance rules, and built-in CDP browser driver commands
- `runweld project validate [PROJECT] [-f F] [--json]` — validate effective project configuration, `AGENTS.md` symlink health, `env_files`, `RUNWELD_PORT`/`RUNWELD_DATA_DIR` references, and finish settings
- `runweld project secrets [PROJECT] [-f F] [--init]` — inspect or create the `0600` machine-local test credentials file (`$RUNWELD_STATE_DIR/local/<factory>/<slug>.toml`)
- `runweld project lesson add [PROJECT] [-f F] --text TEXT [--role ROLE] [--shared]` — append a lesson to project or factory `lessons.md`
- `runweld project lesson list [PROJECT] [-f F]` — show project and shared lessons

### `next`

Deterministic workflow router across every stage (including Clarify and Prototype):

- `runweld next [TASK_ID] [-p PROJECT] [-f FACTORY] [--details] [--json]` — inside a worktree or with a task reference, shows canonical state, current stage, timestamps (`created_at`, `updated_at`, `last_activity_at`), resolved executors, permitted next actions, and (with `--details`) full durable context (`goal`, `discovery` Q&A, recorded `decisions`, `handoff_md`, `active_workers`, `dashboard_url`), factory knowledge, and the current stage guide. In project or global scope, lists active tasks with `created_at`, `updated_at`, and `last_activity_at`.

### `task`

Create and manage isolated tasks:

- `runweld task start <TASK_ID> --goal TEXT [--title TEXT] [-p PROJECT] [--bug] [--base REF] [--workspace worktree|branch] [--profile NAME | tier flags] [--auto [--detach]] [--finish-how MODE] [--finish-target BRANCH] [--delete-backups | --no-delete-backups] [--delete-branch | --no-delete-branch] [--runner-bin NAME=PATH ...] [role exception flags]` — create a task branch (`runweld/<id>`), external worktree (or in-place branch with `--workspace branch`), task directory, and editable `<task>/run.toml`. `--title` sets an optional short single-line title (derived from `--goal` when omitted). See the tier flags below.
- `runweld task list [-p PROJECT] [--all] [--all-projects]` — list tasks grouped by canonical state (project-scoped inside a repo, global outside) with `created_at`, `updated_at`, and `last_activity_at` in JSON. `--all-projects` selects every project even inside a repository. `--all` adds archived tasks.
- `runweld task status [TASK_ID] --wait REQUEST_ID --json` waits for the exact detached run, even across daemon restarts. It returns the saved outcome and `worker_results` for that request. A failed run returns the result with a nonzero exit code. Both task status and task-scoped `next` expose `last_worker_result`, including worker status, summary, reply, settled decisions, blockers and application errors when present.
- `runweld task status [TASK_ID] [--details]` — show canonical state, stage, timestamps (`created_at`, `updated_at`, `last_activity_at`), approvals, baseline check status and secret-free log links (when compiled or recorded), phases, cycles, verdicts, confirmed `active_workers[]` (with verified `hc` terminal addresses), `dashboard_url` (or `null` when UI is stopped), reports, and (with `--details`) sanitized recent/active `attempts` (with `applied` state and `log_path`, excluding internal tokens/raw records) and structured runtime `diagnostics` (`needs_inspection`, `inspection`, failure details)
- `runweld task title [TASK_ID] --title TEXT` — set or refine the short single-line task title during `clarify`, `prototype`, or `plan`
- `runweld task setup [TASK_ID] [--preview]` — preview or run `[runtime].setup` with requested `RUNWELD_PORT` and `RUNWELD_DATA_DIR`. This uses the current draft before approval and the frozen settings afterward. Build runs setup when the approved command or allocation settings differ from the last completed setup.
- `runweld task path [TASK_ID] [AREA]` — print the task directory or `<task_dir>/artifacts/<AREA>` (inside a worktree, `runweld task path <AREA>` resolves the current task automatically)
- `runweld task config show [TASK_ID]` — print effective task (or project) run configuration (`<task>/run.toml` or `project.toml`)
- `runweld task config check [TASK_ID]` — validate task (or project) run configuration, including mandatory project checks, task-scoped `[requirements]` and `[runtime]` settings, and any optional `[checks.phases]` hints
- `runweld task config select [TASK_ID] --revision REV` — accept a reviewed executor change from the draft at the executor revision reported by `task config show`
- `runweld task config reset [TASK_ID] --role ROLE` — remove one role exception from a draft to restore tier inheritance
- `runweld task executors [TASK_ID]` — print resolved assignments for a task or project

Task start fixes `[runtime].workspace` and `[runtime].env_files` when creating the workspace. Plan review, approval, and `task config check` require those values to match the task's original settings.

An explicit task preset or one-off pair takes priority over the project's preset. If neither is set, Runweld waits for a selection before dispatching agents. Inspect `runweld next <TASK_ID>` and apply a factory preset with the displayed task-scoped `profile use` command. A deliberate profile switch also selects the new assignments. Use `runweld task executors <TASK_ID>` to see each resolved assignment before dispatch.
- `runweld task cancel [TASK_ID] --by WHO --reason TEXT` — cancel at the active stage and preserve evidence in a deterministic report

#### Choose two models for a task

```sh
runweld task start rich-push --goal 'Push rich content' \
  --primary gpt-6.3-astra --primary-provider codex --primary-effort high \
  --secondary gpt-6.2-sol --secondary-provider codex --secondary-effort high
runweld task executors rich-push
```

- **Primary** covers Planner, Judge and Reviewer Full.
- **Secondary** covers Scout, Prototyper, Implementer, Verifier, Lander, Reporter and Reviewer Delta.

Provide both models and providers together. Each tier can set its own effort. A one-off pair conflicts with an explicit `--profile`. Project role exceptions apply first, then task exceptions. Use `--<role>-provider`, `--<role>-model`, and `--<role>-effort` to set an exception. Changing the provider requires a model for that provider. Append `--reviewer-model MODEL` to pin both review modes. Run `runweld task config reset rich-push --role reviewer` to restore both modes to their tier.

Full reviews start at the task base. Delta reviews use the pre-fix commit or previous cycle's last reviewed commit when it is a strict ancestor of HEAD distinct from the task base. A missing or unusable baseline falls back to Full.

Inspect both modes with `task executors`, with `plan review` for the candidate, and in the dashboard's Executors rail. Brackets identify the inherited tier and `· override` identifies an explicit exception. The JSON `assignments` array includes both modes. Manual edits to draft executors surface a diff in `task config show`. Review the diff and accept it with `task config select --revision REV` before dispatch, or approve the reviewed plan revision at Iron Gate #1. Approval freezes the tier pair and all exceptions. The effective CLI and dashboard views continue to show the approved assignments and flag later drift. Task profile switches and role resets require a draft.

### `profile`

Manage named executor profiles in `factory.toml`:

- `runweld profile list [-p PROJECT] [-f FACTORY]` — list executor profiles defined in `factory.toml`
- `runweld profile add <NAME> [-f FACTORY] --primary MODEL --primary-provider P [--primary-effort E] --secondary MODEL --secondary-provider P [--secondary-effort E]` — add or update a named Primary and Secondary pair in the factory
- `runweld profile use <NAME> [TASK_ID] [-p [PROJECT]] [-f FACTORY] [--revision REV]` — apply a profile to a draft task, or set a project reference with `--project [PROJECT]` and omit the task ID. The task command from `runweld next` includes `--revision` so it applies only the assignments shown. If the selection expires, run `runweld next` again.

### `ui`

Loopback-only (`127.0.0.1`) global observatory dashboard daemon across all factories and projects. All workflow, task, factory, project, and evidence routes are strictly read-only (`GET`/`HEAD`); General Settings additionally exposes `GET /api/inbox/status` and 4 origin-checked loopback JSON `POST` routes (`/api/inbox/{connect,disconnect,test,sync}`) for Runweld Inbox pairing and control:

- `runweld ui [--port N] [--no-open]` — start the daemon if needed and open the observatory in your browser
- `runweld ui start [--port N]` — start the background daemon (default port `7340`)
- `runweld ui stop` — stop the observatory daemon
- `runweld ui status` — inspect daemon URL, PID, and project/task counts
- `runweld ui serve [--port N]` — run the HTTP server in the foreground (`--port 0` picks an ephemeral port)
- `runweld ui open [TASK_ID] [--port N] [--no-open]` — open the observatory focused on a specific task

### `daemon`

One execution daemon holds an exclusive lock per `RUNWELD_STATE_DIR` and coordinates authorized autonomous runs across all factories there. Autonomous requests record run intent and start the daemon automatically. The read-only UI has its own lifecycle.

- `runweld daemon start [--json]` — start the local coordinator. At startup and periodically, it reconciles active tasks with run intent, adopts confirmed live workers and applies eligible saved results once. It skips tasks that were never requested, were explicitly stopped, need a human decision or are complete.
- `runweld daemon stop [--json]` — stop coordination while live `hc` workers keep running. Start the daemon again to reconcile eligible work across all tasks.
- `runweld daemon status [--json]` — inspect the local coordinator, its log path, lightweight secret-free Inbox outbox counts (`inbox`), and pending notifications, even when the UI or coordinator is stopped. Each entry in `pending_notifications` includes `task_uid`, `outcome`, `cause` and `next_action`. Use `runweld task status [TASK_ID] --details` to inspect an individual task.

### `resources`

All factories sharing a `RUNWELD_STATE_DIR` share these execution limits. By default, up to two agents and one engine check can run concurrently. The existing per-task phase limit also applies.

- `runweld resources show [--json]` — show the effective limits. JSON contains the integer fields `agents` and `checks`.
- `runweld resources set [--agents N] [--checks N] [--json]` — supply one or both positive integer limits and save them atomically. The command reports the resulting limits.

You can also edit `$RUNWELD_STATE_DIR/local/resources.toml` directly. Missing keys use their defaults.

```toml
[slots]
agents = 2
checks = 1
```

Changes apply to new admissions without a daemon restart. Raising a limit lets queued work start when capacity is available. Lowering a limit lets active work finish before granting more slots. If the file is invalid, repair it or remove it to restore the defaults.

### `inbox`

Opt-in, strictly one-way HTTPS publication of sanitized canonical task Session status and ready Final Reports to an external Runweld Inbox. Pairing a Mac at host level (`runweld inbox connect` or `runweld ui` General Settings) writes `0600` `$RUNWELD_STATE_DIR/local/inbox.toml` and automatically enables publication across all factories on this Mac (factories or projects can still opt out via `[inbox].enabled = false`). Legacy per-factory configuration (`[inbox]` in `factory.toml` + `0600` `$RUNWELD_STATE_DIR/local/<factory>/inbox.toml`) remains supported when host pairing is not configured:

- `runweld inbox connect --url URL [--code CODE | --code-stdin | --code-env VAR] [--label LABEL] [--timeout SECONDS] [--json]` — pair this Mac with a Runweld Inbox server via `POST <url>/v1/hosts/pair` using a one-time Server Connect Code (HTTPS required outside loopback), atomically save `0600` `local/inbox.toml`, reset paused outbox rows, enqueue active tasks across non-opted-out factories, and wake the daemon
- `runweld inbox disconnect [--no-remote] [--timeout SECONDS] [--json]` — send a best-effort `POST <url>/v1/hosts/disconnect` revocation (unless `--no-remote`) and delete machine-local `local/inbox.toml`
- `runweld inbox configure [-f FACTORY] [--url URL] [--recipient NAME] [--fields LIST ...] [--attachments inline|none] [--enabled | --no-enabled] [--token-stdin | --token-env VAR] [--json]` — validate and save portable `[inbox]` policy in `factory.toml` (HTTPS required outside loopback; secrets rejected in `factory.toml`/`project.toml`; allowlisted Session fields: `title`, `goal`, `reason`, `progress`, `questions`, `summary`, `integration`, `stats`) and optionally write the `0600` per-factory machine-local bearer token via stdin or an environment variable
- `runweld inbox status [-f FACTORY] [--json]` — show host connection status, effective factory Inbox policies, opted-out projects, token presence (never its value), outbox counts, and recent sanitized errors
- `runweld inbox test [-f FACTORY] [--timeout SECONDS] [--json]` — probe `GET <url>/v1/ingest/ping` (host-level when connected, or per-factory with `-f`) with `Authorization: Bearer` and `X-Runweld-Contract-Version: 1` without mutating tasks or creating letters
- `runweld inbox sync [TASK_ID] [-p PROJECT] [-f FACTORY] [--timeout SECONDS] [--limit N] [--json]` — push the host factory catalog (when connected), enqueue, and synchronously flush Inbox updates for a task, project, factory, or all factories with bounded timeouts
- `runweld inbox disable [-f FACTORY] [-p PROJECT] [--clear-token] [--json]` — disable Inbox publication for a factory (and optionally delete the local per-factory token with `--clear-token`), or opt out a single project with `-p`
- `runweld inbox schema [--json]` — print the complete offline Runweld Inbox Ingest v1 contract descriptor (ingest and host pairing endpoints, legacy and host-scoped percent-encoded `<letter_id>` rules, allowed fields, `notify_hint` values, `attachments` modes, and forbidden data rules)

#### Phase dependencies in v1

`runweld inbox schema --json` describes the Session graph and `runweld finish report schema --json` describes the Final Report graph. Both commands work offline without a registered factory.

When `[inbox].fields` includes `progress` and the plan has a complete graph, every Session PUT includes the full `progress.phases` array in plan order. Each row carries the plan's phase number as `id`, a sanitized `title`, its recorded `status`, and a `waits` list of direct prerequisite IDs. For `1 → {2, 3} → 4`, the lists are `[]`, `[1]`, `[1]`, and `[2, 3]` in phase order. An empty list marks a root, and forward references are valid. A higher `seq` in the same task's Session stream can replace an earlier snapshot even when sequence numbers are skipped.

`phases_total` counts all rows and `phases_done` counts rows with status `done`. `current_phase` gives the first unfinished phase in plan order using `n`, `title`, and `status`, or is `null` once all phases are done. An empty plan or an incomplete or invalid graph leaves the legacy summary without `progress.phases`. Excluding `progress` from `[inbox].fields` omits the entire Session field. Session bodies contain only the canonical envelope and selected, sanitized fields. Machine-local paths, credentials, and internal phase data stay out of the body.

Final Report v1 freezes the same direct edges at closure as `waits` on each phase in `recorded_facts.phases` and the ready `changes` section. The rows also carry their recorded summaries and commits. When dependencies are unavailable, every row omits `waits`, including on retries and cleanup refreshes of legacy reports. Report dependencies are independent of Session field selection and attachment mode. Both v1 contracts reject malformed graph extensions.

### `run`

Autonomous execution requires local herdr-core (`hc`). Install it and verify availability with `runweld tools check` — clean autonomous runs start `hc` automatically when installed (or run `hc server start` manually). If a task already has an unresolved running worker reservation while `hc` is stopped, Runweld fails closed instead of starting a fresh server so a crashed host is never masked. Both foreground and detached requests use the same host. Native Herdr is optional for notifications. Autonomous execution has no fallback host. A missing or unreachable host blocks dispatch. [Official herdr-core installation](https://herdr.dev/core/)

- `runweld run [TASK_ID] [--prep] [--message TEXT] [--detach] [--grant-round [--owner-comment TEXT]] [--clear-blocker] [--max-parallel N] [--runner-bin NAME=PATH ...] [--json]` — drive preparation, drafting, build, review, judge and landing until the next checkpoint or blocker. The daemon preserves exclusive worktree ownership. Each agent attempt has its own `hc` terminal, grouped by task. JSON responses include `dashboard_url` (or `null` when `runweld ui` is stopped) and any already-confirmed `active_workers[]`.
  - `--prep` — during `clarify`, `prototype`, or `plan`, drive reactive Orchestrator preparation using a hot `planner` session that can spawn parallel `scout` workers, run a `prototyper`, persist structured `ask_human` questions, review/adapt a staged external plan, or draft `spec.md` + `plan.md` + `summary.md` for Iron Gate #1. Plain `runweld run` during `clarify` / `prototype` (without `--prep` or `--message`), or during `plan` while open Planner questions remain unanswered, returns `waiting_human` immediately without launching an LLM.
  - `--message TEXT` — durably record a verbatim human reply (archiving open discovery or plan questions when present) and feed it directly into the hot `planner` session during `clarify`, `prototype`, or `plan`.
  - `--detach` — return after a confirmed worker start (`started`), a confirmed wait for host capacity (`queued`), or an immediate outcome (`finished_immediately` on success). Without it, the client waits for the outcome. A client disconnect leaves the request with the daemon.
  - A confirmed detached start or queue receipt returns `request_id` and `delivery` in JSON. With `hc`, the daemon sends a completion summary to the originating agent once that same process is idle or done. It requires only herdr-core. With `wait`, run the wait command once in the calling session’s background tool to receive the result there.
  - `--grant-round` — with human consent, grant one additional judge round when paused at the round limit.
  - `--owner-comment TEXT` — include the owner's verbatim feedback below the Judge notes in both implementer briefs. Requires `--grant-round` and a pending round-limit decision. Works in foreground and detached runs.
  - `--clear-blocker` — clear a resolved non-round build blocker or acknowledge an interrupted step after inspection. This can resume work immediately. Approval, live-worker and round-limit guards still apply.

```sh
runweld run TASK_ID --grant-round --owner-comment 'Keep the public API.
Include the empty-input case.' --detach
```

Read the numbered round's `owner_comment` in `runweld task status TASK_ID --json`. The daemon recovers an accepted grant for the same decision. A later or superseding round-limit decision requires a fresh grant.

#### Recover an interrupted run

1. Read `runweld next [TASK_ID] --details --json` and `runweld task status [TASK_ID] --details`. If the client reports `start_unconfirmed`, the request may already be running. Check `runweld daemon status`. If the daemon exited, `runweld daemon start` reconciles all authorized runs.
2. Inspect the current checkpoint. A new stage or question supersedes an earlier failure or stop. Answer a pending human decision before continuing. For a failure, compare the run and attempt logs with the branch, commits, uncommitted changes and any landing backup. Worker stalls, provider inactivity or a commit without a validated result can leave the outcome uncertain.
3. Follow the reported next action. The Engine checks saved results against the assignment and approved inputs before applying them once. A `needs_inspection` step or unverified attempt or lease stays blocked on daemon restart and plain `run`. After checking the effects, the operator can acknowledge that blocker with `runweld run [TASK_ID] --clear-blocker`. If a worker is still live, inspect it before deciding whether to stop the task.

#### Observe attempts and inspect failures

Use `hc ls` to find a worker terminal and `hc attach --observe <terminal>` to watch it. Press `Ctrl+\` to detach. Terminal cleanup checks committed SQLite state independently and requires an `hc` terminal in the `finished` state. The core ID, address, worker name, command arguments, working directory, PID and identity labels must match the reservation and worker records. Live or ambiguous terminals stay available for inspection.

- **Successful attempt.** Cleanup requires a successful exit and committed result application (`applied_at`).
- **Active task.** Failed and stopped terminals remain available. A validation failure with repair errors becomes eligible once a successful repair in the same task, stage, role, assignment and repair chain has been applied. An unrelated retry with the same phase name does not count.
- **Merged, completed or cancelled task.** Failed and stopped terminals become eligible once no attempts are running and no results are pending. Unapplied results and uncertain saved worker output defer cleanup. Reconciliation retries deferred cleanup even after worktree removal. Terminal removal preserves logs and worker events.

For blocked runs, the CLI and dashboard show the failed step, cause, log location and next action. The run log is `<task>/logs/run.log`, alongside the attempt logs. Runweld saves and deduplicates notifications for failures and human decisions. The daemon retries failed delivery through native Herdr. When native delivery is unavailable, including on `hc`-only installations, read pending notifications with `runweld daemon status`.

### `stop`

- `runweld stop [TASK_ID] [--json]` — stop only the selected task's run and workers. A confirmed stop records an `Idle` state with the stop reason and prevents automatic recovery of that run. If `still_alive` lists processes, the stop is pending. Check status again. Resume explicitly with `runweld run [TASK_ID] --detach` when ready.

### `tools`

Probe installed runners, discover real models, and verify connectivity:

- `runweld tools` / `runweld tools check` — discover `git`, installed CLI runner binaries and versions, and local `hc` availability
- `runweld tools models <provider> [--refresh] [--json]` — query and list real available models and supported reasoning efforts for a runner (the runner may still use its local model cache with `--refresh`)
- `runweld tools test <provider> [--model M] [--effort E]` — execute a minimal read-only connection check against a runner

### `skills`

Install and manage the global `/runweld` (`$runweld`) orchestration skill for native AI coding terminals:

- `runweld skills install [--target TARGET ...] [--json]` — install or update the global `/runweld` skill (`SKILL.md`) for detected clients and `~/.agents` by default. Select `all` or repeat `--target` with `agents`, `codex`, `claude`, `agy` or `opencode`. These are skill destinations. Use `runweld tools check` to see which autonomous runners are installed.
- `runweld skills status [--json]` — report installed skill locations and sync status
- `runweld skills uninstall [--target TARGET ...] [--json]` — remove installed `/runweld` skill entries (default `all`)

### `approve`

Unified checkpoint approval with automatic handoff and optional detached Engine advance:

- `runweld approve [TASK_ID] [--by WHO] [--words TEXT] [--revision REV] [--reason TEXT] [--artifact PATH] [--command CMD] [--run | --no-auto] [--detach] [--no-handoff] [--max-parallel N] [--runner-bin NAME=PATH ...]` — approves the current human checkpoint (`clarify`, `prototype`, `plan`, or `human-gate`). On discovery transitions, automatically writes durable `<task>/handoff.md` (unless `--no-handoff`). By default this also runs the next autonomous stage in the foreground. Use `--detach` to return after launch or `--no-auto` to record approval without dispatch. If submission fails, check `runweld next` before retrying because the approval may already be recorded. `--revision` is required for `plan` approval (Iron Gate #1, which also atomically approves `spec.md` and saves an immutable snapshot under `<task>/revisions/<rev>/`) and binds `human-gate` acceptance to the exact displayed revision.

### `skip`

Skip an optional discovery stage:

- `runweld skip [TASK_ID] [--by WHO] [--words TEXT] [--reason TEXT] [--no-auto] [--detach] [--max-parallel N] [--runner-bin NAME=PATH ...]` — skips `prototype` with explicit human confirmation and starts plan drafting by default. Use `--detach` to return after launch or `--no-auto` to skip without dispatch.

### `handoff`

Persist durable stage context for session switching and Engine handoff:

- `runweld handoff [TASK_ID] [--text TEXT | --file PATH] [--summary TEXT]` — writes or refreshes `<task>/handoff.md` summarizing settled Q&A, decisions, constraints, and artifacts. Pass `--text` or `--file` (plus optional `--summary`) to record an explicit handoff directly from a native AI terminal, or omit them to synthesize from durable task state.

### `prune`

Clean up expired ephemeral task artifacts:

- `runweld prune [--days N] [--dry-run]` — remove expired ephemeral `briefs/` and `logs/` directories from finished tasks (defaults to `[cleanup].retention_days`, 30 days; `0` disables). Historical approved revision snapshots under `<task>/revisions/` are preserved.

### `update`

Update the installed CLI:

- `runweld update [--prefix DIR] [--no-restart]` — install the latest published stable Runweld release, automatically refresh already-installed Runweld-managed `/runweld` skill targets (leaving unmanaged or uninstalled targets untouched), and restart running `runweld ui` (on the same port) and `runweld daemon` processes (leaving live `hc` workers running; pass `--no-restart` to keep running daemons untouched).

---

## Canonical task states (7)

Both the CLI (`runweld task list`, `runweld task status`, `runweld next`) and the read-only `runweld ui` observatory classify every task into exactly one of **7 canonical states**. A current run failure or confirmed stop takes precedence over ordinary routing until superseded by a new checkpoint.

1. **`Cancelled`** (`cancelled`) — archived cancelled task (`runweld task cancel`).
2. **`Completed`** (`completed`) — integrated locally or confirmed merged remotely.
3. **`Waiting on you`** (`waiting`) — active task paused at an explicit human decision or approval checkpoint.
4. **`Running`** (`running`) — active task with admitted work or a verified live process. If one assignment is running while another waits for capacity, the task stays Running and the waiting assignment shows as Queued.
5. **`Queued`** (`queued`) — ready work waits for a host agent or check slot. The daemon admits it automatically when its turn comes. Each assignment shows the reason, position in its queue, elapsed wait and occupancy. Use `runweld stop <TASK_ID>` to withdraw waiting work.
6. **`Blocked`** (`blocked`) — an Engine error, uncertain attempt, failed mandatory check or pending finish cleanup needs attention. An interrupted run can still have a live worker.
7. **`Idle`** (`idle`) — active task with no live worker, no pending human decision, and no blocker (including tasks stopped via `runweld stop` and ready to resume via `runweld run --detach`).

In JSON, task status and task-scoped `next` report assignments in `display_status.queue` and host counts under `resources`. List rows include `queue` and `resources`. Inbox v1 publishes Queued text through the allowed `reason` and `summary` fields, using the existing `idle` envelope state for queue-only tasks. Queue progress generates no operator alert.

---

## Ordered workflow stages (8)

The state machine enforces strict ordering: `clarify` → `prototype` → `plan` → `build` → `review` → `judge` → `human-gate` → `finish`.

### 1. `clarify` (Feature interview or bug reproduction)

- Feature tasks record agreed intent in Clarify, or have Planner verify intent during external plan import. Ask only about unresolved decisions.
  - `runweld clarify start [TASK_ID]`
  - `runweld clarify save [TASK_ID] [--title TEXT] [--result TEXT] [--context TEXT] [--option TEXT ...] [--question TEXT ...] [--answer TEXT] [--clear-questions]` — refine the task title, record open questions with optional Markdown `--context` and repeatable `--option` choices, persist answered Q&A in one step (`--question "..." --answer "..."`), or archive cleared questions (`--clear-questions --answer "..."`, preserving stored `context` and `options`)
  - `runweld clarify done [TASK_ID] --result TEXT --by WHO --words TEXT`
  - `runweld clarify guide`
- Bug tasks (`task start --bug`, cannot skip):
  - `runweld clarify bug start [TASK_ID]`
  - `runweld clarify bug save [TASK_ID] [--title TEXT] [--result TEXT] [--context TEXT] [--option TEXT ...] [--question TEXT ...] [--answer TEXT] [--clear-questions]`
  - `runweld clarify bug done [TASK_ID] --result TEXT --command CMD --artifact PATH --by WHO --words TEXT` — opens `plan` directly (bugs skip `prototype`)
  - `runweld clarify bug guide`

### 2. `prototype` (Optional throwaway variant)

- `runweld prototype start [TASK_ID]`
- `runweld prototype save [TASK_ID] [--title TEXT] [--result TEXT] [--artifact PATH] [--context TEXT] [--option TEXT ...] [--question TEXT ...] [--answer TEXT] [--clear-questions]`
- `runweld prototype done [TASK_ID] --result TEXT [--artifact PATH] --by WHO --words TEXT` — opens `plan`
- `runweld prototype skip [TASK_ID] --by WHO --words TEXT [--reason TEXT]` — opens `plan`
- `runweld prototype guide`

### 3. `plan` (Unified spec + implementation plan — Iron Gate #1)

Optional product rule changes (`<task>/spec.md`) are drafted alongside `<task>/plan.md` and `<task>/summary.md`, validated automatically during `plan compile|review|approve`, and atomically approved with the plan at Iron Gate #1:

- OpenSpec helpers (`spec`):
  - `runweld spec list [-p PROJECT]` — list all product rules in `docs/spec/`
  - `runweld spec show <AREA#RULE> [-p PROJECT]` — inspect one rule and its Git history
  - `runweld spec start [TASK_ID]` — create `<task>/spec.md` draft (allowed during `clarify`, `prototype`, or `plan`)
  - `runweld spec check [TASK_ID] [--base REF]` — validate `<task>/spec.md` against `docs/spec/`
  - `runweld spec apply [TASK_ID]` — write approved rules to `docs/spec/` and commit the update (invoked automatically in `review`)
  - `runweld spec guide`
- Plan commands (`plan`):
  - `runweld plan start [TASK_ID]` — create `<task>/plan.md` draft
  - `runweld plan import [TASK_ID] --plan PATH [--spec PATH] [--summary PATH]` — stage an external plan (either already Runweld-formatted or free-form Markdown) under `<task>/imported/plan.md` along with optional `--spec` / `--summary` (validating source files before mutating task state, preserving any existing `<task>/spec.md` when `--spec` is omitted, enforcing bug reproduction on `--bug` tasks in `clarify`, invalidating any prior planner session, and setting `ready_for_approval = false`). Run `runweld run [TASK_ID] --prep` next so Planner verifies the intent against the repository, adapts to Runweld format if needed, checks `spec.md`/`run.toml`, drafts `summary.md`, completes the baseline check on clean `base`, and stops cleanly at Iron Gate #1
  - `runweld plan compile [TASK_ID]` — reject untouched placeholder templates, validate `<task>/spec.md` (when present and non-`none`), and parse/validate phases, territories, dependencies, and Done cases
  - `runweld plan review [TASK_ID]` — validate `<task>/spec.md` and `<task>/summary.md` (<= 350 words) and show the revision binding live spec, plan, summary and run settings alongside baseline check status. The saved six-section summary and generated `execution_summary` show assignments, draft changes, optional phase check hints, Review checks, task-scoped requirements, runtime and finish. Read `contract_problems` and `baseline` to see what blocks approval. See the [run contract](../resources/workflow/run-file/references/run-contract.md). Open Planner questions, an unprocessed external import, or an unsatisfied baseline check hold back `approve_command`.
  - `runweld plan approve [TASK_ID] --revision REV --by WHO --words TEXT [--acceptor WHO --authority TEXT]` — require a current passing or owner-accepted baseline check on clean `base`, atomically approve `<task>/spec.md` and `<task>/plan.md`, write an immutable historical snapshot under `<task>/revisions/<rev>/` (with baseline audit metadata), freeze `run.toml`, and open `build`
  - `runweld plan baseline status [TASK_ID]` — show baseline check status, tested `base` SHA, probed environment versions, per-step outcomes, secret-free log links, and separate accepted known failures
  - `runweld plan baseline run [TASK_ID] [--detach] [--runner-bin NAME=PATH ...]` — execute task-scoped smoke readiness baseline check on the clean task `base` revision (`setup` when configured, deduplicated `[checks].full ∪ [checks].required` via check slots, and — when automated `## Done` cases exist — a fresh Secondary `verifier` in `baseline` mode for task-selected `[requirements]`, `[runtime]` (`dev`/`url`) readiness, and `[runtime].e2e` smoke checks), reusing unchanged valid steps on resume
  - `runweld plan baseline record [TASK_ID] --step ID --status STATUS [--base SHA] [--fault CAT] [--exit-code N] [--detail TEXT] [--log PATH | --log-text TEXT] [--env-json JSON] [--repair-attempts N] [--keep-running]` — record one baseline step outcome bound to clean `base` and live environment fingerprint (`--repair-attempts` records planner repair count; `--keep-running` preserves aggregate `running` status while remaining steps continue)
  - `runweld plan baseline accept [TASK_ID] --step ID --reason TEXT --by WHO --words TEXT` — explicitly accept a failing baseline step as a known failure (stored separately from `passed`, bound to that step's exact fingerprint, and never waiving post-build Review checks)
  - `runweld plan base <REF> [TASK_ID] [--note TEXT]` — update the task's base commit
  - `runweld plan guide`

### 4. `build` (Parallel phases & feedback rounds)

- `runweld build start [TASK_ID]` — run worktree setup if configured and list ready phases
- `runweld build phase start <N> [TASK_ID] [--note TEXT]`
- `runweld build phase brief <N> [TASK_ID] [--note TEXT]`
- `runweld build phase report <N> [TASK_ID] --became TEXT --commit SHA ... [--check CMD OUTCOME ...] [--interfaces TEXT]`
- `runweld build phase done <N> [TASK_ID]` — verify commits, territory and grants, clean paths, dependencies, and passing real (non-no-op) local check outcomes covering the phase's territory without targeting unwaited parallel sibling territories
- `runweld build owner <PATH> [TASK_ID]` — show which phase owns a path
- `runweld build grant <N> <PATH> [TASK_ID]` — grant an additional path to an active phase
- `runweld build decision [TASK_ID] --question Q --from SRC --answer A --why W --cost C [--context TEXT] [--words TEXT] [--phase N] [--by WHO]` — during Build or Review, record a reversible decision with optional problem/evidence `--context` and verbatim human `--words` (rejects bare yes/no `--answer` lacking `--context` and substantive `--why` with `underspecified-decision`)
- `runweld build round start [TASK_ID] [--conflict TEXT] [--run [--detach] [--runner-bin NAME=PATH ...]]`
- `runweld build round brief [TASK_ID]`
- `runweld build round report [TASK_ID] --became TEXT [--commit SHA ...]`
- `runweld build round done [TASK_ID]` — close the round and open a fresh review cycle
- `runweld build guide`

### 5. `review` (Checks, code review, E2E verification, fixes)

- `runweld review start [TASK_ID] [--note TEXT]` — once all phases close, apply approved spec rules (when present) and open a review cycle. `--note` records context.
- `runweld review checks record [TASK_ID] --cmd CMD --exit CODE [--head SHA] [--log PATH] [--classification environment_error|transient_error|known_baseline_failure|code_failure|unknown] [--reason TEXT] [--evidence TEXT] [--baseline-match STEP_ID] [--uncertainty TEXT] [--next-step TEXT] [--retry-count N] [--equivalence-key KEY] [--env-digest DIGEST] [--clean | --dirty] [--attempt-id ID] [--role ROLE] [--params PARAMS] [--fixture FIXTURE] [--force] [--rerun-reason TEXT]` — record a check command receipt bound to `HEAD` with fault classification, clean/dirty input state, equivalence/environment digests, role/params/fixture metadata, and forced-rerun tracking
- `runweld review checks reuse [TASK_ID] --cmd CMD [--role ROLE] [--head SHA] [--params PARAMS] [--fixture FIXTURE] [--force] [--reason TEXT] [--json]` — query whether a valid passing check receipt exists for the exact clean `HEAD` and inputs so later roles avoid redundant reruns (`--force` or `--reason` bypasses reuse and requires a fresh run)
- `runweld review brief [TASK_ID]` — write reviewer brief with assigned commit range
- `runweld review finding [TASK_ID] --assignment A --range R --kind defect|convention|observation|unjudged [--severity critical|major|minor|improvement] --text TEXT [--where FILE:LINE] [--source SRC] [--again ID]`
- `runweld review complete [TASK_ID] --assignment A --range R [--coverage-json JSON]` — attest review coverage for the exact range (with optional `--coverage-json` array of `{req, status, evidence}` requirement coverage entries)
- `runweld review verify brief [TASK_ID] [--cases 1,2] [--note TEXT]` — write verifier brief with optional `--note` for extra context or incremental verification
- `runweld review verify result [TASK_ID] --cycle N --head SHA --case N --steps-json JSON [--outcome passed|failed|not-reached] [--width WIDTH]` — record all ordered step outcomes, captures, optional derived `--outcome` assertion, viewport `--width`, and (for opt-in visual conformance cases) per-step `comparison` receipts distinguishing reference updates, accepted deviations, missing/non-comparable data, and regressions. See the [verification guide](../resources/workflow/verify/GUIDE.md).
- `runweld review verify browser [ARGS...]` — run the [Chromium browser driver](../resources/workflow/browser-test/GUIDE.md). Use `runweld review verify browser help` to list commands
- `runweld review fix start|brief|report|done [TASK_ID]` — run a bounded fix cycle for open defects, open conventions (written project rule violations), failed checks, and failed Done cases
- `runweld review deviation list [TASK_ID] [--json]` — inspect unplanned check, guardrail, or baseline weakening findings and owner-approved deviations for the exact current `HEAD`
- `runweld review deviation approve [TASK_ID] --item ITEM_ID --by WHO --reason TEXT [--json]` — approve one specific check/baseline deviation scoped strictly to this task and exact `HEAD` (records old/new/reason audit trail on task state and surfaces it in `guide.md`)
- `runweld review guide`

### 6. `judge` (Fresh verdict & hybrid land)

- `runweld judge brief [TASK_ID] [--note TEXT]`
- `runweld judge answer [TASK_ID] --text TEXT [--run [--detach] [--runner-bin NAME=PATH ...]]` — record the human's answer to a pending judge product question and optionally resume execution
- `runweld judge verdict pass [TASK_ID] --report TEXT [--predicted pass|round] [--engine NAME] --retro yes|no [--retro-reason TEXT] [--decide ID ACTION REASON ...] [--changes-json JSON] [--evidence-note TEXT]`
- `runweld judge verdict round [TASK_ID] --report TEXT --note TEXT CAUSE ... [--question TEXT] [--predicted pass|round] [--engine NAME] [--retro yes|no] [--retro-reason TEXT] [--decide ID ACTION REASON ...] [--changes-json JSON] [--evidence-note TEXT]`
- `runweld judge verdict question [TASK_ID] --report TEXT --question TEXT [--predicted pass|round] [--engine NAME] [--retro yes|no] [--retro-reason TEXT] [--decide ID ACTION REASON ...] [--changes-json JSON] [--evidence-note TEXT]`
- `runweld judge verdict evidence-owed [TASK_ID] --owed reviewer|verify [--reviewer-scope full|delta] [--case N ...] [--decide ID ACTION REASON ...] --report TEXT` — request missing review or verification evidence (`--reviewer-scope full` forces a Full review from task base; `--decide` disposes open items)
- `runweld judge land backup [TASK_ID]` — require a clean tree, create `backup/<branch>-N`, and record the checked tree hash
- `runweld judge land record [TASK_ID] --head SHA [--summary TEXT] [--backup REF] [--json]` — record prepared history for the judged backup and clean task-branch HEAD. Supply `--summary` when retaining or deliberately splitting multiple commits. A clean single commit can be recorded as it stands.
- `runweld judge land verify [TASK_ID]` — require a landing record for the current backup and HEAD, verify `HEAD^{tree} == backup^{tree}`, and open `human-gate`
- `runweld judge land accept-diff [TASK_ID] --note TEXT` — require the same landing record and accept an intentional tree difference with a note visible at Human Gate
- `runweld judge land revert [TASK_ID] [--force]` — reset branch to `backup/<branch>-N` (refuses a dirty tree unless `--force` is passed)
- `runweld judge guide`

The first substantive verdict requires `--engine` and `--predicted`. `judge verdict pass` also requires `--retro yes|no` (except explicit human round-limit overrides) and a concise single-line `--retro-reason TEXT` when `--retro yes`; both are recorded in task state, `<task>/judge.md`, and `<task>/report.md`. For a guided pass or round, give each open item a disposition using `--decide ID ACTION REASON` (`let-through` or `round`). `--changes-json` accepts a JSON list of `{behavior, plan_ref, unplanned_ok?, why?}` entries mapping observable diff changes to real existing `plan.md`/`spec.md` references (`Phase N` / `P<N>`, `Done #N` / `Case #N`, `area#rule`, `Round N`, `Note #N`, or `Decision <ID>`); `judge verdict pass` requires a non-empty `--changes-json` list (except explicit human round-limit overrides), rejects nonexistent `plan_ref` strings (`bad-changes`), and refuses blocking unmapped changes (`plan_ref: null`, `unplanned_ok: false`) with `unplanned-changes`, while `human-gate page write` surfaces any justified `unplanned_ok: true` or override-deferred changes in `<task>/guide.md`. At the automatic round limit, wait for human direction. A grant authorizes one more judge round and preserves judge authorship. For manual review, record the explicit direction with `runweld judge verdict pass [TASK_ID] --report TEXT`, then resume landing with `runweld run [TASK_ID] --detach`. This pass uses the report as the reason for any remaining undecided items, clears the matching limit and ends the judge streak. The checked revision and evidence guards still apply. Human Gate shows the deferred items and still requires separate acceptance.

### 7. `human-gate` (Acceptance page, notes, acceptance)

- `runweld human-gate page write [TASK_ID] (--guide TEXT | --guide-file PATH) [--message TITLE]` — publish the review guide and compute its page revision hash. `--message` is required for `no-ff` and `merge-request`.
- `runweld human-gate page show [TASK_ID] [--json]` — use JSON to read the guide, landed `head` and page `revision`
- `runweld human-gate note add [TASK_ID] --text TEXT --cause bug|off-plan|proto-mismatch|clarify-miss|proto-miss|feel-ui|code-taste|task`
- `runweld human-gate note edit <N> [TASK_ID] [--text TEXT] [--cause bug|off-plan|proto-mismatch|clarify-miss|proto-miss|feel-ui|code-taste|task] [--source TAG]`
- `runweld human-gate note drop <N> [TASK_ID]`
- `runweld human-gate accept [TASK_ID] --by WHO --words TEXT [--page-revision REV]` — bind the authorized acceptor's consent to the clean landed HEAD and published guide, opening `finish`. Supply the reviewed `--page-revision` to reject changes since inspection. The equivalent unified command uses `--revision`.
- `runweld human-gate guide`

### 8. `finish` (Integration, cleanup & final report)

- `runweld finish apply [TASK_ID]` — execute local `ff-only` or `no-ff` merge, cleanup, synchronous `report.md` and asynchronous `final-report.json` generation, or display PR/MR push instructions for `merge-request`
- `runweld finish link <URL> [TASK_ID]` — record an opened external PR/MR URL
- `runweld finish confirm [TASK_ID]` — confirm external PR/MR merge, perform cleanup, and queue asynchronous `final-report.json` generation
- `runweld finish cleanup [TASK_ID]` — retry worktree cleanup after resolving preserved unknown ignored files (refreshes recorded cleanup status without scheduling another reporter)
- `runweld finish report [TASK_ID] [--runner-bin NAME=PATH]` — request or retry asynchronous final report generation for a confirmed integrated task without reopening or re-integrating
- `runweld finish report schema [--json]` — print the versioned offline `final-report.json` contract
- `runweld finish report check [TASK_ID] [--stdin] [--json]` — strictly validate `<task>/final-report.json` (or a candidate draft on stdin) without mutating task state
- `runweld finish retro [TASK_ID] [--apply all|IDS] [--json]` — analyze a finished task's report, notes, judge record, plan, review findings, and verify results; previews sanitized project/shared candidate lessons without writing files unless `--apply` explicitly approves selected lessons (with deterministic deduplication)
- `runweld finish guide`

---

## Start or resume a task

```sh
# 1. Start local herdr-core, install the skill and inspect runners and models
hc server start
runweld skills install
runweld tools check
runweld tools models codex

# 2. Initialize a factory and add a preset
runweld factory init personal
runweld profile add gpt --factory personal \
  --primary gpt-6.3-astra --primary-provider codex --primary-effort high \
  --secondary gpt-6.2-sol --secondary-provider codex --secondary-effort high

# 3. Onboard a Git repository (writes nothing to the target repo)
cd ~/src/reports
runweld project onboard --factory personal --profile gpt --check --json
runweld project onboard --factory personal --profile gpt
runweld project validate --json

# 4. Start a task (or run `/runweld Search reports by title` in your native AI terminal)
runweld task start report-search --goal "Search reports by title"
runweld next report-search --details --json
runweld task executors report-search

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

The Engine drafts optional product rule changes (`spec.md`) together with `plan.md` and `summary.md`, then pauses at Iron Gate #1. Inspect the saved summary, generated settings and any gaps with `runweld plan review report-search --json`. Once the contract is complete, use `runweld approve report-search --revision <rev> --by "Alex" --words "<approval>" --detach` with the reviewed revision to approve spec + plan, freeze `run.toml`, and start Build.

From a fresh client, start with `runweld next report-search --details --json`. Resume an eligible idle run with `runweld run report-search --detach`.

Provider session reuse is automatic and scoped to the task. During preparation (`clarify`, `prototype`, `plan`), `planner` reuses a hot session across scout follow-ups, human replies, and plan drafting until `handoff`, `plan import`, or `plan approve` invalidates it. A phase starts with its own session and can resume it for a compatible retry after a grant or result correction. Sequential review fixes and feedback rounds can reuse a separate session. Scouts, prototypers, reviewers, verifiers, judges, landers, and reporters start fresh (`reviewer` and `judge` may run diagnostic commands while the Engine enforces tracked-file and `HEAD` immutability; baseline `verifier` has the same immutability, and `reporter` runs tool-less). Reuse depends on the provider, executor and permissions, and each attempt receives its current brief. See [Sessions and Executors](../resources/references/SESSIONS.md).

From outside the repository, address tasks by `<project>/<task_id>` or `-p <project>`:

```sh
runweld task list --all-projects
runweld next reports/report-search --details --json
runweld run report-search -p personal/reports --detach
runweld stop report-search -p personal/reports
runweld ui open reports/report-search
```

## Runweld UI

Run `runweld ui` to start (or open) the loopback-only HTTP observatory (`127.0.0.1:7340`) serving all factories and projects stored in `$RUNWELD_STATE_DIR/runweld.db`:

- **Read-only observatory + loopback Inbox settings:** all workflow, task, factory, project, and evidence routes are strictly read-only (`GET`/`HEAD` only; `405` on write methods), with zero browser chat panels and zero workflow mutations — every approval, stop, config edit, and merge happens explicitly in your terminal. General Settings additionally exposes a loopback-only Runweld Inbox pairing panel backed by `GET /api/inbox/status` (sanitized, zero bearer tokens) and four origin-checked JSON `POST` routes (`/api/inbox/connect`, `/api/inbox/disconnect`, `/api/inbox/test`, `/api/inbox/sync`).
- **Overview & live status:** All Projects groups repositories by factory. Filter projects by Waiting, Running, Queued, Blocked or Idle. Inside a project, Completed and Cancelled also have filters and share Archive. The dashboard polls with ETags and shows host slot occupancy, queued assignments, live execution and blocker details.
- **Stage workspace & Finish layout:** each task shows the 8 workflow stages plus dynamic inline `Round N` steps immediately after Build (before Review and Judge) whenever follow-up rounds exist — with previously executed Review and Judge marked `Prior cycle` while a round is active — paired with a focused stage workspace and stage sidebar (`?stage=...`). The phase dependency graph renders inside Plan, Build, and `Round N`. Finish loads the selected task's report lazily via `GET /api/task/final-report` and presents Summary & Original Goal, Build Report, a standalone Commits section, Checks & Done Cases, Screenshots with borderless `Final Shots` / `Proto Shots` tabs, Decisions & Limitations, and a right sidebar with Integration Outcome and Run Statistics (plus the Retro link to `report.md`).
- **Terminal decisions:** copy revision-bound `runweld approve` or blocker/baseline commands directly from the active stage workspace. For Plan and Human Gate, confirm the revision, replace the name placeholder and supply the human's words before executing it. Stopping the UI daemon leaves workers running.
- **Inspection & evidence:** open the phase dependency graph, recorded decisions, `handoff.md`, sandboxed prototype previews, commit diff drawers (collapsible per-file unified diff cards with Expand all/Collapse all, SHA and path copy, line counts, and binary indicators), review guides, and E2E screenshots. The selected task loads its evidence catalog from `GET /api/task/evidence` and loads individual non-symlink files through `GET /api/evidence`.
- **Snapshot freshness:** visible tabs poll `GET /api/state` every five seconds. Hidden tabs pause and refresh on return. The server reuses the latest snapshot for two seconds across clients, including manual refreshes. A failed refresh keeps the last available snapshot and displays its timestamp and a warning.

## Workflow actions

`runweld next [TASK_ID] --details --json` returns deterministic routing state and full session-switch context:

- `scope: "task"` — includes `project`, `id`, `status`, `state`, `display_status`, `stage`, `created_at`, `updated_at`, `last_activity_at`, `task_dir`, `worktree`, `branch`, `executors`, `executor_selection`, `actions`, durable `context` (`goal`, `discovery` Q&A, `decisions`, `handoff_md`, `active_workers`, `dashboard_url`), `knowledge`, and `guide` (when `--details` is set).
- `scope: "project"` — active tasks (with `created_at`, `updated_at`, `last_activity_at`) or onboarding guidance for the current repository.
- `scope: "global"` — active tasks (with `created_at`, `updated_at`, `last_activity_at`) across all factories and projects when invoked outside a repository.

`executor_selection` includes `state` (`pending`, `selected`, or `changed`), `revision`, `assignments` and `changes`. When pending, `options` includes each candidate's `profile`, `tiers`, `assignments`, `provider`, `problems` and `command`. The `provider` is the exact common provider when both tiers and all assignments agree on a valid option. It is `null` for mixed or invalid options. A calling chat with a known provider can select the sole valid option that matches and use its returned command. With no reliable unique match, ask the human once.

## Update the CLI

1. Run `runweld update` to install the latest published stable release. It automatically refreshes already-installed Runweld-managed `/runweld` skill targets (leaving unmanaged or uninstalled targets untouched) and restarts running `runweld ui` (on the same port) and `runweld daemon` processes while leaving live `hc` workers running. Stopped daemons stay stopped, and `--no-restart` skips daemon restarts.
2. To install from a local source checkout instead, run `./scripts/install-runweld`, then refresh skills with `runweld skills install` and restart any running `runweld ui` or `runweld daemon`.
3. If you manage multiple `RUNWELD_STATE_DIR` directories, run `runweld daemon stop && runweld daemon start` in any other state directories that run their own daemon. Check `runweld daemon status`, `runweld skills status`, and `runweld tools check` to verify everything is healthy.

## Uninstall

1. Inspect registered factory locations (`runweld factory list`) and active tasks (`runweld task list --all-projects`). Stop any active task you do not want to leave running with `runweld stop <TASK_ID>`.
2. Stop the dashboard and execution daemon (`runweld ui stop && runweld daemon stop`). Stopping them leaves live `hc` workers running; check `hc ls` for any remaining worker terminals. Repeat for any additional `RUNWELD_STATE_DIR` directories.
3. Remove Runweld-managed `/runweld` skill installs (`runweld skills uninstall`) and optionally revoke and delete host Inbox pairing (`runweld inbox disconnect`).
4. Remove the installed launcher and release bundle: `rm -f ~/.local/bin/runweld && rm -rf ~/.local/lib/runweld` (or `<prefix>/bin/runweld` and `<prefix>/lib/runweld` when installed with `--prefix`).
5. **Optional — remove machine-local state:** runtime state lives under `$RUNWELD_STATE_DIR` (default `~/.local/state/runweld`, or `$XDG_STATE_HOME/runweld`). **Warning:** by default, Git-backed factory repositories also live inside `$RUNWELD_STATE_DIR/factories/` unless moved via `runweld factory root` or `$RUNWELD_FACTORIES_DIR`. Push, back up, or move any factory repositories you want to keep before deleting `$RUNWELD_STATE_DIR`. Target project checkouts live outside Runweld and stay intact; if task worktrees under `trees/` were deleted directly, run `git worktree prune` in the affected project repositories.
