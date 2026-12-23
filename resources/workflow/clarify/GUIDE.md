---
name: clarify
description: Question an idea with the human until both agree on what is being built, before any spec, plan, or code. Use when requirements, trade-offs, or scope are unclear.
---

# Clarify

Read shared `AGENTS.md`, [SESSIONS.md](../../references/SESSIONS.md), and [WORKFLOW-PATHS.md](../../references/WORKFLOW-PATHS.md).

Clarify settles product behavior and scope with the human through focused questions in your native AI terminal (`/runweld`) before writing a spec or plan. Do not edit product code during clarify.

## While it runs

- **Check the codebase first.** Trace current behavior, file paths, interfaces, and seams in the task worktree before asking questions the code already answers.
- **Read existing product rules.** Inspect `docs/spec/` (`runweld spec list` and `runweld spec show <area#rule>`; see [FORMAT.md](../spec/references/FORMAT.md)) and surface any conflict with the request, existing rules, code, or ADRs.
- **Ask only what matters and persist immediately.** Put unsettled decisions clearly in prose (1–3 questions at a time; see [INTERVIEW.md](references/INTERVIEW.md)). Persist every question, answer, and major trade-off durably so switching terminals never loses context:
  - Open questions: `runweld clarify save [TASK_ID] --question "..."`
  - Answered Q&A in one step: `runweld clarify save [TASK_ID] --question "..." --answer "..." --result "..."` (or `--clear-questions --answer "..." --result "..."`)
  - Trade-offs: `runweld clarify save [TASK_ID] --context "<options, reasons and costs>" --question "..." --answer "<choice>"`
- **Capture lasting domain terms.** When vocabulary settles, note terms for `CONTEXT.md` or offer an ADR via `runweld help guide domain-modeling`.
- **Title.** Refine the short single-line title (<=100 chars) via `--title` or `runweld task title`.

## Completing Clarify

Capture the agreed intent. For a clear request, record it directly. Planner verifies external feature intent on import and asks only about unresolved choices.

- **Unified CLI (recommended via `/runweld`):** summarize settled decisions, capture the human's exact words, and run `runweld approve [TASK_ID] --by "<Human>" --words "<approval>"` (writes durable `<task>/handoff.md`).
- **Direct stage CLI:**
  - Complete (only after open questions are cleared): `runweld clarify done [TASK_ID] --result "..." --by "<Human>" --words "<approval>"`

After clarify, move to Stage 2 (`prototype`) — offer a quick throwaway prototype or skip to Stage 3 (`plan`) where the Engine drafts optional `spec.md`, `plan.md`, and `summary.md`.
