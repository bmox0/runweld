---
status: accepted
---

# Separate a finished attempt from its effect on the task

A worker can finish and commit changes before the Engine records the round report. Repeating the model call can change the branch again. Runweld 11 stores the validated result with completion and tracks its application separately.

Only the worker for the reserved attempt may publish its result. The Engine applies the result through the same guards as the CLI. One SQLite transaction records the task change, its history and the fact that this attempt has been applied. Writing a marker after a series of commands would leave a crash window between individual findings.

The transaction covers database state. Git operations, file writes and provider requests have separate failure modes. Recovery checks the actual branch and required artifacts before continuing. An ambiguous external effect blocks automatic retry. A generated report can be rebuilt from recorded facts.

An exclusive round needs the expected resulting revision. Parallel phases can advance the same branch independently, so recovery checks each phase's commits and territory. A single equality test against the current branch tip would reject valid parallel work.
