---
name: spec
description: "OpenSpec helper: define lasting product rule changes (`what & why`) in `<task>/spec.md` during Stage 3 (`plan`), or inspect existing product rules in `docs/spec/`."
---

# Spec

Lasting product rules live in `docs/spec/` (one file per domain): each rule states an observable guarantee, why it exists, and verifiable `Done:` scenarios. `<task>/spec.md` defines **what & why** alongside `<task>/plan.md` (**how**) in Stage 3 (`plan`), approved atomically at Iron Gate #1. Boundaries and syntax live in [FORMAT.md](references/FORMAT.md).

## Reading existing rules

- `runweld spec list` — list every rule in `docs/spec/`.
- `runweld spec show <area#rule>` — show a rule, its rationale, scenarios, and Git history.

## Authoring and validating `<task>/spec.md`

Unified `runweld approve` or `runweld skip` starts unified `plan` drafting through the daemon and local `hc` after prototype selection, prototype skip, or confirmed bug reproduction. Add `--detach` to return after launch or `--no-auto` to defer drafting until `runweld run [TASK_ID]`.

1. **Inspect current rules:** run `runweld spec list` and `runweld spec show <area#rule>` to identify rules kept, added (`+`), changed (`~`), or removed (`-`).
2. **Draft `<task>/spec.md`:** run `runweld spec start [TASK_ID]` (allowed in `clarify`, `prototype`, or `plan`) and write `<task>/spec.md` in the project's language ([environment-contract.md](../plan/references/environment-contract.md)).
   - State observable contracts and why each rule exists; put code mechanics in code and architecture choices in ADRs.
   - Every `+ area#rule` entry requires `Why:`, body lines, and at least one verifiable `Done:` scenario (plus `About:` for a new area).
   - Every `~` or `-` entry requires `Why:`.
   - Write `none` under `## Spec` (or omit `<task>/spec.md`) when no lasting product rules change.
3. **Validate:** run `runweld spec check [TASK_ID]`. `plan compile`, `plan review`, and `plan approve` also validate `<task>/spec.md` automatically.
4. **Approve at Iron Gate #1:** inspect `<task>/spec.md`, `plan.md`, and `summary.md` (in your terminal or `runweld ui`), then approve once with `runweld approve [TASK_ID] --revision <rev> --by "<Human>" --words "<approval>" --detach` (or `runweld plan approve`). Approval atomically approves `spec.md`, freezes `run.toml`, and opens Stage 4 (`build`).
5. **Apply:** when Stage 5 (`review`) opens, `runweld review start` applies the approved delta to `docs/spec/` and commits it on the task branch.
