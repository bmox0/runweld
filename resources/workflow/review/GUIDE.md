---
name: review
description: Inspect a commit range in a fresh session against project rules, spec, and plan, reporting structured findings without altering tracked files.
---

# Code Review

Read shared `AGENTS.md`, [SESSIONS.md](../../references/SESSIONS.md), [CRITERIA.md](references/CRITERIA.md), and [gate.md](../build/references/gate.md).

Start each review fresh. Diagnostic scripts are allowed; never modify tracked files or commits (verified by the Engine). Fixes belong to an implementer.

- Use the brief's executor and range. **Full** reviews start at task base (Primary) and check the full diff against `plan.md` (`## Done`) and `<task>/spec.md` delta in one pass without auditing unrelated files or untouched `docs/spec/`. **Delta** reviews start at the pre-fix or prior reviewed commit (Secondary) and check only the delta diff plus addressed items and open gaps. Missing, base, `HEAD`, or rewritten baselines fall back to Full. Reviewer overrides apply to both.
- Finish the pass and report all independent findings together, deduplicated, with `where`, impact, `source`, reproduction details, and `again` on repeats.

## Coverage & Classification

On Full reviews, account for every expected requirement in `coverage[]` (`verified`, `missing`, `deferred_to_verifier`, `deferred_to_human`, `unverified`). Any `missing` item requires a matching blocking `defect`; never mark runtime/E2E/manual checks `verified`. On Delta reviews, `coverage` is optional and delta-scoped.

Classify each finding's **kind** (`defect` with `where`, `convention` citing `source`, `observation`, `unjudged`) and **severity**:

- **`critical`** / **`major`** — data loss, security/secret leak, or broken required behavior/spec/primary scenario. Always block; mandatory failures cannot be downgraded.
- **`minor`** — non-critical issue requiring an explicit fix or deferred-risk decision.
- **`improvement`** — out-of-scope polish; never opens Fix on its own.

## Recording output

- **Autonomous (`runweld run`):** return the brief's JSON (`summary`, `findings`, `coverage`); the engine records it.
- **Manual CLI:**
  ```sh
  runweld review finding [TASK_ID] --assignment <id> --range <a..b> --kind <kind> [--severity <tier>] --text "..." [--where path:line] [--source "..."]
  runweld review complete [TASK_ID] --assignment <id> --range <a..b> [--coverage-json '[...]']
  ```
