---
name: grill
description: Question an idea with the human until both agree on what is being built, before any spec, plan, or code. Use when requirements, trade-offs, or scope are unclear.
---

# Grill

Read shared `AGENTS.md`, [SESSIONS.md](../../references/SESSIONS.md), and [WORKFLOW-PATHS.md](../../references/WORKFLOW-PATHS.md).

Grill settles product behavior and scope with the human through focused questions before writing a spec or plan. Do not edit product code during grill.

## While it runs

- **Check the codebase first.** Trace current behavior, file paths, interfaces, and seams before asking questions the code already answers.
- **Read existing product rules.** Inspect `docs/spec/` (`runweld spec list` and `runweld spec show <area#rule>`; see [FORMAT.md](../spec/references/FORMAT.md)) and surface any conflict with the request, existing rules, code, or ADRs.
- **Ask the human only what matters.** Put unsettled decisions clearly in prose, one batch at a time, and wait for their answers. Follow [INTERVIEW.md](references/INTERVIEW.md).
- **Capture lasting domain terms.** When vocabulary settles, note terms for `CONTEXT.md` or offer an ADR via `runweld help guide domain-modeling`.

## Completing or skipping Grill

Grill requires explicit human confirmation to complete or skip:

- **In an interactive session (`runweld session` or `runweld ui`):** summarize settled decisions and ask the human to approve (`runweld approve [TASK_ID]`) or skip (`runweld skip [TASK_ID] --reason "..."`).
- **Via direct CLI commands:**
  - Save progress/open questions: `runweld grill save [TASK_ID] --result "..." [--question "..." | --clear-questions]`
  - Complete (only after open questions are cleared): `runweld grill done [TASK_ID] --result "..." --by "<Human>" --words "<approval>"`
  - Skip (only with explicit human confirmation): `runweld grill skip [TASK_ID] --by "<Human>" --words "<confirmation>" [--reason "..."]`

After grill, move to Stage 2 (`prototype`) — offer a quick throwaway prototype (HTML file, in-app variant, or logic script) or skip directly to Stage 3 (`spec`).
