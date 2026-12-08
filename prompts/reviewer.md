# Reviewer Brief — Task `{{task_id}}` · {{assignment}}

- **Role:** `reviewer` ({{tier}}: `{{executor}}`)
- **Worktree:** `{{worktree}}` (branch `{{branch}}`)
- **Range:** `{{commit_range}}`
- **Spec file:** `{{spec_file}}`
- **Plan file:** `{{plan_file}}`
{{knowledge_block}}
- **Record finding:** `runweld review finding {{task_id}} --assignment {{assignment}} --range {{commit_range}} --kind defect|convention|observation --where FILE:LINE --text "..."`
- **Complete review:** `runweld review complete {{task_id}} --assignment {{assignment}} --range {{commit_range}}`

---

{{role_guide}}
