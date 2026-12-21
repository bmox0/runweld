# Plan: Approve and enforce the complete run for each task

## Why
Give Planner the actual project capabilities and enforce task-specific checks and verifiable end-to-end outcomes.

## Spec

+ run#capabilities-and-requirements
Project capabilities describe available commands and operating instructions. Task requirements select what this change needs. Mandatory project checks survive every override.
Why: A project may support more environments than a particular change touches.
Done: Onboard a new project then inspect an existing one → capabilities, defaults, actual commands, sources, nested scopes and unknowns visible without running checks or silently changing files.
Done: Select the unambiguous preset for the calling provider → actual Planner and Scouts match preview. Missing selection waits. Override finish target locally → other settings stay inherited and project remains unchanged.
Done: Prepare a task needing only selected services → setup, data, migrations or simulator instructions appear where selected. Unrelated dependencies stay optional. Invalid dependencies or missing phase/case settings prevent approval on both native and imported plans.
Done: Review the summary and resolved draft → phases, checks, E2E, environment, executors and finish are visible together. Reject stale approval, changes to fixed workspace choices and removal of mandatory project checks. Preserve approved settings across resume.

+ planning#complete-run-contract
Before Build the reviewed revision binds a local verification strategy for each phase and a reproducible scenario for each automated Done case. Show concrete requirements and gaps before approval.
Why: Missing verification cannot be discovered only at the end of an expensive run.
Done: Prepare a task needing only selected services → setup, data, migrations or simulator instructions appear where selected. Unrelated dependencies stay optional. Invalid dependencies or missing phase/case settings prevent approval on both native and imported plans.
Done: Review the summary and resolved draft → phases, checks, E2E, environment, executors and finish are visible together. Reject stale approval, changes to fixed workspace choices and removal of mandatory project checks. Preserve approved settings across resume.
Done: Compare two same-stack tasks → requirements determine dependencies, input, data, interactions, mocks, expected effect and cleanup. Reject an incomplete scenario. A launch alone cannot prove success.
Done: Follow updated onboarding and built-in instructions from fresh state → draft, review and verify a complete example with unchanged plan and summary sections, no secrets and no additional interview when choices are clear.

~ build#phase-done-checked
Require Git evidence, clean owned paths, Territory and grants, satisfied Waits and the assigned local outcomes before closing a phase. Reserve global checks for integrated Review.
Why: Concurrent work must be independently testable.
Done: Run two independent phases → distinct local commands catch their own regressions, avoid unrelated failures, and never run the global suite. Reject wrong or missing reports. Integration respects waits and Review detects a cross-phase defect with all mandatory checks.

+ build#step-evidence
Derive automated case outcomes from complete step evidence on the checked revision. A required failure remains failed and an unreachable requirement remains unverified. Retain the identity of retried failures.
Why: A passing final step cannot erase an earlier failure.
Done: Compare two same-stack tasks → requirements determine dependencies, input, data, interactions, mocks, expected effect and cleanup. Reject an incomplete scenario. A launch alone cannot prove success.
Done: Break an obligatory interaction → record failure even with later success or a returned FAILED value, continue independent steps and retain evidence. Unavailable stays not reached. Missing, contradictory or stale evidence cannot pass. A repaired rerun identifies the original failure.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

+ finish#verified-completion
Successful integration follows the required execution and acceptance stages. Cancelling preserves the actual outcome. Recurring task exceptions may inform future settings only with an owner decision.
Why: Closing a task must not manufacture a successful run or change project defaults.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.
Done: Repeat the same explicit override → retro can suggest a project change without editing defaults. Switching presets alone creates no recommendation.

~ final-report#confirmed-outcomes
Keep the deterministic technical report, frozen facts and screenshots on closure. Only a confirmed local merge or confirmed remote integration requests asynchronous Reporter generation. The command returns without waiting. Entering Finish, linking a request and failed merges cannot trigger generation. Cancellation records the actual stage and reason without a worker.
Why: An unfinished task must not claim successful delivery.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

