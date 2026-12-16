# Final Report for closed tasks

## Why

After a task closes, the operator needs to see what shipped, what was verified and what remains uncertain, often on a phone after the worktree is gone. A single portable report keeps the evidence with the explanation. Generating that explanation must never hold up integration or change the result. Retro still needs the deterministic technical record. This change covers local reporting only. Inbox, sync and remote hosting are outside its scope.

## Spec

~ run#executor-profiles-and-roles
Runweld resolves two base tiers (`primary` and `secondary`) and nine optional role overrides (`planner`, `prototyper`, `implementer`, `reviewer`, `verifier`, `judge`, `lander`, `manager`, `reporter`). Named profiles live under `[profiles.<name>]` in `factory.toml`. Operators manage them with `runweld profile list|add|use` or select one with `task start --profile <name>`. Each executor has an opaque provider and model and optional effort. Changing a role's provider without specifying a model clears the inherited model.
The reporter defaults to secondary. `[executors.reporter]` follows the usual factory, project and task precedence. Dispatch and retry use the task's resolved settings, respecting a frozen configuration.
Why: Teams can choose a separate reporting model while existing profiles and tasks keep working without configuration changes.
Done: Define two profiles, select one at project scope and override the reviewer. Verify `runweld task executors <id>` resolves all nine roles, with reporter on the selected secondary and no model leakage across providers.
Done: Override reporter at factory, project and task scope in turn. Verify each takes precedence, then freeze the task and change the factory. The report and its retry use the frozen task override.

+ final-report#confirmed-outcomes
About: The durable account of a merged, completed or cancelled task, its evidence and how to regenerate it.
On closure Runweld synchronously writes the deterministic technical `<task>/report.md` for Retro and initializes `<task>/final-report.json` with recorded facts. It captures eligible screenshot bytes before cleanup can remove them.
A confirmed local merge (`finish apply` in `ff-only` or `no-ff`), a confirmed remote merge (`finish confirm`) or `task complete` creates a `pending` report and requests asynchronous generation through the execution daemon and local `hc`. The command returns without waiting for the reporter. Entering Finish, a failed merge, merge-request instructions and `finish link` do not trigger reporting.
`task cancel` produces a deterministic `ready` report without an agent. Early closure preserves the actual stage and reason.
Why: An operator needs an accurate account of the outcome even when work ends before Build or a merge request stays open.
Done: Apply and link a merge request. Verify no report job or merged outcome appears. Confirm it and verify one request. Repeat with each successful local mode and verify a conflicting merge creates none.
Done: Hold the reporter open after a merge or early completion. The command succeeds, the technical report and initial facts are readable, and cleanup proceeds independently.
Done: Cancel at Prototype with no model available. Verify a valid ready report records the actor, time, reason and stage without claiming implementation, checks or a merge.

+ final-report#independent-retry
Report status is independent of task status and cleanup. A pending request becomes `running` on confirmed dispatch, then `ready` after validation or `failed` with an actionable cause. Preparation, dispatch, provider and validation failures affect only reporting. Preserve the confirmed outcome, available facts, technical report and normal cleanup safeguards.
`runweld finish report <id>` requests generation for a closed task, including a cancelled one. It can retry after cleanup and pruning without the branch, checkout, worktree, briefs or logs. It never reopens the task, reruns checks, merges or performs cleanup. Duplicate requests and daemon recovery must not launch competing reporters or apply a result twice.
Why: A missing provider or interrupted generation must be recoverable without repeating a consequential operation.
Done: Make `hc` unavailable at merge. Verify the task stays merged, the report fails visibly and Retro remains available. Restore the host and retry after worktree and branch deletion. Verify one ready report and no second integration.
Done: Repeat the request during generation and restart the daemon while the worker is live. Verify a single generation completes and the task stays closed. Reject a request for an active task.
Done: Request a report explicitly after cancellation. Verify the reporter can run without changing the cancellation. Retrying pending cleanup updates the recorded cleanup outcome without scheduling another reporter.

