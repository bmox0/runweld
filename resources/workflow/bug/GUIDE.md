---
name: bug
description: Reproduce a bug and pin down its root cause before anything is fixed — a failing command, a red-test artifact, and an evidenced cause. Use for any bug or unexpected behavior.
---

# Bug Reproduction (`clarify bug`)

Read shared `AGENTS.md`, [SESSIONS.md](../../references/SESSIONS.md), and [WORKFLOW-PATHS.md](../../references/WORKFLOW-PATHS.md).

Start a bug task with `runweld task start <id> --bug --goal "..."` (or via `/runweld`) and enter reproduction in your native AI terminal with `runweld clarify bug start [TASK_ID]`. Reproduce on the registered base commit without mutating tracked repository files permanently.

## 1. Reproduce and trace the root cause

Gather two concrete pieces of evidence:

- **A reliable failing reproduction:** a red test or minimal script plus the exact shell command that fails every time. Save the failing test as a patch in the task's external artifacts directory (`runweld task path artifacts`, e.g. `<task_dir>/artifacts/<id>.red.patch`) and leave the working tree clean.
- **An evidenced root cause:** stated as "X is the cause, because Y" and proven by a minimal experiment. Trace the bad value back to its origin ([root-cause-tracing.md](references/root-cause-tracing.md)), compare against working behavior, and inspect recent changes.

Persist findings, open questions, and human answers immediately via `runweld clarify bug save [TASK_ID] --result "..." [--question "..." --answer "..."]` so switching terminals preserves reproduction progress. Never guess a cause you have not reproduced. If the bug cannot be reproduced on demand, report exactly what you checked and ask the human for missing context.

## 2. Confirm with the human

Present the reproduction command, red-test artifact path, and evidenced root cause to the human. Bug tasks cannot skip Stage 1 (they skip Stage 2 `prototype` automatically and advance straight to Stage 3 `plan`).

- **Unified CLI (recommended via `/runweld` — writes `handoff.md` and launches the supervised Engine to draft optional `spec.md`, `plan.md`, and `summary.md`):**
  `runweld approve [TASK_ID] --command "<cmd>" --artifact <path> --by "<Human>" --words "<confirmation>" --detach`
- **Direct stage CLI:**
  `runweld clarify bug done [TASK_ID] --result "<root cause>" --command "<cmd>" --artifact <path> --by "<Human>" --words "<confirmation>"`

## 3. Carry evidence into Plan

- In Stage 3 (`plan`), record any lasting product rule or invariant in `<task>/spec.md` (or write `none` / omit it if the bug simply violated an existing rule).
- Have Phase 1 apply the red patch, observe it fail, and fix the root cause (avoid workarounds or arbitrary sleeps — see [condition-based-waiting.md](references/condition-based-waiting.md) and [defense-in-depth.md](references/defense-in-depth.md)).
