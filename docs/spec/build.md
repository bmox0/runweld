# Build

About: Autonomous and guided execution of an approved plan through phases, review, judge, rounds, and human gate.

## state-through-commands

Validate all stage transitions against stored state and evidence. A note cannot complete pending implementation, skip dependencies or excuse missing required verification. A task may be cancelled at any active stage.
Why: Every successful task must complete the accepted workflow.
Done: Run two independent phases → distinct local commands catch their own regressions, avoid unrelated failures, and never run the global suite. Reject wrong or missing reports. Integration respects waits and Review detects a cross-phase defect with all mandatory checks.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

## parallel-phase-execution

The planner assigns each phase explicit file `Territory:` paths and `Waits:` dependencies; overlapping territories between independent phases are rejected at `plan compile`. Ready phases whose dependencies are closed can run in parallel (up to `--max-parallel`, default 3), each driven by a fresh `implementer` worker using TDD. When a single phase runs or the task uses `branch` mode, it executes directly in the task worktree. When two or more phases run concurrently in `worktree` mode, each phase executes in an isolated per-phase git worktree branched from the task's current `HEAD` (with CoW-cloned dependencies and configured `env_files` copied from the task worktree), eliminating `.git/index.lock` races and cross-phase build-cache contention. Completed phases are validated against their phase worktree and deterministically cherry-picked back onto the task branch in ascending phase order, recording the integrated commit SHAs before removing each phase worktree and temporary branch; a cherry-pick conflict aborts cleanly, leaves the task worktree clean, blocks the phase, and preserves the phase worktree for inspection.
Why: Explicit file ownership, dependency graphs, and isolated per-phase worktrees unlock safe parallel implementation without index locks, cross-phase staging, or merge conflicts inside the task branch.
Done: Compile a plan with two independent non-overlapping phases and one dependent phase; verify overlapping independent territories are refused, independent phases run concurrently in isolated phase worktrees and integrate deterministically into the task branch in ascending phase order with clean worktree and branch cleanup, a cherry-pick conflict aborts cleanly while preserving the phase worktree, and the dependent phase unlocks only after both close.

## phase-done-checked

Require Git evidence, clean owned paths, Territory and grants, satisfied Waits and the assigned local outcomes before closing a phase. Reserve global checks for integrated Review.
Why: Concurrent work must be independently testable.
Done: Run two independent phases → distinct local commands catch their own regressions, avoid unrelated failures, and never run the global suite. Reject wrong or missing reports. Integration respects waits and Review detects a cross-phase defect with all mandatory checks.

## autonomous-ioc-engine

During Preparation (`clarify`, `prototype`, `plan`), `runweld run [TASK_ID] --prep` or `--message TEXT` drives a reactive hot `planner` session that may spawn parallel `scout` workers, run a `prototyper`, persist structured `ask_human` questions, and validate optional product rule changes (`spec.md`) together with the plan (`plan.md`, `summary.md`) before parking at Iron Gate #1 (`plan approve`). After Prototype approval or skip, confirmed bug reproduction, or staging an external plan via `runweld plan import`, `runweld run` in `plan` also runs the same Planner loop. Once the plan is approved at Iron Gate #1, `runweld run [TASK_ID]` drives Build through landing autonomously. The Engine selects ready work, invokes the configured role executors, validates structured results and invariants (such as tracked-file immutability on `reviewer` and `judge`), and advances through CLI commands. It pauses for blockers, human decisions and Human Gate (Iron Gate #2).
Why: Control flow belongs in deterministic code rather than fragile prompt instructions, and every runner obeys identical transition guards.
Done: Start a reviewed plan with `runweld approve <id> --revision <rev> --detach`. Verify the first phase starts, independent phases run in parallel, and a passing run publishes a guide and pauses at `human-gate`. Repeat with `runweld run` on an already approved plan.

## live-process-recovery

