# Sessions and Executors

Task rules, checks, and defaults come from the linked factory repository (`factory.toml`, `projects/<slug>/{project.toml,AGENTS.md,knowledge.md,lessons.md}`) and the task's `<task>/run.toml`. Target repositories stay zero-footprint.

## Roles and executors

Runweld splits work across two default tiers and eight named agent roles:

- **Primary** — planning (`planner`), initial cycle-1 code review (`reviewer`), and every judgment (`judge`).
- **Secondary** — prototyping (`prototyper`), implementation (`implementer`), fixes, feedback rounds, re-reviews, end-to-end verification (`verifier`), commit landing (`lander`), and read-only inspection (`manager`).

Inspect active assignments with `runweld task executors [TASK_ID]` and query real available models via `runweld tools models <provider>`. Manage reusable presets with `runweld profile list|add|use`, or configure per-role overrides in `factory.toml`, `project.toml`, or `<task>/run.toml`.

Provider and model names are opaque identifiers passed to the registered CLI runners (`agy`, `codex`, `opencode`); reasoning effort is optional.

## Execution model

Runweld uses a terminal-first, engine-driven lifecycle paired with a strictly read-only observatory:

1. **Interactive discovery (`clarify`, `prototype`) in your native AI terminal**: drive discovery via the thin global `/runweld` skill (installed with `runweld skills install`) or direct CLI commands, always starting with `runweld next [TASK_ID] --details --json`. Persist every question, human answer (`runweld clarify save`), prototype artifact (`runweld prototype save`), trade-off decision (`runweld decisions record`), and handoff (`runweld handoff`) immediately so any fresh terminal or provider resumes with zero lost context.
2. **Autonomous Engine execution (`spec`, `plan`, `build`, `review`, `judge`, `land`) in Herdr**: once discovery is approved or skipped (`runweld approve [TASK_ID] --detach` / `runweld skip [TASK_ID] --detach`), the Runweld Engine drafts `spec.md`, compiles `plan.md`, and—after your terminal approvals—drives parallel build phases, checks, read-only review, deferred E2E verification, fresh primary judge verdicts, and hybrid commit landing until `human-gate`. Detached runs launch in `herdr-core` (`hc`) tabs automatically when available (falling back to detached background processes). Stop a single task cleanly anytime with `runweld stop [TASK_ID]` and resume with `runweld run [TASK_ID] --detach`.
3. **Read-only observatory (`runweld ui`)**: `runweld ui` is strictly read-only (`GET`/`HEAD` only). Use it to monitor canonical task states (**Waiting on you**, **Running**, **Blocked**, **Idle**, **Completed**, **Cancelled**), inspect phase dependency graphs, preview HTML prototypes, read review guides, and examine side-by-side diffs and E2E screenshots. All approvals and state transitions happen in your terminal.

Each autonomous worker runs in an isolated context with structured JSON output; the Runweld Engine owns every workflow transition and Git verification check.

## Human checkpoints and language

- Never fabricate human approval. Record the human's actual name and words (`--by`, `--words`) on `clarify done|skip`, `clarify bug done`, `prototype done|skip`, `spec approve`, `plan approve`, and `human-gate accept`.
- Plan approval binds `<task>/spec.md`, `<task>/plan.md`, `<task>/summary.md`, and `<task>/run.toml` into one revision hash (`--revision`), freezes `run.toml`, and immediately opens `build`.
- Human-gate acceptance binds consent to the exact landed HEAD and acceptance page revision (`runweld human-gate page show [TASK_ID]` / `runweld approve [TASK_ID] --revision <rev> --by <name> --words "<approval>"`).
- Write repository artifacts in the project's configured language; write summaries, questions, and human review guides in the human's conversation language.
