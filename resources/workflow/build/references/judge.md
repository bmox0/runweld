# Judge

Stage 6 (`judge`) evaluates complete verification evidence in a fresh `judge` executor session. You may run diagnostic commands, but never modify tracked repository files, create commits, or run land commands directly (the Engine verifies tracked-file and `HEAD` immutability).

## Inputs

- The approved `<task>/spec.md` and `<task>/plan.md`.
- Current HEAD check outcomes (`[checks].full` and `[checks].required`).
- Completed review coverage and every open finding (`defect`, `convention`, `observation`, `unjudged`).
- Current-revision step receipts, captures, retry history, and (for visual tasks) agreed prototype/reference paths and per-step `comparison` receipts. A failed or unavailable required step blocks pass.
- Any human answer to a prior judge question (`runweld judge answer [TASK_ID] --text "..."`).

## Verdicts

The judge issues exactly one verdict on the current cycle and HEAD:

- **`pass`**: evidence is complete, every mandatory check passed, no open `critical`/`major` findings remain, every `minor` item has a recorded risk disposition, and no blocking unplanned behavior changes remain. Opens [landing](../../land/GUIDE.md).
- **`round`**: requires another implementation round (`--note TEXT CAUSE`, repeatable), optionally combined with `--question "..."` (stored independently so it is preserved across the round). Refused once a blocking defect recurs after repeated failed fixes without human input.
- **`question`**: pauses for a human product/design decision (`--question "..."`) — required with a revised approach when a blocking defect keeps recurring. After `runweld judge answer`, a fresh judge re-evaluates with the human's answer.
- **`evidence-owed`**: sends the cycle back to Stage 5 (`review`) for fresh `reviewer` or `verify` evidence (`--owed reviewer|verify [--reviewer-scope full|delta] [--case N]`). Use `--reviewer-scope full` when local fixes destabilize an area. For visual tasks, inspect actual captures alongside agreed prototype/reference images: route regressions via `round`, request comparable captures via `evidence-owed` (`--owed verify`) on `not_comparable`/`missing_data`, and use `question` only for product ambiguity or round limits.

The first substantive verdict records `--engine <provider>` and `--predicted pass|round`, writing `<task>/judge.md`. A `pass` verdict also requires `--retro yes|no` (optional on `round`/`question`), with a concise single-line `--retro-reason "..."` required when `--retro yes`. Set `--retro yes` only when the task exposed a lasting lesson (late regression, repeated fix/round pattern, verification data gap, or project/factory gotcha); set `--retro no` for clean, routine tasks. Substantive verdicts map observable behavior changes in `--changes-json` (`behavior`, `plan_ref`, optional `unplanned_ok` and `why`, required non-empty on `pass` except explicit human round-limit overrides) citing real existing task references (`Phase N`/`P<N>`, `Done #N`/`Case #N`, `area#rule`, `Round N`, `Note #N`, or `Decision <ID>`). Bogus `plan_ref` strings fail validation (`bad-changes`), and unmapped blocking changes (`plan_ref: null`, `unplanned_ok: false`) refuse `pass` in the CLI and mechanically downgrade an autonomous `pass` into a `round` with `off-plan` notes. Justified `unplanned_ok: true` adjustments and unplanned changes deferred by manual override are always surfaced in `<task>/guide.md`.

## CLI commands

```sh
runweld judge brief [TASK_ID] [--note "..."]
runweld judge answer [TASK_ID] --text "<human answer>"
runweld judge verdict pass [TASK_ID] --report "..." [--engine <name> --predicted pass|round] --retro yes|no [--retro-reason "..."] [--decide ID let-through|round REASON] [--changes-json '[...]']
runweld judge verdict round [TASK_ID] --report "..." --note "text" <cause> [--question "..."] [--changes-json '[...]']
runweld judge verdict question [TASK_ID] --report "..." --question "..." [--changes-json '[...]']
runweld judge verdict evidence-owed [TASK_ID] --owed reviewer|verify [--reviewer-scope full|delta] [--case N] --report "..."
```

For a guided pass or round, use `--decide ID let-through|round REASON` for each open item. If the human explicitly chooses manual review at the round limit, record that direction with `runweld judge verdict pass [TASK_ID] --report "..."`, then continue landing with `runweld run [TASK_ID] --detach`. The matching checked revision and required evidence still apply. The Human Gate guide shows the outstanding items after landing.