+ final-report#read-only-reporter
The reporter reads only durable evidence of completed work supplied from the task records. It returns structured narrative, screenshot selections by candidate ID and captions. It identifies missing evidence in the affected section. It never inspects or edits project code, runs checks or tests, changes task records or writes the published report. Runweld owns all recorded facts, image bytes, validation and publication.
Why: A generated explanation must remain accountable to the same evidence after the workspace disappears.
Done: Generate from a task with no verification record and no worktree. Verify the reporter receives durable evidence only, describes the gap and performs no repository operations or verification.
Done: Return an invented commit, a changed outcome or a screenshot outside the candidate set. Verify none can enter a ready report.

+ final-report#portable-contract
The single durable `<task>/final-report.json` identifies the task, schema version and report status. It contains no machine-local paths, including in copied text, captions, errors or evidence references. A ready report is readable offline without companion files, image URLs or access to Runweld. Default generated prose is English. Preserve the recorded goal and other quoted content in their original language with local paths removed.
The ready report has exactly nine structured sections in this canonical order, independent of screen layout.
1. `summary` gives the outcome in two to four sentences.
2. `goal` contains the original goal and an optional note on scope changes.
3. `changes` describes observable user and system changes alongside recorded phases and commits.
4. `screenshots` contains selected final images and explicit unavailable entries where appropriate.
5. `decisions_and_rounds` explains key decisions and follow-up rounds.
6. `checks` lists configured commands and verification Done cases with their outcomes.
7. `limitations` includes unreached cases, deferred judge or human items and caveats, or explicitly states there are none.
8. `integration` records the confirmed merge or early closure.
9. `stats` records elapsed time, agent time, usage and work counts.
Why: Readers and future consumers need one predictable, self-contained document across projects and devices.
Done: Prune expired `briefs/` and `logs/` under the default 30-day policy. Verify both reports survive. Copy only the JSON offline and read all nine sections and images in order without resolving a local path.
Done: Complete a task with a non-English goal containing a local path and no changes or images. Verify the goal's language survives, generated prose defaults to English, absent evidence is explicit and no host path survives.

+ final-report#recorded-facts
Runweld derives the original goal, phases, commits, round history, checks, integration and statistics from task records. Use the final applicable revision and verification cycle. Never carry forward a superseded pass or infer success from a merge.
List the union of full and required commands with their membership and every planned verification Done case. Distinguish `passed`, `failed`, `not_run` and `not_reached` with recorded detail. Flag `attachment_unavailable` separately from the result. Keep the reason for each unreached case visible in limitations.
For `merged`, include mode, target, merge SHA, PR/MR URL where applicable and actual cleanup status. For `completed` or `cancelled`, include the outcome, actor (`by`), `reason`, timestamp (`at`) and `stage`. Mark unknown facts explicitly.
Measure wall-clock duration through closure separately from summed agent duration. Include input, cached, output and total tokens, counts of phases, cycles, rounds and attempts, and models used. Report generation and retries do not inflate the completed run's figures.
Why: Operators need to distinguish a failed check, missing coverage and missing evidence, and compare the work consistently across retries.
Done: Record a failed command, a required-only command never run, a passed case with a missing capture and an unreachable device case. Verify all four distinctions, the device explanation and the separate attachment flag.
Done: Follow a passing cycle with a round lacking fresh verification. Verify no stale pass, and compare counts, overlapping agent durations, models and token totals with the task records before and after retry.
Done: Confirm a PR with no recorded merge SHA and pending cleanup. Verify the URL and cleanup state are shown and no SHA is guessed from the branch.

+ final-report#inline-screenshots
Only final-version screenshots from the latest applicable verification cycle and final image artifacts qualify. Exclude superseded captures, prototypes including HTML previews and unrelated files. Retain eligible bytes durably before cleanup for selection and later retries, without creating separate attachment files. Publish only selected evidence in the ready report.
Each entry has `id`, `name`, `caption` (at most 500 characters), `status`, `source_case`, `unavailable_reason`, `mime_type`, `size_bytes`, `sha256` and `data_base64`. An `available` entry embeds a PNG, JPEG or WebP (`image/png`, `image/jpeg`, `image/webp`) up to 3 MiB decoded. Its type, byte count and SHA-256 must match the decoded bytes. An `unavailable` entry explains why and carries no fabricated payload. An absent case reference is valid for a standalone final artifact.
Why: Evidence must survive workspace deletion without silently substituting old images or relying on local attachment paths.
Done: Supply a pre-round capture, a prototype, a current worktree capture and a final image artifact. After cleanup and a failed attempt, retry and select the two eligible images. Verify their decoded bytes match the originals.
Done: Accept a valid 3 MiB image and 500-character caption. Mark missing, unsupported, corrupt or oversized source images unavailable with reasons, preserving the associated case results.

