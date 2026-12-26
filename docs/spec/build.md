# Build

About: Autonomous and guided execution of an approved plan through phases, review, judge, rounds, and human gate.

## state-through-commands

Validate every stage transition against stored state and recorded evidence. A note cannot complete pending implementation, skip dependencies, or excuse missing required verification. A task may be cancelled at any active stage.
Why: Skipping transitions or relying on unverified notes lets unfinished work slip through as complete.
Done: Attempt to advance past unfinished phases, unmet waits, missing checks, or unverified steps (including via a note) -> every transition is refused.
Done: Cancel an active task at any stage -> history and evidence are preserved without launching an agent, while optional prototype, spec, and rounds remain optional.

## parallel-phase-execution

Each phase declares explicit file ownership (`Territory:`) and prerequisites (`Waits:`); independent phases with overlapping territories are rejected at `plan compile`. Ready independent phases run concurrently (up to `--max-parallel`, default 3) in isolated workspaces so parallel builds never interfere with each other, and integrate back onto the task branch in deterministic ascending phase order. A merge conflict aborts cleanly, leaves the task branch clean, blocks the phase, and preserves the phase workspace for inspection.
Why: Explicit file ownership and isolated parallel execution prevent concurrent phases from corrupting each other's work or staging conflicts on the task branch.
Done: Compile a plan with overlapping independent territories -> refused. Run two independent non-overlapping phases and one dependent phase -> independent phases run concurrently in isolation and integrate in ascending phase order, a conflict aborts cleanly while preserving the phase workspace, and the dependent phase starts only after both close.

## phase-done-checked

Require Git evidence, clean owned paths, Territory and grants, satisfied Waits, and at least one passing real (non-no-op) local check covering the phase's territory (chosen by the Implementer from project `[checks].phase` candidates or optional `[checks.phases]` hints) before closing a phase. Reject empty check reports, failed checks, no-op commands, and check commands targeting an unwaited parallel sibling phase's territory. Reserve global checks for integrated Review.
Why: Concurrent phases must be independently verified with real territory-scoped checks without forcing rigid upfront command bindings or failing from unrelated parts of the repository.
Done: Run two independent phases -> each phase chooses and reports passing local checks for its territory (with or without optional `[checks.phases]` hints), while empty reports, failed checks, no-op commands, and commands targeting an unwaited sibling territory are rejected; integration respects waits, and Review catches cross-phase defects with all mandatory checks.

## autonomous-ioc-engine

During preparation (`clarify`, `prototype`, `plan`), `runweld run [TASK_ID] --prep` or `--message TEXT` drives a reactive planner loop that can dispatch parallel scouts or a prototyper, record human questions, process staged external plans (`runweld plan import`), and validate optional product rule changes alongside the plan before stopping at Iron Gate #1 (`plan approve`). Once approved, `runweld run [TASK_ID]` drives build, review, judge, and landing autonomously through the same CLI transition guards as guided execution, enforcing tracked-file immutability on reviewers and judges and pausing for blockers, human decisions, and Human Gate (Iron Gate #2).
Why: Putting workflow transitions in deterministic code guarantees autonomous and guided runs obey identical guards instead of relying on fragile prompt compliance.
Done: Start an approved plan with `runweld approve <id> --revision <rev> --detach` -> ready phases start (independent phases in parallel), and a passing run publishes a review guide and pauses at `human-gate`. Repeat with `runweld run` on an already approved plan.

## live-process-recovery

Maintain exclusive workspace ownership per task and a distinct, task-grouped terminal for each agent attempt. Reserve work before dispatch and confirm worker identity before reporting a start. On startup and periodically, reconcile reservations, live workers, and pending results across active tasks with authorized run intent before scheduling new work; never auto-schedule unrequested, explicitly stopped, decision-blocked, or completed tasks. `runweld stop [TASK_ID]` stops only that task until explicitly resumed; closing a terminal client or restarting the UI leaves active execution running.

