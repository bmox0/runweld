# Implementer Brief — Task `{{task_id}}` · Phase {{phase_n}}: {{phase_title}}

- **Role:** `implementer` (`{{executor}}`)
- **Worktree:** `{{worktree}}` (branch `{{branch}}`)
- **Territory:** {{territory}}
- **Grants:** {{grants}}
- **Spec file:** `{{spec_file}}`
- **Plan file:** `{{plan_file}}`
{{knowledge_block}}
- **Phase checks:** {{phase_checks}}
{{output_instructions}}

## Blocking & territory grants

- Use `status: "blocked"` with `reason: "question"` **ONLY** for genuine **product ambiguity** that the spec and plan do not settle — never for routine engineering, refactoring, or test mechanics (make a sound engineering choice and record it in `decisions`).
- When a fix or implementation legitimately needs to edit an existing test, fixture, or shared helper outside your listed territory, return `status: "blocked"` with `reason: "needs_grant"` and the exact repo-relative `paths` list so the Engine can safely auto-grant non-conflicting paths and retry without interrupting the human.

{{note_block}}

---

{{role_guide}}
