# Planning

About: Discovery, bug reproduction, optional prototyping, and plan approval before execution.

## early-progress

Keep explicit discovery stages, recorded questions and answers across sessions. Feature preparation records intent through native or reactive discovery or Planner verification of an imported plan. Keep structured questions, human confirmations and answers in SQLite. Reactive preparation can use Planner with parallel Scouts, an optional Prototyper confined to task artifacts and approval of the exact plan revision by the owner. Bug preparation requires a reproduction command and red evidence. Prototype is optional. Plain run during discovery without a message or prep, unresolved decisions and pending imports cannot authorize work automatically.
Why: The task must preserve agreed intent without repeating an interview.
Done: Select the unambiguous preset for the calling provider → actual Planner and Scouts match preview. Missing selection waits. Override finish target locally → other settings stay inherited and project remains unchanged.
Done: Prepare a task needing only selected services → setup, data, migrations or simulator instructions appear where selected. Unrelated dependencies stay optional. Invalid dependencies or missing phase/case settings prevent approval on both native and imported plans.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

## prototype-confirmation

When `prototype` is used, the worker saves throwaway variant artifacts under the task directory (`runweld prototype save --artifact ...`), and `runweld prototype done` requires an existing recorded artifact plus explicit human confirmation (`--by` and `--words`).
Why: Prototyping settles design choices against real inspectable artifacts before finalizing the plan.
Done: Record a prototype HTML artifact, inspect it in Runweld UI, and verify `prototype done` refuses without an existing artifact and advances to `plan` once confirmed.

## summary-before-build

The `plan` stage is mandatory and cannot be skipped. Before opening `build`, the planner drafts optional `<task>/spec.md` (when product rules change), compiles non-placeholder `<task>/plan.md` (`runweld plan compile`, which rejects untouched `PLAN_TEMPLATE` and validates `spec.md` automatically), and writes a concise free-form `<task>/summary.md` of at most 350 words. External plans (either already Runweld-formatted or free-form Markdown) enter via `runweld plan import [TASK_ID] --plan PATH [--spec PATH] [--summary PATH]`, which validates source files and any supplied `--spec`/`--summary` before mutating state, preserves any existing `<task>/spec.md` when `--spec` is omitted, enforces bug reproduction evidence on `--bug` tasks in `clarify`, stages the external plan under `<task>/imported/plan.md` with `ready_for_approval = false`, and hands off to `planner` (`runweld run <id> --prep`) to verify against the repository, adapt into Runweld format if needed, draft `summary.md`, and stop at Iron Gate #1. Plan readiness progresses explicitly (`draft` → `valid` → `ready_for_approval` → `approved`): `runweld plan review` and approval commands refuse while open `plan` questions or an unprocessed external import remain. `runweld plan review` computes a revision hash binding the live validated spec digest, `plan.md`, `summary.md`, and `<task>/run.toml`. One human approval at Iron Gate #1 (`runweld plan approve --revision <rev> --by <name> --words "<approval>"` or `runweld approve --revision <rev>`, requiring explicit `--revision`) atomically approves `spec.md`, saves an immutable historical snapshot under `<task>/revisions/<rev>/`, clears any hot planner session, freezes `run.toml`, and opens `build`.
Why: Iron Gate #1 confirms shared understanding of what to build under one revision-bound approval covering spec, phases, checks, executors, and finish strategy, while preserving immutable historical snapshots of every approved revision.
Done: Compile a plan (verifying untouched template is rejected), inspect the revision hash from `runweld plan review`, edit `spec.md`, `plan.md`, `summary.md`, or `run.toml` afterward, and verify approval without `--revision` or with a stale revision is refused until the updated revision is reviewed and approved, and verify `<task>/revisions/<rev>/` preserves each approved revision across later edits and `runweld prune`.
Done: Stage both a Runweld-formatted plan and a free-form Markdown plan via `runweld plan import`, verify existing `<task>/spec.md` is preserved when `--spec` is omitted, verify `plan review`/`plan approve` refuse until Planner processes the import via `run --prep`, verify invalid `--spec`/`--summary`/missing `--plan` fail without mutating task state, and verify `--bug` tasks without reproduction evidence are refused.
Done: Copy the plan approval command from Runweld UI and verify its `--revision` matches the displayed plan (and is omitted whenever open questions or an unprocessed import hold back readiness). Execute it in the terminal and verify the CLI rejects a plan changed after copying.

## progressive-run-settings

Planning completes the existing task draft with applicable execution requirements. Plan review exposes actual assignments and execution settings together and freezes them on approval.
Why: The first agent needs an executor before the owner knows the final checks and environment.
Done: Refine checks, environment, E2E and finish during planning → summary and review show changes without repeating executor selection. Reject stale approval. Freeze the reviewed revision and retry on the same assignments.

## complete-run-contract

Before Build the reviewed revision binds a local verification strategy for each phase and a reproducible scenario for each automated Done case. Show concrete requirements and gaps before approval.
Why: Missing verification cannot be discovered only at the end of an expensive run.
Done: Prepare a task needing only selected services → setup, data, migrations or simulator instructions appear where selected. Unrelated dependencies stay optional. Invalid dependencies or missing phase/case settings prevent approval on both native and imported plans.
Done: Review the summary and resolved draft → phases, checks, E2E, environment, executors and finish are visible together. Reject stale approval, changes to fixed workspace choices and removal of mandatory project checks. Preserve approved settings across resume.
Done: Compare two same-stack tasks → requirements determine dependencies, input, data, interactions, mocks, expected effect and cleanup. Reject an incomplete scenario. A launch alone cannot prove success.
Done: Follow updated onboarding and built-in instructions from fresh state → draft, review and verify a complete example with unchanged plan and summary sections, no secrets and no additional interview when choices are clear.
