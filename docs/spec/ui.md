# UI

About: Read-only local observatory for all registered factories, projects and tasks.

## command-and-server

`runweld ui` starts or opens one global HTTP daemon on `127.0.0.1` (default port `7340`). Use `ui start`, `ui status` and `ui stop` to manage it, `ui serve` for foreground operation and `ui open <task>` for a specific task. The Engine runs independently of the dashboard.
Why: Closing a browser or restarting the daemon must leave live work alone.
Done: Start with `runweld ui start --port 0`, check `/`, `/healthz` and `/api/state`, then stop and restart the daemon while a worker is running. Verify the same worker remains active.

## live-state-snapshot

`GET /api/state` returns `read_only`, factories, linked projects, task snapshots, live attempts, `running_tasks` and `needs_human`. Each task includes its display state, available evidence and next command. The dashboard polls with ETags, keeping selection across refreshes. `GET /api/tools` reports runner availability separately.
Why: A single snapshot lets operators follow parallel work without modifying tasks or Git.
Done: Repeat the request with `If-None-Match` and expect 304 while unchanged. Advance a task from the CLI and verify the next poll returns 200 and preserves the selected task.

## interactive-controls

The server accepts reads via `GET` and `HEAD` on loopback. It rejects `POST`, `PUT`, `PATCH` and `DELETE` with 405 and `Allow: GET, HEAD` for a valid local host. Factory and project inspectors show configuration and commands. Local credential status exposes key metadata only. Operators onboard, edit configuration, run, stop and approve in the terminal.
Why: Inspecting projects and copying commands must never start work or expose secret values.
Done: Try all four write methods against a local API route and verify the method error and unchanged task state. Check that `/api/project/env` omits secret values.

## revision-bound-approvals

For a task awaiting plan or Human Gate approval, the dashboard builds a `runweld approve` command using the displayed `plan.review_revision` or `human_gate.page.revision`. Copying only fills the clipboard. The operator supplies their identity and words and runs the command in a terminal. The CLI checks the revision against current files and task state.
Why: Approval must apply to the version the human reviewed.
Done: Copy each command, confirm the task has not advanced, then change the plan or published guide before running the command. Verify the stale approval fails and the user must review the current version.

## cockpit-layout-and-navigation

All Projects groups repositories by factory and highlights tasks waiting for a decision or blocked. Project filters include Waiting, Running, Blocked and Idle. A project lists tasks as cards or a table, with Completed and Cancelled grouped in Archive and separately filterable. Settings and inspectors open on dedicated screens. Task History shows events and, when available, a recorded transcript.
Why: Operators can find pending decisions across projects and review the context in one place.
Done: Open a project with tasks in all six states, compare filter counts, expand Archive and verify each task appears once. Open a task and inspect its History, Run files and `run.toml`.

## stage-workspace-and-evidence

Each task displays its goal, branch, resolved executors, run manifest (`Editable` or `Frozen` with TOML highlighting), nine-stage timeline from Clarify to Finish (plus `Rounds` when rounds exist), stage artifacts, and stage history. HTML prototypes preview in a sandboxed iframe (`sandbox allow-scripts`, no `allow-same-origin`); Markdown renders safely with verbatim Copy/Source; diff/patch files color additions and deletions; and polling preserves selection, focus, and open artifact groups.
Why: Operators can inspect any stage's artifacts and history without losing focus or risking untrusted HTML executing in the dashboard origin.
Done: Switch across stages, inspect `run.toml`, preview an HTML prototype confirming CSP sandbox headers, and verify polling preserves selected artifacts and keyboard focus.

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
