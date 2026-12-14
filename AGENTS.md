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
**E2E.** explicitly selected native host checks; default tests use fixtures
**Dependencies.** Bash, Python 3.11+, Node, Git and standard shell tools; AI clients are optional
**Language.** English
**Runtime.** a CLI invocation — `bin/runweld`, `scripts/check`, `scripts/test`,
and `workflow/browser-test/tab.mjs` are run directly from a shell; `runweld ui` starts a
local loopback-only (`127.0.0.1`) strictly read-only observatory dashboard server

## Executors

Configure primary and secondary defaults in `factory.toml` (or via named profiles
with `runweld profile add|use`) and optional project or role overrides in
`project.toml` or `<task>/run.toml`. Planning, coordination, the first review of a
range (including a small gate), and every judge use primary; prototyping,
implementation, E2E verification, fixes, rounds, landing, manager turns, and
rechecks use secondary unless overridden by role. Provider and model names are
opaque identifiers and effort is optional. Read resolved executors from
`runweld task executors [TASK_ID]`. Apply the selected settings explicitly to
each dispatch. [SESSIONS.md](references/SESSIONS.md) holds the shared handoff and
acceptance rules.

## Project documents

See the [glossary](CONTEXT.md) and [current product rules](docs/spec/README.md).
The [Runweld 11 specification](docs/runweld-11.md) links the accepted architecture
decisions and describes the target behavior for the next major release.
