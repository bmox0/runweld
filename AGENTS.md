## Environment

**Build.** none
**Typecheck.** none
**Lint.** `scripts/check`
**Tests.** `scripts/test`
**Phase checks.** `scripts/check`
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

Configure `[executors.default]` in `factory.toml` (or via named profiles with
`runweld profile add|use`) and optional project or per-role overrides
(`[executors.<role>]`) in `project.toml` or `<task>/run.toml`. The 9 named
agent roles are `scout`, `planner`, `prototyper`, `implementer`, `reviewer`,
`verifier`, `judge`, `lander`, and `reporter`. On untiered tasks, every role inherits
`[executors.default]` unless overridden explicitly (or all 9 roles are defined
explicitly). A task started with `--primary` and `--secondary` inherits its base
from those tiers. Provider and model names are opaque identifiers and effort is
optional. Read resolved executors from `runweld task executors [TASK_ID]`.
Apply the selected settings explicitly to each dispatch, using the assigned
range to select Reviewer Full or Delta on tiered tasks.
[SESSIONS.md](resources/references/SESSIONS.md) holds the shared handoff and
acceptance rules.

## Project documents

See the [glossary](CONTEXT.md), [product rules](docs/spec/README.md) and
[architecture decisions](docs/adr/).
