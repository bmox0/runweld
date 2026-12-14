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
and `workflow/browser-test/tab.mjs` run directly from a shell. A single Runweld daemon per
`RUNWELD_STATE_DIR` coordinates foreground and detached requests. Use
`runweld daemon status` to check it and `runweld stop [TASK_ID]` to stop one
task. Stopping the daemon leaves live `hc` workers running. `runweld ui` starts
a loopback-only (`127.0.0.1`) read-only observatory dashboard server.

## Executors

Configure primary and secondary defaults in `factory.toml` (or via named profiles
with `runweld profile add|use`) and optional project or role overrides in
`project.toml` or `<task>/run.toml`. Planning, the initial review in cycle 1
(including a small gate) and every judge use primary by default. Prototyping,
implementation, E2E verification, fixes, rounds, landing, manager turns,
rechecks and subsequent review cycles use secondary unless overridden by role. Provider and model names are
opaque identifiers and effort is optional. Read resolved executors from
`runweld task executors [TASK_ID]`. Apply the selected settings explicitly to
each dispatch. [SESSIONS.md](references/SESSIONS.md) holds the shared handoff and
acceptance rules.

## Project documents

See the [glossary](CONTEXT.md) and [current product rules](docs/spec/README.md).
The [Runweld 11 specification](docs/runweld-11.md) links the accepted architecture
decisions and explains supervised execution and recovery.
