---
name: plan
description: Write the plan a change is built from — one screen, phases with territories and a graph, how it is checked, what done looks like. Use after Stage 3 (`spec`) approval, before any code is written.
---

# Plan

Read shared `AGENTS.md` and the executor contract:
[SESSIONS.md](../../references/SESSIONS.md).

Planning uses primary; research helpers use secondary. This session plans and never edits code.

[Enter or resume the task](../../references/WORKFLOW-PATHS.md) before planning.
Read the saved discovery, approved `spec.md`, worktree, branch and registered
base with `runweld next`. Choose conditional references from the commands below.

A plan is always a file (`<task>/plan.md`), about 1000 words. Product rules
(*what & why*) were already approved in Stage 3 (`spec.md`); the plan defines
*how* to implement them. It holds only what an implementer cannot decide alone:
the technical decisions with a reason each, the interfaces where two phases
meet, what is out, how it is checked. Implementers explore the code; omit
mechanisms and file lists beyond territories.

Its Result is a finished feature.
Work that does not fit one plan becomes an epic only on the human's word:
propose it with the reason, and the human decides (`runweld help guide epic`).

## Before writing

- Discovery (`clarify` or `clarify bug`, and `prototype` if needed) is complete, and
  `<task>/spec.md` is approved in Stage 3 (`spec`). If a prototype was skipped
  or not yet offered during Stage 2, flag it before committing to a risky design
  (`runweld prototype guide`).
- Inspect the affected codebase paths, interfaces, relevant guides, and
  `runweld spec list` areas before splitting work into phases.
- Inspect the task's editable `<task>/run.toml` (`runweld task config show` and
  `runweld task config check`; see `runweld help guide run-file`) so checks,
  executors, profiles, and finish settings are ready before approval freezes them.
- Write the plan in the project's document language from
  [environment-contract.md](references/environment-contract.md). Use the original
  conversation language for human messages and the gate guide, per
  [SESSIONS.md](../../references/SESSIONS.md).

## The file

Initialize `<task>/plan.md` with `runweld plan start`.
A worked example: [example.md](references/example.md).

```markdown
# Plan: <what the human gets, in a few words>

Gate: <small | normal>
Clarify: <done | skipped>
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
- Gate: <small | normal> — <why, in one line>

## Done

1. <do this> → <see that>
2. <do this> → <see that> — you check
```

Record `Clarify: done` after clarify or `Clarify: skipped` when omitted.
Leave the field out when its history is unavailable.
Do not duplicate `## Spec` inside `plan.md` — product rules live in `<task>/spec.md`
(checked via `runweld spec check`, formatted per [FORMAT.md](../spec/references/FORMAT.md))
and are applied automatically when Stage 6 (`review`) opens.

## Phases and the graph

- 2–5 phases, each a task for a capable engineer. The first one gives
  something to look at.
- Phases whose territories overlap never run side by side: one waits for the
  other via `Waits: <n>`. An interface is written out only where two phases meet.
- A bug: Phase 1 starts from the red test that reproduces it. A refactor, or an
  improvement with tests: Phase 1 pins today's behaviour with tests.
- Under an epic, an `Epic: <path> · row <n>` line follows `Gate:`; the epic's
  decisions are not repeated.

## Handing it over

Before showing it:

- **The spec.** Confirm `<task>/spec.md` is approved (rerun `runweld spec check`
  if you verified against an updated base).
- **What e2e cannot do.** A Done use case e2e cannot reach with what `<task>/run.toml`
  gives (`[runtime]`, `[checks]`), or one judged by its look alone, is marked
  `— you check`: the human checks it at the human gate. What e2e needs goes into
  `<task>/run.toml` (`runweld task config check`); what the file lacks is `— you check`.
- **The gate level** follows [gate.md](../build/references/gate.md) and is set on
  the top-level `Gate: small | normal` line.

Run `runweld plan compile` until validation passes; compilation updates task state
without recording consent.
Write `<task>/summary.md` in the conversation language (≤350 words).
Follow [the worked summary](references/resume.example.md), preserving its six
sections in order. Number translated headings (`## 4. Проверки`); write a
brief answer under each. Link the plan, spec and `run.toml` at the top. Review
includes the recorded prototype or bug cause, red command and evidence. Attach
available screenshots. On reapproval, explain the diff. Under Your approval,
give the finish method, target and executors and ask for one decision.

Present the saved summary from `runweld plan review` in chat, link the task
files and attach the evidence. Record the human's unchanged words:
`runweld plan approve [TASK_ID] --revision <revision> --by <name> --words "<unchanged approval>"`.
The approver is the acceptor unless the human explicitly delegates. Record
that grant with `--acceptor <name> --authority "<unchanged grant>"`.
Material edits require human approval of the new revision. Recompile plan edits
with `runweld plan compile` before recording consent.

`runweld plan approve` freezes `<task>/run.toml` and immediately opens Stage 5
(`build`). Start execution with `runweld run [TASK_ID] --detach`. To approve
and start together, use `runweld approve [TASK_ID] --revision <revision> --by <name> --words "<approval>" --detach`
in the terminal in place of `plan approve`. Inspect progress with `runweld next` or `runweld ui`. See
[SESSIONS.md](../../references/SESSIONS.md).
