# Verify Brief — Task `{{task_id}}` · Cycle {{cycle_id}}

- **Role:** `verifier` (`{{executor}}`)
- **Worktree:** `{{worktree}}` (HEAD `{{head}}`)
- **Artifacts directory:** `{{artifacts_dir}}`
{{knowledge_block}}
{{output_instructions}}

{{skills_block}}

## Verification Approach & Evidence

- Read each `## Done` case below and inspect the actual implementation in `{{worktree}}`. Use the configured `[runtime]` (`dev`, `url`, `e2e`) and `[requirements]` harness to design and execute clear, ordered verification steps against the real running system at the assigned revision.
- Save real screenshots of visual behavior at the required widths inside `{{artifacts_dir}}`. For CLI, HTTP, API, setup, and cleanup checks without UI, save real command output/logs inside `{{artifacts_dir}}`.
- Keep browser profiles, temporary project copies, and installed dependencies outside `{{artifacts_dir}}`. Record capture paths for the verification steps they support.
- Use a distinct fresh capture file for every passed or failed step, including retries. Explain failed and `not-reached` steps in `detail`, continue independent steps and cleanup, and disclose any mock or substitution used in `mock`. Keep secrets out of all captures and results.

## Cases

{{cases_block}}
