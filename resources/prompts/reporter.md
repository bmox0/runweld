# Final Report Brief — Task `{{task_id}}` ({{project}})

- **Role:** `reporter` (`{{executor}}`)
- **Outcome:** `{{outcome}}` (stage: `{{stage}}`)

## Rules

- Use **only** the sanitized durable evidence supplied below. Do not call tools, run commands, or probe any repository or filesystem.
- Write all generated prose in **English** by default. Preserve the original language of quoted task content (such as the recorded goal) without translating it.
- **Never** include machine-local paths (such as `/Users/...`, `/home/...`, `/tmp/...`, `~/...`, `C:\...`, or `file://...`) anywhere in prose, captions, or caveats.
- Do **not** invent commits, phases, check passes, outcomes, or screenshot IDs. Runweld owns all recorded facts and image bytes.
- Identify missing evidence (such as absent verification records, missing captures, unreached Done cases, or an unknown remote merge SHA) explicitly in the affected section.
- Select screenshots strictly by `id` from the candidate list below. Each caption must be at most 500 characters. You may include `unavailable` candidates when relevant to explain missing visual evidence.
- Runweld mediates a read-only `runweld finish report check {{task_id}} --stdin` self-check on the assembled draft and independently revalidates before publication.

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
  "changes_narrative": "<English narrative of observable user and system changes alongside recorded phases and commits, or explicit note if none>",
  "screenshots": [
    {"id": "<candidate-id-from-list-above>", "caption": "<concise English caption <= 500 chars>"}
  ],
  "screenshots_note": "<optional English note when screenshots are absent or incomplete, or null>",
  "decisions_and_rounds_narrative": "<English narrative of key decisions and follow-up rounds, or explicit note if none>",
  "limitations_summary": "<English summary of unreached cases, deferred items, missing evidence, and caveats, or explicit statement that there are none>",
  "caveats": [
    {"kind": "caveat | missing_evidence", "title": "<short title>", "detail": "<specific explanation>"}
  ]
}
```
