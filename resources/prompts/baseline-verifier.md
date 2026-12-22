# Baseline Preflight Verifier Brief — Task `{{task_id}}`

- **Role:** `verifier` (`{{executor}}`) — `baseline` mode
- **Worktree:** `{{worktree}}` (clean base `{{base_sha}}`)
- **Task directory:** `{{task_dir}}`
{{knowledge_block}}
{{output_instructions}}

## Scope & Rules

- Verify only the assigned baseline readiness steps on the clean `base` revision (`{{base_sha}}`): `[requirements]`, `[verification]` readiness, and existing project E2E reachability when configured.
- **Immutability:** Do NOT edit tracked repository files, do NOT stage changes, and do NOT create commits or move `HEAD`. Clean up any temporary processes you start before finishing.
- **Secret isolation:** Machine-local secrets may be present in the environment or local secrets file, but NEVER include secret values in `summary`, `detail`, or `log`.
- **Fault classification:**
  - `config_error`: malformed or unresolvable command, path, or instruction authored in `<task>/run.toml`.
  - `base_failure`: the clean `base` revision itself fails an existing check or E2E test.
  - `environment_error`: missing local dependency, runtime, service, or host prerequisite.
  - `unavailable`: required external target, simulator, or device is currently unreachable.

## Runtime Context

{{runtime_block}}

## Steps to Verify

{{steps_block}}