Stream redacted live worker status and keep terminal cleanup conservative: remove a finished worker's terminal only after its result is durably recorded and its terminal identity is unambiguously verified. While a task is active, keep failed, stopped, or mismatched terminals available for inspection until a matching repair attempt succeeds and is recorded. Once a task closes with no running work or pending results (including unapplied results or uncertain worker output), clean up remaining confirmed terminals — retrying after workspace removal if needed — while always preserving attempt logs and events.
Why: Concurrent launches and lost acknowledgements can duplicate writers or hide running workers, while premature terminal removal destroys evidence needed to diagnose or recover failures.
Done: Submit twice and lose the first launch acknowledgement -> a confirmed live worker is adopted once, and an unconfirmed start never reports success or launches a second writer.
Done: Restart the daemon while concurrent phases or review checks are live -> active assignments stay distinct with no duplicate dispatch; stop one task explicitly and restart again -> only that task stays Idle while other tasks continue.
Done: Finish a worker before its result is recorded, then record the result while cleanup is temporarily unavailable -> the terminal stays available until recording commits and is removed by reconciliation afterward.
Done: Fail validation on an active task and repair it -> unrelated or rolled-back retries leave the failed terminal intact; committing the matching repair removes rejected ancestors while preserving logs and unrelated failed or stopped terminals.
Done: Close a task while a sibling is running, unapplied, or uncertain -> cleanup defers until no pending work remains, retries after workspace removal, leaves ambiguous or mismatched terminals for inspection, and preserves attempt logs and events.

## checks-and-review-first

Every review cycle applies any approved spec to `docs/spec/` and runs the deduplicated union of `[checks].full` and `[checks].required` bound to the exact `HEAD` alongside independent code review using the configured reviewer for the review range. Checks and review precede E2E verification; once eligible failures are resolved, the verifier runs every automated `## Done` case and skips cleanly when all Done cases are manual.
Why: Mandatory checks and independent review must validate the exact revision before verification runs.
Done: Drive a task with automated Done cases through review -> full and required checks and independent review precede E2E verification, changing `HEAD` invalidates prior coverage, and a manual-only plan skips verification cleanly.

## check-fault-classification

Before invoking independent review or opening a fix cycle, Runweld classifies every non-zero review check outcome using persisted failure evidence and the recorded baseline (never re-running baseline during review) into `environment_error`, `transient_error`, `known_baseline_failure`, `code_failure`, or `unknown`, persisting the classification, reason, redacted evidence, baseline match, explicit uncertainty, and next step. A `transient_error` gets one bounded automatic retry without spending a fix or judge round and blocks with diagnostics if it fails again. An `environment_error` blocks with cause, evidence, and recovery instructions without opening a fix, consuming a judge round, or running the reviewer, keeping mandatory checks unsatisfied until a rerun passes; recovering the environment on the same `HEAD` preserves prior review coverage and never launches an empty-diff review. A `known_baseline_failure` matching an accepted baseline command and failure signature is surfaced separately for reviewer, judge, and owner rather than routed to a fix, while a new failure on the same command routes normally. An `unknown` failure routes to a fix with an explicit uncertainty note when baseline passed cleanly, and blocks with diagnostics when baseline is missing or did not pass. Unavailable verification requirements block only the Done cases that declare them without misclassifying unrelated checks or cases.
Why: Routing broken environments, transient glitches, or accepted baseline failures into code fixes wastes rounds, corrupts healthy code, and hides real recovery steps.
Done: Trigger a native ABI mismatch (`NODE_MODULE_VERSION` / `ERR_DLOPEN_FAILED`) on a reviewed revision -> classified as `environment_error` and blocked without fix, reviewer, or round; fix the environment and resume on the same `HEAD` -> the check passes with no code edits, no fix, no round spent, and no empty-diff review.
Done: Trigger a `code_failure`, a `transient_error` (passing on retry and failing twice), a `known_baseline_failure` vs. a new regression on the same command, an ambiguous `unknown` failure with and without a clean baseline, and an unavailable verification requirement -> each routes strictly according to its classification and dependency scope.

## findings-and-bounded-fixes

