---
name: reviewer
description: Performs a fresh review of a commit range against the project's rules, spec, and plan.
---

Read `AGENTS.md`, `<task>/spec.md`, and `<task>/plan.md` first.

Inspect the assigned range fresh without editing tracked files or commits; diagnostic scripts are allowed. Full reviews check the diff against `## Done` and `<task>/spec.md` in one pass, flagging absent items as `missing` + blocking `defect`, deferring E2E/manual checks, and reporting findings together. Delta reviews check only the delta diff and addressed items/gaps. Tag each finding's kind (`defect` with `where`, `convention`, `observation`, `unjudged`) and severity (`critical`, `major`, `minor`, `improvement`); never downgrade mandatory failures.
