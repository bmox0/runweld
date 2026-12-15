# Verify Brief — Task `{{task_id}}` · Cycle {{cycle_id}}

- **Role:** `verifier` (`{{executor}}`)
- **Worktree:** `{{worktree}}` (HEAD `{{head}}`)
- **Artifacts directory:** `{{artifacts_dir}}`
{{knowledge_block}}
{{output_instructions}}

## Evidence & Screenshots

- For every UI, visual, or browser-driven Done case, you MUST save a real screenshot (`.png`) inside `{{artifacts_dir}}` (e.g. `case-<N>.png`) and report its path as the capture. DOM text alone is NOT acceptable for visual checks.
- For CLI, HTTP, or API Done cases, save the command output log under `{{artifacts_dir}}` (e.g. `case-<N>.log`) and report its path as the capture.

## Cases

{{cases_block}}