The daemon preserves exclusive worktree leases. Each agent attempt has a distinct terminal grouped by task. Reserve the work before dispatch and confirm worker identity before reporting a start. At startup and periodically, reconcile reservations, live workers and pending results across active tasks with authorized run intent before scheduling more work. Skip never-requested, intentionally stopped, decision-blocked and completed work. `runweld stop [TASK_ID]` stops only that task and persists the stop until explicit resumption. Closing the terminal client or restarting the UI leaves execution alone.

Active tasks host a per-task orchestrator terminal in `herdr.space=runweld` (`herdr.tab`, `runweld.task`, `runweld.role=orchestrator`, `runweld.task_nonce`) that streams the task timeline and OSC 7501 status; workers launch nested beneath it via `--parent <task_terminal> --no-notify --outlive-parent` (omitting `herdr.space`, carrying `runweld.worker`, `runweld.task`, and `runweld.tab`) and emit live redacted output with OSC 0 titles and colon-base64 OSC 7501 status, falling back to standalone `herdr.space` / `herdr.tab` reservations when no parent terminal is confirmed.

Require an independent read-only view of committed SQLite state and an `hc` terminal in exactly the finished state for every removal. Match the saved herdr-core ID, terminal address, worker name, command arguments, working directory, PID, and identity labels (`runweld.worker` nonce plus either `parent`, `runweld.task`, `runweld.tab` with absent `herdr.space`, or standalone `herdr.space` and `herdr.tab`). Keep ambiguous or mismatched terminals for inspection, and remove the per-task orchestrator terminal once the run finishes and no live child workers remain.

Remove a successful terminal only after its result application commits `applied_at`. For an active task, a failed validation attempt with repair errors becomes eligible only when a descendant from the same task, stage, role, assignment and repair lineage is done and its application has committed. Keep other failed and stopped terminals for inspection while the task is active. For a merged, completed or cancelled task, failed and stopped terminals become eligible when the task has no running attempts or pending results, including done results awaiting application and uncertain saved worker output. Retry deferred cleanup during reconciliation even after worktree removal. Preserve the attempt logs and worker events.
Why: Two launches can race, and a lost acknowledgement can hide a worker that already started.
Done: Submit twice and lose the first launch acknowledgement. A confirmed live worker is adopted once. An unconfirmed start never reports success or launches a second writer.
Done: Restart the supervisor while two phases, or two different checks in a single review cycle, are running. Both assignments remain distinct and neither is repeated.
Done: Stop one task and restart the supervisor. Only that task's workers stop. It shows Idle with the stop reason until explicitly resumed.
Done: Run two tasks with authorized intent. Interrupt a task driver and restart the daemon while a worker remains live and another has a saved result. Verify automatic reconciliation across both tasks with no duplicate calls. Stop one task explicitly, restart the daemon again and verify it stays Idle while the other task continues.
Done: Leave a successful worker terminal finished before its result is applied, then apply the result while terminal cleanup is temporarily unavailable. Verify reconciliation removes that terminal after application, including if the task has finished. Verify unapplied results retain their terminals.
Done: On an active task, fail validation and run a repair. Verify a rolled-back application, another attempt with the same phase name, and a repair from a different assignment or retry all leave the rejected terminal available. Commit the matching repair and verify reconciliation removes its rejected ancestors while preserving their logs and unrelated failed or stopped terminals.
Done: Verify cleanup leaves live terminals and terminals with any missing or mismatched identity field available for inspection. Close a task with a running sibling, a done sibling awaiting application, or uncertain saved worker output. Verify each condition defers failed and stopped terminal cleanup. Once the task has no pending work, verify reconciliation retries cleanup after worktree removal. It removes a confirmed stopped terminal without a saved result and a failed terminal with a nonzero exit even without a repair. Verify attempt logs and worker events survive.

## checks-and-review-first

