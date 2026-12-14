---
name: build
description: Drive an approved plan through parallel build phases, verification, judge verdict, land, and human gate. Use once Stage 4 (`plan`) is approved.
---

# Build

Read shared `AGENTS.md`, [SESSIONS.md](../../references/SESSIONS.md), and [WORKFLOW-PATHS.md](../../references/WORKFLOW-PATHS.md).

`runweld plan approve` freezes `<task>/run.toml` and opens Stage 5 (`build`).

## Recommended autonomous path

Run the Runweld engine to drive `build -> review -> judge -> land` automatically until `human-gate`:

```sh
runweld run [TASK_ID]
```

Use `runweld ui` to monitor progress. Run copied commands in the terminal. The engine dispatches isolated `implementer`, `reviewer`, `verifier`, `judge`, and `lander` workers using the approved executors, runs configured checks, enforces territory boundaries, and pauses cleanly for human decisions.

## Stage commands (manual / inspection)

Inspect current status and next due step with `runweld next [TASK_ID] [--details]` or `runweld task status [TASK_ID] --details`.

### Parallel phases

- Start a ready phase (dependencies met): `runweld build phase start <N> [TASK_ID]`
- Write implementer brief: `runweld build phase brief <N> [TASK_ID]`
- Record phase report (commits + phase checks): `runweld build phase report <N> [TASK_ID] --became "..." --commit <sha> --check "<cmd>" passed`
- Verify territory/cleanliness and close phase: `runweld build phase done <N> [TASK_ID]`
- Inspect path ownership or grant an extra path: `runweld build owner <path> [TASK_ID]` / `runweld build grant <N> <path> [TASK_ID]`
- Record a reversible implementation decision: `runweld build decision [TASK_ID] --from "<source>" --question "..." --answer "..." --why "..." --cost "..."`

### Review, Judge, and Human Gate

Once all phases close, open Stage 6 (`review`) with `runweld review start [TASK_ID]` (applies approved `spec.md` to `docs/spec/` and computes the cycle gate level). Follow [gate.md](references/gate.md), [judge.md](references/judge.md), [rounds.md](references/rounds.md), and [human-guide.md](references/human-guide.md).

- Record feedback notes: `runweld human-gate note add [TASK_ID] --text "..." --cause <cause>`
- Run a feedback round: `runweld build round start|brief|report|done [TASK_ID]`
- Publish and show the acceptance guide: `runweld human-gate page write|show [TASK_ID]`
- Record human acceptance (opens Stage 9 `finish`): `runweld human-gate accept [TASK_ID] --by "<Human>" --words "<approval>"`
