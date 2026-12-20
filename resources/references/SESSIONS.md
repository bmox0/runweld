# Sessions and Executors

Task rules, checks, and defaults come from the linked factory repository (`factory.toml`, `projects/<slug>/{project.toml,AGENTS.md,knowledge.md,lessons.md}`) and the task's `<task>/run.toml`. Target repositories stay zero-footprint.

## Roles and executors

Runweld defines `[executors.default]` and nine named agent roles: `scout`, `planner`, `prototyper`, `implementer`, `reviewer`, `verifier`, `judge`, `lander`, and `reporter`. On untiered tasks every role inherits `[executors.default]` unless explicitly overridden (or all nine roles are configured explicitly).

Inspect active assignments with `runweld task executors [TASK_ID]` and query real available models via `runweld tools models <provider>`. Manage reusable presets with `runweld profile list|add|use`, or configure per-role overrides in `factory.toml`, `project.toml`, or `<task>/run.toml`.

Provider and model names are opaque identifiers passed to the registered CLI runners (`agy`, `codex`, `opencode`); reasoning effort is optional.

For [tiered tasks](../workflow/run-file/GUIDE.md#two-models-for-one-task), follow the assigned review range and executor.

## Execution model

Runweld uses a terminal-first, engine-driven lifecycle paired with a strictly read-only observatory:

1. **Preparation (`clarify`, `prototype`, `plan`)**: run `runweld run [TASK_ID] --prep` or `--message TEXT` to drive the reactive `planner` with parallel `scout` workers and optional `prototyper`, lead discovery directly via CLI (`runweld next [TASK_ID] --details --json`), or stage an external plan via `runweld plan import [TASK_ID] --plan <path>` for `planner` to review, adapt if needed, and summarize before Iron Gate #1.
2. **Autonomous execution (`plan`, `build`, `review`, `judge`, landing)** requires local `hc`. Clean runs auto-start installed `hc` (or run `hc server start`); tasks with an unresolved running worker fail closed if `hc` is stopped. Runweld starts its own daemon automatically for foreground and detached requests. Use `runweld daemon start|stop|status` to manage one coordinator per `RUNWELD_STATE_DIR`. Starting it reconciles authorized runs across tasks. Stopping it leaves live workers running. `runweld stop [TASK_ID]` stops one task until explicitly resumed. [Official herdr-core installation](https://herdr.dev/core/)
3. **Read-only observatory (`runweld ui`)**: `runweld ui` is strictly read-only (`GET`/`HEAD` only). Use it to monitor canonical task states (**Waiting on you**, **Running**, **Blocked**, **Idle**, **Completed**, **Cancelled**), inspect phase graphs, preview HTML prototypes, read review guides, and examine diffs and screenshots. All approvals and transitions happen in your terminal.

Find attempts with `hc ls` and watch one with `hc attach --observe <terminal>`. Runweld removes successful terminals after applying their validated results. Check `runweld task status [TASK_ID] --details` for blockers, failed attempts, logs and next actions.

## Provider sessions

During preparation, `planner` keeps a hot `planner` session across `clarify`, `prototype`, and `plan`, invalidated on `plan approve`, `plan import`, `handoff`, or executor changes; `scout` and `prototyper` always start cold. Each implementation phase starts with its own provider session, while sequential review fixes and feedback rounds may share a separate fixer session. Every `reviewer`, `verifier`, `judge`, `lander`, and `reporter` starts fresh (`reviewer` and `judge` may run diagnostic commands while the Engine enforces tracked-file and `HEAD` immutability; `reporter` runs tool-less). Session reuse requires compatible executor settings and permissions, and current briefs and grants still apply. Codex uses `codex exec resume`, OpenCode uses `-s`, and Antigravity uses `session/resume`. See `runweld help guide codex` for persistence and sandbox details.

Saved results govern recovery independently of provider session availability. For `needs_inspection` or an unverified attempt or lease, inspect the logs, branch and worktree before acknowledging the interruption with `runweld run [TASK_ID] --clear-blocker`. This can resume the step immediately. Check `runweld daemon status` for pending notices.

## Human checkpoints and language

- Never fabricate human approval. Record the human's actual name and words (`--by`, `--words`) on `clarify done|skip`, `clarify bug done`, `prototype done|skip`, `plan approve`, and `human-gate accept`.
- Plan approval (Iron Gate #1) requires explicit `--revision` binding `<task>/spec.md`, `plan.md`, `summary.md`, and `run.toml`, atomically approving `spec.md`, saving `<task>/revisions/<rev>/`, freezing `run.toml`, and opening `build`. Open Planner questions or pending imports block approval until resolved.
- Human-gate acceptance binds consent to the exact landed HEAD and acceptance page revision (`runweld human-gate page show [TASK_ID] --json` / `runweld approve [TASK_ID] --revision <rev> --by <name> --words "<approval>"`).
- Write repository artifacts in the project's configured language; write summaries, questions, and human review guides in the human's conversation language.
