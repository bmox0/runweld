# Planning

About: Discovery, bug reproduction, optional prototyping, and plan approval before execution.

## early-progress

Preserve explicit discovery stages, structured questions, answers, and human confirmations across sessions. Every task records a dedicated short single-line `title` (at most 100 characters) alongside its full `goal`: accepted optionally at task start, derived deterministically from the first line or sentence of `goal` when omitted, and editable or refinable during Clarify and Plan without altering the original `goal`. Preparation prompts state title length and format limits upfront and reject overlong or multiline titles instead of silently truncating them. Feature preparation captures intent through native discovery, reactive preparation (planner with parallel scouts and an optional prototyper confined to task artifacts), or planner verification of an imported plan. Bug preparation requires a reproduction command and failing evidence. Prototyping remains optional. Plain `run` during discovery without `--prep` or `--message`, unresolved decisions, or pending imports never authorizes work automatically.
Why: Tasks must retain both scannable short titles and full agreed intent across sessions without silent truncation, re-interviewing the owner, or starting unapproved execution.
Done: Start one task with `--title` and one omitting `--title` with a long multiline goal, reject a >100-character title, and refine the title during Clarify and Plan -> the short single-line title persists and updates cleanly while the original goal remains intact.
Done: Record discovery questions, answers, and confirmations across sessions -> intent persists cleanly without repeating the interview; a bug task cannot leave discovery without reproduction command and failing evidence.
Done: Run plain `runweld run` during discovery without `--prep` or `--message`, with open questions, or with an unprocessed import -> zero unauthorized work starts.

## prototype-confirmation

When `prototype` is used, the worker saves throwaway variant artifacts under the task directory (`runweld prototype save --artifact ...`), and `runweld prototype done` requires an existing recorded artifact plus explicit human confirmation (`--by` and `--words`).
Why: Prototyping settles design choices against real inspectable artifacts before finalizing the plan.
Done: Record a prototype HTML artifact and inspect it in Runweld UI -> `prototype done` refuses without an existing artifact and advances to `plan` once confirmed.

## summary-before-build

The `plan` stage is mandatory and cannot be skipped. Before opening `build`, the planner drafts optional `<task>/spec.md`, compiles a non-placeholder `<task>/plan.md` (`runweld plan compile`, which rejects untouched templates and validates any `spec.md`), and writes a concise `<task>/summary.md` of at most 350 words. External plans (Runweld-formatted or free-form Markdown) enter via `runweld plan import`, which validates inputs before mutating state, preserves an existing `<task>/spec.md` when `--spec` is omitted, enforces bug reproduction evidence on `--bug` tasks, and requires planner verification (`runweld run <id> --prep`) and baseline checks before approval can open.

`runweld plan review` and approval commands refuse while open planning questions, an unprocessed external import, or an unsatisfied baseline check remain. Review computes a revision hash binding the validated spec, plan, summary, and `<task>/run.toml` and displays baseline status alongside execution settings. One explicit revision-bound human approval at Iron Gate #1 (`runweld plan approve --revision <rev>` or `runweld approve --revision <rev>`) atomically approves `spec.md`, preserves an immutable historical snapshot of the approved revision, clears preparation context, freezes `run.toml`, and opens `build`.
Why: Iron Gate #1 establishes shared agreement on scope, verification, executors, baseline readiness, and finish strategy under one revision-bound approval while preserving immutable revision history.
Done: Compile a plan (confirming untouched templates are rejected), pass baseline checks, inspect the revision from `runweld plan review`, then edit `spec.md`, `plan.md`, `summary.md`, or `run.toml` -> approval without `--revision`, with a stale revision, or with a missing/stale baseline is refused, while each approved revision snapshot survives later edits and `runweld prune`.
Done: Import both a Runweld-formatted plan and a free-form Markdown plan via `runweld plan import` -> invalid inputs leave state unchanged, omitting `--spec` preserves an existing `spec.md`, `--bug` tasks without reproduction evidence are refused, and approval stays blocked until Planner verifies the import and baseline checks pass or are explicitly accepted.
Done: Copy the approval command from Runweld UI -> its `--revision` matches the displayed plan (and is omitted whenever open questions, a pending import, or an unsatisfied baseline block readiness), and editing the plan after copying causes the CLI to reject approval.

## progressive-run-settings

Planning completes the existing task draft with applicable execution requirements. Plan review exposes actual assignments and execution settings together and freezes them on approval.
Why: The first preparation agent needs an executor before the owner knows the final checks and runtime requirements.
Done: Refine checks, environment, E2E, and finish settings during planning -> summary and review reflect the updates without repeating executor selection, stale approval is refused, and approval freezes the reviewed revision for execution and retries.

## complete-run-contract

Before Build opens, the reviewed revision binds a local verification command for every phase and a reproducible scenario for every automated Done case, surfacing concrete requirements and gaps before approval.
Why: Missing verification setup should be caught before approval rather than discovered at the end of an expensive build.
Done: Prepare a task requiring only selected services -> setup, data, migrations, or simulator instructions appear where needed while unrelated dependencies stay optional; invalid dependencies or missing phase/case settings prevent approval on both native and imported plans.
Done: Compare two same-stack tasks -> requirements determine dependencies, inputs, interactions, mocks, expected effects, and cleanup; incomplete scenarios or launch-only checks are rejected, and mandatory project checks cannot be removed.

## baseline-preflight

Before Iron Gate #1 (`plan approve`) opens on a native or imported plan, Runweld verifies the clean task base revision once `spec.md`, `plan.md`, `summary.md`, and `run.toml` are valid. Baseline checks execute task setup, the deduplicated union of `[checks].full` and `[checks].required`, and applicable `[checks.phases]` commands (marking phase commands whose targets do not yet exist on base as not applicable while failing missing runners or invalid commands), then verify declared runtime requirements and existing E2E reachability without modifying tracked files or `HEAD`.

Runweld persists the tested base revision, commands, probed environment versions, per-step results, and redacted log links. Valid step results are reused on resume; changing the base revision, environment versions, setup inputs, or relevant checks/requirements/verification settings invalidates only affected steps and blocks approval until refreshed. Authoring errors in `run.toml` or planned commands route back to the planner for bounded automatic repair; genuine base failures, missing dependencies, or exhausted repairs notify the operator immediately with redacted log links, offering retry (`runweld plan baseline run`) or explicit per-step known-failure acceptance (`runweld plan baseline accept`, stored separately from passing results and bound to that step's exact fingerprint). Baseline results on base never satisfy post-build phase or review checks.
Why: Pre-existing base failures, missing dependencies, and broken run commands must be fixed or explicitly accepted before Iron Gate #1 without contaminating post-build verification evidence.
Done: Compile a valid plan with a local secret configured -> `plan approve` refuses until baseline passes; running baseline on clean base runs applicable checks, marks planned-new-target checks not applicable, records base revision, tool versions, and redacted logs without leaking secrets, and unlocks `plan approve`.
Done: Break a command in `run.toml` during autonomous planning (native or imported) -> baseline routes the authoring error back to the planner, re-runs only affected steps after repair, and opens Iron Gate #1; break a mandatory check on base -> owner is notified with redacted log links, approval stays blocked, and only fixing + retrying or explicit `plan baseline accept` (kept distinct from `passed`) unlocks approval.
Done: Resume an already-verified plan -> unchanged steps are reused; change base, a runtime version, or one check/requirement -> only affected steps and stale acceptances invalidate; completing Build still requires fresh post-build checks and verification on the changed `HEAD`.
