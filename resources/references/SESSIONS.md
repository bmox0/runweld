# Sessions and Executors

Task rules, checks, and defaults come from the linked factory repository (`factory.toml`, `projects/<slug>/{project.toml,AGENTS.md,knowledge.md,lessons.md}`) and the task's `<task>/run.toml`. Target repositories stay zero-footprint.

## Roles and executors

Primary covers Planner, Judge and Reviewer Full. Secondary covers Scout, Prototyper, Implementer, Verifier, Lander, Reporter and Reviewer Delta. The assigned review range determines the mode. One Reviewer exception covers both modes.

Each tier specifies a provider, opaque model ID and optional effort. Discover models with `runweld tools models <provider>`. A task choice wins over the project preset. For pending choices, inspect `runweld next [TASK_ID] --json` and follow the selection rules in the [Run file guide](../workflow/run-file/GUIDE.md).

Before dispatch, show assignments from `runweld task executors [TASK_ID]`. For manual edits, show the diff and obtain selection or approval of the reviewed plan revision.

## Execution model

Runweld uses a terminal-first, engine-driven lifecycle paired with a strictly read-only observatory:

1. **Preparation (`clarify`, `prototype`, `plan`)**: run `runweld run [TASK_ID] --prep` or `--message TEXT` to drive the reactive `planner` with parallel `scout` workers and optional `prototyper`, lead discovery directly via CLI (`runweld next [TASK_ID] --details --json`), or stage an external plan via `runweld plan import [TASK_ID] --plan <path>` for `planner` to review, adapt if needed, and summarize before Iron Gate #1.
2. **Autonomous execution (`plan`, `build`, `review`, `judge`, landing)** requires local `hc`. Clean runs auto-start installed `hc` (or run `hc server start`); tasks with an unresolved running worker fail closed if `hc` is stopped. Runweld starts its own daemon automatically for foreground and detached requests. Use `runweld daemon start|stop|status` to manage one coordinator per `RUNWELD_STATE_DIR`. Starting it reconciles authorized runs across tasks. Stopping it leaves live workers running. `runweld stop [TASK_ID]` stops one task until explicitly resumed. [Official herdr-core installation](https://herdr.dev/core/)
3. **Read-only observatory (`runweld ui`)**: strictly read-only (`GET`/`HEAD`). Monitor task states, phase graphs, prototypes, baseline status, review guides, diffs, and screenshots; approve in the terminal.

Find attempts with `hc ls` and watch with `hc attach --observe <terminal>`. Runweld removes successful terminals after applying results. Check `runweld task status [TASK_ID] --details` for blockers, baseline status, failed attempts, logs and next actions.

## Provider sessions

During preparation, `planner` keeps a hot `planner` session across `clarify`, `prototype`, and `plan`, invalidated on `plan approve`, `plan import`, `handoff`, or executor changes; `scout` and `prototyper` start cold. Each build phase has its own session; sequential fixes and rounds share a fixer session. `reviewer`, `verifier`, `judge`, `lander`, and `reporter` start fresh (`reviewer`, `judge`, and baseline `verifier` have Engine-enforced tracked-file and `HEAD` immutability; `reporter` runs tool-less). Session reuse requires compatible executor settings and permissions, and current briefs and grants apply. Codex uses `codex exec resume`, Claude Code `--resume`, OpenCode `-s`, Antigravity `session/resume`. See `runweld help guide codex`.

Saved results govern recovery independently of provider sessions. For `needs_inspection` or unverified attempts/leases, inspect logs, branch and worktree before running `runweld run [TASK_ID] --clear-blocker`. Check `runweld daemon status` for pending notices.

## Human checkpoints and language

- Never fabricate human approval. Record the human's actual name and words (`--by`, `--words`) on `clarify done`, `clarify bug done`, `prototype done|skip`, `plan approve`, `plan baseline accept`, and `human-gate accept`.
- Plan approval (Iron Gate #1) requires a passing or owner-accepted baseline check on clean `base` (`plan baseline run` / `accept`; never satisfies Review) and explicit `--revision` binding `spec.md`, `plan.md`, `summary.md`, and `run.toml`, atomically approving `spec.md`, saving `<task>/revisions/<rev>/`, freezing `run.toml`, and opening `build`. Open questions or pending imports block approval.
- Human-gate acceptance binds consent to the exact landed HEAD and acceptance page revision (`runweld human-gate page show [TASK_ID] --json` / `runweld approve [TASK_ID] --revision <rev> --by <name> --words "<approval>"`).
- Write repository artifacts in the project's configured language; write summaries, questions, and human review guides in the human's conversation language.
