# Review the complete run

## Inspect project defaults

Use `runweld project onboard --factory <name> --check --json` for a new checkout and `runweld project show --json` to audit a linked project. Inspect `check_audit` for command sources, local targets, global suites and unknown scope. The preview inspects files without executing checks. Confirm defaults and add optional project recipes using repeatable `--capability NAME=INSTRUCTIONS` at onboarding or the `[capabilities]` table in the project TOML. Use `--required-check CMD` for mandatory project commands. The task inherits those obligations at creation.

## Complete the task draft

- **Requirements and runtime.** Declare task-scoped `[requirements]` recipes and `[runtime]` settings (`setup`, `dev`, `url`, `e2e`) for touched subsystems, mapping each entry to concrete setup, data, or launch steps while keeping secrets out of task files. For visual requirements, declare the project environment, comparison method, data, and actions here; non-visual tasks add nothing.
- **Checks.** Keep mandatory entries in `[checks].required`; Review runs `[checks].full` ∪ `[checks].required`. `[checks].phase` lists local candidates and `[checks.phases]` holds advisory hints. Implementers run real local checks scoped to their isolated Territory (no full-system startup or full E2E per phase).
- **Verification.** `## Done` defines observable behavior and `[runtime]` + `[requirements]` provide the harness; `verifier` runs ordered step evidence with fresh captures. Visual conformance to an agreed prototype/reference is opt-in in `## Done` (allowing minor pixel tolerance) with per-step `comparison` receipts; visual match never substitutes for non-visual E2E, and non-visual tasks add none. Manual cases use `— you check`.
- **Skills.** Optionally curate Build+Review `[[skills]]` (`name`, `scope`, `path`, `description`) from freshly discovered skills — never clarify- or prototype-only skills — and list them in `summary.md` under Checks.

## Review and approve

Run `runweld plan compile`, `runweld task config check`, baseline verification (`runweld plan baseline run`), and `runweld plan review [TASK_ID] --json`. Baseline verification runs task-scoped smoke readiness on clean `base`: configured `setup`, `[checks].full` ∪ `[checks].required`, and — when automated `## Done` cases exist — task-selected `[requirements]`, `[runtime]` (`dev`/`url`), and `[runtime].e2e` smoke readiness. Unchanged valid steps are reused on resume; changes to `base`, probed tool versions, `setup`, review checks, `[requirements]`, or `[runtime]` selectively invalidate only affected steps. Failing steps can be retried or explicitly accepted as known failures (`runweld plan baseline accept`), stored separately from `passed`; baseline results never satisfy post-build Build or Review checks. Use `task config show` to inspect gaps, present the six-section `summary` with `execution_summary`, resolve all `contract_problems` and baseline blockers, and approve the newly reviewed revision after any edit. Workspace mode and copied env files are fixed at task creation.

The [worked plan](../../plan/references/example.md), [summary](../../plan/references/resume.example.md) and [run file](example.run.toml) show the same example. Its project uses pnpm with Vitest, ESLint and phase-local TypeScript configs. Adapt the example's commands and requirements to the actual repository.
