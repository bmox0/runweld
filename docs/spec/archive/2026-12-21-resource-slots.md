# Plan: Keep the factory responsive under concurrent load

## Why
Share work across projects and keep dashboard reads bounded.

## Spec

+ build#fifo-admission
Queue ready agents and engine checks independently in durable arrival order. Exclude queue time from timeouts, preserve ownership across restarts and release only confirmed idle resources.
Why: Parallel tasks must avoid oversubscription, duplicate work and starvation.
Done: Start five tasks across two projects → at most two agents and one check run concurrently by default. Each queue advances independently in arrival order.
Done: Request three independent phases → two work, the third queues. Seven checks run one by one. Waiting consumes no execution timeout.
Done: Enter Needs You → slots and expendable owned processes are released. Preserve approved previews and workspace for resume.
Done: Restart the daemon during work → retain order and running workers without duplicates. Unknown workers hold capacity. Retry a confirmed lost check once without blindly repeating agent work.
Done: Stop a mixed task → withdraw queued work, release slots after confirmed exit and resume at the tail.

~ distribution#command-help
Keep both forms of command help identical throughout the command tree including resources show and set. Retain agent help, guides, role cards and actionable usage errors for invalid paths.
Why: Operators and agents need accurate commands from the installed binary.
Done: Compare both help forms across the command tree, including `daemon start|stop|status`. Verify that `runweld help agents`, all guides and all role cards resolve. Confirm unknown paths return exit code 2 with a recovery hint.

+ inbox#queued-progress
Convey automatic resource waits in existing allowed v1 text without prompting the operator.
Why: A waiting worker needs capacity rather than a human decision.
Done: Inspect CLI, dashboard and Inbox → show Queued, reason, position, occupancy and time without alert. A partially running task stays Running with waiting phases identified. Compare all seven state filters and Archive, then inspect history and run files.

+ run#host-slots
Configure local agent and check limits live using CLI or host TOML. Defaults are two and one respectively.
Why: All factories using one execution daemon share the computer.
Done: Start five tasks across two projects → at most two agents and one check run concurrently by default. Each queue advances independently in arrival order.
Done: Change limits via CLI and TOML → increases admit work, decreases drain naturally, invalid values cannot corrupt configuration.

~ ui#live-state-snapshot
GET /api/state returns read-only factories, projects, running tasks, human decisions, canonical and displayed stages, rounds, task states, queue progress, live attempts, configured checks, scouts, landed commits and planning metadata including approvals, questions, imports and phase descriptions. Keep worker events redacted and symlink-safe without hc subprocesses. Preserve selection across ETag polls, discover evidence for the selected task on demand via conditional GET /api/task/evidence and fetch file content via /api/evidence. Include X-Runweld-Snapshot-At and mark stale results with X-Runweld-Snapshot-Stale. Check tools separately via /api/tools.
Why: Browsing the factory must avoid a full artifact scan and protect local data.
Done: Open several clients, delay builds and disconnect → one snapshot build, bounded threads and descriptors, responsive health, correct ETags and recovery.
Done: Add 23,000 scratch files → no global crawl. Open a task, change a capture and refresh → current authorized evidence appears, symlinks remain unavailable.
Done: Observe visible tabs every five seconds, hide or close them → periodic work stops. Return → immediate refresh. Repeated manual reloads share results for two seconds. Failure shows last good state, timestamp and warning.

~ ui#cockpit-layout-and-navigation
Group projects by factory and highlight decisions and blockers. Filter tasks by Waiting, Running, Queued, Blocked and Idle. Preserve card and table views, separate Completed and Cancelled filters in Archive, settings, inspectors, task history, transcripts and run files.
Why: Operators need to distinguish a capacity wait from a decision while preserving navigation.
Done: Inspect CLI, dashboard and Inbox → show Queued, reason, position, occupancy and time without alert. A partially running task stays Running with waiting phases identified. Compare all seven state filters and Archive, then inspect history and run files.

+ ui#bounded-observation
Share bounded snapshots, show queue progress, load evidence on demand and pause polling when hidden. Keep the last good view clearly dated during failures.
Why: Observing the factory must leave resources available for execution.
Done: Inspect CLI, dashboard and Inbox → show Queued, reason, position, occupancy and time without alert. A partially running task stays Running with waiting phases identified. Compare all seven state filters and Archive, then inspect history and run files.
Done: Open several clients, delay builds and disconnect → one snapshot build, bounded threads and descriptors, responsive health, correct ETags and recovery.
Done: Add 23,000 scratch files → no global crawl. Open a task, change a capture and refresh → current authorized evidence appears, symlinks remain unavailable.
Done: Observe visible tabs every five seconds, hide or close them → periodic work stops. Return → immediate refresh. Repeated manual reloads share results for two seconds. Failure shows last good state, timestamp and warning.
Done: Combine five tasks, concurrent phases, checks, large artifacts, multiple clients, disconnects, human waits and restart → log CPU, memory, threads, descriptors and response times before, during and after. Resources settle after work ends.
