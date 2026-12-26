# Sessions and Executors

Task rules, checks, optional curated Build+Review `[[skills]]`, and defaults come from the linked factory (`factory.toml`, `projects/<slug>/{project.toml,AGENTS.md,knowledge.md,lessons.md}`) and `<task>/run.toml`. Target repositories stay zero-footprint.

## Roles and executors

Primary covers Planner, Judge, and Reviewer Full. Secondary covers Scout, Prototyper, Implementer, Verifier, Lander, Reporter, and Reviewer Delta. The assigned review range selects Full or Delta, and Judge can force a Full review from task base via `judge verdict evidence-owed --owed reviewer --reviewer-scope full`. One Reviewer exception covers both modes.

Each tier sets a provider, opaque model ID, and optional effort (`runweld tools models <provider>`). A task choice overrides the project preset. For pending choices, inspect `runweld next [TASK_ID] --json` and follow the [Run file guide](../workflow/run-file/GUIDE.md). Show resolved assignments from `runweld task executors [TASK_ID]` before dispatch; manual draft edits require `task config select` or plan approval.

## Execution model

Runweld pairs a terminal-first lifecycle with a loopback observatory and optional one-way Runweld Inbox publication (`runweld inbox connect|status|test|sync|disconnect`):

1. **Preparation (`clarify`, `prototype`, `plan`)**: drive reactive `planner` (with parallel `scout` workers and optional `prototyper`) via `runweld run [TASK_ID] --prep` or `--message TEXT`, lead discovery directly via CLI (`runweld next [TASK_ID] --details --json`), or stage an external plan via `runweld plan import` for `planner` to verify, adapt, and summarize before Iron Gate #1.
2. **Autonomous execution (`plan`, `build`, `review`, `judge`, landing)** requires local `hc` ([install](https://herdr.dev/core/)). Clean runs auto-start installed `hc`; unresolved live workers fail closed if `hc` is stopped. One daemon per `RUNWELD_STATE_DIR` (`runweld daemon start|stop|status`) coordinates authorized runs and reconciles on restart; stopping it leaves live workers running. `runweld stop [TASK_ID]` stops one task until resumed.
3. **Observatory (`runweld ui`)**: workflow, task, factory, project, and evidence routes are strictly read-only (`GET`/`HEAD`); monitor task states, phase graphs, prototypes, baseline status, review guides, diffs, and screenshots, and approve in the terminal. General Settings additionally exposes 4 origin-checked loopback `POST` routes for Runweld Inbox pairing and sync.

During `review`, `review checks reuse` avoids redundant check reruns on matching clean `HEAD`/inputs, `review finding --severity` classifies findings (`critical|major|minor|improvement`), and `review deviation list|approve` tracks owner-approved check or baseline deviations for the exact `HEAD`. Watch live terminals with `hc ls` and `hc attach --observe <terminal>`; inspect blockers and logs with `runweld task status [TASK_ID] --details`.

## Provider sessions

During preparation, `planner` keeps a hot session across `clarify`, `prototype`, and `plan`, invalidated on `plan approve`, `plan import`, `handoff`, or executor changes; `scout` and `prototyper` start cold. Each build phase has its own session; sequential fixes and rounds share a fixer session. `reviewer`, `verifier`, `judge`, `lander`, and `reporter` start fresh. `reviewer` and `judge` may run diagnostic commands while the Engine enforces tracked-file and `HEAD` immutability (same immutability for baseline `verifier`; `reporter` runs tool-less). Session reuse requires compatible executor settings and permissions, and current briefs and grants apply. Codex uses `codex exec resume`, Claude Code `--resume`, OpenCode `-s`, Antigravity `session/resume`. See `runweld help guide codex`.

Saved results govern recovery independently of provider sessions. For `needs_inspection` or unverified attempts/leases, inspect logs, branch, and worktree before `runweld run [TASK_ID] --clear-blocker`. Check `runweld daemon status` for pending notices.

## Human checkpoints and language

- Never fabricate human approval. Record actual `--by` and `--words` on `clarify done`, `clarify bug done`, `prototype done|skip`, `plan approve`, `plan baseline accept`, and `human-gate accept`.
- Plan approval (Iron Gate #1) requires a passing or owner-accepted baseline check on clean `base` (`plan baseline run` / `accept`; never satisfies Review) and explicit `--revision` binding `spec.md`, `plan.md`, `summary.md`, and `run.toml`, atomically approving `spec.md`, saving `<task>/revisions/<rev>/`, freezing `run.toml`, and opening `build`. Open questions or pending imports block approval.
- Human-gate acceptance binds consent to the exact landed HEAD and acceptance page revision (`runweld human-gate page show [TASK_ID] --json` / `runweld approve [TASK_ID] --revision <rev> --by <name> --words "<approval>"`).
- Write repository artifacts in the project's configured language; write summaries, questions, and review guides in the human's conversation language.
