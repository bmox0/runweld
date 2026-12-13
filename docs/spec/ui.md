# Ui

About: Interactive local desktop dashboard and control plane served by `runweld ui`.

## command-and-server

`runweld ui [start|stop|status|serve|open] [--port N] [--no-open]` manages a single global Python stdlib HTTP daemon bound strictly to `127.0.0.1` (default port `7340`) serving all registered factories and projects from `$RUNWELD_STATE_DIR/runweld.db`. Stopping the daemon (`runweld ui stop` or SIGINT/SIGTERM) shuts down active background runs cleanly within a grace period before exiting.
Why: One loopback daemon gives cross-project visibility and control without starting a separate server per repository or adding external dependencies.
Done: Run `runweld ui start --port 0`, verify HTTP 200 on `/`, `/healthz`, and `/api/state`, and verify `runweld ui stop` shuts down cleanly.

## live-state-snapshot

`GET /api/state` reads factories, linked projects, tasks, live attempts, chat messages, and configured runner availability from `$RUNWELD_STATE_DIR/runweld.db` (SQLite WAL), computes each task's `next` actions, live `plan.review_revision`, `spec.current_digest`, live `human_gate.page.revision` (reflecting on-disk `<task>/guide.md` drift), and global `needs_human` summary, loads markdown artifacts with symlink-safe `O_NOFOLLOW` reads, returns an ETag for HTTP 304 caching, and never mutates task state or Git repositories.
Why: Fast ETag-cached polling keeps parallel tasks across all projects current without losing UI selection or mutating repositories on reads.
Done: Poll `/api/state` and confirm `If-None-Match` returns 304 when unchanged and 200 after a task advances, with zero files modified on read.

## interactive-controls

All UI mutation endpoints (`POST`/`PUT`/`PATCH`/`DELETE /api/...`) require matching loopback `Host` and `Origin` headers plus a valid session `X-Runweld-Token` header, return structured JSON errors (`{"error": ..., "message": ..., "recovery": ...}`) on `RunweldError`, and never expose unauthenticated write paths. The UI supports initializing/cloning factories, onboarding/linking repositories, starting/stopping autonomous runs, creating/closing tasks, editing factory/project settings and executor profiles, chatting with `planner` and `manager`, and approving checkpoints.
Why: Operators need a complete local control plane in the browser while preventing cross-site requests from local pages and surfacing actionable errors cleanly.
Done: Confirm mutation endpoints reject missing/wrong `X-Runweld-Token` or mismatched `Origin` with HTTP 403 and return HTTP 400 JSON with `error`, `message`, and `recovery` when a `RunweldError` occurs.
Done: Approve a plan with `Approve plan & run` from the UI and verify the autonomous run starts immediately and creates the first implementer attempt.

## revision-bound-approvals

UI approval controls bind every human decision to the exact version displayed on screen: `plan_approve` requires the displayed `plan.review_revision`, `human_gate_accept` requires the displayed `human_gate.page.revision` (in addition to Git HEAD and on-disk `<task>/guide.md` integrity verification), and `spec_approve` forwards `spec.current_digest`. If the underlying file or commit changed after rendering — including direct on-disk edits to `<task>/guide.md` — the server rejects the approval without advancing the task and the UI refreshes state so the human re-reads the updated version.
Why: A human must never unknowingly approve a plan, spec, or acceptance page that changed on disk after they read it.
Done: Render a task in `plan` or `human-gate`, modify `plan.md` or `summary.md` or rewrite/edit `guide.md` directly on disk behind the scenes, submit the UI approval carrying the stale or drifted revision, and verify the API refuses with `plan-stale` / `review-stale` / `page-stale` (and `spec-stale` on spec drift) without advancing the task.

## cockpit-layout-and-navigation

The dashboard supports a global overview and per-factory/per-project views via a top breadcrumb switcher, grouping tasks into mutually exclusive Waiting on you, In progress, and Completed sections. A global Needs Human banner surfaces pending checkpoints across all projects. Opening a task jumps to its active stage and supports toggling Settings, Chat, Task History, and Run Manifest drawers.
Why: Operators managing parallel tasks across several repositories can see immediately which task needs a decision and jump straight to it.
Done: Open a dashboard with tasks in Waiting on you, In progress, and Completed across projects; verify each appears once, active counts match, and breadcrumbs switch cleanly between global, factory, project, and task views.

## stage-workspace-and-evidence

Each task displays its goal, branch, resolved executors, run manifest (`Editable` or `Frozen` with TOML highlighting), 9-stage timeline (plus `Rounds` when rounds exist), stage artifacts, and stage history. HTML prototypes preview in a sandboxed iframe (`sandbox allow-scripts`, no `allow-same-origin`); Markdown renders safely with verbatim Copy/Source; diff/patch files color additions and deletions; and polling preserves selection, focus, and open artifact groups.
Why: Operators can inspect any stage's artifacts and history without losing focus or risking untrusted HTML executing in the dashboard origin.
Done: Switch across stages, inspect `run.toml`, preview an HTML prototype confirming CSP sandbox headers, and verify polling preserves selected artifacts and keyboard focus.

## phase-board

The task workspace renders a persistent compact 2D branching SVG phase graph (`.phase-dag-card`) inside a scrollable canvas showing planned phases, dependency edges, and feedback rounds. Nodes display phase/round code, title, status indicator (`done`, `in progress`, `waiting`), and recorded duration, provide hover popovers, and select the corresponding phase or round detail panel on click while preserving selection across polls.
Why: Operators need an at-a-glance view of parallel phases, dependencies, and rounds without jumping away from the current stage workspace.
Done: Open a multi-phase task with dependencies and a round; verify nodes and edges render with accurate status badges, hovering shows details, clicking selects the corresponding phase or round, and polling preserves selection.

## commit-inspection

Clicking any recorded commit SHA (from Build phase reports, Review fixes, or Rounds) opens a read-only commit drawer fetching the exact Git patch by object ID. The drawer provides a changed-file list with line counts, numbered Unified and Side-by-side diff views, hunk navigation, verbatim Source view, binary/mode-change indicators, and `.patch` download — with zero host-specific terminal or editor hardcoding.
Why: Any operator on macOS or Linux can inspect recorded commits thoroughly inside the browser or download the `.patch` without relying on a specific terminal emulator.
Done: Open a recorded commit, switch between Unified, Side-by-side, and Source views, jump between hunks, download the `.patch`, and confirm unavailable commits display a clear English message without crashing the drawer.

## english-interface

All dashboard-owned UI chrome, navigation, badges, controls, tooltips, accessibility labels, empty states, and error messages are written in English, while project-authored goals, notes, files, chat messages, commands, commit subjects, and patches are rendered verbatim in their recorded language.
Why: One consistent English control surface pairs cleanly with repositories and teams working in any language.
Done: Verify `dashboard.html` contains zero non-English UI strings while a task with non-English goals, notes, and commit messages renders its recorded text verbatim.
