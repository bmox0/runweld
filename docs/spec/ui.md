# UI

About: Read-only local observatory for all registered factories, projects and tasks.

## command-and-server

`runweld ui` starts or opens one global HTTP daemon on `127.0.0.1` (default port `7340`). Use `ui start`, `ui status`, and `ui stop` to manage it, `ui serve` for foreground operation, and `ui open <task>` to jump to a specific task. Execution runs independently of the dashboard.
Why: Closing a browser or restarting the dashboard must leave live work untouched.
Done: Start with `runweld ui start --port 0`, check `/`, `/healthz`, and `/api/state`, then stop and restart the UI while a worker is active -> the same worker continues uninterrupted.

## live-state-snapshot

`GET /api/state` returns a read-only snapshot of factories, projects, tasks, decisions, canonical and displayed stages, rounds, queue progress, live attempts, checks, scouts, landed commits, and planning metadata (approvals, questions, imports, and phases) without spawning `hc` subprocesses or crawling task artifact directories. Worker events remain redacted; task evidence is discovered lazily via `GET /api/task/evidence` and served via `/api/evidence` while rejecting symlinks. Conditional ETag polling preserves UI selection, tool availability is probed separately, and stale fallback snapshots are clearly timestamped and flagged.
Why: Browsing the factory must stay fast without scanning arbitrary artifacts or leaking local data.
Done: Open multiple clients, delay builds, and disconnect -> one shared snapshot build, bounded threads and descriptors, responsive health checks, valid ETags, and clean recovery.
Done: Add 23,000 scratch files -> no global directory crawl occurs; open a task, update a capture, and refresh -> current authorized evidence appears while symlinks remain refused.
Done: Observe visible tabs every five seconds, hide or close them -> periodic polling stops and resumes immediately on return; failures display the last good snapshot with timestamp and warning.

## interactive-controls

All workflow, task, factory, project, and evidence routes are strictly read-only (`GET` and `HEAD` on loopback), rejecting `POST`, `PUT`, `PATCH`, and `DELETE` with `405` and `Allow: GET, HEAD`. Project inspectors expose configuration and credential key names only (never secret values), and operators onboard, edit configuration, run, stop, and approve from the terminal.

General Settings additionally exposes a loopback-only Runweld Inbox pairing panel backed by `GET /api/inbox/status` (sanitized, zero bearer tokens) and four origin-checked JSON `POST` routes (`/api/inbox/connect`, `/api/inbox/disconnect`, `/api/inbox/test`, `/api/inbox/sync`). Each `POST` route enforces a loopback `Host`, an exact matching `Origin: http://<Host>` (`403` otherwise), `Content-Type: application/json` (`415` otherwise), a 16 KiB body limit, `405` on other write methods, and zero secret leakage in responses.
Why: Inspecting tasks must never trigger workflow actions or expose secrets, while operators still have a CSRF-safe local flow to pair, test, sync, and disconnect Inbox notifications.
Done: Send write methods to non-inbox API routes -> `405` with `Allow: GET, HEAD` and unchanged task state; verify `/api/project/env` and `/api/inbox/status` omit secret values; verify `/api/inbox/{connect,test,sync,disconnect}` succeed with matching loopback `Host` + `Origin` and reject missing/foreign `Origin` (`403`), non-JSON content (`415`), and `PUT`/`PATCH`/`DELETE` (`405`).

## revision-bound-approvals

When a task is ready for Plan or Human Gate approval, the dashboard builds a copyable `runweld approve` command bound to the exact displayed revision. Whenever open planner questions, an unprocessed external import, or an unsatisfied baseline check block readiness, the dashboard omits the plan approval command and instead surfaces the readiness blocker, baseline results (base revision, probed environment versions, per-step status, separate accepted known failures, symlink-safe redacted log links, and copyable baseline CLI commands), open questions with a reply command, or the staged import notice. Snapshot polling evaluates baseline validity from persisted records without spawning probe subprocesses. Approved plan revisions remain listed with inspectable snapshots. Copying only writes to the clipboard; the operator supplies identity and approval words in the terminal, and the CLI re-verifies the revision and live baseline state before advancing.
Why: Approval must apply strictly to a finalized, baseline-verified version the human actually reviewed, without breaking bounded UI polling.
Done: Copy a plan or Human Gate approval command, confirm the task did not advance, then alter the plan, baseline inputs, or published guide before executing it -> the CLI rejects the stale approval; verify open questions, pending imports, or pending/failed/stale baselines hide the approval command and render the blocker, baseline details, and corresponding CLI command.

