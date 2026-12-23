# Judge Brief — Task `{{task_id}}` · Cycle {{cycle_id}}

- **Role:** `judge` (`{{executor}}`)
- **Worktree:** `{{worktree}}` (branch `{{branch}}`, HEAD `{{head}}`)
- **Spec file:** `{{spec_file}}`
- **Plan file:** `{{plan_file}}`
{{knowledge_block}}
{{question_answer_block}}
{{note_block}}

## Open items requiring decision

{{items_block}}

## Verdict policy

- Open `defect` and `convention` findings (explicit written project rule violations) are **blocking** — NEVER wave them through as "non-blocking" or pass while they remain unresolved. Order a fix round whenever an open `defect` or `convention` remains unfixed.
- Only `observation` items are non-blocking. Evaluate the shared current-revision check outcomes and ordered step receipts, including failures and unavailable interactions. Require fresh passing evidence for every required step.
- Treat reviewer `coverage` items marked `deferred_to_verifier`, `deferred_to_human`, `unverified`, or `missing` as NOT verified by the reviewer; require Verifier step evidence (or explicit human check at Human Gate) and never let `missing` requirements pass unresolved.
- Map every observable behavior change in the diff to a real existing `plan.md` / `spec.md` reference in `changes[]` (`Phase N` / `P<N>`, `Done #N` / `Case #N`, `area#rule`, `Round N`, `Note #N`, or `Decision <ID>`, required non-empty on `pass`). Any unmapped change (`plan_ref: null`, `unplanned_ok: false`) blocks `pass`; only set `unplanned_ok: true` with a clear `why` for strictly necessary benign incidental adjustments (surfaced at human review).
- On `pass`, set `retro: "yes"` with a concise 1-line `retro_reason` only when the task revealed a lasting lesson (e.g., missed regression caught late, repeated fix/round pattern, verification data gap, or project/factory gotcha worth preventing); set `retro: "no"` for clean, routine tasks with no lasting lesson.

{{output_instructions}}

---

{{role_guide}}
