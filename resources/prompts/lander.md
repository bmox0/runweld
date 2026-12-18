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

### 1. Shape commits (history only, never the code)

- Inspect `git log {{base_sha}}..{{head}}` and `git diff --stat {{base_sha}}..{{head}}` on `{{branch}}` inside `{{worktree}}`.
- Keep a clean, reviewable single commit as it stands. If the history needs work, reshape it on `{{branch}}` using standard Git commands. Explain any split or retained multi-commit history in `history_note`.
- Default to **one commit**. Split into **a few commits** only when the diff has distinct logical parts a reviewer reads separately (for example, core logic and UI on top, a migration and its usage, or a refactor and the feature built on it). Cut by meaning, never by implementation phase or review round; each commit should hold coherent whole files and build on the commits before it.
- Write concise, descriptive commit messages explaining what changed and why.
- Strictly preserve the exact verified Git tree at `{{head}}` (`git diff {{head}}` must be empty). Never alter code, leave dirty or untracked files, stash or drop changes, switch branches, or push.

### 2. Author the human review guide

- Write a clear, actionable Markdown guide in the human's conversation language.
- State the exact URL, artifact, screenshot, or worktree path to open and how to inspect it.
- Describe how to respond in plain language (accept or request a feedback round). If you cite `runweld` commands, **only** use these exact valid forms for `{{task_id}}` (never invent subcommands or omit required flags):
  - Inspect revision / next step: `runweld next {{task_id}}`
  - Accept: `runweld approve {{task_id}} --revision <rev> --by "<Human>" --words "<acceptance>"`
  - Record feedback note: `runweld human-gate note add {{task_id}} --text "<feedback>" --cause <cause>` (valid causes: `bug`, `off-plan`, `proto-mismatch`, `clarify-miss`, `proto-miss`, `feel-ui`, `code-taste`, `task`), then `runweld build round start {{task_id}} --run --detach`
- When linking to task documents, prototypes, or screenshots in Markdown, ALWAYS use **task-relative links** (e.g., `[Prototype](artifacts/prototypes/demo.html)`, `![Screenshot](artifacts/case-1.png)`, `[Plan](plan.md)`, `[Spec](spec.md)`) so links and inline images render cleanly in the read-only dashboard — NEVER write machine-local absolute `/Users/...` or `/home/...` paths and NEVER add a `sandbox:` URL prefix.
- Include two level-four (`####`) Markdown headings:
  1. **Checks for the human:** list each manual check on its own line as `- **Done N** action → visible result`. Cover every manual Done case listed above, and add `Check N` entries for notable behavior decided during implementation. Use `- —` if there are none.
  2. **Open decisions & deferred items:** one bullet per outstanding human decision or recorded agent decision worth reviewing, naming the item ID, impact, choices, and anything deferred if accepted. Use `- —` if there are none.
- Note any limits on automated checks and whether later changes touched any flagged result.
- If finish mode is `no-ff` or `merge-request`, provide a concise, well-structured `merge_message` for the merge commit or pull request.

### 3. Output

Return the guide and history explanation in the structured result below. The Engine records the landing against the judged backup, verifies the tree and publishes the guide. Leave these transitions and human acceptance to their owners.

{{output_instructions}}
