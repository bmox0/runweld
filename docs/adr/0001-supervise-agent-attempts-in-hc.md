---
status: accepted
---

# Supervise each agent attempt in its own herdr-core terminal

In Runweld 10, the terminal hosts the Engine. When it exits, the operator can lose the only visible explanation for a stalled task. For Runweld 11 we require herdr-core (`hc`) and separate the lifetime of each agent attempt from that of the supervisor.

The Runweld daemon supervises execution independently of the read-only UI. The Engine retains the workflow rules. Each agent attempt runs a small worker in a named, detached `hc` terminal grouped by task. The worker owns the provider connection, log and result. The supervisor can restart while that worker finishes.

The supervisor reserves an assignment before launch and ties its terminal name to the attempt ID. Distinct checks in the same cycle need distinct assignments even if they share a display label. After a restart the supervisor checks the reservation, terminal and process identity. It adopts confirmed live work, hands saved results to the Engine and reports unresolved ownership to the operator.

Using one terminal for the entire task would still tie all provider connections to one process. Driving interactive agents by reading terminal output would make validation depend on each provider's screen layout. We keep structured runner protocols and use the terminal for observation.

Operators must install `hc`. A missing or unreachable host leaves the work undispatched. Native Herdr panes and detached local processes are no longer alternative execution paths.
