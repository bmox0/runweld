# UI

About: Read-only local observatory for all registered factories, projects and tasks.

## command-and-server

`runweld ui` starts or opens one global HTTP daemon on `127.0.0.1` (default port `7340`). Use `ui start`, `ui status` and `ui stop` to manage it, `ui serve` for foreground operation and `ui open <task>` for a specific task. The Engine runs independently of the dashboard.
Why: Closing a browser or restarting the daemon must leave live work alone.
Done: Start with `runweld ui start --port 0`, check `/`, `/healthz` and `/api/state`, then stop and restart the daemon while a worker is running. Verify the same worker remains active.

## live-state-snapshot

GET /api/state returns read-only factories, projects, running tasks, human decisions, canonical and displayed stages, rounds, task states, queue progress, live attempts, configured checks, scouts, landed commits and planning metadata including approvals, questions, imports and phase descriptions. Keep worker events redacted and symlink-safe without hc subprocesses. Preserve selection across ETag polls, discover evidence for the selected task on demand via conditional GET /api/task/evidence and fetch file content via /api/evidence. Include X-Runweld-Snapshot-At and mark stale results with X-Runweld-Snapshot-Stale. Check tools separately via /api/tools.
Why: Browsing the factory must avoid a full artifact scan and protect local data.
Done: Open several clients, delay builds and disconnect → one snapshot build, bounded threads and descriptors, responsive health, correct ETags and recovery.
Done: Add 23,000 scratch files → no global crawl. Open a task, change a capture and refresh → current authorized evidence appears, symlinks remain unavailable.
Done: Observe visible tabs every five seconds, hide or close them → periodic work stops. Return → immediate refresh. Repeated manual reloads share results for two seconds. Failure shows last good state, timestamp and warning.

## interactive-controls

The server keeps all workflow, task, factory, project, and evidence routes strictly read-only (`GET` and `HEAD` on loopback), rejecting `POST`, `PUT`, `PATCH`, and `DELETE` on them with `405` and `Allow: GET, HEAD` for a valid local host. Factory and project inspectors show configuration and commands, local credential status exposes key metadata only, and operators onboard, edit configuration, run, stop, and approve in the terminal.
General Settings additionally exposes a strictly loopback-scoped Runweld Inbox pairing panel backed by `GET /api/inbox/status` (sanitized, zero bearer tokens) and four origin-checked JSON `POST` routes (`/api/inbox/connect`, `/api/inbox/disconnect`, `/api/inbox/test`, `/api/inbox/sync`). Each `POST` route enforces a loopback `Host`, an exact matching `Origin: http://<Host>` header (`403` on missing or mismatched `Origin`), `Content-Type: application/json` (`415` otherwise), a 16 KiB body limit, `405` on `PUT`/`PATCH`/`DELETE`, and zero secret leakage in responses.
Why: Inspecting projects and copying commands must never start work or expose secret values, while operators still have a safe local UI flow to pair, test, sync, and disconnect host-level Runweld Inbox notifications without cross-origin CSRF exposure.
Done: Try all four write methods against non-inbox local API routes and verify `405` with `Allow: GET, HEAD` and unchanged task state; verify `/api/project/env` and `/api/inbox/status` omit secret values; verify `/api/inbox/{connect,test,sync,disconnect}` succeed with matching loopback `Host` + `Origin` and reject missing/foreign `Origin` (`403`), non-JSON `Content-Type` (`415`), and `PUT`/`PATCH`/`DELETE` (`405`).

## revision-bound-approvals

