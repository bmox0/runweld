---
name: spec
description: "Stage 3 (OpenSpec): define what changes and why in `<task>/spec.md` before planning, or read existing product rules in `docs/spec/`."
---

# Spec

The project's lasting product rules live in `docs/spec/`, one file per area, each rule with its reason and scenarios. `runweld spec` checks and applies them from `<task>/spec.md`; the grammar is in [`FORMAT.md`](references/FORMAT.md). A rule is changed through `runweld spec`, never by hand.

## Reading the rules

- `runweld spec list` — list every area and rule in `docs/spec/`.
- `runweld spec show <area#rule>` — show one rule with its reason, scenarios and archive history.

## Stage 3: spec before plan

In Runweld v8, `spec` is Stage 3 (after discovery, before `plan`): `<task>/spec.md` defines **what & why**, while `<task>/plan.md` defines **how**.

1. **Read existing rules**: run `runweld spec list`, then `runweld spec show <area#rule>` or read touched area files in `docs/spec/`. Identify which rules this task keeps, changes or adds.
2. **Initialize `<task>/spec.md`**: run `runweld spec start [TASK_ID]` to create the draft in the [task directory](../../references/WORKFLOW-PATHS.md), written in the project's language ([environment-contract.md](../plan/references/environment-contract.md)).
3. **Author the delta**: decide the area, rule ID, `+`, `~` or `-`, and wording; ask the human only what discovery did not settle — what must stay true and why. Rules about code structure belong in ADRs, not `docs/spec/`. Every added rule cites a Done item; every changed or removed rule states its reason. Use `none` when no product rule changes.
4. **Validate**: run `runweld spec check [TASK_ID]`, fix every finding, and rerun until it passes.
5. **Approve**: present `<task>/spec.md` to the human and record explicit consent:
   `runweld spec approve [TASK_ID] --by "<Human>" --words "<approval>"` (or `--none --reason "<why>"`). Approval opens Stage 4 (`plan`).
6. **Apply**: during Stage 6 (`review`), `runweld review start` (or `runweld spec apply [TASK_ID]`) writes the approved delta to `docs/spec/` and commits it on the task branch.
