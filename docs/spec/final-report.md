# Final Report

About: The durable account of a merged, completed or cancelled task, its evidence and how to regenerate it.

## confirmed-outcomes

Preserve the deterministic technical report, frozen facts, and screenshots on closure. Only a confirmed local merge or confirmed remote integration schedules asynchronous Reporter generation, returning immediately without blocking. Entering Finish, linking a pull/merge request, or a failed merge never triggers generation. Cancellation records the actual stage and reason deterministically without launching a worker.
Why: An unfinished or cancelled task must never claim successful delivery or spend model calls on an unmerged change.
Done: Enter Finish, link a PR, fail a merge, and cancel a task -> none launches Reporter, while cancellation preserves the deterministic report with actual stage and reason; confirm a local merge or remote integration -> Reporter is queued asynchronously without blocking the CLI.

## independent-retry

An integrated task can retry Final Report generation after workspace cleanup without reapplying integration. Retries and daemon recovery preserve deduplication, report lifecycle states (`pending`, `running`, `ready`, `failed`), actionable error messages, the technical report, and independent cleanup. Recovery never reopens a task, reruns checks, or repeats integration, and a cancelled task never launches a Reporter.
Why: Retrying or recovering report generation must never reopen a shipped task or alter its integration record.
Done: Finish and clean up a task whose report generation fails, then retry report generation and restart the daemon -> integration and checks are not re-run, duplicate jobs are avoided, and the report reaches `ready` from frozen task evidence; verify a cancelled task cannot launch Reporter.

## read-only-reporter

The reporter reads only durable evidence of completed work supplied from task records. It returns structured narrative, screenshot selections by candidate ID, and captions, noting missing evidence in the affected section. It never inspects or edits project code, runs checks or tests, mutates task records, or writes the published report. Runweld owns all recorded facts, image bytes, validation, and publication.
Why: A published explanation must stay accountable to frozen evidence even after the workspace is deleted.
Done: Generate a report for a task with no verification record and no worktree -> the reporter uses durable evidence only, reports the gap, and performs no repository or test commands.
Done: Supply an invented commit, altered check outcome, or out-of-set screenshot ID -> validation rejects every fabricated claim before publication.

## portable-contract

A single durable `<task>/final-report.json` identifies the task, schema version, optional short single-line task `title` (at most 100 characters, emitted on newly generated reports while legacy reports without `title` remain valid), and report status. It contains no machine-local paths or local secrets anywhere (including copied text, captions, errors, diffs, or evidence references). A ready report is readable offline without companion files, external image URLs, or a running Runweld instance. Default generated prose is English, while recorded goals and quoted content stay in their original language with local paths stripped.

A ready report has exactly nine structured sections in canonical order, independent of screen layout:
1. `summary` — outcome in two to four sentences.
2. `goal` — full original goal and optional note on scope changes.
3. `changes` (titled `Build Report`) — concise single-paragraph overview (one to three sentences, no bullet-list phase dumps) of observable user and system changes alongside recorded phases and chronological commits.
4. `screenshots` — selected final images, explicit unavailable entries where appropriate, and an optional single-line note (or `null` when absent).
5. `decisions_and_rounds` — optional concise single-paragraph overview (or `null` when empty or unneeded) alongside recorded decisions and follow-up rounds.
6. `checks` — configured commands and verification Done cases with their outcomes.
7. `limitations` — unreached cases, deferred items, and caveats, plus an optional concise single-paragraph summary (or `null` when empty or unneeded).
8. `integration` — confirmed merge or early closure details.
9. `stats` — elapsed time, agent time, token usage, and work counts.
Why: Readers and mobile Inbox views need one predictable, self-contained document with scannable short titles, a clear `Build Report` section, and clean `null` empty states instead of repetitive prose walls.
Done: Prune expired `briefs/` and `logs/` under the default 30-day policy -> both reports survive; copy only `final-report.json` offline -> top-level short `title`, all nine sections (with section 3 titled `Build Report`), clean `null` empty-state narratives, full sanitized commit diffs, and embedded images read cleanly with zero local paths or secrets.
Done: Close a task with a non-English goal containing a local path and no changes, decisions, limitations, or images -> the full goal's language survives in section 2, generated prose defaults to English, absent optional narratives use clean `null` states, and no host path survives.

## recorded-facts

Runweld derives the short task title, original goal, phases, chronological commits with full per-commit file diffs, round history, checks, integration, and statistics from recorded task facts using the final applicable revision and verification cycle, never carrying forward a superseded pass or inferring success from a merge.

Commits are recorded in chronological earliest-to-latest order with `phase_id` and `round_id` attribution and full sanitized per-file diffs captured before worktree cleanup (`path`, `old_path`, `status`, `additions`, `deletions`, `binary`, and full unified `patch` for text files or `null` for binary files, scrubbed of machine-local paths and secrets with no byte truncation cap). Legacy facts and reports without `title`, `round_id`, or `files` remain valid across checks and cleanup refreshes.

