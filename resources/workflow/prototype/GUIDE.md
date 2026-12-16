---
name: prototype
description: Build a throwaway prototype to answer a design question before spec and plan — how something looks, behaves, or models state. Offered after clarify; the human decides.
---

# Prototype

Read shared `AGENTS.md`, [SESSIONS.md](../../references/SESSIONS.md), and [WORKFLOW-PATHS.md](../../references/WORKFLOW-PATHS.md).

After clarify, offer a throwaway prototype in one line: an HTML file, an in-app variant with real data, or a small logic script. The human chooses a shape or skips prototyping.

## Shapes

- **HTML file:** one self-contained HTML file with no remote scripts, styles, fonts, or images, saved under the task's external artifacts directory (`<task_dir>/artifacts/prototypes/YYYY-MM-DD-<topic>.html`).
- **In-app variant:** temporary variants inside the app behind `?variant=` (see [UI.md](references/UI.md)); remove temporary prototype code before Stage 4 (`build`).
- **Logic script:** a small runnable script exercising tricky state transitions or edge cases (see [LOGIC.md](references/LOGIC.md)), saved under `<task_dir>/artifacts/prototypes/YYYY-MM-DD-<topic>/`.

Keep prototypes throwaway: one command runs it, no unnecessary persistence, no polish or abstractions. Persist progress and open questions immediately via `runweld prototype save [TASK_ID] --artifact <path> --result "..."` (plus `--question` / `--answer` / `--clear-questions`) so switching terminals preserves every iteration. Preview HTML files safely in the read-only `runweld ui` observatory (`runweld ui open [TASK_ID]`).

## Completing or skipping Prototype

Prototype requires explicit human confirmation in the terminal:

- **Unified CLI (recommended via `/runweld` — hands off to the supervised Engine to draft optional `spec.md`, `plan.md`, and `summary.md`):**
  - Approve chosen variant: `runweld approve [TASK_ID] --artifact <path> --by "<Human>" --words "<confirmation>" --detach`
  - Skip: `runweld skip [TASK_ID] --by "<Human>" --words "<confirmation>" --reason "..." --detach`
- **Direct stage CLI:**
  - Complete (requires an existing artifact): `runweld prototype done [TASK_ID] --result "<chosen variant>" --artifact <path> --by "<Human>" --words "<confirmation>"`
  - Skip: `runweld prototype skip [TASK_ID] --by "<Human>" --words "<confirmation>" [--reason "..."]`

Completing or skipping `prototype` opens Stage 3 (`plan`).