For a task awaiting plan or Human Gate approval, the dashboard builds a `runweld approve` command using the displayed `plan.review_revision` or `human_gate.page.revision`. When `plan` still has open Planner questions, an unprocessed external import, `ready_for_approval = false`, or an unsatisfied baseline preflight (`pending`, `running`, `failed`, or `stale`), `plan.review_revision` is `null` and the dashboard omits the plan approval command while displaying the plan readiness status, Baseline Preflight card (base SHA, environment versions, per-step results, separate Accepted Known Failures block, symlink-safe secret-free log links, and copyable `runweld plan baseline run` / `accept` commands), open questions/Q&A (with a `--message` reply command), or staged external import banner (`runweld run <id> --prep`). Snapshot polling evaluates baseline validity from persisted records and files without spawning environment-probe subprocesses. Approved plan revisions are listed with their metadata and inspectable snapshots. Copying only fills the clipboard. The operator supplies their identity and words and runs the command in a terminal. The CLI checks the revision and live baseline state against current files and task state.
Why: Approval must apply strictly to a finalized, baseline-verified version the human reviewed, while surfacing baseline failures, accepted known failures, open questions, staged external plans, and revision history transparently without breaking bounded UI polling.
Done: Copy each command, confirm the task has not advanced, then change the plan, baseline inputs, or published guide before running the command. Verify the stale approval fails and the user must review the current version, and verify an open Planner question, pending external import, or pending/failed/stale baseline clears `plan.review_revision`, hides the approval command, renders the English Baseline Preflight card with separate Accepted Known Failures and symlink-safe log access, and surfaces the corresponding CLI command in the Plan view.

## cockpit-layout-and-navigation

Group projects by factory and highlight decisions and blockers. Filter tasks by Waiting, Running, Queued, Blocked and Idle. Preserve card and table views, separate Completed and Cancelled filters in Archive, settings, inspectors, task history, transcripts and run files.
Why: Operators need to distinguish a capacity wait from a decision while preserving navigation.
Done: Inspect CLI, dashboard and Inbox → show Queued, reason, position, occupancy and time without alert. A partially running task stays Running with waiting phases identified. Compare all seven state filters and Archive, then inspect history and run files.

## stage-workspace-and-evidence

Each task keeps the existing Task Header and contextual Status Strip above a 3-column desktop workspace: a sticky 222 px left `Stages` vertical stepper listing the 8 base Runweld stages from Clarify to Finish — and inserting dynamic inline `Round 1`, `Round 2`, ... steps between `Judge` and `Human Gate` whenever `>= 1` rounds exist (solid-green circle with pure-white checkmark for completed stages in both themes, vertical connecting lines, right-aligned gate and progress chips, and no generic `Rounds` stage tab, Focus button, left-rail Inspectors, or Brief buttons), a scrolling center column driven by one outer full-width scrollbar, and a sticky 348 px scroll-free right rail. Each stage displays only its own focused view and only Finish renders the complete Final Report; initial `Build`, `Review`, and `Judge` stay isolated from follow-up round workers, cycles, screenshots, and verdicts while each `Round N` view presents its own rework context, Cycle `C` review/checks/done-cases/screenshots, Judge verdict/landing, and round-scoped workers. Stage selection syncs with `?stage=...` (including `?stage=round-N`) and stays preserved across polls. `Executors` lists all 9 resolved roles without a `default` row or `Editable` tag, highlighting only roles active in the viewed stage (shown on Prototype, Plan, Build, Review, Judge, and `Round N`, where `implementer`, `reviewer`, `verifier`, and `judge` are highlighted alongside Run Statistics; omitted on Clarify, Human Gate, and Finish). Prototype renders full-height visual HTML previews in a sandboxed iframe (`sandbox allow-scripts`, no `allow-same-origin`) with a file switcher and `Open in new tab ↗` alongside `Executors` and `Questions` in the right rail. Live worker bars display role, model, effort, redacted live status, and a copyable `hc attach --observe` command without progress bars; commit rows on stage views omit `+/-` line counts; verification Screenshot Galleries use a responsive multi-column grid with Case filtering, folding for large galleries, and a Prev/Next zoom lightbox without MIME, size, or filename clutter. Formatted Markdown renders safely with verbatim Copy/Source in full-document drawers (`spec.md`, `plan.md`, `guide.md`, `report.md`, `revisions/<rev>/*`, `run.toml` TOML highlighting, and `Run files`), `/api/evidence` safely serves task-scoped evidence while rejecting symlinks, and polling preserves stage, phase, filter, and open drawer state.
Why: Operators see exactly the decisions, live workers, follow-up rework cycles, and evidence relevant to the viewed stage with zero double scrollbars or visual noise, while untrusted HTML remains sandboxed and full source artifacts stay one click away.
Done: Switch across all 8 base stages and dynamic `Round N` steps (including 0, 1, and 2 rounds, active rounds in Build/Review/Judge, and `?stage=round-N` deep-links) in dark and light themes at desktop widths; verify the 3-column shell, solid-green white-check completed markers, isolated initial vs round-scoped views, 100%-height sandboxed HTML prototype (confirming CSP sandbox headers and no logic-mode switcher), 9-role stage-aware `Executors`, live worker bars without progress bars, scalable Screenshot Gallery with Case filter and Prev/Next lightbox, safe symlink-rejecting `/api/evidence` access, and poll-safe selection preservation.

