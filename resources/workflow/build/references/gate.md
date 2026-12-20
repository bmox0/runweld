# Verification Gate and Fix Loop

Stage 5 (`review`) collects objective evidence for the judge before landing.

## Uniform verification

Every task follows the same review pipeline:

- Runs all configured `[checks].full` and `[checks].required` project checks plus fresh independent code review.
- Runs automated end-to-end verification (`verifier`) for every `## Done` case not marked `— you check`, and skips `verifier` cleanly when all Done cases are manual.

## Verification order

In autonomous mode (`runweld run`), Runweld runs fast shell checks and the independent code reviewer in parallel first, runs bounded fix cycles for defects, convention violations or failed checks, and defers the heavier E2E verifier until checks and review are clean (or the fix budget is reached).

- Reviewer, Implementer and Verifier use their approved task assignments. On tiered tasks the assigned review range selects Reviewer Full or Reviewer Delta. See the [Code Review guide](../../review/GUIDE.md).
- Every command in `[checks].full` and `[checks].required` must be recorded on the exact current HEAD (`runweld review checks record [TASK_ID] --cmd "<cmd>" --exit <code>`). Required checks require a clean tree and block `judge verdict pass` if failing.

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
