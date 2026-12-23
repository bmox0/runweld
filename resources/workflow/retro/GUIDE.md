---
name: retro
description: Review a finished task's report, notes, and findings to capture lasting project or shared lessons in the factory repository.
---

# Retro

After `finish apply` or `finish confirm`, Runweld recommends retro only when Judge set `retro: "yes"` or Human Gate recorded feedback notes or follow-up rounds. Clean tasks (`retro: "no"` and no human-gate rework) stay silent and create no retro files. When two or more tasks in the same project made the same explicit override, `report.md` may suggest a project default change; an owner decides whether to update defaults.

## Preview and apply lessons

Run owner-gated retro analysis on a finished task:

```sh
runweld finish retro [TASK_ID]              # preview only; writes nothing
runweld finish retro [TASK_ID] --apply 1,2  # append only approved lessons (or --apply all)
```

`finish retro` reads `<task>/report.md`, `notes.md` (`--source`), `judge.md`, `plan.md`, review findings, and verify results. It separates missed regressions from new wishes and consciously accepted exceptions, scrubs secrets and local paths, and deduplicates existing entries.

## Where lessons belong

- **Project-specific rule, stack/E2E procedure, or file gotcha:** `<factory>/projects/<slug>/lessons.md` (`runweld project lesson add --text "..."`).
- **Cross-project engineering discipline:** `<factory>/shared/lessons.md` (`runweld project lesson add --shared --text "..."`); never force project-specific stacks or E2E steps into shared lessons.
- **Product behavior rule:** update `docs/spec/` via a task's Stage 3 (`<task>/spec.md`), never during retro.
- **Environment / architecture rule:** update `<factory>/projects/<slug>/AGENTS.md` or add an ADR (`runweld help guide domain-modeling`).

Keep lessons concise and concrete; every future task brief loads them automatically.
