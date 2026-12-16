---
name: retro
description: Review a finished task's report, notes, and findings to capture lasting project or shared lessons in the factory repository.
---

# Retro

Run a short retrospective after a task finishes (`merged` or `completed`) so recurring issues improve future tasks automatically.

## What to read

1. `<task>/report.md` — full summary of stages, attempts, token/time totals, findings, and outcome.
2. `<task>/guide.md` and `<task>/notes.md` — human acceptance notes and their root-cause `--source` tags.
3. `<task>/judge.md` — judge prediction and verdicts.

## Where lessons belong

Classify each actionable takeaway and put it in the right durable place:

- **Project-specific engineering rule or gotcha:** add to `<factory>/projects/<slug>/lessons.md` via:
  ```sh
  runweld project lesson add --text "<concise rule and why>"
  ```
- **Cross-project engineering lesson:** add to `<factory>/shared/lessons.md` via:
  ```sh
  runweld project lesson add --shared --text "<concise rule and why>"
  ```
- **Product behavior rule:** belongs in `docs/spec/` through a task's Stage 3 (`plan`, `<task>/spec.md`), never edited casually during retro.
- **Project environment / architecture rule:** update `<factory>/projects/<slug>/AGENTS.md` or record an ADR (`runweld help guide domain-modeling`).

Keep lessons concise, concrete, and verifiable — avoid vague advice. Because lessons live in your Git-backed factory repository, every future Runweld task and runner automatically receives them in its brief.
