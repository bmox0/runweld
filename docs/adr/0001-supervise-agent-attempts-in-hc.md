---
status: accepted
---

# Supervise each agent attempt in its own herdr-core terminal

In Runweld 10, the terminal hosts the Engine. When it exits, the operator can lose the only visible explanation for a stalled task. For Runweld 11 we require herdr-core (`hc`) and separate the lifetime of each agent attempt from that of the supervisor.

One local Runweld daemon per `RUNWELD_STATE_DIR` holds an exclusive `flock` and supervises execution independently of the read-only UI. The Engine retains the workflow rules and worktree leases. Operators manage coordination with `runweld daemon start|stop|status`. Autonomous requests start the daemon when needed and record run intent durably before dispatch. Each agent attempt runs a small worker in a named, detached `hc` terminal grouped by task. The worker owns the provider connection, log and result.

The Engine reserves an assignment before launch and ties its terminal name to the attempt ID. Distinct checks in the same cycle need distinct assignments even if they share a display label. The daemon reconciles eligible tasks at startup and periodically. It checks reservation, terminal and process identity, adopts confirmed live work and applies eligible saved results through the Engine. Never-requested tasks, explicit stops, human decisions and completed tasks prevent automatic execution. Uncertain effects require inspection.

Stopping or restarting the daemon leaves live `hc` workers running. `runweld stop [TASK_ID]` stops only that task's run and workers and persists the stop until explicit resumption. A watchdog detects stalled workers and stalled providers. Failures become durable blockers with a run log and next action. Notifications include the cause, persist independently of the UI, and retry native Herdr delivery with deduplication. Pending notifications remain visible through `runweld daemon status` when native delivery is unavailable.

Runweld checks committed SQLite state through a separate read-only connection before removing a finished terminal. It verifies the herdr-core ID, terminal address, worker name, command arguments, working directory, PID, and identity labels (`runweld.worker` nonce, `herdr.space`, and `herdr.tab`). It retains terminals with uncertain identity.

Successful attempts require a committed `applied_at`. An active task keeps failed and stopped terminals for inspection. A rejected validation attempt becomes eligible once a matching repair from the same assignment and lineage has committed its application. After a task is merged, completed or cancelled, its failed and stopped terminals become eligible once no attempt is running and no result is pending or uncertain. Reconciliation retries deferred cleanup even after the worktree is removed and preserves the attempt logs and worker events.

Using one terminal for the entire task would still tie all provider connections to one process. Driving interactive agents by reading terminal output would make validation depend on each provider's screen layout. We keep structured runner protocols and use the terminal for observation.

Operators must install `hc`. A missing or unreachable host leaves the work undispatched. Native Herdr panes and detached local processes are no longer alternative execution paths.