Reviewers record structured findings (`defect`, `convention`, `observation`, `unjudged`) and explicit range completion through `runweld review finding` and `runweld review complete`; verifiers record Done case outcomes (`passed`, `failed`, `not-reached`) through `runweld review verify result` with verified capture paths. Full reviews cross-check the full build diff against approved `## Done` items and `<task>/spec.md` rule deltas in one complete pass, recording per-requirement coverage (`verified`, `missing`, `deferred_to_verifier`, `deferred_to_human`, `unverified`) where every `missing` requirement must have a matching `defect`, non-verified/deferred items stay explicitly surfaced to the Judge rather than counted as verified, and all independent findings are reported together. Delta reviews stay strictly scoped to the fix or round diff plus addressed items and open gaps without requiring full-plan coverage. Open defects, convention violations, failed checks, and failed Done cases enter one bounded fix cycle (`runweld review fix`); any item that survives its fix moves to Open for judge or human decision instead of looping indefinitely. Fix and round limits are enforced solely in code and never stated as numeric quotas in agent prose.
Why: Structured records and single-pass full coverage catch independent defects and missing planned items together without wasting fix rounds or turning Delta reviews into full re-audits, while bounding fix loops cleanly.
Done: Record findings across all valid kinds (confirming invalid kinds are rejected), run a fix cycle where one defect recurs with `--again` -> the surviving defect moves to Open, and `scripts/test test/shell/harness.test.sh` confirms no numeric fix or round quotas appear in agent prose.
Done: Run a Full review with independent diff defects, a missing planned Done item, and deferred E2E/manual checks -> all findings and coverage statuses record in one pass, omitting a requirement or marking one `missing` without a matching defect is rejected, a subsequent Delta review validates without full-plan coverage, and the Judge brief surfaces non-verified coverage clearly.

## fresh-judge

