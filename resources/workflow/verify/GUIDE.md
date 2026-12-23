---
name: verify
description: Exercise each automated Done case on the running system and record ordered step evidence.
---

# End-to-End Verification

Read [SESSIONS.md](../../references/SESSIONS.md) and the approved task run file. The Verifier works in Stage 5 after checks and code review, on the exact clean HEAD. Use `runweld review verify brief [TASK_ID]` for assigned automated cases. Human-only cases go to Human Gate.

## Design and run verification

- Inspect `## Done` and the actual implementation in the worktree. Use the configured `[runtime]` (`dev`, `url`, `e2e`) and `[requirements]` harness. Use machine-local credentials via `runweld project secrets` and keep secret values out of captures and `detail`.
- Author and run a clear, ordered sequence of verification steps for each automated Done case — covering setup, real execution/interactions against the built system, observable assertions, and cleanup. Exercise the required widths and devices for UI work. Continue independent steps and cleanup after failures, and record any blocked dependent steps in order as `not-reached`.
- Use a fresh file under task artifacts for each step and each retry. Record real UI screenshots at the required widths, or command/HTTP/API logs for non-UI evidence. See the [browser guide](../browser-test/GUIDE.md).

## Record step evidence

Each step has a unique single-line `step` name and an `outcome`. Use `passed` with `capture`, `failed` with `capture` and `detail`, or `not-reached` with `detail` explaining the unavailable environment or prerequisite. Disclose any mock or substitution used in `mock`. A capture path is relative to task artifacts or an absolute path inside them.

For example, a setup entry is `{"step":"setup","outcome":"passed","capture":"case-1/run-2/seed.log"}`. Report all executed steps in execution order in the same non-empty array. The case outcome comes from the entire receipt: a failed step or captured failure leaves the case `failed` even if later steps pass, and any remaining `not-reached` step leaves the case `not-reached`. A retry retains the prior result.

Autonomous Verifiers return the `results` array in the brief. In guided mode, save the ordered step array as `steps.json` and record it:

```sh
runweld review verify result [TASK_ID] --cycle <N> --head <sha> --case <N> --steps-json "$(cat steps.json)"
```