## phase-board

The 2D branching SVG phase graph renders inside the Plan (`Phases` card: DAG plus clickable phase rows with descriptions and no territory lists), Build (`Phase Graph` card: DAG plus compact status/commit rows above spacious per-phase cards), and dynamic `Round N` (`Phase Graph` card: completed Build phases dimmed, viewed `Round N` node highlighted, plus a compact round pipeline sub-step strip without repeating Build `Phases` cards) stages rather than as a persistent banner across all stages. Nodes display phase or round code, title, status indicator (`done`, `in progress`, `waiting`), dependency edges, and recorded duration. Selecting a phase node highlights that phase in Plan/Build (switching from `Round N` to Build), selecting a round node jumps to `Round N`, and polling preserves the selection.
Why: Placing the phase graph directly where phases are reviewed (Plan), executed (Build), and reworked (`Round N`) keeps other stages uncluttered while preserving parallel dependency visibility and direct phase/round navigation.
Done: Open Plan, Build, and `Round N` in a multi-phase task with dependencies and follow-up rounds; verify nodes, edges, status indicators, dimmed Build phases vs highlighted `Round N` node, and durations render cleanly (and not as a persistent header in Clarify or Finish), clicking navigates phases and rounds, and polling preserves the selection.

## commit-inspection

Clicking a recorded commit SHA in Build, Review, Rounds or Finish opens a read-only commit drawer fetching the exact Git patch by object ID. The drawer provides a changed-file list with line counts, numbered Unified and Split diff views, hunk navigation, verbatim Source view, binary/mode-change indicators, and `.patch` download — with zero host-specific terminal or editor hardcoding.
Why: Any operator on macOS or Linux can inspect recorded commits thoroughly inside the browser or download the `.patch` without relying on a specific terminal emulator.
Done: Open a recorded commit, switch between Unified, Split, and Source views, jump between hunks, download the `.patch`, and confirm unavailable commits display a clear English message without crashing the drawer.

## english-interface

All dashboard-owned UI chrome, navigation, badges, controls, tooltips, accessibility labels, empty states, and error messages are written in English, while project-authored goals, notes, files, recorded messages, commands, commit subjects, and patches are rendered verbatim in their recorded language.
Why: One consistent English control surface pairs cleanly with repositories and teams working in any language.
Done: Verify `dashboard.html` contains zero non-English UI strings while a task with non-English goals, notes, and commit messages renders its recorded text verbatim.

## final-report-access

`GET /api/state` exposes only lightweight `final_report` metadata per task, sufficient to detect status and content changes. Never include report bodies, candidate bytes or base64 images in polling or generic artifact previews. Finish loads the selected task's full report lazily via read-only `GET /api/task/final-report`. Scope the response to that task. Reads never trigger generation.
Why: Dashboard polling should remain small even when archived reports contain many images.
Done: Poll with two image-heavy reports, then open one in Finish. Verify only that task's report loads, unchanged polls do not refetch it and a new ready revision refreshes the selection. Reject writes and cross-task file access.

## finish-report

