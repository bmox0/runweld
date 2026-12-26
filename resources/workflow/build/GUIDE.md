---
name: build
description: Drive an approved plan through parallel build phases, verification, judge verdict, land, and human gate. Use once Stage 3 (`plan`) is approved.
---

# Build

Read shared `AGENTS.md`, [SESSIONS.md](../../references/SESSIONS.md), and [WORKFLOW-PATHS.md](../../references/WORKFLOW-PATHS.md).

`runweld plan approve` freezes `<task>/run.toml` and opens Stage 4 (`build`).

## Recommended autonomous path

Run the Runweld engine to drive `build -> review -> judge -> land` automatically until `human-gate`:

```sh
runweld run [TASK_ID]
```

Both foreground and detached runs require local herdr-core (`hc`). Clean runs auto-start an installed `hc`. To start it manually, run `hc server start` and `runweld tools check`. Unresolved running worker reservations fail closed if `hc` is stopped. Add `--detach` to return after a confirmed start, a queued receipt, or an immediate outcome. The daemon starts automatically and reconciles authorized runs even if the client disconnects. `runweld daemon stop` leaves live workers running. To stop only this task until explicit resumption, use `runweld stop [TASK_ID]`.

Use `runweld ui` to monitor progress. Run copied commands in the terminal. The engine dispatches isolated `implementer`, `reviewer`, `verifier`, `judge`, and `lander` workers using the approved executors, runs configured checks, enforces territory boundaries, and pauses cleanly for human decisions.

Each phase starts a separate session. A compatible grant or result correction can resume it. Sequential fixes and rounds can share a separate task session. Reviews and judgments start fresh and read-only.

## Interruptions

Inspect `runweld task status [TASK_ID] --details`, the worktree and the run and attempt logs. Check `runweld daemon status` for pending notifications. A saved result may still await application. For `needs_inspection` or an unverified attempt or lease, plain `run` and daemon restart leave the step blocked. After inspection, the operator can use `runweld run [TASK_ID] --clear-blocker` to resume eligible work. Approvals, live workers and round limits still apply.

Run relevant local checks covering each phase's isolated territory (using project candidates or suggested commands as appropriate) without starting the full system or running full visual frame sets or full E2E suites per phase. Before changing behavior, reproduce it with a failing test at the affected seam, then verify green and exercise the neighboring behavior relevant to this change. Run global checks, E2E, and opt-in visual design verification in integrated Review.

## Stage commands (manual / inspection)

Inspect current status and next due step with `runweld next [TASK_ID] [--details]` or `runweld task status [TASK_ID] --details`.

### Parallel phases

- Start a ready phase (dependencies met): `runweld build phase start <N> [TASK_ID]`
- Write implementer brief: `runweld build phase brief <N> [TASK_ID]`
- Record phase report (commits + local checks run for the phase's territory): `runweld build phase report <N> [TASK_ID] --became "..." --commit <sha> --check "<cmd>" passed`
- Verify territory/cleanliness and close phase: `runweld build phase done <N> [TASK_ID]`
- Inspect path ownership or grant an extra path: `runweld build owner <path> [TASK_ID]` / `runweld build grant <N> <path> [TASK_ID]`
- Record a reversible implementation decision: `runweld build decision [TASK_ID] --from "<source>" --question "..." --answer "..." --why "..." --cost "..."`

### Review, Judge, and Human Gate

Once all phases close, open Stage 5 (`review`) with `runweld review start [TASK_ID]` (applies approved `spec.md` when present). Use `--note` to record context. Follow [gate.md](references/gate.md), [judge.md](references/judge.md), [rounds.md](references/rounds.md), and [human-guide.md](references/human-guide.md).

- Record feedback notes: `runweld human-gate note add [TASK_ID] --text "..." --cause <cause>`
- Run a feedback round: `runweld build round start|brief|report|done [TASK_ID]`
- Publish and show the acceptance guide: `runweld human-gate page write|show [TASK_ID]`
- Read the page revision from `runweld human-gate page show [TASK_ID] --json`. Record explicit acceptance with `runweld human-gate accept [TASK_ID] --page-revision <rev> --by "<Human>" --words "<approval>"` to open Stage 8 (`finish`).
