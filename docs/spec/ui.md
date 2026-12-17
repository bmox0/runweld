# UI

About: Read-only local observatory for all registered factories, projects and tasks.

## command-and-server

`runweld ui` starts or opens one global HTTP daemon on `127.0.0.1` (default port `7340`). Use `ui start`, `ui status` and `ui stop` to manage it, `ui serve` for foreground operation and `ui open <task>` for a specific task. The Engine runs independently of the dashboard.
Why: Closing a browser or restarting the daemon must leave live work alone.
Done: Start with `runweld ui start --port 0`, check `/`, `/healthz` and `/api/state`, then stop and restart the daemon while a worker is running. Verify the same worker remains active.

## live-state-snapshot

`GET /api/state` returns `read_only`, factories, linked projects, task snapshots, live attempts, `running_tasks` and `needs_human`. Each task includes its display state, available evidence, next command, and `plan` metadata (`readiness`, `ready_for_approval`, open `questions`, archived `qa`, sanitized `imported` status, and approved `revisions`, with file bodies fetched lazily via `/api/evidence`). The dashboard polls with ETags, keeping selection across refreshes. `GET /api/tools` reports runner availability separately.
Why: A single snapshot lets operators follow parallel work and preparation state without modifying tasks, leaking host paths, or loading large file bodies on every poll.
Done: Repeat the request with `If-None-Match` and expect 304 while unchanged. Advance a task from the CLI and verify the next poll returns 200 and preserves the selected task.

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

Each task displays its goal, branch, resolved executors, run manifest (`Editable` or `Frozen` with TOML highlighting), eight-stage timeline from Clarify to Finish (plus `Rounds` when rounds exist, with `spec.md`, staged `imported/*` files, `handoff.md`, `briefs/scout-*.md` reports, and immutable `revisions/<rev>/*` snapshots inspectable in `plan` and `clarify`), stage artifacts, and stage history. HTML prototypes preview in a sandboxed iframe (`sandbox allow-scripts`, no `allow-same-origin`) while non-HTML logic prototypes render safely via the document viewer; Markdown renders safely with verbatim Copy/Source; diff/patch files color additions and deletions; and polling preserves selection, focus, and open artifact groups.
Why: Operators can inspect any stage's artifacts, scout reports, logic or UI prototypes, external plan sources, and revision history without losing focus or risking untrusted HTML executing in the dashboard origin.
Done: Switch across stages, inspect `run.toml`, preview both an HTML prototype (confirming CSP sandbox headers) and a logic prototype, inspect staged `imported/*`, `briefs/scout-*.md`, `handoff.md`, and `revisions/<rev>/*` safely (rejecting symlinks), and verify polling preserves selected artifacts and keyboard focus.

## phase-board

The task workspace renders a persistent compact 2D branching SVG phase graph (`.phase-dag-card`) inside a scrollable canvas showing planned phases, dependency edges, and feedback rounds. Nodes display phase/round code, title, status indicator (`done`, `in progress`, `waiting`) and recorded duration. Hovering reveals details. In Build and Rounds, selecting a node opens its detail panel and polling preserves the selection.
Why: Operators need an at-a-glance view of parallel phases, dependencies, and rounds without jumping away from the current stage workspace.
Done: Open Build or Rounds in a multi-phase task with dependencies and a round; verify nodes and edges render with accurate status badges, hovering shows details, clicking selects the corresponding phase or round, and polling preserves selection.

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

Both layouts use unnumbered pill headings and a clean header without redundant Final Report or Deterministic tags. The Merged badge omits the target branch. Integration details carry the branch and mode.
On phones use a single reading column with full integration details directly in the header, without an Integration tag. Follow with Summary, Original Goal, What Changed, Relevant Screenshots, Checks & Done Cases, Key Decisions & Follow-up Rounds, Remaining Limitations and Run Statistics, in that order. Screenshots swipe at full column width without a Swipe hint. Run Statistics starts with Duration, Checks and Tokens cards and includes the Retro link.
On desktop group Summary & Original Goal, What Changed, Relevant Screenshots, Key Decisions & Follow-up Rounds and Remaining Limitations in the main column. A sticky right rail shows Integration Outcome, Run Statistics and Checks & Done Cases, in that order. Thick left accents have square left corners and 10 px right corners.
Why: Phone readers need the outcome immediately and a continuous reading order. Desktop readers can keep facts alongside the narrative.
Done: At 390 px in light and dark themes verify the header, section order, swipe and zoom, and that metric cards appear only inside Run Statistics. Verify no page-wide horizontal scrolling.
Done: At desktop width in both themes verify the combined heading, rail order, sharp left edge of limitations, clean badge and accessible Retro link.
