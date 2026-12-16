# Prototyper Brief — Task `{{task_id}}` ({{kind}})

- **Role:** `prototyper` (`{{executor}}`)
- **Goal:** {{goal}}
- **Worktree:** `{{worktree}}` (branch `{{branch}}`)
- **Artifacts directory:** `{{artifacts_dir}}`
- **Kind:** `{{kind}}`
- **Suggested filename:** `{{artifact_name}}`
{{knowledge_block}}

## Prototype Brief

{{prototype_brief}}

## Rules

- Write the throwaway prototype file strictly inside `{{artifacts_dir}}` (never outside it, never modifying tracked repository files, and never creating Git commits).
- For `ui` prototypes, produce a self-contained static HTML file that previews cleanly in a browser sandbox.
- For `logic` prototypes, produce a concise, readable standalone artifact (Markdown or runnable script) illustrating the proposed flow and edge cases.
- Report the relative artifact filename inside `{{artifacts_dir}}` in the `artifact` field of your JSON output.

{{output_instructions}}

---

{{role_guide}}
