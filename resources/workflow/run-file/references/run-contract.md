# Review the complete run

## Inspect project defaults

Use `runweld project onboard --factory <name> --check --json` for a new checkout and `runweld project show --json` to audit a linked project. Inspect `check_audit` for command sources, local targets, global suites and unknown scope. The preview inspects files without executing checks. Confirm defaults and add optional project recipes using repeatable `--capability NAME=INSTRUCTIONS` at onboarding or the `[capabilities]` table in the project TOML. Use `--required-check CMD` for mandatory project commands. The task inherits those obligations at creation.

## Complete the task draft

- **Requirements and runtime.** Declare task-scoped `[requirements]` recipes and `[runtime]` settings (`setup`, `dev`, `url`, `e2e`) for the subsystems this task touches. Map each selected `[requirements]` entry to concrete setup, data, or launch steps, referencing local credentials while keeping secret values out of task files.
- **Checks.** Keep mandatory entries in `[checks].required`; integrated Review runs `[checks].full` ∪ `[checks].required`. `[checks].phase` lists local check candidates, and `[checks.phases]` holds optional advisory hints. Implementers choose and run real local checks covering their Territory (from `[checks].phase` or optional `[checks.phases]` hints); the Engine requires non-empty passing checks scoped to the phase's Territory and completed dependencies.
- **Verification.** `## Done` in `plan.md` defines observable behavior, and `[runtime]` + `[requirements]` provide the harness. In Review, `verifier` inspects `## Done`, the implementation, and the harness, then authors and runs ordered step evidence with fresh captures and logs. Manual cases use `— you check`.
- **Skills.** Optionally curate Build+Review task skills in `[[skills]]` (each entry specifying `name`, `scope`, `path`, and `description`) from freshly discovered project/global skills. Keep selection stage-specific: never carry clarify-only or prototype-only skills into `[[skills]]` for Build/Review. List selected skills in `summary.md` under Checks.

## Review and approve

Run `runweld plan compile`, `runweld task config check`, baseline verification (`runweld plan baseline run`), and `runweld plan review [TASK_ID] --json`. Baseline verification runs task-scoped smoke readiness on clean `base`: configured `setup`, `[checks].full` ∪ `[checks].required`, and — when automated `## Done` cases exist — task-selected `[requirements]`, `[runtime]` (`dev`/`url`), and `[runtime].e2e` smoke readiness. Unchanged valid steps are reused on resume; changes to `base`, probed tool versions, `setup`, review checks, `[requirements]`, or `[runtime]` selectively invalidate only affected steps. Failing steps can be retried or explicitly accepted as known failures (`runweld plan baseline accept`), stored separately from `passed`; baseline results never satisfy post-build Build or Review checks. Use `task config show` to inspect gaps, present the six-section `summary` with `execution_summary`, resolve all `contract_problems` and baseline blockers, and approve the newly reviewed revision after any edit. Workspace mode and copied env files are fixed at task creation.

The [worked plan](../../plan/references/example.md), [summary](../../plan/references/resume.example.md) and [run file](example.run.toml) show the same example. Its project uses pnpm with Vitest, ESLint and phase-local TypeScript configs. Adapt the example's commands and requirements to the actual repository.
