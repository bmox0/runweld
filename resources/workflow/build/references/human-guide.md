# Human Review Guide

`<task>/guide.md` is the acceptance walkthrough written for the human at Stage 7 (`human-gate`), published with `runweld human-gate page write [TASK_ID]`. See [example.guide.md](example.guide.md) for a concise example.

## What belongs in the guide

Write in the human's conversation language. Keep it scannable and concrete:

1. **Where to inspect:** exact worktree path, branch, URL, or artifact path to open.
2. **Manual checks:** each manual Done case (`— you check` items) stated as an action and expected result.
3. **Key decisions:** summarize decisions recorded during build (`question -> answer`, rationale, and cost if wrong).
4. **Deferred / open items:** list any finding let through by the judge or any `not-reached` E2E case with why it was deferred.
5. **Commit walkthrough:** one-line summary of the landed commits and (for `no-ff` or `merge-request` finish modes) the proposed merge/PR message.
6. **How to respond:** state in plain language how to accept or request a feedback round; if citing commands, only use exact forms (`runweld next [TASK_ID]`, `runweld approve [TASK_ID] --revision <rev> --by "<Human>" --words "<acceptance>"`, `runweld human-gate note add [TASK_ID] --text "<feedback>" --cause <cause>`, `runweld build round start [TASK_ID] --run --detach`) — see [rounds.md](rounds.md).

## Publishing and inspecting

```sh
runweld human-gate page write [TASK_ID] --guide-file <path> [--message "<merge/PR title>"]
runweld human-gate page show [TASK_ID]
```

In autonomous runs (`runweld run`), the `lander` drafts the guide and merge message. The Engine records the landing and publishes `<task>/guide.md` after tree verification passes.
