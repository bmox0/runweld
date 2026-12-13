# Human Review Guide

`<task>/guide.md` is the acceptance walkthrough written for the human at Stage 8 (`human-gate`), published with `runweld human-gate page write [TASK_ID]`. See [example.guide.md](example.guide.md) for a concise example.

## What belongs in the guide

Write in the human's conversation language. Keep it scannable and concrete:

1. **Where to inspect:** exact worktree path, branch, URL, or artifact path to open.
2. **Manual checks:** each manual Done case (every Done case on a `small` gate, or `— you check` items on a `normal` gate) stated as an action and expected result.
3. **Key decisions:** summarize decisions recorded during build (`question -> answer`, rationale, and cost if wrong).
4. **Deferred / open items:** list any finding let through by the judge or any `not-reached` E2E case with why it was deferred.
5. **Commit walkthrough:** one-line summary of the landed commits and (for `no-ff` or `merge-request` finish modes) the proposed merge/PR message.

## Publishing and inspecting

```sh
runweld human-gate page write [TASK_ID] --guide-file <path> [--message "<merge/PR title>"]
runweld human-gate page show [TASK_ID]
```

In autonomous runs (`runweld run`), the `lander` role produces the guide Markdown and merge message automatically, and the engine publishes `<task>/guide.md` once `judge land verify` passes.
