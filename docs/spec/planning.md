# Planning

About: Discovery, bug reproduction, optional prototyping, and plan approval before execution.

## early-progress

Explicit stage entry, saved progress, open questions, and human-confirmed completion or skips (`--by` and `--words`) persist across sessions in SQLite. Feature tasks may skip `clarify` or `prototype` with human confirmation; bug tasks (`task start --bug`) require `clarify bug done` with a reproduction command and red-test artifact and cannot skip `clarify`.
Why: A human or fresh session must be able to resume discovery at any turn without losing settled decisions or bypassing bug reproduction.
Done: Save open questions in `clarify`, clear them with an answer, complete or skip optional stages with `--by` and `--words`, and verify a bug task refuses `clarify skip` and requires `--command` and `--artifact` on `clarify bug done`.

## prototype-confirmation

When `prototype` is used, the worker saves throwaway variant artifacts under the task directory (`runweld prototype save --artifact ...`), and `runweld prototype done` requires an existing recorded artifact plus explicit human confirmation (`--by` and `--words`).
Why: Prototyping settles design choices against real inspectable artifacts before writing the product spec.
Done: Record a prototype HTML artifact, inspect it in Runweld UI, and verify `prototype done` refuses without an existing artifact and advances to `spec` once confirmed.

## summary-before-build

The `plan` stage is mandatory and cannot be skipped. Before opening `build`, the planner compiles `<task>/plan.md` (`runweld plan compile`) and writes `<task>/summary.md` of at most 350 words. `runweld plan review` computes a revision hash binding the approved spec digest, `plan.md`, `summary.md`, and `<task>/run.toml`. One human approval (`runweld plan approve --revision <rev> --by <name> --words "<approval>"` or `runweld approve --revision <rev>`) freezes `run.toml` and opens `build`.
Why: One revision-bound approval covers the exact spec, implementation phases, verification checks, executors, and finish strategy presented to the human.
Done: Compile a plan, inspect the revision hash from `runweld plan review`, edit `plan.md`, `summary.md`, or `run.toml` afterward, and verify approval with the stale revision is refused until the updated revision is reviewed and approved.
Done: Copy the plan approval command from Runweld UI and verify its `--revision` matches the displayed plan. Execute it in the terminal and verify the CLI rejects a plan changed after copying.
