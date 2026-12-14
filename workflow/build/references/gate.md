# Verification Gate Levels and Fix Loop

Stage 6 (`review`) collects objective evidence for the judge before landing.

## Gate levels

- **`small`:** runs all configured full and required project checks plus read-only code review. All Done cases remain manual for the human review guide.
- **`normal`:** runs full and required checks, read-only code review, and automated end-to-end verification (`verifier`) for every Done case not marked `— you check`.
- **Auto-promotion:** if the branch diff touches files outside phase territories and grants (excluding `docs/spec/`), `runweld review start` automatically raises a `small` gate to `normal` so non-manual Done cases run through the E2E verifier.

## Verification order

In autonomous mode (`runweld run`), Runweld runs fast shell checks and the read-only code reviewer in parallel first, runs bounded fix cycles for defects, convention violations or failed checks, and defers the heavier E2E verifier until checks and review are clean (or the fix budget is reached).

- Cycle 1 initial review uses **primary**; re-reviews, fixes, and E2E verification use **secondary** (or per-role overrides in `run.toml`).
- Every command in `[checks].full` and `[checks].required` must be recorded on the exact current HEAD (`runweld review checks record [TASK_ID] --cmd "<cmd>" --exit <code >`). Required checks require a clean tree and block `judge verdict pass` if failing.

## Fix loop commands

```sh
runweld review start [TASK_ID]
runweld review checks record [TASK_ID] --cmd "<cmd>" --exit 0
runweld review brief [TASK_ID]
runweld review finding [TASK_ID] --assignment <id> --range <a..b> --kind defect|convention|observation|unjudged --text "..." [--where path:line]
runweld review complete [TASK_ID] --assignment <id> --range <a..b>
runweld review verify brief [TASK_ID] [--cases 1,2]
runweld review verify result [TASK_ID] --cycle <N> --head <sha> --case <N> --outcome passed|failed|not-reached [--capture <path>]
runweld review fix start|brief|report|done [TASK_ID]
```

After `review fix done`, rerun checks and re-review the new commit range before calling the judge.
