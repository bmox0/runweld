---
name: verify
description: Exercise each approved Done scenario on the running system and record ordered step evidence.
---

# End-to-End Verification

Read [SESSIONS.md](../../references/SESSIONS.md) and the approved task run file. The Verifier works in Stage 5 after checks and code review, on the exact clean HEAD. Use `runweld review verify brief [TASK_ID]` for assigned automated cases. Human-only cases go to Human Gate.

## Run the scenario

- Use the approved `[runtime]` and each case's `needs` from `[requirements]`. Use machine-local credentials via `runweld project secrets`. Keep values out of captures and detail.
- Run `setup`, `action`, every `interaction-1` onward, `expected` and `cleanup` in order. Check observable effects, including required interactions after launch. Exercise the required widths and devices. Continue independent steps and cleanup after failures. Record blocked dependent steps in order.
- Use a fresh file under task artifacts for each step and each retry. Record actual UI screenshots at the required widths, or command logs for CLI, API and setup evidence. See the [browser guide](../browser-test/GUIDE.md).

## Record step evidence

Each step has `step` and `outcome`. Use `passed` with `capture`, `failed` with `capture` and `detail`, or `not-reached` with `detail` explaining the unavailable environment or prerequisite. Add `mock` only for an approved substitution used on that step. A capture path is relative to task artifacts or an absolute path inside them.

For example, a setup entry is `{"step":"setup","outcome":"passed","capture":"case-1/run-2/seed.log"}`. Include all approved steps in the same array. The case outcome comes from the entire receipt. A failed step or captured failure remains failed even if later steps pass. Any remaining unavailable step leaves the case not reached. A retry retains the prior result.

Autonomous Verifiers return the `results` array in the brief. In guided mode, save the full ordered step array as `steps.json` and record it:

```sh
runweld review verify result [TASK_ID] --cycle <N> --head <sha> --case <N> --steps-json "$(cat steps.json)"
```
