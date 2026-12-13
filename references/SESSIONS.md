# Sessions and Executors

Task rules, checks, and defaults come from the linked factory repository (`factory.toml`, `projects/<slug>/project.toml`, `AGENTS.md`, `lessons.md`) and the task's `<task>/run.toml`.

## Roles and executors

Runweld splits work across two default tiers and eight named agent roles:

- **Primary** — planning (`planner`), initial cycle-1 code review (`reviewer`), and every judgment (`judge`).
- **Secondary** — prototyping (`prototyper`), implementation (`implementer`), fixes, feedback rounds, re-reviews, end-to-end verification (`verifier`), commit landing (`lander`), and read-only run Q&A (`manager`).

Inspect active assignments with `runweld admin executor show [TASK_ID]`. Manage reusable presets with `runweld admin profile list|add|use`, or configure per-role overrides in `factory.toml`, `project.toml`, or `<task>/run.toml`.

Provider and model names are opaque identifiers passed to the registered CLI runners (`agy`, `codex`, `opencode`); reasoning effort is optional.

## Execution model

Runweld drives tasks through two complementary phases:

1. **Interactive planning (`grill`, `prototype`, `spec`, `plan`)**: work with the planner via `runweld session [TASK_ID]` or the chat panel in `runweld ui`. Use `runweld handoff [TASK_ID]` (or automatic handoff on `runweld approve`) to summarize progress into `<task>/handoff.md` and start a fresh planner session between stages.
2. **Autonomous execution (`build`, `review`, `judge`)**: after plan approval, `runweld run [TASK_ID]` (or **Approve plan & run** in `runweld ui`) drives parallel build phases, checks, read-only review, deferred E2E verification, fresh primary judge verdicts, and hybrid commit landing until `human-gate`.

Each autonomous worker runs in an isolated context with structured JSON output; the Runweld engine owns every workflow transition and Git verification check.

## Human checkpoints and language

- Never fabricate human approval. Record the human's actual name and words (`--by`, `--words`) on `grill done|skip`, `grill bug done`, `prototype done|skip`, `spec approve`, `plan approve`, and `human-gate accept`.
- Plan approval binds `<task>/spec.md`, `<task>/plan.md`, `<task>/summary.md`, and `<task>/run.toml` into one revision hash, freezes `run.toml`, and immediately opens `build`.
- Human-gate acceptance binds the human's consent to the exact landed HEAD and acceptance page revision (`runweld human-gate page show [TASK_ID]` / `runweld human-gate accept [TASK_ID] --by <name> --words "<approval>"`).
- Write repository artifacts in the project's configured language; write summaries, questions, and human review guides in the human's conversation language.
