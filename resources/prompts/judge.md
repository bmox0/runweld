# Judge Brief — Task `{{task_id}}` · Cycle {{cycle_id}}

- **Role:** `judge` (`{{executor}}`)
- **Worktree:** `{{worktree}}` (branch `{{branch}}`, HEAD `{{head}}`)
- **Spec file:** `{{spec_file}}`
- **Plan file:** `{{plan_file}}`
{{knowledge_block}}
{{question_answer_block}}
{{note_block}}

{{skills_block}}

## Open items requiring decision

{{items_block}}

## Verdict policy

- Open `critical` and `major` findings (and mandatory check or verify failures) are **blocking** — NEVER wave them through or `pass` while they remain unresolved.
- Open `minor` findings (including `unjudged`) require an explicit decision: fix (`round`) or explicitly defer (`let-through`) with recorded risk surfaced in the guide and report. Only `improvement` items (`observation`) are non-blocking.
- When same-area churn or repeated defect recurrence is flagged, stop blind local patching: choose `evidence-owed` (`owed: "reviewer"`, `reviewer_scope: "full"`) to force a Full review from task base, a root-cause `round` with adjacent-case guidance, or `question` to escalate a revised approach to the human owner (required once a blocking defect recurs after repeated failed fixes).
- Expose clear justification for every open finding (fix, defer with risk, escalate, or full re-review). Evaluate shared current-revision check outcomes and ordered step receipts; require fresh passing evidence for every required step.
- Treat reviewer `coverage` items marked `deferred_to_verifier`, `deferred_to_human`, `unverified`, or `missing` as NOT verified by the reviewer; require Verifier step evidence (or explicit human check at Human Gate) and never let `missing` requirements pass unresolved.
- When agreed prototype/reference artifacts or step `comparison` receipts are present, inspect both the actual captures and the agreed reference/prototype images directly. Treat `regression`, `not_comparable`, or `missing_data` (or unconfirmed data / incomparable conditions) as unresolved verification failures and route discrepancies through standard `round` (for implementation fixes) or `evidence-owed` (`owed: "verify"` for missing or incomparable captures), escalating to `question` only on genuine product/design ambiguity or round limits.
- Map every observable behavior change in the diff to a real existing `plan.md` / `spec.md` reference in `changes[]` (`Phase N` / `P<N>`, `Done #N` / `Case #N`, `area#rule`, `Round N`, `Note #N`, or `Decision <ID>`, required non-empty on `pass`). Any unmapped change (`plan_ref: null`, `unplanned_ok: false`) blocks `pass`; only set `unplanned_ok: true` with a clear `why` for strictly necessary benign incidental adjustments (surfaced at human review).
- On `pass`, set `retro: "yes"` with a concise 1-line `retro_reason` only when the task revealed a lasting lesson (e.g., missed regression caught late, repeated fix/round pattern, verification data gap, or project/factory gotcha worth preventing); set `retro: "no"` for clean, routine tasks with no lasting lesson.

{{output_instructions}}

---

{{role_guide}}
