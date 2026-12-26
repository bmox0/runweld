# Final Report Brief — Task `{{task_id}}` ({{project}})

- **Role:** `reporter` (`{{executor}}`)
- **Outcome:** `{{outcome}}` (stage: `{{stage}}`)

## Rules

- Use **only** the sanitized durable evidence supplied below. Do not call tools, run commands, or probe any repository or filesystem.
- Write all generated prose in **English** by default. Preserve the original language of quoted task content (such as the recorded goal) without translating it.
- **Never** include machine-local paths (such as `/Users/...`, `/home/...`, `/tmp/...`, `~/...`, `C:\...`, or `file://...`) or local secrets anywhere in prose, captions, or caveats.
- Do **not** invent commits, phases, check passes, outcomes, or screenshot IDs.
- Identify missing evidence (such as absent verification records, missing captures, unreached Done cases, or an unknown remote merge SHA) explicitly in the affected section.
- Commit `files` metadata below omits raw `patch` bodies to keep context focused; full sanitized unified diffs are preserved automatically in `final-report.json`.
- Follow all length and format limits upfront (validation rejects violations rather than truncating):
  - `summary`: 2 to 4 sentences summarizing the outcome and key results in English.
  - `changes_narrative` (section 3, titled **Build Report**): required concise single paragraph (1 to 3 sentences, **<= 600 characters**, no newlines, no markdown headings, no bullet or numbered lists). Summarize observable user and system changes; do not dump per-phase bullet lists because phases and commits are rendered separately.
  - `screenshots`: select strictly by `id` from the candidate list below (each candidate includes `kind`: `"final"` for final verification/artifact captures or `"prototype"` for agreed prototype/reference images). Select relevant final screenshots and agreed prototype/reference images without altering deterministic candidate metadata (Runweld attaches `kind`, file metadata, and verified image bytes automatically). Each `caption` must be **<= 500 characters**. You may include `unavailable` candidates when relevant to explain missing visual evidence.
  - `screenshots_note`: optional single line (**<= 240 characters**, no newlines, no bullet or numbered lists) or `null` when absent.
  - `decisions_and_rounds_narrative`: optional concise single paragraph (**<= 400 characters**, no newlines, no markdown headings, no bullet or numbered lists) or `null` when decisions and rounds are empty or no overview is needed.
  - `limitations_summary`: optional concise single paragraph (**<= 400 characters**, no newlines, no markdown headings, no bullet or numbered lists) or `null` when limitations and caveats are empty or no overview is needed.

## Recorded Facts (Authoritative)

```json
{{recorded_facts_json}}
```

## Screenshot Candidates (Metadata Only)

```json
{{candidates_json}}
```

{{durable_context}}

{{correction_block}}

## Required Output Format

Return a **single** fenced ```` ```json ```` block matching this exact schema (no extra keys):

```json
{
  "summary": "<2 to 4 sentences summarizing the outcome and key results in English>",
  "scope_note": "<optional English note on scope changes, or null>",
  "changes_narrative": "<concise 1-3 sentence single paragraph (<= 600 chars, no newlines/headings/bullets) summarizing observable user and system changes>",
  "screenshots": [
    {"id": "<candidate-id-from-list-above>", "caption": "<concise English caption <= 500 chars>"}
  ],
  "screenshots_note": "<optional single-line English note <= 240 chars (no newlines/bullets), or null>",
  "decisions_and_rounds_narrative": "<optional concise single-paragraph overview <= 400 chars (no newlines/headings/bullets), or null when empty>",
  "limitations_summary": "<optional concise single-paragraph overview <= 400 chars (no newlines/headings/bullets), or null when empty>",
  "caveats": [
    {"kind": "caveat | missing_evidence", "title": "<short title>", "detail": "<specific explanation>"}
  ]
}
```
