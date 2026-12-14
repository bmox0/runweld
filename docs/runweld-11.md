# Runweld 11 — supervised execution and recovery

This document records the architecture accepted for Runweld 11. The current product rules are in the [published specification](spec/README.md).

## Why

In one task, an implementer finished a feedback round and the Engine failed while recording the result. The terminal disappeared, the task showed Idle, and a second attempt repeated checks on the same commit. Later, a decision to proceed to human review left the round limit active. Manual verification accepted the unchanged tree with all 14 working commits.

An operator needs to know who is working, what finished, what failed and which decision is pending. Recovery must preserve completed work and leave approvals in human hands.

## Decisions

Use the [project glossary](../CONTEXT.md) to distinguish a run, an attempt and a session.

| Decision | Consequence |
| --- | --- |
| [ADR 0001 · Supervise agent attempts in hc](adr/0001-supervise-agent-attempts-in-hc.md) | One local daemon coordinates authorized tasks and recovers them automatically while agent attempts keep their own terminals. |
| [ADR 0002 · Apply results once](adr/0002-apply-attempt-results-once.md) | A saved result can outlive the process that must advance the task. |
| [ADR 0003 · Scope agent sessions](adr/0003-scope-agent-sessions.md) | Corrections can retain context while reviewers and judges keep an independent view. |

## Delivery and migration

| Priority | Scope | Evidence before moving on |
| --- | --- | --- |
| P0 | Require `hc`, fix round ownership, errors, overrides and landing. Save complete results and recover interrupted rounds. | Interrupt a round after the commit and after the result is saved. Confirm either a precise blocker or one new review cycle with no duplicate attempt. |
| P1 | Supervise each attempt, reconcile all authorized tasks, detect stalls and clean applied terminals. | Restart the daemon during parallel work, interrupt a multi-finding review and stop one of two tasks. Verify the other work continues automatically, every finding appears once and successful terminals are removed after application. |
| P2 | Resume compatible implementation sessions. | Trace session identities through parallel phases, a grant, fixes, rounds and fresh reviews. Compare actual usage and elapsed time before claiming savings. |

For the upgrade, document `hc` as a prerequisite in installation, onboarding and help. Check for live 10.x work before switching execution hosts. Let it finish or have the operator explicitly stop it. Preserve existing task IDs, frozen configurations, worktrees, decisions, evidence and history. Treat legacy attempts without enough evidence to establish their effect as requiring inspection. Never infer a fresh dispatch from an upgrade.

Use fixtures for `scripts/check` and `scripts/test`. Before release, separately verify a real local `hc` launch, client disconnect, daemon restart with two active tasks, targeted stop, applied terminal cleanup and provider resume. The supported `hc` version, provider-specific resume behavior and stall thresholds remain to be measured.

This change leaves the nine stages, executor selection, required checks, human approvals, integration strategies and read-only dashboard intact. Reopening a finished task and automatically rewriting a merged branch are outside its scope.

## Spec

+ distribution#execution-host

Runweld requires a running local herdr-core (`hc`) for autonomous execution. Both foreground and detached requests use it. A missing or unreachable host produces an actionable error before dispatch. There is no fallback to native Herdr panes or direct execution.

One persistent local Runweld daemon per `RUNWELD_STATE_DIR` holds an exclusive `flock` independently of the UI. `runweld daemon start|stop|status` manages its lifecycle. Any autonomous request starts it when needed and records authorized run intent before dispatch. Stopping or restarting the daemon leaves live `hc` agents running.

Why: Operators need the same supervision and recovery guarantees for every launch.

Done: With only `herdr` available, request a run. Verify the CLI explains the missing dependency, starts no provider and leaves the task resumable.

Done: Upgrade with a live 10.x worker. Verify no second worker starts and the original task and its evidence survive.

Done: Submit concurrent autonomous requests with the daemon stopped. Verify one daemon starts for the state directory, reports through `daemon status --json`, and dispatches each task only after recording its intent. Stop the UI and then the daemon. Confirm the live `hc` agents survive both stops.

+ build#attempt-result

An agent attempt reaches `done` only with a saved, validated result. A result remains available until the Engine can apply it to the intended step. The task change, its history and the record of application take effect together.

Why: A crash between worker completion and a workflow transition must neither lose work nor repeat its effects.

Done: Interrupt a round after its result is saved. Resume twice on the same eligible revision. Verify one report, one new review cycle and no repeat call to the round implementer.

