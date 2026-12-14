# Execution ownership and inspection

## Why

Operators need to know whether a worker still owns the worktree and whether an interrupted step can safely resume.

## Spec

~ build#run-failure
An Engine failure leaves the task Blocked with the failed step, cause, log location and safe next action visible in the CLI and dashboard. Preserve the run log and attempt logs under the task's existing retention rules. Record operator notifications durably with the failure cause, deduplicate them and retry failed native Herdr delivery. Expose pending notifications in `runweld daemon status`, including when the UI is closed or native delivery is unavailable. A pending human decision shows Waiting on you.

A step marked `needs_inspection` or blocked by an unverified attempt or lease stays Blocked by default. After inspecting the evidence, the operator may explicitly acknowledge the blocker with `runweld run [TASK_ID] --clear-blocker` and resume that step if eligible. Approval, live worker and round limit guards still apply.

Run status applies to its recorded stage and checkpoint. A later stage or newer checkpoint, including a new question in the same stage, supersedes earlier failed, stopped or orphaned run status in `runweld task status`, `runweld next` and the dashboard.
Why: A vanished terminal or undelivered notification must leave enough information to diagnose the run.
Done: Fail the transition after a successful attempt and close the client. Check `next`, task status and the dashboard after restart. Each shows the failure, the run log is readable and the notification describes the error.
Done: Fail native Herdr notification delivery with the UI stopped and interrupt the daemon before delivery succeeds. Verify `runweld daemon status --json` lists the pending notification with its cause and next action. Restart the daemon with native delivery available and verify it retries and clears the pending notice on delivery.
Done: Interrupt a step with uncertain effects and repeat with an unverified attempt or lease. Verify daemon restart and plain `run` leave the task Blocked without dispatch. After inspection, verify `run --clear-blocker` resumes the eligible step and still refuses dispatch if an approval is missing, a live worker owns the work, or the round limit is active.
Done: Leave failed, stopped or orphaned run status and advance the task to a later stage through the CLI. Repeat by recording a new human question at the same stage as the old run status. Verify `task status`, `next` and the dashboard show the current stage and report Waiting on you for the new question.

~ distribution#execution-host
Runweld requires a running local herdr-core (`hc`) for autonomous execution. Both foreground and detached requests use it. A missing or unreachable host produces an actionable error before dispatch. There is no fallback to native Herdr panes or direct execution.

One persistent local Runweld daemon per `RUNWELD_STATE_DIR` holds an exclusive `flock` independently of the UI. `runweld daemon start|stop|status` manages its lifecycle. Any autonomous request starts it when needed and records authorized run intent before dispatch. Stopping or restarting the daemon leaves live `hc` agents running.
Why: Operators need the same supervision and recovery guarantees for every launch.
Done: With only `herdr` available, request a run. Verify the CLI explains the missing dependency, starts no provider and leaves the task resumable.
Done: Request a run while a live worker without assignment metadata owns the same worktree. Verify that no second worker starts and that the task and its evidence remain intact.
Done: Submit concurrent autonomous requests with the daemon stopped. Verify one daemon starts for the state directory, reports through `daemon status --json`, and dispatches each task only after recording its intent. Stop the UI and then the daemon. Confirm the live `hc` agents survive both stops.