Every review cycle applies any approved spec to `docs/spec/` and runs the union of `[checks].full` and `[checks].required` bound to exact HEAD alongside independent code review using the configured `reviewer` executor selected for the actual review range. In autonomous `runweld run`, checks and review precede E2E verification. After addressing eligible failures within the fix budget, the `verifier` runs every automated (non-manual) `## Done` case and skips cleanly when all Done cases are manual.
Why: Checks and independent review must cover the exact revision before verification, regardless of which model reviews it.
Done: Drive a task with automated Done cases through review. Verify full and required checks and the configured `reviewer` executor precede E2E verification, changing HEAD invalidates prior coverage, and a manual-only plan skips `verifier` cleanly.

## findings-and-bounded-fixes

Reviewers record structured findings (`defect`, `convention`, `observation`, `unjudged`) and explicit range completion through `runweld review finding` and `runweld review complete`; verifiers record Done case outcomes (`passed`, `failed`, `not-reached`) through `runweld review verify result` with verified capture paths. Open defects, convention violations, failed checks, and failed Done cases enter a single bounded fix list (`runweld review fix`); an item that survives its fix moves to Open for judge or human decision instead of looping indefinitely. Fix caps and round convergence limits are enforced solely in code and never stated as quotas in agent prose.
Why: Structured records eliminate free-text parsing ambiguity and prevent infinite fix or round loops.
Done: Record findings across all valid kinds (confirming invalid kinds are rejected), run a fix cycle where one defect recurs with `--again`, verify the surviving defect moves to Open, and verify `scripts/test test/shell/harness.test.sh` confirms no numeric fix/round quotas appear in agent prose.

## fresh-judge