## cockpit-layout-and-navigation

Group projects by factory and highlight decisions and blockers. Filter tasks by Waiting, Running, Queued, Blocked, and Idle. Preserve card and table views, separate Completed and Cancelled filters in Archive, settings, inspectors, task history, transcripts, and run files.
Why: Operators need to distinguish a capacity wait from a human decision while keeping navigation consistent across views.
Done: Verify all task state filters and Archive (`Completed` vs `Cancelled`), confirm queued tasks display capacity wait status without decision alerts while partially running tasks stay `Running`, and inspect history, transcripts, and run files.

## stage-workspace-and-evidence

Each task presents its stage navigation — the 8 base stages from Clarify to Finish plus dynamic inline `Round N` steps immediately after Build (before Review and Judge) whenever follow-up rounds exist — alongside a focused stage workspace and stage sidebar, synced with the URL (`?stage=...`) and preserved across polls. While a follow-up round is active, previously executed Review and Judge display as `Prior cycle` (amber indicator with the prior-cycle output banner when viewed), turning `Completed` once the task reaches Human Gate or Finish. Each stage shows only its own context and evidence: initial Build, Review, and Judge remain isolated from follow-up rounds, while each `Round N` view scopes its rework context, review cycle, screenshots, verdict, landing, and workers. Only Finish renders the full Final Report.

Resolved executors list all 9 roles and highlight those active in the viewed stage. Prototype previews render untrusted HTML in an isolated sandbox without same-origin access. Live worker rows display role, model, effort, redacted status, and a copyable `hc attach --observe` command. Verification screenshots open in a filterable gallery and zoom lightbox; full source artifacts (`spec.md`, `plan.md`, `guide.md`, `report.md`, approved revision snapshots, `run.toml`, and run files) open in read-only drawers with verbatim copy/source; `/api/evidence` serves only task-scoped non-symlink files.
Why: Placing follow-up rounds directly after Build reflects the rework-then-re-review loop and keeps stage-scoped evidence, prior-cycle indicators, and safe sandboxing clear without visual noise or losing selection across refreshes.
Done: Switch across all 8 base stages and dynamic `Round N` steps (including `?stage=round-N` deep-links) in light and dark themes -> when follow-up rounds exist, `Round 1..N` appear immediately after Build (before Review and Judge) in both `/api/state` and the stage sidebar; while a round is active, previously executed Review and Judge show `Prior cycle` and turn `Completed` at Human Gate/Finish; initial vs round-scoped views stay isolated, HTML prototypes render sandboxed without same-origin access, executors highlight active stage roles, screenshots filter by case and open in a zoom lightbox, `/api/evidence` rejects symlinks, and polling preserves selection and open drawers.

## phase-board

The interactive dependency graph appears inside Plan, Build, and dynamic `Round N` views rather than as a persistent banner across unrelated stages. Nodes display phase or round identity, title, status (`done`, `in progress`, `waiting`), dependency edges, and recorded duration. Selecting a node highlights or navigates to that phase or round (dimming completed Build phases when viewing `Round N`), and polling preserves the selection.
Why: Showing the dependency graph where phases are planned, built, and reworked keeps other stages uncluttered while preserving parallel dependency visibility and direct navigation.
Done: Open Plan, Build, and `Round N` in a multi-phase task with dependencies and follow-up rounds -> graph renders cleanly in those stages (and not in Clarify or Finish), clicking navigates phases and rounds, and polling preserves selection.

## commit-inspection

Clicking a recorded commit SHA in Build, Review, Rounds, or Finish opens a read-only commit drawer fetching the exact Git patch by object ID, providing a changed-file list with line counts, Unified and Split diff views, hunk navigation, verbatim Source view, binary/mode-change indicators, and `.patch` download without hardcoding any host terminal or editor.
Why: Operators on any platform can thoroughly inspect recorded commits in the browser or download patches without depending on a specific local tool.
Done: Open a recorded commit, switch between Unified, Split, and Source views, navigate hunks, download the `.patch`, and confirm unavailable commits show a clear English message without breaking the drawer.

## english-interface

All dashboard-owned UI chrome, navigation, badges, controls, tooltips, accessibility labels, empty states, and error messages are written in English, while project-authored goals, notes, files, messages, commands, commit subjects, and patches render verbatim in their recorded language.
Why: One consistent English control surface pairs cleanly with repositories and teams working in any language.
Done: Inspect the dashboard interface -> zero non-English UI strings appear, while a task with non-English goals, notes, and commit messages renders its recorded text verbatim.

## final-report-access