Done: Interrupt a review while recording three findings. After recovery each finding and the review completion appear exactly once.

Done: Interrupt a worker after a commit with no validated result. The task exposes the uncertain outcome and preserves the branch for inspection.

+ build#round-authorship

Judge notes stay attributed to the judge even when a human authorizes another round. Only human feedback starts a human round. Starting a judge round preserves the consecutive judge round count. Root-cause sources apply only to eligible human notes in the active round.

Why: Misclassifying judge feedback can prevent a valid report from being recorded and bypass the consecutive round limit.

Done: Return a successful judge round with nonempty `note_sources` for judge notes. The report is recorded, no judge source changes, and the consecutive round count is preserved.

Done: Omit a required source on a human note. Closing the round fails until the missing source is recorded. No unrelated note changes.

+ build#round-limit-decision

At the automatic round limit, wait for explicit direction. Granting one more round authorizes exactly that round. An authorized pass on the checked revision records the disposition of outstanding items, clears the matching limit, ends that judge streak and continues through landing. Superseded judge notes remain visible in history without becoming open human feedback.

Why: Choosing manual review must preserve unresolved risks without asking for the same decision again.

Done: Choose manual review with two judge items outstanding. The next action continues landing. Both items appear in the guide, unrelated human notes remain open and acceptance still requires the human's approval.

Done: Change the reviewed revision or leave a required check failing. An override cannot bypass the existing guards.

~ land#checked-tree

Landing requires a recorded lander result bound to the judged backup and resulting commit. The lander prepares reviewable history, normally one commit, and accounts for any deliberate split or retained history. Verification checks the resulting tree against the backup. A mismatch requires a revert or an explicit, recorded `accept-diff` explanation before Human Gate. Both paths to Human Gate require the landing record.

Why: Equal trees establish content identity but cannot show whether anyone reviewed the history.

Done: Back up a branch with 14 working commits and go straight to verification. Neither verification nor a tree exception can skip the lander.

Done: Record landing for a clean single commit without rewriting it. Verify the same tree and open Human Gate. A subsequent unrecorded commit invalidates the landing record.

Done: Change the tree during landing. Verification reports the difference and an explicitly accepted exception remains visible in the guide.

+ build#run-failure

An Engine failure leaves the task Blocked with the failed step, cause, log location and safe next action visible in the CLI and dashboard. Preserve the run log and attempt logs under the task's existing retention rules. Record operator notifications durably with the failure cause, deduplicate them and retry failed native Herdr delivery. Expose pending notifications in `runweld daemon status`, including when the UI is closed or native delivery is unavailable. A pending human decision shows Waiting on you.

A step marked `needs_inspection` or blocked by an ambiguous legacy attempt or lease stays Blocked by default. After inspecting the evidence, the operator may explicitly acknowledge the blocker with `runweld run [TASK_ID] --clear-blocker` and resume that step if eligible. Approval, live worker and round limit guards still apply.

Run status applies to its recorded stage and checkpoint. A later stage or newer checkpoint, including a new question in the same stage, supersedes earlier failed, stopped or orphaned run status in `runweld task status`, `runweld next` and the dashboard.

Why: A vanished terminal or undelivered notification must leave enough information to diagnose the run.

Done: Fail the transition after a successful attempt and close the client. Check `next`, task status and the dashboard after restart. Each shows the failure, the run log is readable and the notification describes the error.

Done: Fail native Herdr notification delivery with the UI stopped and interrupt the daemon before delivery succeeds. Verify `runweld daemon status --json` lists the pending notification with its cause and next action. Restart the daemon with native delivery available and verify it retries and clears the pending notice on delivery.

Done: Interrupt a step with uncertain effects and repeat with an ambiguous legacy attempt or lease. Verify daemon restart and plain `run` leave the task Blocked without dispatch. After inspection, verify `run --clear-blocker` resumes the eligible step and still refuses dispatch if an approval is missing, a live worker owns the work, or the round limit is active.

Done: Leave failed, stopped or orphaned run status and advance the task to a later stage through the CLI. Repeat by recording a new human question at the same stage as the old run status. Verify `task status`, `next` and the dashboard show the current stage and report Waiting on you for the new question.

~ build#live-process-recovery

