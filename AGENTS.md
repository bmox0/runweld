## Environment

**Build.** none
**Typecheck.** `scripts/check` (`pyright` on `core/` and `state/`)
**Lint.** `scripts/check` (`check-links.py` + `ruff`)
**Tests.** `scripts/test` (`test/**/test_*.py` + shell-only `test/**/*.test.sh`; use `scripts/test --unit` for `test/unit/` only)
**Phase checks.** Use a scoped `scripts/test <path>` or a focused check for the phase territory. The unfiltered `scripts/check` runs in integrated Review.
**Full checks.** `scripts/check`, `scripts/test`
**Required checks.** `scripts/check`, `scripts/test`
**CI workflow.** `.github/workflows/ci.yml`
**CI checks.** `scripts/check`, `scripts/test`
**Worktree setup.** none
**Single test file.** `scripts/test <path>`
**Dev server.** none
**E2E.** explicitly selected real-host checks. Default tests use fixtures.
**Dependencies.** Bash, Python 3.11+, Node, Git and standard shell tools. Autonomous runs require local herdr-core (`hc`) and a supported AI CLI.
**Language.** English
**Runtime.** a CLI invocation — `bin/runweld`, `scripts/check`, `scripts/test`,
and `resources/workflow/browser-test/tab.mjs` run directly from a shell. A single Runweld daemon per
`RUNWELD_STATE_DIR` coordinates foreground and detached requests. Use
`runweld daemon status` to check it and `runweld stop [TASK_ID]` to stop one
task. Stopping the daemon leaves live `hc` workers running. `runweld run [TASK_ID] --prep`
or `--message TEXT` drives reactive preparation (hot `planner`, parallel `scout`
workers, optional `prototyper`), and `runweld plan import` stages external plans
for `planner` verification and summarization before Iron Gate #1.
`runweld ui` starts a loopback-only (`127.0.0.1`) read-only observatory dashboard server.

## Executors

Define named Primary and Secondary presets in `factory.toml` via `runweld
profile add`. A task can select a preset or a one-off pair before dispatch.
Project settings can reference a preset. Set role exceptions
(`[executors.<role>]`) in `project.toml` or the task's draft `run.toml`.
Primary supplies Planner, Judge and Reviewer Full. Secondary supplies Scout,
Prototyper, Implementer, Verifier, Lander, Reporter and Reviewer Delta.
Provider and model names are opaque identifiers and each assignment can set
effort. Inspect and show resolved assignments from `runweld task executors
[TASK_ID]` before dispatch. Apply the selected provider, model and effort
explicitly to each dispatch, using the assigned range to select Reviewer Full or
Delta.
[SESSIONS.md](resources/references/SESSIONS.md) holds the shared handoff and
acceptance rules. The [run contract](resources/workflow/run-file/references/run-contract.md) describes project capabilities, selected task requirements,
phase-local checks and automated Done scenarios.

## Project documents

See the [glossary](CONTEXT.md), [product rules](docs/spec/README.md) and
[architecture decisions](docs/adr/).