`GET /api/state` exposes only lightweight `final_report` metadata per task, sufficient to detect status and content changes, never embedding report bodies, candidate bytes, or base64 images in polling or generic previews. Finish loads the selected task's full report lazily via read-only `GET /api/task/final-report`, scoped strictly to that task and never triggering generation.
Why: Polling responses must stay small even when archived tasks contain image-heavy reports.
Done: Poll with two image-heavy reports, then open one in Finish -> only that task's report loads, unchanged polls do not refetch it, a new ready revision refreshes the selection, and write or cross-task requests are rejected.

## finish-report

Finish displays actual integration and cleanup independently of report progress, including on tasks closed at earlier stages. Before confirmation it shows the pending integration step; for the report it shows pending, running, or failed state honestly with the error cause and a copyable `runweld finish report <id>` retry command on failure, keeping existing evidence accessible when no report is ready.

A ready Final Report is the primary Finish view, safely rendering all nine sections with English controls and verbatim report text, fullscreen zoom for available screenshots, explicit reasons for unavailable ones, commit drawer links for recorded SHAs, and a Technical report (Retro) link to `report.md`.
Why: Operators must inspect delivery outcomes, evidence, and technical details in the read-only dashboard without mistaking a reporting failure for a failed merge.
Done: Inspect a linked PR, a running report, a failed report, an early cancellation from Archive, and an older task without JSON -> states render accurately, copying retry touches only the clipboard, report text cannot execute markup, and image zoom, commit links, and Retro all return to the same task.

## finish-layout

Finish presents the integration outcome cleanly (branch, mode, and compact PR/MR link when applicable) without redundant status tags. On mobile viewports, Finish renders a single continuous reading column starting with integration details in the header, followed by Summary, Original Goal, Build Report, standalone Commits (with count), Screenshots with borderless `Final Shots` and `Proto Shots` tabs (with counts, full-width swipeable with fullscreen zoom, treating legacy screenshots without `kind` as `Final Shots`), Checks & Done Cases, Key Decisions & Follow-up Rounds, Remaining Limitations, and Run Statistics (including the Retro link), with zero horizontal page overflow. On desktop viewports, the main column presents Summary & Original Goal, Build Report, standalone Commits (matching Build Report's section heading and styling with count), Checks & Done Cases, Screenshots with borderless `Final Shots` and `Proto Shots` tabs (matching the `Summary`/`Original Goal` and `Decisions`/`Limitations` switcher pattern with counts), and Key Decisions & Follow-up Rounds / Remaining Limitations, while the right sidebar presents Integration Outcome and Run Statistics (with the Retro link) in normal document flow within the single page scroll, without its own scrollbar.
Why: Promoting Commits to its own section clarifies delivery history at the same visual level as Build Report, while borderless `Final Shots` / `Proto Shots` tabs keep final captures and agreed prototypes easy to compare on both desktop and mobile without adding layout clutter.
Done: Verify Finish at mobile (390 px) and desktop (1280 px) widths in light and dark themes with a report containing both `final` and `prototype` screenshots (and a legacy report omitting `kind`) -> `Commits` renders as its own standalone section after `Build Report`, `Final Shots` and `Proto Shots` tabs switch cleanly with counts and fullscreen zoom, legacy screenshots appear under `Final Shots`, mobile has zero horizontal scroll, and desktop renders the right sidebar in normal document flow within the single page scroll without an inner scrollbar or clipping.

## task-requirements

Surface each task's mandatory and Review checks, optional phase check hints and reported phase check outcomes, task-scoped runtime and requirement harness settings, approval gaps, and verifier-authored per-step evidence (including retries) in the read-only dashboard, keeping commands copyable without triggering writes.
Why: Owners need to compare approved checks and requirements against what actually executed before accepting work.
Done: Inspect a task in Plan, Build, and Review -> mandatory checks, optional phase hints and actual reported phase checks, task-scoped runtime requirements, approval gaps, and per-step verification evidence (including retries) are all visible and commands are copyable without mutating task state.

## bounded-observation

Share bounded snapshot builds across clients, display queue progress, load evidence lazily on demand, and pause periodic polling when tabs are hidden. During snapshot failures, retain the last good view with a clear timestamp and warning.
Why: Observing the factory must never starve active task execution of CPU, memory, or file descriptors.
Done: Combine five active tasks, concurrent phases and checks, 23,000 scratch files, multiple clients, hidden tabs, disconnects, and restarts -> snapshot builds are shared, hidden tabs stop polling, resources stay bounded and settle after work ends, and failures preserve the dated last good state.
