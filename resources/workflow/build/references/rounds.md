# Human Gate and Feedback Rounds

Stage 7 (`human-gate`) pauses for the human to review the landed commits, E2E captures, recorded decisions, and acceptance guide (`<task>/guide.md`).

## Reviewing and deciding

Inspect the guide via `runweld ui` or `runweld human-gate page show [TASK_ID] --json`. Check the landed `head`, `guide` and page `revision` together.

- **Accept:** record explicit consent bound to the exact landed HEAD and acceptance page revision:
  `runweld human-gate accept [TASK_ID] --by "<Human>" --words "<approval>" --page-revision <rev>`
  Use the authorized acceptor's identity. The equivalent `runweld approve` command takes `--revision <rev>`. Acceptance opens Stage 8 (`finish`).
- **Request changes (notes):** record concrete feedback notes with a cause (`bug`, `off-plan`, `proto-mismatch`, `clarify-miss`, `proto-miss`, `feel-ui`, `code-taste`, `task`):
  ```sh
  runweld human-gate note add [TASK_ID] --text "..." --cause <cause>
  runweld human-gate note edit <N> [TASK_ID] [--text "..."] [--cause <cause>] [--source <P#|missed>]
  runweld human-gate note drop <N> [TASK_ID]
  ```
  Notes with cause `task` are tracked as follow-up work and do not open a round.

## Running a feedback round

When open feedback notes exist (from the human or a `judge verdict round`), or when `finish apply` stops with `merge-conflict`:

1. Start the round: `runweld build round start [TASK_ID] [--conflict "<what>"]` (returns to Stage 4 `build`).
2. Drive autonomously with `runweld run [TASK_ID] --detach`, or step manually:
   - `runweld build round brief [TASK_ID]`
   - `runweld build round report [TASK_ID] --became "..." --commit <sha>`
   - Record required root-cause sources on active human notes (`runweld human-gate note edit <N> [TASK_ID] --source P1|missed`). Judge notes retain their original authorship even when the human authorizes another round.
   - `runweld build round done [TASK_ID]` (opens a fresh Stage 5 `review` cycle).
3. Run checks, review, E2E verification, fresh judge verdict, and land to publish an updated `<task>/guide.md`.

When `[pipeline].max_auto_rounds` blocks a round, check `runweld next [TASK_ID]`. With human approval, grant one additional round using `runweld run [TASK_ID] --grant-round`. To include the owner's feedback verbatim, pass it as one quoted argument.

```sh
runweld run TASK_ID --grant-round --owner-comment 'Keep the public API.
Include the empty-input case.'
```

The implementer brief shows the owner comment below the Judge notes. The numbered round in `runweld task status TASK_ID --json` retains `owner_comment`. Recovery resumes the accepted grant for the same decision. A later or superseding round-limit decision requires a fresh grant.

If the human chooses manual review, record that choice using `runweld judge verdict pass [TASK_ID] --report "<human direction>"` on the checked revision, then continue through landing. Resume landing with `runweld run [TASK_ID] --detach`. The authorized pass ends the judge streak and clears the matching limit. The original judge notes remain in history and the guide shows the outstanding items. Unrelated human notes stay open.
