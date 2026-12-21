# Review the complete run

## Inspect project defaults

Use `runweld project onboard --factory <name> --check --json` for a new checkout and `runweld project show --json` to audit a linked project. Inspect `check_audit` for command sources, local targets, global suites and unknown scope. The preview inspects files without executing checks. Confirm defaults and add optional project recipes using repeatable `--capability NAME=INSTRUCTIONS` at onboarding or the `[capabilities]` table in the project TOML. Use `--required-check CMD` for mandatory project commands. The task inherits those obligations at creation.

## Complete the task draft

- **Requirements.** Read the project catalog and choose only the services, devices, test data and setup this task needs. Under `[requirements]`, map each chosen name to task-specific steps for using it. Include migration, seeding or launch instructions as needed. Use local credentials by reference.
- **Phase checks.** Under `[checks.phases]`, map each quoted phase number to its command list. Scope checks to that phase's Territory and the dependencies it waits for. In `[checks.rationale]`, explain how a custom command stays local and identify each explicit out-of-territory target it checks. If a wrapper can only run the full suite, assign a different focused test. `[checks].phase` lists reusable candidates. Review runs the deduplicated union of `[checks].full` and `[checks].required` on the integrated revision. Keep all project-mandated entries in `[checks].required`.
- **Verification.** Give each automated Done number its own `[verification."N"]` table. Describe `setup` (including the exact input data), `action`, ordered `interactions`, `expected` observable effect and `cleanup`. List required names from `[requirements]` in `needs` and permitted substitutions in `mocks`. Use empty lists where applicable. Verify the real interaction and record which approved mock was used if a step uses one. Keep human-only cases marked `— you check`.

## Review and approve

Use `runweld plan compile`, then `runweld task config check` and `runweld plan review [TASK_ID] --json`. Use `task config show` to inspect the draft when checks report gaps. Present the saved six-section `summary` with the generated `execution_summary`. Resolve all `contract_problems` before asking for approval. Review exposes assignments and draft changes, phase checks and dependencies, required checks, selected requirements, every scenario, runtime and finish. After any edit, use the newly reviewed revision to approve. Task workspace mode and copied environment files are fixed at task creation.

The [worked plan](../../plan/references/example.md), [summary](../../plan/references/resume.example.md) and [run file](example.run.toml) show the same example. Its project uses pnpm with Vitest, ESLint and phase-local TypeScript configs. Adapt the example's commands and requirements to the actual repository.