Checks list the union of full and required commands and every planned verification Done case, distinguishing `passed`, `failed`, `not_run`, and `not_reached`, flagging missing attachments (`attachment_unavailable`) separately from the case result, and explaining unreached cases in `limitations`. Integration records mode, target, merge SHA, PR/MR URL, and actual cleanup status for `merged` (or outcome, actor, reason, timestamp, and stage for `completed` or `cancelled`), marking unknown facts explicitly. Wall-clock duration through closure is reported separately from summed agent duration alongside token totals, models used, and phase/cycle/round/attempt counts; report generation and retries never inflate the completed run's figures.
Why: Operators and mobile Inbox consumers need chronological commits, round attribution, and self-contained diffs after worktree deletion, alongside accurate check distinctions and consistent run metrics across report retries.
Done: Merge a task with a Phase 1 commit (text file with a local path and secret, a binary PNG, and a rename) and a follow-up Round 1 commit, then delete the worktree -> commits appear earliest-to-latest with `phase_id` and `round_id`, text patches are full and scrubbed of paths and secrets, binary entries carry `binary: true` and `patch: null`, and renamed files preserve `old_path`.
Done: Record a failed command, an unrun required-only command, a passed case with a missing capture, and an unreachable device case -> all four distinctions and the separate attachment flag appear accurately.
Done: Follow a passing cycle with an unverified round -> no stale pass carries forward, and durations, counts, models, and token totals match task records before and after retry; confirm a PR with no merge SHA and pending cleanup -> URL and cleanup state appear without guessing a SHA.

## inline-screenshots

Final-version screenshots from the latest applicable verification cycle, final image artifacts, and eligible prototype/reference image artifacts qualify; superseded captures, raw HTML previews, and unrelated files are excluded. Eligible bytes are retained durably before cleanup for selection and later retries without creating separate attachment files, and only selected images are published in the ready report.

Each screenshot entry carries its identity, caption (at most 500 characters), availability status, optional source case, optional kind (`final` or `prototype`, emitted on newly generated reports while legacy reports without `kind` remain valid and default to `final`), and either a verified inline PNG, JPEG, or WebP payload (up to 3 MiB decoded, matching MIME type, byte count, and SHA-256) or an explicit `unavailable` reason with no fabricated payload.
Why: Readers and mobile Inbox views need both final screenshots and agreed prototype/reference images to survive workspace deletion with clear separation, while still excluding stale captures and raw HTML previews and keeping legacy reports valid.
Done: Supply a pre-round capture, an HTML prototype preview, an eligible prototype PNG, a current worktree capture, and a final image artifact, clean up the workspace, fail once, and retry -> only the eligible final and prototype images can be selected with distinct `final` vs `prototype` kinds and intact bytes, while the stale capture and HTML preview remain excluded.
Done: Accept a 3 MiB image with a 500-character caption, validate legacy reports omitting `kind`, and mark missing, unsupported, corrupt, or oversized source images `unavailable` with reasons while preserving associated case results.

## contract-validation

`runweld finish report schema --json` describes the versioned contract offline (section order, canonical titles including `Build Report`, short title bounds, status rules, commit diff fields, narrative length and format limits, and image limits). `runweld finish report check <id>` validates without mutating the task or launching generation, exiting nonzero with specific diagnostics on invalid input.

Agent prompts and schemas declare all length and format constraints upfront rather than silently truncating output. The reporter self-checks against the contract using `finish report check`, and Runweld independently validates every candidate before publication — including agreement with recorded facts, candidate evidence, concise single-paragraph narrative rules without bullet-list dumps, and valid commit diff structures — requesting bounded corrections on error and marking the report failed when retries are exhausted. Only validated content can become `ready`, including deterministic cancellation reports.
Why: Telling agents format and length limits upfront and validating strictly before publication prevents silent truncation, prose walls, and fabricated claims while keeping offline diagnostics trustworthy.
Done: Inspect the schema and validate a ready report offline -> wrong section titles (including `What Changed`), missing or reordered sections, overlong titles, bullet-list walls in narratives, invalid types, local paths in text or patches, non-null patches on binary files, overlong captions, malformed base64, mismatched digests, and altered deterministic facts are all rejected.
Done: Return a bullet-list dump in `changes_narrative` or an invalid screenshot selection, then fix it from validation feedback -> only the corrected report becomes `ready`; repeat with persistently invalid output -> bounded failure leaves a usable manual retry.

## phase-dependencies

Final Report v1 records the complete direct phase dependencies described by `inbox#phase-snapshots` at closure. Each phase in `recorded_facts.phases` and `changes` preserves `id`, `title`, `status`, `summary`, `commits`, and includes `waits` (using the same numeric IDs as Session) on every phase when the graph is known, or omits `waits` everywhere when unknown. Legacy facts and reports without dependencies remain valid across retries and cleanup refreshes without inventing links, and validation rejects mixed presence, invalid graphs, or deviations from recorded facts.
Why: A portable report must preserve the actual execution dependency graph even after live progress or the original task is gone.
Done: Close a four-phase task with dependencies -> ready `changes` and `recorded_facts` match the final Session phase IDs and direct dependencies (including `[]` on phase 1).
Done: Check a report with a missing `waits` list, a cycle, or an edge differing from frozen facts -> each check fails with a phase diagnostic; recheck an unchanged legacy report after cleanup refresh -> passes without invented links.