The daemon preserves exclusive worktree leases. Each agent attempt has a distinct terminal grouped by task. Reserve the work before dispatch and confirm worker identity before reporting a start. At startup and periodically, reconcile reservations, live workers and pending results across active tasks with authorized run intent before scheduling more work. Skip never-requested, intentionally stopped, decision-blocked and completed work. `runweld stop [TASK_ID]` stops only that task and persists the stop until explicit resumption. Closing the terminal client or restarting the UI leaves execution alone.

Require an independent read-only view of committed SQLite state and an `hc` terminal in exactly the finished state for every removal. Match the saved herdr-core ID, terminal address, worker name, command arguments, working directory, PID, and identity labels (`runweld.worker` nonce, `herdr.space`, and `herdr.tab`). Keep ambiguous or mismatched terminals for inspection.

Remove a successful terminal only after its result application commits `applied_at`. For an active task, a failed validation attempt with repair errors becomes eligible only when a descendant from the same task, stage, role, assignment and repair lineage is done and its application has committed. Keep other failed and stopped terminals for inspection while the task is active. For a merged, completed or cancelled task, failed and stopped terminals become eligible when the task has no running attempts or pending results, including done results awaiting application and uncertain saved worker output. Retry deferred cleanup during reconciliation even after worktree removal. Preserve the attempt logs and worker events.

Why: Two launches can race, and a lost acknowledgement can hide a worker that already started.

Done: Submit twice and lose the first launch acknowledgement. A confirmed live worker is adopted once. An unconfirmed start never reports success or launches a second writer.

Done: Restart the supervisor while two phases, or two different checks in a single review cycle, are running. Both assignments remain distinct and neither is repeated.

Done: Stop one task and restart the supervisor. Only that task's workers stop. It shows Idle with the stop reason until explicitly resumed.

Done: Run two tasks with authorized intent. Interrupt a task driver and restart the daemon while a worker remains live and another has a saved result. Verify automatic reconciliation across both tasks with no duplicate calls. Stop one task explicitly, restart the daemon again and verify it stays Idle while the other task continues.

Done: Leave a successful worker terminal finished before its result is applied, then apply the result while terminal cleanup is temporarily unavailable. Verify reconciliation removes that terminal after application, including if the task has finished. Verify unapplied results retain their terminals.

Done: On an active task, fail validation and run a repair. Verify a rolled-back application, another attempt with the same phase name, and a repair from a different assignment or retry all leave the rejected terminal available. Commit the matching repair and verify reconciliation removes its rejected ancestors while preserving their logs and unrelated failed or stopped terminals.

Done: Verify cleanup leaves live terminals and terminals with any missing or mismatched identity field available for inspection. Close a task with a running sibling, a done sibling awaiting application, or uncertain saved worker output. Verify each condition defers failed and stopped terminal cleanup. Once the task has no pending work, verify reconciliation retries cleanup after worktree removal. It removes a confirmed stopped terminal without a saved result and a failed terminal with a nonzero exit even without a repair. Verify attempt logs and worker events survive.

+ build#recovery-evidence

Check each saved result against the current task, step and approved inputs. Exclusive changes require the recorded resulting revision. Review and judgment require the exact assessed revision or range. Parallel phases must still satisfy branch, territory, grant and check rules. Watch for worker and provider stalls. A stall, a lost worker with no usable result or an uncertain side effect leaves the task Blocked for investigation.

Why: A sibling phase may legitimately advance the branch, while an unrelated change can invalidate evidence.

Done: Phase B commits after phase A finishes. Accept A's pending report if its commits remain on the branch and its territory and checks pass. Reject an out-of-scope edit or missing commit.

Done: Advance the branch after a verdict or interrupt landing during a rewrite. Preserve the backup and block stale application or blind replay.

Done: Simulate an unresponsive worker, then an unavailable host. Surface the affected attempt and its last evidence without launching a replacement on a timeout alone.

Done: Stall a provider while its worker still responds. Verify the watchdog records a blocker and a durable notification with the cause, preserving the attempt for inspection.

+ build#session-scope

Each phase starts with a separate implementation session. Compatible retries after a grant or result correction can resume that phase. Sequential review fixes and feedback rounds share a separate implementation session within the task. Every reviewer and judge starts fresh and read-only. Session reuse never changes approved permissions or replaces the current brief.

Why: Implementers need continuity for related corrections while parallel work and independent assessments need isolation.

Done: Run two phases concurrently and grant one an extra path. Only that phase resumes its own context. A later fix and round share a separate session. Rechecks and verdicts all use distinct sessions.

Done: Change the provider or invalidate a session. No incompatible context is reused and no completed work is redispatched.