Every judge verdict runs in a fresh context using the approved judge executor, reading the plan, review findings, check records, verification outcomes, and recorded decisions. Reviewers and judges may run diagnostic commands freely, while tracked repository files and `HEAD` remain unchanged. The judge issues one of four verdicts: `pass` (opens `land`), `round` (opens a feedback round in the judge's exact words up to the configured auto-round limit), `question` (pauses for explicit human input via `runweld judge answer`), or `evidence-owed` (requests missing review or verification evidence).

Substantive verdicts must map observed diff changes to real plan, spec, round, note, or decision references (or explicitly justify strictly necessary benign adjustments). Nonexistent references fail validation, and unmapped blocking changes cannot pass without an explicit round-limit override (in autonomous runs, an unmapped blocking change converts `pass` into a feedback round). After a human answers a question or owed evidence arrives, autonomous execution always invokes a fresh judge verdict on the updated evidence. At the auto-round limit or consecutive-round guard, execution pauses for explicit human direction (`--grant-round` grants one more round, or an explicit override escalates to landing and human review).
Why: Fresh, isolated judgment prevents stale context or unapproved scope drift from passing review silently.
Done: Drive a task where the judge returns `evidence-owed`, then `question`, then receives `runweld judge answer` -> the engine gathers owed evidence, pauses for input, re-invokes a fresh judge after the answer, and proceeds to `land` and `human-gate` once `pass` is returned.
Done: Submit a `pass` with an omitted change list, a nonexistent plan/spec reference, or an unmapped blocking change -> manual `judge verdict pass` refuses each, an autonomous `pass` with an unmapped blocking change downgrades to a feedback round, and tracked-file edits by `reviewer` or `judge` are rejected while untracked diagnostic files are permitted.

## judge-after-every-round

Whether initiated by the judge (within the auto-round limit) or by the human at `human-gate` via feedback notes (`runweld human-gate note add`), every feedback round implements the recorded notes in their author's words, opens a fresh review cycle, and ends with a fresh judge verdict before landing and publishing an updated human-gate page.
Why: Post-review edits can introduce regressions and must be re-verified and re-judged before acceptance.
Done: Add a human note at `human-gate`, run a round through `build round start|report|done`, complete fresh review and judge `pass` -> landing and a new human-gate page supersede the earlier acceptance.

## human-check-guide

At `human-gate`, Runweld publishes a validated review guide (`<task>/guide.md`) via `runweld human-gate page write` listing the exact worktree or URL, manual Done cases to check, mid-build decisions, any landing diff exceptions, any judge-noted unplanned changes, and open items to accept or defer. Acceptance (`runweld human-gate accept` or `runweld approve`) binds strictly to both the landed commit and the published guide revision.
Why: The human reviewer must know exactly what to verify and which trade-offs they are accepting, and acceptance must cover only the version they actually read.
Done: Publish a human-gate page -> `human-gate accept` succeeds with the current revision and refuses if the page is rewritten or a new commit is added afterward.

## context-handoffs-and-reports

At discovery checkpoint approvals (`clarify`, `prototype` via `runweld approve`) or on demand (`runweld handoff`), Runweld generates `<task>/handoff.md` capturing settled decisions and artifacts and starts the next stage with clean planner context; approving `plan` clears planner context before entering `build`. When a task finishes or closes, Runweld generates `<task>/report.md` summarizing outcomes, attempts, token usage, and timing.
Why: Clean stage handoffs prevent context bloat across preparation, and structured reports preserve an audit trail for retrospectives.
Done: Run `runweld approve` on discovery stages and `runweld handoff` -> `<task>/handoff.md` is written and planner context resets; finish a task -> `<task>/report.md` is written.

## attempt-result

An agent attempt reaches `done` only with a saved, validated result. A result remains available until the Engine can apply it to the intended step. The task change, its history, and the record of application take effect together.
Why: A crash between worker completion and a workflow transition must neither lose work nor repeat its effects.
Done: Interrupt a round after its result is saved and resume twice on the same eligible revision -> one report, one new review cycle, and no repeat call to the round implementer.
Done: Interrupt a review while recording three findings -> after recovery each finding and the review completion appear exactly once.
Done: Interrupt a worker after a commit with no validated result -> the task exposes the uncertain outcome and preserves the branch for inspection.

## round-authorship

Judge notes stay attributed to the judge even when a human authorizes another round. Only human feedback starts a human round. Starting a judge round preserves the consecutive judge round count. Root-cause sources apply only to eligible human notes in the active round.
Why: Misclassifying judge feedback as human feedback can reject valid reports and bypass the consecutive round limit.
Done: Return a successful judge round with root-cause entries for judge notes -> the report is recorded, no judge attribution changes, and the consecutive judge round count is preserved.
Done: Omit a required root-cause source on a human note -> closing the round fails until the missing source is recorded, without altering unrelated notes.

## round-limit-decision

At the automatic round limit, execution waits for explicit owner direction. Granting one more round authorizes exactly that Judge round and may carry an optional multiline owner comment while keeping the Judge notes unchanged in format, order, and authorship; both autonomous and guided implementer briefs show the Judge notes followed by a separate verbatim `Owner comment` section when supplied. Recovery preserves the comment once and cannot authorize a later round, and all question, consecutive-round, and approval guards still apply.

Choosing an authorized override on the checked revision records the disposition of outstanding items, clears the limit, ends the Judge streak, and continues through landing while keeping superseded Judge notes visible in history without turning them into open human feedback.
Why: Owners need to add guidance or proceed to human review without overwriting Judge authorship, losing outstanding risks, or re-authorizing later rounds by mistake.
Done: Grant a capped round with two Judge notes and a multiline owner comment -> both briefs show unchanged Judge notes followed by one verbatim owner block, and recovery creates one round with one copy of the comment; a comment without a grant or against a superseded decision is refused.
Done: Choose manual review with two Judge items outstanding -> landing proceeds, both items appear in the guide, unrelated human notes stay open, and changing the revision or leaving a required check failing still blocks override.

## run-failure

An Engine failure leaves the task `Blocked` with the failed step, cause, log location, and safe next action visible in the CLI and dashboard, while preserving run and attempt logs under retention rules. Operator notifications are recorded durably with the failure cause, deduplicated, retried if native delivery fails, and surfaced in `runweld daemon status` even when the UI is closed. A pending human decision shows `Waiting on you`.

A step blocked pending inspection (or by an unverified attempt or workspace lease) stays `Blocked` by default until the operator explicitly acknowledges it with `runweld run [TASK_ID] --clear-blocker`, while approval, live worker, and round-limit guards still apply. Run status applies only to its recorded stage and checkpoint: advancing to a later stage or recording a new checkpoint (such as a new human question) supersedes earlier failed, stopped, or orphaned run status in `task status`, `next`, and the dashboard.
Why: A vanished terminal, undelivered alert, or stale error must never hide why a run stopped or misstate the task's current state.
Done: Fail a transition after a successful attempt and close the client -> `next`, `task status`, and the dashboard show the failure, readable run log, and error notification; when native delivery fails, `runweld daemon status --json` exposes the pending notice and clears it once retried delivery succeeds.
Done: Interrupt a step with uncertain effects or an unverified lease -> daemon restart and plain `run` stay `Blocked`; `run --clear-blocker` resumes the eligible step while still refusing if approval is missing, a live worker owns the work, or the round limit is active.
Done: Advance a task past an earlier failed, stopped, or orphaned run status (or record a new human question at the same stage) -> `task status`, `next`, and the dashboard reflect the current stage and show `Waiting on you` for the new question.

## recovery-evidence

Check each saved result against the current task, step, and approved inputs. Exclusive changes require the recorded resulting revision; review and judgment require the exact assessed revision or range; parallel phases must still satisfy branch, territory, grant, and check rules. Watch for worker and provider stalls, distinguishing an active child test or check process from a stalled worker and surfacing last activity, new commits, uncommitted files, saved results, and missing local checks.

When a timed-out or interrupted build phase leaves no structured result but has clean, strictly in-territory commits descending from its base revision with no external `HEAD` rewrite, no live process, and no explicit user stop, verify only the missing pre-configured `[checks.phases]` checks against `HEAD` when present and apply the phase once without re-running the implementer; when no pre-configured `[checks.phases]` commands exist, or if any check fails or the state is unsafe, ambiguous, dirty, out-of-territory, or explicitly stopped, preserve all commits and files and leave the task `Blocked` with actionable owner options.
Why: A sibling phase may legitimately advance the branch and a timed-out implementer may already have finished committing valid work, whereas blind re-runs waste work and unrelated changes, dirty trees, unverified commits, or silent stalls can corrupt evidence.
Done: Phase B commits after phase A finishes -> accept A's pending report if its commits remain on the branch and its territory and checks pass; reject an out-of-scope edit or missing commit.
Done: Advance the branch after a verdict or interrupt landing during a rewrite -> preserve the backup and block stale application or blind replay.
Done: Simulate an unresponsive worker, an unavailable host, or a stalled provider -> record a blocker and durable notification distinguishing a running check from a stalled worker without blindly launching a replacement on timeout alone.
Done: Time out or interrupt a build phase after clean in-territory commits before its structured result -> when pre-configured `[checks.phases]` exist, run only the missing checks and apply the phase once across restarts without re-running the implementer; when none are pre-configured, or on dirty files, out-of-territory edits, foreign `HEAD` changes, or explicit user stop, block safely while preserving commits and files.

## session-scope

During preparation (`clarify`, `prototype`, `plan`), `planner` reuses one task-scoped session across scout follow-ups, human replies, and plan drafting until `handoff`, `plan import`, `plan approve`, or an executor/permission change invalidates it. Each build phase starts its own implementation session, resuming only on compatible retries after a grant or result correction; sequential review fixes and feedback rounds share a separate implementation session. Every `scout`, `prototyper`, `reviewer`, `verifier`, `judge`, `lander`, and `reporter` starts fresh. Session reuse never widens approved permissions or overrides the current brief.
Why: Preparation and related build fixes benefit from continuity, while reconnaissance, parallel phases, prototyping, and independent assessments require clean isolation.
Done: Run `planner` across `clarify` -> `scout` -> `prototype` -> `plan` -> the same planner session resumes while `scout` and `prototyper` start fresh, and `handoff` or `plan approve` invalidates it.
Done: Run two phases concurrently and grant one an extra path -> only that phase resumes its own session; a later fix and round share a separate session; reviews and verdicts start fresh; changing provider invalidates reuse without redispatching completed work.

## reviewer-by-range

On tiered tasks a review from the task base is Full and uses Primary, including a later full review after rewritten history. A review from a usable pre-fix revision or the previous cycle's last completed review revision is Delta and uses Secondary. If the intended incremental baseline is unavailable, equal to `HEAD`, or no longer an ancestor, fall back to the full task range. A shared Reviewer override applies in either mode; cycle number and retry count never select the model. The brief, worker, and recorded evidence must agree on the assignment, range, and executor; evidence for a different range cannot complete the assignment.
Why: Review effort depends on the actual changes under review, and a repeated full review requires the same depth as the first.
Done: Review a new task, verify a fix, then review a later cycle from a valid prior review -> Full, Delta, Delta; rewrite away the baseline -> Full; repeat with a pinned model -> same ranges, one model throughout.
Done: Retry a Delta and replay its saved result -> one completion for the original range; change the baseline while keeping `HEAD` -> stale evidence cannot complete a Full review.

## step-evidence

During Review, `verifier` inspects `## Done`, the actual implementation, and the configured `[runtime]` and `[requirements]` harness to author and execute clear ordered verification steps against the built system. Derive automated case outcomes from those complete per-step receipts on the checked revision with fresh non-empty captures, zero secret values, and explicit disclosure of any mock or substitution used: a failure or captured error stays `failed` even if later steps pass, an unreachable requirement stays `not-reached`, and retried failures retain the identity of the original failure.
Why: Verifier-authored steps adapt cleanly to the real implementation without rigid upfront scripts, while hard evidence invariants ensure a passing final step cannot erase an earlier failure or fabricate an untested requirement.
Done: Run automated Done cases -> verifier records ordered steps with fresh non-empty captures and discloses any mock used; break an interaction -> record `failed` even with a later passing step, continue independent steps, and retain evidence; unavailable requirements stay `not-reached`; missing, reused, secret-bearing, invalid-mock, or contradictory evidence cannot pass; a repaired rerun identifies the original failure.

## fifo-admission

Queue ready agents and engine checks independently in durable arrival order. Exclude queue wait time from execution timeouts, preserve ownership across restarts, and release capacity only after confirmed resource exit.
Why: Parallel tasks sharing one host must avoid oversubscription, duplicate work, and starvation.
Done: Start five tasks across two projects -> at most two agents and one check run concurrently by default, advancing independently in arrival order; queue wait time consumes no execution timeout.
Done: Enter a human wait or stop a task -> withdraw queued work, release idle slots after confirmed exit while preserving workspace and approved previews, and resume stopped work at the tail; restart the daemon mid-run -> preserve order and running workers without duplicates, retrying a confirmed lost check once without blindly repeating agent work.

## branch-divergence-guard

Before running expensive review checks, independent code review, E2E verification, or landing rewrites, inspect live divergence between the task branch and `[finish].target` read-only (without touching working trees, branches, or the Git index). When `[finish].target` has not moved ahead of the task branch, proceed with zero extra stops. When `[finish].target` has moved ahead, run an in-memory merge conflict probe across all finish modes (`ff-only`, `no-ff`, and `merge-request`) and block only when conflicts exist; when the probe is clean, surface a non-blocking warning with ahead commit counts and overlapping paths and continue toward Human Gate. Autonomous blockers record the structured divergence cause and next sync step, notify the owner, and never auto-rebase or rewrite user commits.
Why: Catching real merge conflicts before review, verification, and landing avoids wasted compute and stale evidence while keeping non-conflicting parallel worktree tasks moving under `ff-only`, `no-ff`, and `merge-request`.
Done: Merge parallel task 1 into `main` with non-conflicting changes under `ff-only` -> task 2 surfaces a non-blocking divergence warning with ahead counts and overlapping paths and proceeds through review checks, verification, judge, and landing toward Human Gate without mutating branches or worktrees.
Done: Advance `main` with conflicting changes under `ff-only`, `no-ff`, or `merge-request` -> task 2 blocks before review checks, verification, or landing with the exact conflicting file list and a durable notification without mutating branches or worktrees.

## approved-checks-guard

Before Review and before Judge acceptance, Runweld deterministically inspects the task diff (`base..HEAD`) against approved `plan.md`, `<task>/spec.md`, and `run.toml` to flag unplanned weakening of checks, guardrails, or reference baselines: relaxed or removed CI/linter/typecheck/check-runner rules, added test disables/skips/lint-or-type suppressions or deleted test assertions without replacement, loosened timeouts/retries/thresholds, and modified reference snapshots/baselines (explicitly distinguishing baseline edits with zero product code changes from edits alongside product code). Adding regression tests, moving or extracting test helpers while preserving assertions, and changes explicitly declared in approved plan/spec pass with zero blocking items and zero lines added to briefs. Any unplanned weakening is surfaced in `review` and `judge` briefs and mechanically blocks `judge verdict pass` until reverted/fixed or explicitly approved as a task- and revision-scoped deviation via `runweld review deviation approve` (recording old value, new value, reason, approver, timestamp, and exact `HEAD` on task state and surfacing the audit trail in `guide.md` without excusing unrelated weakenings, later revisions, or future tasks).
Why: Quietly skipping tests, raising timeouts, loosening linters, or swapping golden snapshots to make checks pass undermines approved quality bars unless the owner explicitly reviews and authorizes the exact deviation.
Done: Introduce an unplanned timeout increase or `@unittest.skip` / `# noqa`, or modify a baseline/snapshot with zero product code changes -> flagged pre-review (with `product_changed: false` for baseline-only swaps), surfaced in reviewer and judge briefs, and mechanically blocks `judge verdict pass` until reverted or approved for that exact item and `HEAD`.
Done: Approve one deviation with `runweld review deviation approve` -> records old/new/reason/head audit trail, unblocks that item, surfaces in `guide.md`, and still blocks unrelated weakenings or subsequent regressions; planned config changes, new regression tests, and assertion-preserving test helper refactors produce zero blocking items and zero brief lines.

## check-reuse-receipts

Every recorded review check carries a deterministic, secret-free equivalence receipt bound to the exact command string, exact `HEAD` commit SHA, clean tracked worktree fingerprint, runtime/environment digest (probed tool versions plus sorted relevant env key names and hashed non-secret tool paths, never secret values), and optional parameters/fixture identifier. Passing clean receipts are reusable across roles (`engine`, `reviewer`, `verifier`, `judge`) on unchanged state without re-executing, concurrent identical check requests coalesce onto a single in-flight execution, and `<task>/report.md` distinguishes actual executions (`executed`) from reuses (`reused`). Baseline preflight results, failed, non-zero, interrupted, or dirty-tree runs are never eligible for reuse; changing `HEAD`, making uncommitted local edits, changing runtime versions, changing fixtures/parameters, or explicitly requesting `--force` / `--reason` triggers a fresh run. Reviewer, Verifier, and Judge briefs surface only an ultra-compact one-line receipt per verified passing check plus one concise instruction sentence without log or environment dumps.
Why: Re-running identical build/test commands across roles wastes time and compute, while loose caching or verbose brief dumps risks stale evidence and context bloat.
Done: Request the same passing check from Engine, Verifier, and Judge on unchanged state -> executes once, reuses cleanly, and `<task>/report.md` distinguishes `executed` vs `reused`; change `HEAD`, edit locally, change runtime version, change fixture/params, or pass `--force` -> triggers a fresh execution; issue concurrent identical requests -> coalesced to one execution; baseline/failed/interrupted/dirty runs never reuse; briefs stay compact with zero secret values persisted.

## defect-severity-and-anti-churn

Every review finding carries both its kind (`defect`, `convention`, `observation`, `unjudged`) and a structured severity tier (`critical`, `major`, `minor`, `improvement`; defaulting to `major` for `defect`/`convention`, `improvement` for `observation`, and `minor` for `unjudged`). `critical` and `major` findings always block `judge verdict pass` (except explicit human round-limit overrides); `minor` findings require an explicit Judge disposition and may be deferred with recorded risk surfaced in `<task>/guide.md` and `<task>/report.md`; `improvement` findings never open Fix on their own. Mandatory failures (failed required checks, missing required Done coverage items, or broken spec rules) cannot be downgraded below `major`.

Runweld tracks defect recurrence across fixes and cycles via explicit `again` links and normalized rule/symptom matching without conflating distinct defects in the same file, deduplicating within a single review pass and never incrementing recurrence on re-verification without an intervening fix. First occurrences open normal local Fixes; second occurrences pass full prior failure history and require root-cause analysis plus adjacent-case checks. When a post-fix review introduces a new blocking defect or reopens a prior finding in a file/area just modified by an earlier fix (same-area churn), or when the same blocking defect recurs after repeated failed fixes, local Fix loops stop immediately without raising round limits and hand off to Judge with structured recurrence and area-churn history. Judge can force a Full review from task base via `evidence-owed` (`--owed reviewer --reviewer-scope full`), order a root-cause `round`, or escalate a revised approach to the human owner via `question` (enforced once a blocking defect hits repeated recurrence).
Why: Differentiating blocking defects from polish, injecting failure history on retries, and stopping same-area oscillation or repeated local patch loops prevents whack-a-mole churn while preserving explicit risk decisions.
Done: Record mixed `critical`, `major`, `minor`, and `improvement` findings -> `improvement` never opens Fix, `critical`/`major` block `pass`, `minor` can be explicitly deferred with recorded risk, and downgrading a mandatory failure is refused.
Done: Repeat a defect under rephrased wording after repeated failed fixes -> recognized across passes without inflating on single-pass duplicates or fix-free rechecks, local Fix stops without raising limits, and Judge enforces human escalation via `question`.
Done: Fix defect A in a file and introduce a distinct blocking defect B in the same file -> distinct defects are not conflated, same-area churn stops local Fix and hands off to Judge, and Judge `evidence-owed` with `reviewer_scope: "full"` forces a Full Primary review from task base.

## visual-design-verification

Visual conformance to an agreed prototype or reference design is verified in Review as a standard `## Done` acceptance criterion using the task's configured `[runtime]` and `[requirements]` harness (with project verification environment and comparison method declared in project capabilities/runtime and minor pixel tolerance allowed so identical-outcome refactors pass). Tasks with no visual requirements add no visual checks, visual match alone never satisfies non-visual E2E criteria, and Build phase checks remain scoped to each phase's isolated territory without full-system startup or full visual suites.

When a task has visual requirements, Review verification confirms that required data and the target state are actually present before comparing, aligns comparable capture conditions (viewport, theme, scale, system insets, scroll position, and animation moment; re-capturing on mismatch and never counting missing-data or incomparable frames as passed), compares against the already-agreed reference version, and records per compared state the reference version, actual capture, observed differences, and verdict distinguishing `match`, `reference_update`, `accepted_deviation`, `regression`, `not_comparable`, and `missing_data`. Discrepancies route through standard Fix and Judge rounds with Judge receiving direct access to both actual captures and agreed reference/prototype images, escalating to the human only on genuine product questions or round limits.
Why: Treating design conformance as an ordinary Review acceptance criterion catches real visual regressions on populated, comparable states without inventing a heavy separate subsystem or burdening non-visual tasks and isolated Build phases.
Done: Record a visual verification step with missing data, incomparable capture conditions, or an unexpected visual regression -> passing is refused, `missing_data` / `not_comparable` / `regression` fail or remain `not-reached` with explanation, while aligned `match`, planned `reference_update`, and owner-accepted `accepted_deviation` pass with recorded reference version, capture, differences, and verdict.
Done: Generate Verifier and Judge briefs for a task with agreed prototype/reference images and recorded visual comparisons versus a task with no visual requirements -> the visual task surfaces agreed reference paths, actual captures, and comparison verdicts to Verifier and Judge, while the non-visual task adds zero visual checks or noise.
