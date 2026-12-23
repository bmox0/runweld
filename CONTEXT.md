# Runweld

Runweld coordinates work on a repository from the first question about a change through human acceptance and integration.

## Language

### Work and execution

**Factory**

A collection of projects with shared execution settings and project knowledge.

**Project**

A repository registered with a factory, together with the rules for working on it.

**Capability**

An optional project recipe describing how to use a service, device or other verification dependency.

**Requirement**

A dependency selected for a task with concrete instructions for setup and use.

**Task**

One requested change in a project, including its decisions, work, evidence and outcome. A task can span many runs.

**Run**

One period of autonomous work on a task, ending at a decision, a stop, a failure or completion.

**Phase**

A unit of planned implementation with its own dependencies, territory, and territory-scoped local verification (using `[checks].phase` candidates or optional `[checks.phases]` hints).

**Territory**

The paths a phase may change, including any additional paths explicitly granted to it.

**Executor**

The provider, model and optional effort selected for a role on a task. The Reviewer has a Full and a Delta assignment.

**Task model tiers**

Primary and Secondary each have their own provider, model and optional effort. Primary covers Planner, Judge and Reviewer Full. Secondary covers the other assignments, including Reviewer Delta. Explicit role overrides take precedence.

**Attempt**

One invocation of an agent or check for a specific piece of work. A finished attempt can still have a result awaiting application to the task.

**Result application**

The Engine's act of recording a validated result's effect on the task. A saved result can await application after the worker exits.

**Worker**

The agent or check carrying out one attempt.

**Engine**

The part of Runweld that decides which work is eligible and whether a task can advance.

**Supervisor**

The part of Runweld responsible for starting work, tracking active attempts and detecting interrupted runs.

**Execution daemon**

The single local process that coordinates authorized runs in a state directory. It can restart while workers continue in their own herdr-core (`hc`) terminals.

**Session**

The conversation an agent can continue across compatible attempts. `planner` keeps a hot session across preparation until handoff, `plan import`, or `plan approve`. Each phase has its own session, and sequential fixes and feedback rounds can share a separate session within the task. `scout`, `prototyper`, `reviewer`, `verifier`, `judge`, `lander`, and `reporter` start fresh (`reviewer`, `judge`, and `verifier` in baseline mode are verified not to alter tracked repository files or `HEAD`).

**Baseline check**

Task-scoped smoke readiness check on the clean task `base` revision before Iron Gate #1: runs configured `setup`, the union of `[checks].full` and `[checks].required`, and — when the plan has automated `## Done` cases — task-selected `[requirements]`, `[runtime]` (`dev`/`url`), and `[runtime].e2e` readiness. Valid step results are reused on resume; changes to `base`, environment versions, setup, review checks, `[requirements]`, or `[runtime]` invalidate only affected steps. Failing steps can be retried (`plan baseline run`) or explicitly accepted as known failures (`plan baseline accept`) stored separately from `passed`. Baseline results never satisfy post-build Build or Review checks.

**Iron Gates**

Runweld's two human alignment stops: **Iron Gate #1 (`plan approve`)** confirms shared understanding of what to build (requiring a passing or owner-accepted baseline check on clean `base`, atomically approving optional `spec.md`, `plan.md`, `summary.md`, and `run.toml`, and saving an immutable `<task>/revisions/<rev>/` snapshot); **Iron Gate #2 (`human-gate`)** confirms the factory built what was agreed on. Between them the factory runs autonomously.

### Review and acceptance

**Review cycle**

The assessment of a task branch after the initial build or a feedback round, including checks, findings, fixes, verification and judgment.

**Step evidence**

An ordered receipt of verifier-authored steps for an automated Done case on the checked revision, backed by fresh captures or logs, explicit mock disclosure when any substitution is used, and no secret values. Each step records its outcome and the evidence or reason it could not be reached.

**Full and Delta reviews**

A Full review starts at the task base. A Delta review starts at a usable pre-fix or previous review commit and covers the changes since that commit.

**Fix**

A correction made within a review cycle. A fix leads to a recheck in that cycle.

**Feedback round**

A return to Build for judge feedback, human feedback or a merge conflict. Closing a round opens a new review cycle.

**Note**

A recorded item of feedback attributed to a human or the judge. The author remains the same when someone grants another round.

**Landing**

Preparation of the judged branch for human review, including its commit history, verified contents and review guide.

**Human Gate**

The checkpoint where a person reviews the landed change and accepts a specific revision or requests changes.

**Finish**

Integration of the accepted branch and cleanup of the task workspace.
