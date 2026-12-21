# Verify Brief — Task `{{task_id}}` · Cycle {{cycle_id}}

- **Role:** `verifier` (`{{executor}}`)
- **Worktree:** `{{worktree}}` (HEAD `{{head}}`)
- **Artifacts directory:** `{{artifacts_dir}}`
{{knowledge_block}}
{{output_instructions}}

## Evidence & Screenshots

- Follow the approved scenario and record every ordered step at the assigned revision. Save real screenshots of visual behavior at the required widths inside `{{artifacts_dir}}`. For setup and cleanup without UI, use command evidence.
- Keep browser profiles, temporary project copies, and installed dependencies outside `{{artifacts_dir}}`. Record capture paths for the verification steps they support.
- Use a distinct fresh capture for every passed or failed step, including retries. Save CLI, HTTP and API responses as logs. Explain failed and unavailable steps, continue independent steps and cleanup, and record any approved mock used. Keep secrets out of all results.

## Cases

{{cases_block}}
