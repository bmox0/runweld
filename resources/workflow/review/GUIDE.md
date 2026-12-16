---
name: review
description: Inspect a commit range in read-only mode against project rules, spec, and plan, reporting structured findings without modifying files.
---

# Code Review

Read shared `AGENTS.md`, [SESSIONS.md](../../references/SESSIONS.md), [CRITERIA.md](references/CRITERIA.md), and [gate.md](../build/references/gate.md).

Start each review and recheck in a fresh **read-only** session. Edit no files and create no commits. Fixes belong to an implementer.

- Every review and fix re-review runs on the task's resolved `reviewer` executor (`[executors.default]` plus any explicit `[executors.reviewer]` override).
- Read `<task>/spec.md`, `<task>/plan.md`, relevant `docs/spec/` area files, and the exact commit range assigned (`<base>..HEAD` or `<before_fix>..HEAD`).

## Classification

Classify every finding as one of four kinds:

- **`defect`** — correctness bug, broken behavior, security/data-integrity issue, broken spec rule, unreachable Done case, or tautological test. Always include an exact `path:line` location (`where`).
- **`convention`** — violation of an explicit written project rule (cite the rule in `source`).
- **`observation`** — non-blocking note, smell, or risk worth surfacing.
- **`unjudged`** — item requiring judge or human judgment.

## Recording output

- **Autonomous engine (`runweld run`):** return the structured JSON object specified in your brief (`findings` list + `summary`); the engine records findings and completion automatically.
- **Manual CLI mode:**
  ```sh
  runweld review finding [TASK_ID] --assignment <id> --range <a..b> --kind <kind> --text "..." [--where path:line] [--source "..."]
  runweld review complete [TASK_ID] --assignment <id> --range <a..b>
  ```
