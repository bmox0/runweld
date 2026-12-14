# Judge

Stage 7 (`judge`) evaluates complete verification evidence from a fresh, strictly read-only **primary** context. The judge edits no files and never runs land commands directly.

## Inputs

- The approved `<task>/spec.md` and `<task>/plan.md`.
- Current HEAD check outcomes (`[checks].full` and `[checks].required`).
- Completed review coverage and every open finding (`defect`, `convention`, `observation`, `unjudged`).
- End-to-end verification outcomes and captures (for `normal` gate cycles).
- Any human answer to a prior judge question (`runweld judge answer [TASK_ID] --text "..."`).

## Verdicts

The judge issues exactly one verdict on the current cycle and HEAD:

- **`pass`**: evidence is complete, every mandatory check passed, and every open item has a recorded disposition. Opens [landing](../../land/GUIDE.md).
- **`round`**: requires another implementation round (`--note TEXT CAUSE`, repeatable), optionally combined with `--question "..."` (stored independently so it is preserved across the round).
- **`question`**: pauses for a human product/design decision (`--question "..."`). After `runweld judge answer`, a fresh judge re-evaluates with the human's answer.
- **`evidence-owed`**: sends the cycle back to Stage 6 (`review`) for fresh `reviewer` or `verify` evidence (`--owed reviewer|verify [--case N]`).

The first substantive verdict records `--engine <provider>` and `--predicted pass|round`, writing `<task>/judge.md`.

## CLI commands

```sh
runweld judge brief [TASK_ID] [--note "..."]
runweld judge answer [TASK_ID] --text "<human answer>"
runweld judge verdict pass [TASK_ID] --report "..." [--engine <name> --predicted pass|round] [--decide ID let-through|round REASON]
runweld judge verdict round [TASK_ID] --report "..." --note "text" <cause> [--question "..."]
runweld judge verdict question [TASK_ID] --report "..." --question "..."
runweld judge verdict evidence-owed [TASK_ID] --owed reviewer|verify [--case N] --report "..."
```

For a guided pass or round, use `--decide ID let-through|round REASON` for each open item. If the human explicitly chooses manual review at the round limit, record that direction with `runweld judge verdict pass [TASK_ID] --report "..."`, then continue landing with `runweld run [TASK_ID] --detach`. The matching checked revision and required evidence still apply. The Human Gate guide shows the outstanding items after landing.
