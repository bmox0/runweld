# UI

About: Read-only local observatory for all registered factories, projects and tasks.

## command-and-server

`runweld ui` starts or opens one global HTTP daemon on `127.0.0.1` (default port `7340`). Use `ui start`, `ui status` and `ui stop` to manage it, `ui serve` for foreground operation and `ui open <task>` for a specific task. The Engine runs independently of the dashboard.
Why: Closing a browser or restarting the daemon must leave live work alone.
Done: Start with `runweld ui start --port 0`, check `/`, `/healthz` and `/api/state`, then stop and restart the daemon while a worker is running. Verify the same worker remains active.

## live-state-snapshot

`GET /api/state` returns `read_only`, factories, linked projects, task snapshots, live attempts, `running_tasks` and `needs_human`. Each task preserves its canonical `stage` alongside derived `display_stage` (`round-N` when a follow-up round is active in Build, Review, or Judge), `active_round`, and `display_stages` (inserting `round-1`..`round-N` between `judge` and `human-gate` when rounds exist), plus its display state, available evidence, next command, configured `checks` (`phase`, `full`, `required` from effective `run.toml`), normalized `scouts`, `landed_commits` for verified landed stacks, sanitized `live_workers` (derived from running attempts plus symlink-safe direct reads of worker `ready.json` and redacted `events.jsonl` without spawning `hc` subprocesses during polling), and `plan` metadata (`readiness`, `ready_for_approval`, open `questions`, archived `qa`, sanitized `imported` status, approved `revisions`, and per-phase `description` extracted from `plan.md`, with file bodies fetched lazily via `/api/evidence`). The dashboard polls with ETags, keeping selection across refreshes. `GET /api/tools` reports runner availability separately.
Why: A single lightweight snapshot lets operators follow parallel workers, scouts, follow-up rounds, checks, phase descriptions, and preparation state without modifying tasks, spawning subprocesses on poll, leaking host paths or secrets, or loading large file bodies on every poll.
Done: Repeat `/api/state` with `If-None-Match` and expect 304 while unchanged; advance a task (including through follow-up rounds) or update worker `ready.json`/`events.jsonl` and verify the next poll returns 200 with accurate `display_stage`, `active_round`, `display_stages`, phase descriptions, `checks`, `scouts`, `landed_commits`, and redacted `live_workers` while preserving the selected stage and phase.

## interactive-controls

The server accepts reads via `GET` and `HEAD` on loopback. It rejects `POST`, `PUT`, `PATCH` and `DELETE` with 405 and `Allow: GET, HEAD` for a valid local host. Factory and project inspectors show configuration and commands. Local credential status exposes key metadata only. Operators onboard, edit configuration, run, stop and approve in the terminal.
Why: Inspecting projects and copying commands must never start work or expose secret values.
Done: Try all four write methods against a local API route and verify the method error and unchanged task state. Check that `/api/project/env` omits secret values.

## revision-bound-approvals

For a task awaiting plan or Human Gate approval, the dashboard builds a `runweld approve` command using the displayed `plan.review_revision` or `human_gate.page.revision`. When `plan` still has open Planner questions, an unprocessed external import, or `ready_for_approval = false`, `plan.review_revision` is `null` and the dashboard omits the plan approval command while displaying the plan readiness status, open questions/Q&A (with a `--message` reply command), or staged external import banner (`runweld run <id> --prep`). Approved plan revisions are listed with their metadata and inspectable snapshots. Copying only fills the clipboard. The operator supplies their identity and words and runs the command in a terminal. The CLI checks the revision against current files and task state.
Why: Approval must apply strictly to a finalized version the human reviewed, while surfacing open questions, staged external plans, and revision history transparently.
Done: Copy each command, confirm the task has not advanced, then change the plan or published guide before running the command. Verify the stale approval fails and the user must review the current version, and verify an open Planner question or pending external import clears `plan.review_revision`, hides the approval command, and surfaces the corresponding prompt in the Plan view.

## cockpit-layout-and-navigation

All Projects groups repositories by factory and highlights tasks waiting for a decision or blocked. Project filters include Waiting, Running, Blocked and Idle. A project lists tasks as cards or a table, with Completed and Cancelled grouped in Archive and separately filterable. Settings and inspectors open on dedicated screens. Task History shows events and, when available, a recorded transcript. Run Files lets operators inspect `run.toml`, `spec.md`, `plan.md`, and `summary.md`.
Why: Operators can find pending decisions across projects and review the context in one place.
Done: Open a project with tasks in all six states, compare filter counts, expand Archive and verify each task appears once. Open a task and inspect its History, Run files (`run.toml`, `spec.md`, `plan.md`, `summary.md`) and `run.toml`.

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
