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

## Verdict commands

- `runweld judge verdict pass {{task_id}} --report "..." --engine <name> --predicted pass|round`
- `runweld judge verdict round {{task_id}} --report "..." --note "text" <cause> [--question "..."]`
- `runweld judge verdict question {{task_id}} --report "..." --question "..."`
- `runweld judge verdict evidence-owed {{task_id}} --owed reviewer|verify --report "..."`

---

{{role_guide}}