+ final-report#contract-validation
`runweld finish report schema --json` describes the versioned contract offline, including section order, status-specific requirements, field types and image limits. `runweld finish report check <id>` validates without changing the task or starting generation and reports specific violations with a nonzero exit on invalid input.
The reporter uses `runweld finish report check <id>` for a read-only self-check against the contract. Runweld independently validates the assembled candidate before publication using the same strict rules, including agreement with recorded facts and candidate evidence. Runweld automatically requests corrections with specific feedback up to a bounded limit. Exhaustion leaves a failed report. Only validated content can become ready, including deterministic cancellation reports.
Why: A consumer must be able to trust a ready document and diagnose a rejected one without making another model call.
Done: With the host offline, inspect the schema and check a ready report. Reject missing, reordered or extra sections, invalid types, local paths, overlong captions, malformed base64, mismatched MIME, size or digest and altered deterministic facts.
Done: Return an invalid selection then correct it using validation feedback. Verify only the corrected report becomes ready. Repeat with persistently invalid output and verify bounded failure and a usable manual retry.

+ ui#final-report-access
`GET /api/state` exposes only lightweight `final_report` metadata per task, sufficient to detect status and content changes. Never include report bodies, candidate bytes or base64 images in polling or generic artifact previews. Finish loads the selected task's full report lazily via read-only `GET /api/task/final-report`. Scope the response to that task. Reads never trigger generation.
Why: Dashboard polling should remain small even when archived reports contain many images.
Done: Poll with two image-heavy reports, then open one in Finish. Verify only that task's report loads, unchanged polls do not refetch it and a new ready revision refreshes the selection. Reject writes and cross-task file access.

+ ui#finish-report
Finish shows actual integration and cleanup independently of report progress, including on tasks closed at earlier stages. Before confirmation show the outstanding integration step. Show pending, running or failed status honestly, with the cause and a copyable `runweld finish report <id>` for retry on failure. Keep existing evidence accessible when a report is absent.
A ready Final Report is the primary Finish view. Render the nine sections safely with English controls and verbatim report text. Available screenshots open a dismissible fullscreen zoom viewer. Unavailable ones show their reason. Recorded SHAs open the existing commit drawer. The Technical report (Retro) link opens `report.md`.
Why: Operators can inspect the outcome, evidence and technical details without leaving the read-only dashboard or mistaking a reporting failure for a failed merge.
Done: Inspect a linked PR, a running report, a failed report and an older task without JSON. Verify accurate states and that copying retry only changes the clipboard. Open an early cancellation from Archive and read its report without changing its stage.
Done: Open and dismiss an image, inspect a missing capture, follow a commit SHA and open Retro. Verify each returns to the same task and report text cannot execute markup.

+ ui#finish-layout
Both layouts use unnumbered pill headings and a clean header without redundant Final Report or Deterministic tags. The Merged badge omits the target branch. Integration details carry the branch and mode.
On phones use a single reading column with full integration details directly in the header, without an Integration tag. Follow with Summary, Original Goal, What Changed, Relevant Screenshots, Checks & Done Cases, Key Decisions & Follow-up Rounds, Remaining Limitations and Run Statistics, in that order. Screenshots swipe at full column width without a Swipe hint. Run Statistics starts with Duration, Checks and Tokens cards and includes the Retro link.
On desktop group Summary & Original Goal, What Changed, Relevant Screenshots, Key Decisions & Follow-up Rounds and Remaining Limitations in the main column. A sticky right rail shows Integration Outcome, Run Statistics and Checks & Done Cases, in that order. Thick left accents have square left corners and 10 px right corners.
Why: Phone readers need the outcome immediately and a continuous reading order. Desktop readers can keep facts alongside the narrative.
Done: At 390 px in light and dark themes verify the header, section order, swipe and zoom, and that metric cards appear only inside Run Statistics. Verify no page-wide horizontal scrolling.
Done: At desktop width in both themes verify the combined heading, rail order, sharp left edge of limitations, clean badge and accessible Retro link.
