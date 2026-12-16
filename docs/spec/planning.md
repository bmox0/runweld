# Planning

About: Discovery, bug reproduction, optional prototyping, and plan approval before execution.

## early-progress

Explicit stage entry, saved progress, open questions, and human-confirmed completion or skips (`--by` and `--words`) persist across sessions in SQLite. Feature tasks may skip `clarify` or `prototype` with human confirmation; bug tasks (`task start --bug`) require `clarify bug done` with a reproduction command and red-test artifact and cannot skip `clarify`. Operators can also delegate preparation to the Orchestrator via `runweld run [TASK_ID] --prep` or `--message TEXT`, driving a hot `planner` session that may spawn parallel read-only `scout` workers, run a `prototyper` writing strictly under `<task>/artifacts/`, persist structured `ask_human` questions into SQLite, and transition cleanly to `plan` without bypassing bug reproduction or self-approving Iron Gate #1; plain `runweld run` during `clarify` or `prototype` (without `--prep` or `--message`) remains idle and returns `waiting_human` without launching an LLM.
Why: A human or fresh session must be able to resume discovery at any turn without losing settled decisions or bypassing bug reproduction, whether driving discovery manually or via Orchestrator-managed preparation.
Done: Save open questions in `clarify`, clear them with an answer, complete or skip optional stages with `--by` and `--words`, and verify a bug task refuses `clarify skip` and requires `--command` and `--artifact` on `clarify bug done`.
Done: Run `runweld run <id> --prep` to drive hot `planner` + parallel read-only `scout` workers + structured `ask_human` persistence, reply via `runweld run <id> --message "..."` to resume the hot `planner` session, verify `prototyper` artifacts stay strictly inside `<task>/artifacts/`, and verify plain `runweld run <id>` in `clarify` still returns `waiting_human` with zero attempts.

## prototype-confirmation

When `prototype` is used, the worker saves throwaway variant artifacts under the task directory (`runweld prototype save --artifact ...`), and `runweld prototype done` requires an existing recorded artifact plus explicit human confirmation (`--by` and `--words`).
Why: Prototyping settles design choices against real inspectable artifacts before finalizing the plan.
Done: Record a prototype HTML artifact, inspect it in Runweld UI, and verify `prototype done` refuses without an existing artifact and advances to `plan` once confirmed.

## summary-before-build

The `plan` stage is mandatory and cannot be skipped. Before opening `build`, the planner drafts optional `<task>/spec.md` (when product rules change), compiles `<task>/plan.md` (`runweld plan compile`, which also validates `spec.md` automatically), and writes `<task>/summary.md` of at most 350 words. External plans can also enter Iron Gate #1 directly via `runweld plan import [TASK_ID] --plan PATH [--spec PATH] [--summary PATH]`, which validates `spec.md`, `plan.md` (including DAG cycles and non-overlapping independent territories), and `summary.md` (synthesizing one when omitted) before mutating task state, enforces bug reproduction evidence on `--bug` tasks in `clarify`, and parks at `plan` with zero LLM attempts. `runweld plan review` computes a revision hash binding the live validated spec digest, `plan.md`, `summary.md`, and `<task>/run.toml`. One human approval at Iron Gate #1 (`runweld plan approve --revision <rev> --by <name> --words "<approval>"` or `runweld approve --revision <rev>`) atomically approves `spec.md`, clears any hot planner session, freezes `run.toml`, and opens `build`.
Why: One revision-bound approval covers the exact spec, implementation phases, verification checks, executors, and finish strategy presented to the human without a redundant pre-plan stop, whether authored by the Planner or imported externally.
Done: Compile a plan, inspect the revision hash from `runweld plan review`, edit `spec.md`, `plan.md`, `summary.md`, or `run.toml` afterward, and verify approval with the stale revision is refused until the updated revision is reviewed and approved.
Done: Import a valid external `plan.md` from `clarify` via `runweld plan import` straight to Iron Gate #1 with zero attempts, verify invalid plans/specs/summaries fail without mutating task state, and verify `--bug` tasks without reproduction evidence are refused.
Done: Copy the plan approval command from Runweld UI and verify its `--revision` matches the displayed plan. Execute it in the terminal and verify the CLI rejects a plan changed after copying.
