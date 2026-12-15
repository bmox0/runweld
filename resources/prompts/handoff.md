# Handoff Synthesis — Task `{{task_id}}` (`{{project}}`)

- **Goal:** {{goal}}
- **Transition:** `{{from_stage}}` -> `{{to_stage}}`
- **Repository / Worktree:** `{{worktree}}`
- **Task directory:** `{{task_dir}}`
{{knowledge_block}}

## Instructions

- You are generating a clean, durable handoff document (`handoff.md`) so the next context starts fresh without losing decisions or rejected alternatives.
- **Read-only:** do NOT edit repository files or create commits.
- Preserve everything still relevant from the existing handoff below and incorporate all new decisions (with rationale), **rejected options and why**, settled terms, out-of-scope constraints, open items / next stage entry, and concrete `path:line` receipts from the conversation below.
- Never omit or assert uncertain facts — mark them explicitly as uncertain. Include no secrets.
- Write from what this conversation holds without extra repository exploration or asking follow-up questions; synthesize the complete handoff directly into the required structured output.

{{existing_handoff}}

{{conversation_history}}

{{output_instructions}}
