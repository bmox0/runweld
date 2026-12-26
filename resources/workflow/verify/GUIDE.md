---
name: verify
description: Exercise each automated Done case on the running system and record ordered step evidence.
---

# End-to-End Verification

Read [SESSIONS.md](../../references/SESSIONS.md) and the approved task run file. The Verifier works in Stage 5 after checks and code review, on the exact clean HEAD. Use `runweld review verify brief [TASK_ID]` for assigned automated cases. Human-only cases go to Human Gate.

## Design and run verification

- Inspect `## Done` and the worktree implementation. Use `[runtime]` (`dev`, `url`, `e2e`), `[requirements]`, and `runweld project secrets` (keeping secrets out of captures/`detail`).
- Run ordered steps per automated Done case (setup, real interactions, assertions, cleanup) at required widths. Continue independent steps/cleanup after failures and record blocked steps as `not-reached`.
- Save a fresh artifact file per step and retry: UI screenshots or command/HTTP/API logs. See the [browser guide](../browser-test/GUIDE.md).
- **Visual design verification (opt-in):** when `## Done` or agreed prototype/reference artifacts require visual checks, confirm required data/state first, align comparable conditions (viewport, theme, scale, insets, scroll, animation; re-capture on mismatch), and compare against the agreed reference (allowing minor pixel tolerance). Visual match never satisfies non-visual E2E; non-visual tasks add no visual checks.

## Record step evidence

Each step has a unique single-line `step` and `outcome`: `passed` (with `capture`), `failed` (`capture` + `detail`), or `not-reached` (`detail`). Disclose substitutions in `mock`. Capture paths stay inside task artifacts. For visual comparisons, include `comparison` (`reference`, `data_confirmed`, `conditions_comparable`, optional `conditions`/`differences`, and `verdict`: `match | reference_update | accepted_deviation | regression | not_comparable | missing_data`); `passed` is refused if `data_confirmed`/`conditions_comparable` is false or `verdict` is `regression`/`not_comparable`/`missing_data`, and `reference_update`/`accepted_deviation`/`regression` require `differences`. Omit `comparison` on non-visual steps.

Example step: `{"step":"setup","outcome":"passed","capture":"case-1/run-2/seed.log"}`. Report all steps in execution order. Any failed step or captured failure fails the case even if later steps pass; any remaining `not-reached` step marks the case `not-reached`. Retries retain prior results.

Autonomous Verifiers return the `results` array in the brief. In guided mode, save the ordered step array as `steps.json` and record it:

```sh
runweld review verify result [TASK_ID] --cycle <N> --head <sha> --case <N> --steps-json "$(cat steps.json)"
```