Every judge verdict runs in a fresh `judge` executor context (inheriting Primary on tiered tasks or the ordinary default otherwise, unless `[executors.judge]` is overridden) reading the plan, review findings, check records, E2E outcomes, and recorded decisions. Both `reviewer` and `judge` may execute diagnostic or verification commands/scripts freely, while the Orchestrator deterministically verifies that tracked repository files and `HEAD` remain untouched (permitting untracked scratch/fixtures). The judge issues one of four verdicts: `pass` (opens `land`), `round` (opens a feedback round with judge notes in the judge's exact words, up to `[pipeline].max_auto_rounds`), `question` (pauses for explicit human input via `runweld judge answer`), or `evidence-owed` (requests missing reviewer or verifier evidence). Substantive verdicts map observable diff changes in `changes[]` (required non-empty on both autonomous and manual `judge verdict pass`, except explicit human round-limit overrides) to real existing `plan.md` or `spec.md` references (`plan_ref`: phase, Done case, spec rule, round, note, or decision), optionally justifying strictly necessary benign adjustments with `unplanned_ok: true` and `why`; bogus/nonexistent `plan_ref` citations fail validation (`bad-changes`), and unmapped blocking changes (`plan_ref: null`, `unplanned_ok: false`) are refused by `judge verdict pass` (unless overridden at the round limit) and mechanically downgrade an autonomous `pass` into a `round` with `off-plan` notes. After a human answers a `question` or owed evidence arrives, autonomous `runweld run` always invokes a fresh judge verdict on the updated evidence instead of reusing the prior verdict. At the configured auto-round limit the Engine waits for human direction. `runweld run <id> --grant-round` grants one additional round. A separate guard against consecutive Judge rounds can record a stopped verdict and escalate to landing and human review.
Why: A fresh judge uses the approved Primary assignment or its explicit exception while retaining independent verification, evidence and change mapping requirements.
Done: Drive an autonomous task where the judge returns `evidence-owed`, then `question`, then receives `runweld judge answer --text ...`; verify the engine gathers the owed evidence, pauses for the answer, re-invokes the judge after the answer, and proceeds to `land` and `human-gate` once the judge returns `pass`. Also verify an autonomous `pass` containing an unmapped blocking change is mechanically downgraded to `round` with an `off-plan` note, `judge verdict pass` requires non-empty `--changes-json` with real `plan_ref` targets (rejecting omitted lists, nonexistent phases/rules, and blocking unmapped changes), and `reviewer`/`judge` may create untracked diagnostic fixtures while tracked-file mutations are rejected.

## judge-after-every-round

Whether initiated by the judge (within `[pipeline].max_auto_rounds`) or by the human at `human-gate` via feedback notes (`runweld human-gate note add`), every feedback round implements the recorded notes in their author's words, opens a fresh review cycle, and ends with a fresh `judge` verdict before landing and publishing an updated human-gate page.
Why: Post-review changes can introduce regressions and must be re-verified and re-judged before acceptance.
Done: Add a human note at `human-gate`, run `build round start|report|done`, complete the fresh review cycle and judge `pass`, and verify landing and a new human-gate page supersede the earlier acceptance.

## human-check-guide

At `human-gate`, a validated review guide (`<task>/guide.md`) is published via `runweld human-gate page write` with the exact worktree/URL, manual Done cases to try, coordinator decisions recorded mid-build, any land-diff exception notes, any judge-noted unplanned changes (`## Unplanned changes noted by Judge`, covering justified `unplanned_ok` adjustments and unplanned changes deferred via round-limit override), and open items to accept or defer. Acceptance (`runweld human-gate accept` or `runweld approve`) binds to both the landed commit SHA and the published acceptance page revision hash (`--page-revision` for `human-gate accept` or `--revision` for `approve`).
Why: The human reviewer must know exactly what to verify and what trade-offs they are accepting, and acceptance must apply strictly to the version they actually read.
Done: Publish a human-gate page, verify `human-gate accept` succeeds with the current `--page-revision` and refuses if the page is rewritten or a new commit is added after the human loaded the page.

## context-handoffs-and-reports

At discovery checkpoint approvals (`clarify`, `prototype` via `runweld approve`) or on demand (`runweld handoff`), Runweld generates `<task>/handoff.md` capturing settled decisions and artifacts and resets the planner session ID so the next stage begins with clean context; approving `plan` clears planner session state before entering `build`. When a task finishes or closes, Runweld generates `<task>/report.md` summarizing outcomes, attempts, token usage, and timing.
Why: Clean stage handoffs prevent context bloat across discovery and planning, and structured reports give teams an audit trail and retrospective data.
Done: Run `runweld approve` on discovery stages and `runweld handoff`, confirm `<task>/handoff.md` is written and planner session ID resets; finish a task and confirm `<task>/report.md` is written.

## attempt-result

An agent attempt reaches `done` only with a saved, validated result. A result remains available until the Engine can apply it to the intended step. The task change, its history and the record of application take effect together.
Why: A crash between worker completion and a workflow transition must neither lose work nor repeat its effects.
Done: Interrupt a round after its result is saved. Resume twice on the same eligible revision. Verify one report, one new review cycle and no repeat call to the round implementer.
Done: Interrupt a review while recording three findings. After recovery each finding and the review completion appear exactly once.
Done: Interrupt a worker after a commit with no validated result. The task exposes the uncertain outcome and preserves the branch for inspection.

## round-authorship

Judge notes stay attributed to the judge even when a human authorizes another round. Only human feedback starts a human round. Starting a judge round preserves the consecutive judge round count. Root-cause sources apply only to eligible human notes in the active round.
Why: Misclassifying judge feedback can prevent a valid report from being recorded and bypass the consecutive round limit.
Done: Return a successful judge round with nonempty `note_sources` for judge notes. The report is recorded, no judge source changes, and the consecutive round count is preserved.
Done: Omit a required source on a human note. Closing the round fails until the missing source is recorded. No unrelated note changes.

## round-limit-decision

At the automatic round limit, wait for explicit direction. Granting one more round authorizes exactly that Judge round. Only an explicit grant for the pending decision may carry an optional multiline owner comment. Keep the Judge notes in their existing format, order and authorship. In both autonomous and guided implementer briefs, follow the notes with a separate `Owner comment` section containing the exact supplied text when present. Without a comment, preserve the existing grant behavior and brief.
Round history retains the text, owner attribution and round number. Recovery of the same authorized request preserves the comment exactly once and cannot grant a later round. All question, round limit, consecutive Judge round and approval safeguards still apply.
An authorized pass on the checked revision records the disposition of outstanding items, clears the matching limit, ends that Judge streak and continues through landing. Superseded Judge notes remain visible in history without becoming open human feedback.
Why: Owners can pass on external feedback without changing who wrote the findings. Either decision preserves outstanding risks and avoids repeating a decision already made.
Done: Grant a capped round with two Judge notes and a multiline owner comment -> both briefs show the unchanged notes followed by one verbatim owner block. The numbered Judge round identifies the owner text separately.
Done: Recover the authorized request before or after round creation and regenerate the brief -> one grant opens one round with one copy of the comment. A later grant without a comment has the original brief format and the earlier text remains in history.
Done: Supply a comment without a grant or against a superseded decision -> no round opens and no comment attaches to a later decision.
Done: Choose manual review with two Judge items outstanding. The next action continues landing. Both items appear in the guide, unrelated human notes remain open and acceptance still requires the human's approval.
Done: Change the reviewed revision or leave a required check failing. An override cannot bypass the existing guards.

## run-failure

An Engine failure leaves the task Blocked with the failed step, cause, log location and safe next action visible in the CLI and dashboard. Preserve the run log and attempt logs under the task's existing retention rules. Record operator notifications durably with the failure cause, deduplicate them and retry failed native Herdr delivery. Expose pending notifications in `runweld daemon status`, including when the UI is closed or native delivery is unavailable. A pending human decision shows Waiting on you.

A step marked `needs_inspection` or blocked by an unverified attempt or lease stays Blocked by default. After inspecting the evidence, the operator may explicitly acknowledge the blocker with `runweld run [TASK_ID] --clear-blocker` and resume that step if eligible. Approval, live worker and round limit guards still apply.

Run status applies to its recorded stage and checkpoint. A later stage or newer checkpoint, including a new question in the same stage, supersedes earlier failed, stopped or orphaned run status in `runweld task status`, `runweld next` and the dashboard.
Why: A vanished terminal or undelivered notification must leave enough information to diagnose the run.
Done: Fail the transition after a successful attempt and close the client. Check `next`, task status and the dashboard after restart. Each shows the failure, the run log is readable and the notification describes the error.
Done: Fail native Herdr notification delivery with the UI stopped and interrupt the daemon before delivery succeeds. Verify `runweld daemon status --json` lists the pending notification with its cause and next action. Restart the daemon with native delivery available and verify it retries and clears the pending notice on delivery.
Done: Interrupt a step with uncertain effects and repeat with an unverified attempt or lease. Verify daemon restart and plain `run` leave the task Blocked without dispatch. After inspection, verify `run --clear-blocker` resumes the eligible step and still refuses dispatch if an approval is missing, a live worker owns the work, or the round limit is active.
Done: Leave failed, stopped or orphaned run status and advance the task to a later stage through the CLI. Repeat by recording a new human question at the same stage as the old run status. Verify `task status`, `next` and the dashboard show the current stage and report Waiting on you for the new question.

## recovery-evidence

Check each saved result against the current task, step and approved inputs. Exclusive changes require the recorded resulting revision. Review and judgment require the exact assessed revision or range. Parallel phases must still satisfy branch, territory, grant and check rules. Watch for worker and provider stalls. A stall, a lost worker with no usable result or an uncertain side effect leaves the task Blocked for investigation.
Why: A sibling phase may legitimately advance the branch, while an unrelated change can invalidate evidence.
Done: Phase B commits after phase A finishes. Accept A's pending report if its commits remain on the branch and its territory and checks pass. Reject an out-of-scope edit or missing commit.
Done: Advance the branch after a verdict or interrupt landing during a rewrite. Preserve the backup and block stale application or blind replay.
Done: Simulate an unresponsive worker, then an unavailable host. Surface the affected attempt and its last evidence without launching a replacement on a timeout alone.
Done: Stall a provider while its worker still responds. Verify the watchdog records a blocker and a durable notification with the cause, preserving the attempt for inspection.

## session-scope

During preparation (`clarify`, `prototype`, `plan`), `planner` reuses a single task-scoped session (`planner`) across scout follow-ups, human replies, and plan drafting until `handoff`, `plan import`, `plan approve`, or an executor/permission change invalidates it. Each build phase starts with a separate implementation session. Compatible retries after a grant or result correction can resume that phase. Sequential review fixes and feedback rounds share a separate implementation session within the task. Every `scout`, `prototyper`, `reviewer`, `verifier`, `judge`, `lander`, and `reporter` starts fresh (active workspace roles run with command execution access; `reviewer` and `judge` are verified for tracked-file and `HEAD` immutability; `reporter` runs tool-less over recorded facts). Session reuse never changes approved permissions or replaces the current brief.
Why: Preparation and related build corrections benefit from continuity while reconnaissance, parallel phases, prototyping, and independent assessments need isolation.
Done: Run hot `planner` across `clarify` -> `scout` follow-up -> `prototype` -> `plan` and verify the same planner session resumes, while `scout` and `prototyper` start cold and `handoff` or `plan approve` invalidates the planner session.
Done: Run two phases concurrently and grant one an extra path. Only that phase resumes its own context. A later fix and round share a separate session. Rechecks and verdicts all use distinct sessions.
Done: Change the provider or invalidate a session. No incompatible context is reused and no completed work is redispatched.

## reviewer-by-range

On tiered tasks a review from the task base is Full and uses Primary, including a later full review after rewritten history. A review from a usable pre-fix revision or the previous cycle's last completed review revision is Delta and uses Secondary. If the intended incremental baseline is unavailable, equal to HEAD or no longer an ancestor, use the full task range. A shared Reviewer override applies in either mode. The cycle number and retry count never select the model.
The brief, worker and recorded evidence agree on the assignment, range and executor. A technical retry or recovery retains that selection. Evidence for a different range cannot complete the assignment.
Why: Workload depends on the changes under review. A repeated full review needs the same coverage as the first one.
Done: Review a new task, verify a fix, then review a later cycle from a valid previous review -> Full, Delta, Delta. Rewrite away the baseline -> Full. Repeat with a pinned model -> same ranges, one model throughout.
Done: Retry a Delta and replay its saved result -> one completion for the original range. Change the baseline while keeping HEAD and assignment ID -> stale evidence cannot complete a Full review.

## step-evidence

Derive automated case outcomes from complete step evidence on the checked revision. A required failure remains failed and an unreachable requirement remains unverified. Retain the identity of retried failures.
Why: A passing final step cannot erase an earlier failure.
Done: Compare two same-stack tasks → requirements determine dependencies, input, data, interactions, mocks, expected effect and cleanup. Reject an incomplete scenario. A launch alone cannot prove success.
Done: Break an obligatory interaction → record failure even with later success or a returned FAILED value, continue independent steps and retain evidence. Unavailable stays not reached. Missing, contradictory or stale evidence cannot pass. A repaired rerun identifies the original failure.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

## fifo-admission

Queue ready agents and engine checks independently in durable arrival order. Exclude queue time from timeouts, preserve ownership across restarts and release only confirmed idle resources.
Why: Parallel tasks must avoid oversubscription, duplicate work and starvation.
Done: Start five tasks across two projects → at most two agents and one check run concurrently by default. Each queue advances independently in arrival order.
Done: Request three independent phases → two work, the third queues. Seven checks run one by one. Waiting consumes no execution timeout.
Done: Enter Needs You → slots and expendable owned processes are released. Preserve approved previews and workspace for resume.
Done: Restart the daemon during work → retain order and running workers without duplicates. Unknown workers hold capacity. Retry a confirmed lost check once without blindly repeating agent work.
Done: Stop a mixed task → withdraw queued work, release slots after confirmed exit and resume at the tail.
