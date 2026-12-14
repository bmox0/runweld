---
status: accepted
---

# Scope agent sessions to the work they may continue

An implementer correcting a defect benefits from knowing why an earlier edit was made. Sharing one conversation across parallel phases would mix their permissions and assumptions. Runweld 11 gives each phase its own session and keeps a separate task session for sequential review fixes and feedback rounds.

The existing implementer role handles both kinds of work. A session can resume only when the task, scope, resolved executor and permissions remain compatible. The Engine supplies current evidence and rechecks grants on each attempt. Reviewers and judges start fresh, read-only sessions to preserve independent assessment.

Session continuity is an aid to reasoning. The [recorded attempt result](0002-apply-attempt-results-once.md) determines whether the work still needs to be applied. Losing a conversation cannot authorize another execution.
