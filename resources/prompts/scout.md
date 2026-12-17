# Scout Brief — Task `{{task_id}}` · {{label}}

- **Role:** `scout` (`{{executor}}`)
- **Goal:** {{goal}}
- **Focus:** {{focus}}
- **Worktree:** `{{worktree}}` (branch `{{branch}}`)
{{knowledge_block}}

## Assignment

{{scout_prompt}}

## Rules

- Reconnaissance mode: inspect code, specs, and tests — you may run diagnostic commands or scripts, without modifying tracked repository files or creating Git commits.
- Cite concrete repo-relative file paths (`path` or `path:line`) for every factual claim.
- Surface real risks, edge cases, and existing conventions concisely.

{{output_instructions}}

---

{{role_guide}}
