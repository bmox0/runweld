# Verification Gate and Fix Loop

Stage 5 (`review`) collects objective evidence for the judge before landing.

## Uniform verification

Every task follows the same review pipeline:

- After all phases close, runs the union of full and required checks, deduplicated, plus independent code review.
- Runs automated end-to-end verification (`verifier`) for every `## Done` case not marked `— you check`, and skips `verifier` cleanly when all Done cases are manual.

## Verification order

In autonomous mode (`runweld run`), Runweld runs the shell checks, then dispatches the independent code reviewer. It runs bounded fix cycles for defects, convention violations or failed checks, and defers the E2E verifier until checks and review are clean (or the fix budget is reached).

- Reviewer, Implementer and Verifier use their approved task assignments. The assigned review range selects Reviewer Full or Reviewer Delta. See the [Code Review guide](../../review/GUIDE.md).
- Every command in `[checks].full` and `[checks].required` must be recorded on the exact current HEAD (`runweld review checks record [TASK_ID] --cmd "<cmd>" --exit <code>`). Required checks require a clean tree and block `judge verdict pass` if failing.

## Fix loop commands

```sh
runweld review start [TASK_ID]
runweld review checks record [TASK_ID] --cmd "<cmd>" --exit 0
runweld review brief [TASK_ID]
runweld review finding [TASK_ID] --assignment <id> --range <a..b> --kind defect|convention|observation|unjudged --text "..." [--where path:line]
runweld review complete [TASK_ID] --assignment <id> --range <a..b>
runweld review verify brief [TASK_ID] [--cases 1,2]
runweld review verify result [TASK_ID] --cycle <N> --head <sha> --case <N> --steps-json "$(cat steps.json)"
runweld review fix start|brief|report|done [TASK_ID]
```

See the [verification guide](../../verify/GUIDE.md) for step receipts. After `review fix done`, rerun checks and re-review the new commit range before calling the judge.