~ final-report#independent-retry
An integrated task can retry report generation after cleanup without reapplying integration. Preserve deduplication across retries and daemon recovery, pending, running, ready and failed states, actionable errors, technical report and independent cleanup. Recovery never reopens a task, reruns checks or repeats integration. A cancelled task retains its deterministic report and never launches a Reporter.
Why: Reporting must not reopen a task or bypass required work.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

~ build#state-through-commands
Validate all stage transitions against stored state and evidence. A note cannot complete pending implementation, skip dependencies or excuse missing required verification. A task may be cancelled at any active stage.
Why: Every successful task must complete the accepted workflow.
Done: Run two independent phases → distinct local commands catch their own regressions, avoid unrelated failures, and never run the global suite. Reject wrong or missing reports. Integration respects waits and Review detects a cross-phase defect with all mandatory checks.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

~ planning#early-progress
Keep explicit discovery stages, recorded questions and answers across sessions. Feature preparation records intent through native or reactive discovery or Planner verification of an imported plan. Keep structured questions, human confirmations and answers in SQLite. Reactive preparation can use Planner with parallel Scouts, an optional Prototyper confined to task artifacts and approval of the exact plan revision by the owner. Bug preparation requires a reproduction command and red evidence. Prototype is optional. Plain run during discovery without a message or prep, unresolved decisions and pending imports cannot authorize work automatically.
Why: The task must preserve agreed intent without repeating an interview.
Done: Select the unambiguous preset for the calling provider → actual Planner and Scouts match preview. Missing selection waits. Override finish target locally → other settings stay inherited and project remains unchanged.
Done: Prepare a task needing only selected services → setup, data, migrations or simulator instructions appear where selected. Unrelated dependencies stay optional. Invalid dependencies or missing phase/case settings prevent approval on both native and imported plans.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

~ run#mandatory-checks
At task creation retain the project’s required commands independently of the editable run. Allow extra task checks. Never approve a draft missing any pinned requirement. Review runs the deduplicated union of full and required checks, including required-only commands, on the current HEAD. Missing or nonzero required checks cannot be waived.
Why: A task-specific override must preserve project obligations.
Done: Review the summary and resolved draft → phases, checks, E2E, environment, executors and finish are visible together. Reject stale approval, changes to fixed workspace choices and removal of mandatory project checks. Preserve approved settings across resume.
Done: Run two independent phases → distinct local commands catch their own regressions, avoid unrelated failures, and never run the global suite. Reject wrong or missing reports. Integration respects waits and Review detects a cross-phase defect with all mandatory checks.

~ run#e2e-within-run-config
Automated scenarios identify required services, devices, test data and permitted substitutions. Use approved task instructions and local secrets. Never expose credentials in evidence. Record unavailable steps with a not-reached reason and block a successful verdict until the obligatory interaction is verified.
Why: A missing device or interaction must be distinguishable from a passed case.
Done: Compare two same-stack tasks → requirements determine dependencies, input, data, interactions, mocks, expected effect and cleanup. Reject an incomplete scenario. A launch alone cannot prove success.
Done: Break an obligatory interaction → record failure even with later success or a returned FAILED value, continue independent steps and retain evidence. Unavailable stays not reached. Missing, contradictory or stale evidence cannot pass. A repaired rerun identifies the original failure.

~ distribution#task-outcome
An operator may cancel an active task with `runweld task cancel`, `--by` and `--reason`. Preserve stage, outcome, branch and evidence, refuse later workflow transitions and omit the cancelled task from active suggestions. Reserve successful completion for confirmed integration.
Why: A change abandoned before delivery must remain distinguishable from a shipped one.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

+ ui#task-requirements
Expose the selected phase checks, requirements, mandatory checks, approval gaps, case instructions and step evidence including retries. Keep commands copyable and the workflow read-only.
Why: Owners need to compare the plan with what actually ran.
Done: Review the summary and resolved draft → phases, checks, E2E, environment, executors and finish are visible together. Reject stale approval, changes to fixed workspace choices and removal of mandatory project checks. Preserve approved settings across resume.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.
