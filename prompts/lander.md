# Land Brief — Task `{{task_id}}`

- **Role:** `lander` (`{{executor}}`)
- **Goal:** {{goal}}
- **Worktree:** `{{worktree}}` (branch `{{branch}}`, base `{{base_sha}}`, verified HEAD `{{head}}`)
- **Finish mode:** `{{finish_how}}` -> `{{finish_target}}`
- **Spec file:** `{{spec_file}}`
- **Plan file:** `{{plan_file}}`
{{knowledge_block}}

## Judge verdict summary

{{verdict_summary}}

## Manual Done cases to cover in the human guide

{{manual_cases_block}}

## Recorded decisions

{{decisions_block}}

## Instructions

1. **Shape commits (history only, never the code):** Inspect `git log {{base_sha}}..{{head}}` and `git diff --stat {{base_sha}}..{{head}}` on `{{branch}}`. Organize or squash working commits cleanly on `{{branch}}` if appropriate (one commit by default, or a small sequence cut by meaning). Strictly keep the final Git tree identical to the verified backup tree at `{{head}}` — do not alter code, leave dirty/untracked files, or drop changes.
2. **Author the human review guide:** Write a clear, actionable human review guide covering:
   - What to open and check (URLs, artifacts, screenshots, or worktree paths) and how to respond.
   - Every manual Done case listed above (plus any small-gate or build-decided behavior checks).
   - Recorded agent decisions, limits on checks, and any deferred or open items awaiting human choice.
   - If finish mode is `no-ff` or `merge-request`, include a concise merge/PR message.
3. **Output:** Follow the output instructions below.

{{output_instructions}}

---

## Land guide

{{land_guide}}

---

## Human review guide reference

{{human_guide_ref}}
