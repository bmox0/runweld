# Judge Brief — Task `{{task_id}}` · Cycle {{cycle_id}}

- **Role:** `judge` (`{{executor}}`)
- **Worktree:** `{{worktree}}` (branch `{{branch}}`, HEAD `{{head}}`)
- **Gate level:** {{gate_level}}
- **Spec file:** `{{spec_file}}`
- **Plan file:** `{{plan_file}}`
{{knowledge_block}}
{{question_answer_block}}
{{note_block}}

## Open items requiring decision

{{items_block}}

## Verdict policy

- Open `defect` and `convention` findings (explicit written project rule violations) are **blocking** — NEVER wave them through as "non-blocking" or pass while they remain unresolved. Order a fix round whenever an open `defect` or `convention` remains unfixed.
- Only `observation` items are non-blocking.

{{output_instructions}}

---

{{role_guide}}
