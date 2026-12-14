# Human Gate and Feedback Rounds

Stage 8 (`human-gate`) pauses for the human to review the landed commits, E2E captures, recorded decisions, and acceptance guide (`<task>/guide.md`).

## Reviewing and deciding

Inspect the guide via `runweld ui` or `runweld human-gate page show [TASK_ID]`.

- **Accept:** record explicit consent bound to the exact landed HEAD and acceptance page revision:
  `runweld human-gate accept [TASK_ID] --by "<Human>" --words "<approval>" [--page-revision <rev>]`
  Acceptance opens Stage 9 (`finish`).
- **Request changes (notes):** record concrete feedback notes with a cause (`bug`, `off-plan`, `proto-mismatch`, `clarify-miss`, `proto-miss`, `feel-ui`, `code-taste`, `task`):
  ```sh
  runweld human-gate note add [TASK_ID] --text "..." --cause <cause>
  runweld human-gate note edit <N> [TASK_ID] [--text "..."] [--cause <cause>] [--source <P#|missed>]
  runweld human-gate note drop <N> [TASK_ID]
  ```
  Notes with cause `task` are tracked as follow-up work and do not open a round.

## Running a feedback round

When open feedback notes exist (from the human or a `judge verdict round`), or when `finish apply` stops with `merge-conflict`:

1. Start the round: `runweld build round start [TASK_ID] [--conflict "<what>"]` (returns to Stage 5 `build`).
2. Drive autonomously with `runweld run [TASK_ID] --detach`, or step manually:
   - `runweld build round brief [TASK_ID]`
   - `runweld build round report [TASK_ID] --became "..." --commit <sha>`
   - Tag root-cause phase on resolved human notes (`runweld human-gate note edit <N> [TASK_ID] --source P1|missed`).
   - `runweld build round done [TASK_ID]` (opens a fresh Stage 6 `review` cycle).
3. Run checks, review, E2E verification, fresh judge verdict, and land to publish an updated `<task>/guide.md`.

Automatic judge rounds are bounded by `[pipeline].max_auto_rounds` in `factory.toml` (default `1`). When this limit blocks a round, check `runweld next [TASK_ID]`. With human approval, grant one additional round using `runweld run [TASK_ID] --grant-round`. A separate consecutive-round guard can stop the verdict and escalate to landing and human review.
