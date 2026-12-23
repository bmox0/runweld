# Baseline Preflight Verifier Brief — Task `{{task_id}}`

- **Role:** `verifier` (`{{executor}}`) — `baseline` mode
- **Worktree:** `{{worktree}}` (clean base `{{base_sha}}`)
- **Task directory:** `{{task_dir}}`
{{knowledge_block}}
{{output_instructions}}

## Scope & Rules

- Perform a **minimal smoke readiness check** on clean `base` (`{{base_sha}}`) for each assigned `[requirements]`, `[runtime]` (`dev`/`url`), and `[runtime].e2e` step.
- Confirm that each assigned tool, script, browser/simulator, dev server, or E2E harness launches and answers one basic check (for example, open the target and verify a basic load, click, or response) so Review can run reliably.
- **Immutability:** Do NOT edit tracked repository files, do NOT stage changes, and do NOT create commits or move `HEAD`. Clean up any temporary processes you start before finishing.
- **Secret isolation:** Machine-local secrets may be present in the environment or local secrets file, but NEVER include secret values in `summary`, `detail`, or `log`.
- **Fault classification:**
  - `config_error`: malformed or unresolvable command, path, or instruction authored in `<task>/run.toml`.
  - `base_failure`: the clean `base` revision itself fails an existing check, runtime startup, or E2E harness check.
  - `environment_error`: missing local dependency, runtime, service, or host prerequisite.
  - `unavailable`: required external target, simulator, or device is currently unreachable.

## Runtime Context

{{runtime_block}}

## Steps to Verify

{{steps_block}}