Finish shows actual integration and cleanup independently of report progress, including on tasks closed at earlier stages. Before confirmation show the outstanding integration step. Show pending, running or failed status honestly, with the cause and a copyable `runweld finish report <id>` for retry on failure. Keep existing evidence accessible when a report is absent.
A ready Final Report is the primary Finish view. Render the nine sections safely with English controls and verbatim report text. Available screenshots open a dismissible fullscreen zoom viewer. Unavailable ones show their reason. Recorded SHAs open the existing commit drawer. The Technical report (Retro) link opens `report.md`.
Why: Operators can inspect the outcome, evidence and technical details without leaving the read-only dashboard or mistaking a reporting failure for a failed merge.
Done: Inspect a linked PR, a running report, a failed report and an older task without JSON. Verify accurate states and that copying retry only changes the clipboard. Open an early cancellation from Archive and read its report without changing its stage.
Done: Open and dismiss an image, inspect a missing capture, follow a commit SHA and open Retro. Verify each returns to the same task and report text cannot execute markup.

## finish-layout

Both layouts use unnumbered pill headings and a clean header without redundant Final Report or Deterministic tags. The Merged badge omits the target branch. Integration details carry the branch, mode, and compact `Link ↗` for PR/MR links.
On phones (`<= 760 px`) use the Mobile M1 Clean Reader single reading column with full integration details directly in the header, without an Integration tag. Follow with Summary, Original Goal, What Changed, Relevant Screenshots, Checks & Done Cases, Key Decisions & Follow-up Rounds, Remaining Limitations and Run Statistics, in that order. Screenshots swipe at full column width without a Swipe hint. Run Statistics starts with Duration, Checks and Tokens cards and includes the Retro link.
On desktop inside the 3-column Task workspace, the center column shows Summary & Original Goal (with Retro button), What Changed (with Landed Commits without `+/-` counts), Checks & Done Cases, Relevant Screenshots (scalable multi-column gallery without MIME, size, or filename clutter), Key Decisions & Follow-up Rounds, and Remaining Limitations, in that order. The sticky right rail shows Integration Outcome and Run Statistics (including the Retro link), in that order, keeping the right rail compact and scroll-free. Thick left accents have square left corners and 10 px right corners.
Why: Phone readers need the outcome immediately and a continuous reading order for future Inbox integration; desktop readers keep compact integration and run facts pinned beside the complete narrative without scrolling the right rail.
Done: At 390 px in light and dark themes verify the Mobile M1 header, section order, 88% edge-bleed swipe and zoom, metric cards only inside Run Statistics, and zero page-wide horizontal scrolling.
Done: At desktop width in both themes verify the 3-column Finish view with Checks & Done Cases in the center column, scroll-free Integration Outcome and Run Statistics right rail, sharp left edge of limitations, clean badges, and accessible Retro link.

## task-requirements

Expose the selected phase checks, requirements, mandatory checks, approval gaps, case instructions and step evidence including retries. Keep commands copyable and the workflow read-only.
Why: Owners need to compare the plan with what actually ran.
Done: Review the summary and resolved draft → phases, checks, E2E, environment, executors and finish are visible together. Reject stale approval, changes to fixed workspace choices and removal of mandatory project checks. Preserve approved settings across resume.
Done: Inspect guided and autonomous reports, recovery, dashboard and Judge → same phase obligations and revision-bound per-step evidence. Reject early success, including attempts to skip through a note. Only confirmed integration starts Reporter. Cancellation preserves history without an agent. Optional prototype, spec and rounds remain optional.

## bounded-observation

Share bounded snapshots, show queue progress, load evidence on demand and pause polling when hidden. Keep the last good view clearly dated during failures.
Why: Observing the factory must leave resources available for execution.
Done: Inspect CLI, dashboard and Inbox → show Queued, reason, position, occupancy and time without alert. A partially running task stays Running with waiting phases identified. Compare all seven state filters and Archive, then inspect history and run files.
Done: Open several clients, delay builds and disconnect → one snapshot build, bounded threads and descriptors, responsive health, correct ETags and recovery.
Done: Add 23,000 scratch files → no global crawl. Open a task, change a capture and refresh → current authorized evidence appears, symlinks remain unavailable.
Done: Observe visible tabs every five seconds, hide or close them → periodic work stops. Return → immediate refresh. Repeated manual reloads share results for two seconds. Failure shows last good state, timestamp and warning.
Done: Combine five tasks, concurrent phases, checks, large artifacts, multiple clients, disconnects, human waits and restart → log CPU, memory, threads, descriptors and response times before, during and after. Resources settle after work ends.
