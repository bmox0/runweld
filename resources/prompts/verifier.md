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
- **Visual design verification (opt-in only):** when `## Done` includes visual requirements or agreed prototype/reference artifacts are listed above, confirm required data and the target UI state are populated before capturing, align comparable capture conditions (viewport, theme, scale, system insets, scroll position, and animation moment — re-capturing on mismatch and never passing missing-data or incomparable frames), compare against the agreed reference version (allowing minor pixel tolerance so identical-outcome refactors pass), and record the step's `comparison` object (`reference`, `data_confirmed`, `conditions_comparable`, optional `conditions`/`differences`, and `verdict`: `match | reference_update | accepted_deviation | regression | not_comparable | missing_data`). Visual match alone never satisfies non-visual E2E criteria, and non-visual tasks add no visual checks or `comparison` objects.

## Cases

{{cases_block}}
