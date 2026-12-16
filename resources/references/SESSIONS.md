# Sessions and Executors

Task rules, checks, and defaults come from the linked factory repository (`factory.toml`, `projects/<slug>/{project.toml,AGENTS.md,knowledge.md,lessons.md}`) and the task's `<task>/run.toml`. Target repositories stay zero-footprint.

## Roles and executors

Runweld splits work across two default tiers and nine named agent roles:

- **Primary** — planning (`planner`), initial cycle-1 code review (`reviewer`), and every judgment (`judge`).
- **Secondary** — prototyping (`prototyper`), implementation (`implementer`), fixes, feedback rounds, re-reviews, end-to-end verification (`verifier`), commit landing (`lander`), read-only inspection (`manager`), and final reporting (`reporter`).

Inspect active assignments with `runweld task executors [TASK_ID]` and query real available models via `runweld tools models <provider>`. Manage reusable presets with `runweld profile list|add|use`, or configure per-role overrides in `factory.toml`, `project.toml`, or `<task>/run.toml`.

Provider and model names are opaque identifiers passed to the registered CLI runners (`agy`, `codex`, `opencode`); reasoning effort is optional.

## Execution model

Runweld uses a terminal-first, engine-driven lifecycle paired with a strictly read-only observatory:

1. **Interactive discovery (`clarify`, `prototype`)** uses your native AI client or direct CLI commands. Start with `runweld next [TASK_ID] --details --json`. Persist questions, answers, decisions, prototype artifacts and handoffs as you go.
2. **Autonomous execution (`spec`, `plan`, `build`, `review`, `judge`, landing)** requires local `hc`. Clean runs auto-start installed `hc` (or run `hc server start`); tasks with an unresolved running worker fail closed if `hc` is stopped. Runweld starts its own daemon automatically for foreground and detached requests. Use `runweld daemon start|stop|status` to manage one coordinator per `RUNWELD_STATE_DIR`. Starting it reconciles authorized runs across tasks. Stopping it leaves live workers running. `runweld stop [TASK_ID]` stops one task until explicitly resumed. [Official herdr-core installation](https://herdr.dev/core/)
3. **Read-only observatory (`runweld ui`)**: `runweld ui` is strictly read-only (`GET`/`HEAD` only). Use it to monitor canonical task states (**Waiting on you**, **Running**, **Blocked**, **Idle**, **Completed**, **Cancelled**), inspect phase dependency graphs, preview HTML prototypes, read review guides, and examine side-by-side diffs and E2E screenshots. All approvals and state transitions happen in your terminal.

Find attempts with `hc ls` and watch one with `hc attach --observe <terminal>`. Runweld removes successful terminals after applying their validated results. Check `runweld task status [TASK_ID] --details` for blockers, failed attempts, logs and next actions.

## Provider sessions

Each implementation phase starts with its own provider session. Compatible retries after a grant or result correction may resume that phase. Sequential review fixes and feedback rounds may share a separate task session. Every reviewer and judge starts fresh and read-only. Session reuse depends on compatible executor settings and permissions, and the current brief and grants still apply. Codex uses `codex exec resume` with the selected thread ID, OpenCode uses `-s`, and Antigravity uses `session/resume`. See `runweld help guide codex` for persistence and sandbox details.

Saved results govern recovery independently of provider session availability. For `needs_inspection` or an unverified attempt or lease, inspect the logs, branch and worktree before acknowledging the interruption with `runweld run [TASK_ID] --clear-blocker`. This can resume the step immediately. Check `runweld daemon status` for pending notices.

## Human checkpoints and language

- Never fabricate human approval. Record the human's actual name and words (`--by`, `--words`) on `clarify done|skip`, `clarify bug done`, `prototype done|skip`, `spec approve`, `plan approve`, and `human-gate accept`.
- Plan approval binds `<task>/spec.md`, `<task>/plan.md`, `<task>/summary.md`, and `<task>/run.toml` into one revision hash (`--revision`), freezes `run.toml`, and immediately opens `build`.
- Human-gate acceptance binds consent to the exact landed HEAD and acceptance page revision (`runweld human-gate page show [TASK_ID] --json` / `runweld approve [TASK_ID] --revision <rev> --by <name> --words "<approval>"`).
- Write repository artifacts in the project's configured language; write summaries, questions, and human review guides in the human's conversation language.
