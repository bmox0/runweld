# Implementer Brief — Task `{{task_id}}` · Phase {{phase_n}}: {{phase_title}}

- **Role:** `implementer` (`{{executor}}`)
- **Worktree:** `{{worktree}}` (branch `{{branch}}`)
- **Territory:** {{territory}}
- **Grants:** {{grants}}
- **Spec file:** `{{spec_file}}`
- **Plan file:** `{{plan_file}}`
{{knowledge_block}}
- **Phase checks:** {{phase_checks}}
- Run and report real local check command(s) covering your territory (you may adapt suggested commands or use project candidates; do not target an unwaited sibling phase's territory).
{{output_instructions}}

{{skills_block}}

## Blocking & territory grants

- Use `status: "blocked"` with `reason: "question"` **ONLY** for genuine **product ambiguity** that the spec and plan do not settle — never for routine engineering, refactoring, or test mechanics (make a sound engineering choice and record it in `decisions`).
- When a fix or implementation legitimately needs to edit an existing test, fixture, or shared helper outside your listed territory, return `status: "blocked"` with `reason: "needs_grant"` and the exact repo-relative `paths` list.

{{note_block}}

---

{{role_guide}}
