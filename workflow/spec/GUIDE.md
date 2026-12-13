---
name: spec
description: "Stage 3 (OpenSpec): define what changes and why in `<task>/spec.md` before planning, or inspect existing product rules in `docs/spec/`."
---

# Spec

Lasting product rules live in `docs/spec/` (one area file per domain), each rule with its rationale and verifiable scenarios. `<task>/spec.md` defines **what & why** in Stage 3 before Stage 4 (`plan`) defines **how**. Full syntax is in [FORMAT.md](references/FORMAT.md).

## Reading existing rules

- `runweld spec list` — list every rule in `docs/spec/`.
- `runweld spec show <area#rule>` — show a rule, its rationale, scenarios, and archive history.

## Authoring and approving Stage 3 (`spec`)

1. **Inspect current rules:** check `docs/spec/` with `runweld spec list` and `runweld spec show <area#rule>` to identify rules kept, added (`+`), changed (`~`), or removed (`-`).
2. **Draft `<task>/spec.md`:** run `runweld spec start [TASK_ID]` (done automatically in `runweld session`) and write `<task>/spec.md` in the project's language ([environment-contract.md](../plan/references/environment-contract.md)).
   - Every `+ area#rule` entry requires `Why:`, body lines, and at least one verifiable `Done:` scenario (plus `About:` when introducing a new area).
   - Every `~` or `-` entry requires `Why:`.
   - Write `none` under `## Spec` when no lasting product rules change.
   - Put code structure choices in ADRs, not `docs/spec/`.
3. **Validate:** run `runweld spec check [TASK_ID]` (run automatically by `runweld session`) until validation passes.
4. **Approve:** present `<task>/spec.md` to the human for explicit approval via `runweld approve [TASK_ID]`, `runweld ui`, or `runweld spec approve [TASK_ID] --by "<Human>" --words "<approval>"` (or `--none --reason "<why>"`). Approval opens Stage 4 (`plan`).
5. **Apply:** when Stage 6 (`review`) opens, `runweld review start` applies the approved delta to `docs/spec/` and commits it on the task branch.
