# Plan: Choose executors before the first agent

## Why
Select the intended executors before the first agent invocation.

## Spec

~ run#executor-profiles-and-roles
Only factories define named presets. Every selected configuration uses a complete Primary and Secondary pair with independent providers, models and optional effort. Reject incomplete or unsupported formats. A provider change requires a matching explicit model. Reporter dispatch and retries follow the task’s resolved assignments.
Why: One validated representation keeps previews and dispatch consistent.
Done: Choose a mixed preset → independent providers and effort survive reload. Replace Secondary → all its inherited roles change together. Invalid pairs leave existing settings intact.
Done: Refine checks, environment, E2E and finish during planning → summary and review show changes without repeating executor selection. Reject stale approval. Freeze the reviewed revision and retry on the same assignments.
Done: Start with empty state → initialize a factory, add a preset, onboard a project and launch a task. Reset a draft exception → restore inheritance. Supply an obsolete executor shape → validation fails before dispatch without conversion or fallback.

~ run#task-model-tiers
Presets and one-off pairs assign Planner, Judge and Reviewer Full to Primary. Scout, Prototyper, Implementer, Verifier, Lander, Reporter and Reviewer Delta use Secondary. Task exceptions override project exceptions. One Reviewer exception covers both ranges. Resetting a draft exception restores inheritance. Approval binds both groups and every exception.
Why: Changing a group updates every inheriting role while retaining deliberate exceptions.
Done: Select GPT → Planner, Judge and Reviewer Full use Astra. Scout, Prototyper, Implementer, Verifier, Lander, Reporter and Reviewer Delta use Sol. First dispatch agrees with the preview.
Done: Choose a mixed preset → independent providers and effort survive reload. Replace Secondary → all its inherited roles change together. Invalid pairs leave existing settings intact.
Done: Change an executor in the draft → show the difference and wait, even when only one assignment changed. Change only project defaults → existing task stays pinned. Re-select → the next agent uses the new assignment.
Done: Start with empty state → initialize a factory, add a preset, onboard a project and launch a task. Reset a draft exception → restore inheritance. Supply an obsolete executor shape → validation fails before dispatch without conversion or fallback.

+ run#executor-selection
Before dispatch, resolve task selection, project selection or an unambiguous chat-provider choice. Surface unresolved choices without launching agents. Retain resolved assignments until explicitly changed and show differences before using changed settings.
Why: Preparation must use the intended models even after a restart.
Done: Offer GPT and Gemini to a Codex chat → GPT is the unique match. Add GPT Economy → one choice is requested. Without a reliable match ask once. An explicit project choice works. A task choice wins without changing the project.
Done: Leave selection unresolved → preparation, messages, automatic transitions, imported plans and recovered requests create zero agent attempts. Select once and resume → no repeated question or duplicate attempt.
Done: Change an executor in the draft → show the difference and wait, even when only one assignment changed. Change only project defaults → existing task stays pinned. Re-select → the next agent uses the new assignment.

+ planning#progressive-run-settings
Planning completes the existing task draft with applicable execution requirements. Plan review exposes actual assignments and execution settings together and freezes them on approval.
Why: The first agent needs an executor before the owner knows the final checks and environment.
Done: Refine checks, environment, E2E and finish during planning → summary and review show changes without repeating executor selection. Reject stale approval. Freeze the reviewed revision and retry on the same assignments.
