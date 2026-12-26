---
name: plan
description: Write the plan (and optional product rule changes in `spec.md`) a change is built from — one screen, phases with territories and a graph, how it is checked, what done looks like. Use after discovery/prototype before any code is written.
---

# Plan

Read shared `AGENTS.md` and the executor contract:
[SESSIONS.md](../../references/SESSIONS.md).

Planning uses the `planner` executor; focused exploration uses `scout`. This session plans and never edits repository code.

[Enter or resume the task](../../references/WORKFLOW-PATHS.md) before planning.
Read the saved discovery, worktree, branch and registered
base with `runweld next`. Choose conditional references from the commands below.

Stage 3 (`plan`) produces `<task>/plan.md` (about 1000 words), `<task>/summary.md`,
and optional `<task>/spec.md` when lasting product rules change (otherwise write `none`
or omit `spec.md`). The plan holds only what an implementer cannot decide alone:
the technical decisions with a reason each, the interfaces where two phases
meet, what is out, how it is checked. Implementers explore the code; omit
mechanisms and file lists beyond territories.

Its Result is a finished feature.
Work that does not fit one plan becomes an epic only on the human's word:
propose it with the reason, and the human decides (`runweld help guide epic`).

## Before writing

- Discovery (`clarify` or `clarify bug`, and `prototype` if needed) is complete.
  If a prototype was skipped or not yet offered during Stage 2, flag it before
  committing to a risky design (`runweld prototype guide`).
- Inspect the affected codebase paths, interfaces, relevant guides, and
  `runweld spec list` areas before splitting work into phases.
- Inspect `<task>/run.toml` (`runweld task config show`, `runweld task config check`; see `runweld help guide run-file`) before approval: keep mandatory/full checks, configure task-needed `[requirements]`/`[runtime]`, optional `[checks.phases]` hints, and Build+Review `[[skills]]` only (no discovery/prototype-only skills). Keep secrets out of drafts and artifacts.
- Write `<task>/spec.md` and `<task>/plan.md` in the project's document language from
  [environment-contract.md](references/environment-contract.md). Use the original
  conversation language for human messages and the gate guide, per
  [SESSIONS.md](../../references/SESSIONS.md).

## The file

Initialize `<task>/plan.md` with `runweld plan start` (and `<task>/spec.md` with `runweld spec start` when product rules change).
A worked example: [example.md](references/example.md). Follow the [run contract](../run-file/references/run-contract.md) to configure task checks, requirements, and the verification harness.

```markdown
# Plan: <what the human gets, in a few words>

Clarify: done
Prototype: <path, the chosen variant> | none

## Result

<One sentence on the problem, then two or three lines: what the human can do when this plan is done.>

## Approach

<A short paragraph: how it is solved and how the parts fit together.>

- <A decision the implementer cannot make alone> — <why, in one line>

## Out of scope

- <…>

## Phases

### Phase <n>: <task>

<What to build and why; interfaces shared with other phases; what becomes true when it is done.>
Territory: <comma-separated directories or files this phase changes>
Waits: <phases> | none

## Checks

- Every phase: <the project's commands>, on its own territory while other phases run.
- After all phases: <the full commands>; a review against the project's rules;
  e2e through <browser | simulator | curl | CLI>, <where it runs>, at <each
  width: the prototype's and the human's real screen>.

## Done

1. <do this> → <see that>
2. <do this> → <see that> — you check
```

Record `Clarify: done` after native or reactive discovery, or after Planner verifies imported feature intent.
Do not duplicate `## Spec` inside `plan.md` — product rules live in `<task>/spec.md`
(checked via `runweld spec check`, formatted per [FORMAT.md](../spec/references/FORMAT.md))
and are applied automatically when Stage 5 (`review`) opens.

## Phases and the graph

- 2–5 phases, each a task for a capable engineer. The first one gives
  something to look at.
- Phases whose territories overlap never run side by side: one waits for the
  other via `Waits: <n>`. An interface is written out only where two phases meet.
- A bug: Phase 1 starts from the red test that reproduces it. A refactor, or an
  improvement with tests: Phase 1 pins today's behaviour with tests.
- Under an epic, an `Epic: <path> · row <n>` line appears at the top of the plan;
  the epic's decisions are not repeated.

## Handing it over

Before showing it:

- **The spec.** If product rules change, write `<task>/spec.md` and verify it passes
  `runweld spec check`; otherwise write `none` or omit it.
- **Short title.** Refine the single-line task title (<=100 chars) with `runweld task title [TASK_ID] --title "..."` without altering `goal`.
- **What e2e cannot do.** `## Done` defines observable behavior and `[runtime]` + `[requirements]` define the harness; `verifier` authors ordered steps in Review. Visual checks against an agreed prototype/reference are opt-in in `## Done` (allowing minor pixel tolerance) and `[runtime]`/`[requirements]`; non-visual tasks add none. Phase checks stay scoped to isolated territory (no full-system startup or full E2E per phase). Mark look-only cases `— you check`. Resolve missing automation before approval.

Run `runweld plan compile` until validation passes; compilation validates `<task>/spec.md`
and updates task state without recording consent.
Write `<task>/summary.md` in the conversation language (≤350 words).
Follow [the worked summary](references/resume.example.md), preserving its six
sections in order. Number translated headings (`## 4. Проверки`); write a
brief answer under each. Link the plan, spec and `run.toml` at the top. Review
includes the recorded prototype or bug cause, red command and evidence. Attach
available screenshots. On reapproval, explain the diff. Under Your approval,
give the finish method, target and executors and ask for one decision.

Under Checks, list full/required commands, optional phase hints, runtime setup, task-scoped E2E requirements, and selected `[[skills]]` (if any). Under Your approval, give provider, exact model, and effort for each assignment (including Reviewer Full/Delta and role exceptions), grouping identical roles and showing changed settings.

Present the saved summary, `execution_summary`, and baseline status from `runweld plan review --json`. Baseline runs task-scoped smoke readiness on clean `base` (`setup`, `full ∪ required`, and for tasks with automated `## Done` cases, task-selected `[requirements]` and `[runtime]`/`e2e` smoke readiness) via `runweld plan baseline run` / `accept` before Iron Gate #1 opens. Link the task files and attach evidence. Record the human's unchanged words:
`runweld plan approve [TASK_ID] --revision <revision> --by <name> --words "<unchanged approval>"`.
The approver is the acceptor unless delegated via `--acceptor <name> --authority "<unchanged grant>"`.
Material edits to `spec.md`, `plan.md`, `summary.md`, or `run.toml` require re-review and approval (recompile plan edits with `runweld plan compile`).

`runweld plan approve` (Iron Gate #1) atomically approves `spec.md` and `plan.md`, freezes `run.toml`, and opens Stage 4 (`build`).
Start execution with `runweld run [TASK_ID] --detach`, or approve and start together with `runweld approve [TASK_ID] --revision <revision> --by <name> --words "<approval>" --detach`. Inspect progress with `runweld next` or `runweld ui`. See [SESSIONS.md](../../references/SESSIONS.md).
