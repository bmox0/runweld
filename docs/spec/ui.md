# Ui

About: Interactive local desktop dashboard and control plane served by `runweld ui`.

## command-and-server

`runweld ui [start|stop|status|serve|open] [--port N] [--no-open]` manages a single global Python stdlib HTTP daemon bound strictly to `127.0.0.1` (default port `7340`) serving all registered factories and projects from `$RUNWELD_STATE_DIR/runweld.db`. Stopping the daemon (`runweld ui stop` or SIGINT/SIGTERM) shuts down active background runs cleanly within a grace period before exiting.
Why: One loopback daemon gives cross-project visibility and control without starting a separate server per repository or adding external dependencies.
Done: Run `runweld ui start --port 0`, verify HTTP 200 on `/`, `/healthz`, and `/api/state`, and verify `runweld ui stop` shuts down cleanly.

## live-state-snapshot

`GET /api/state` reads factories, linked projects, tasks, live attempts, chat messages, and configured runner availability from `$RUNWELD_STATE_DIR/runweld.db` (SQLite WAL), computes each task's `next` actions, live `plan.review_revision`, `spec.current_digest`, `human_gate.page.revision`, and global `needs_human` summary, loads markdown artifacts with symlink-safe `O_NOFOLLOW` reads, returns an ETag for HTTP 304 caching, and never mutates task state or Git repositories.
Why: Fast ETag-cached polling keeps parallel tasks across all projects current without resetting graph pan/zoom or mutating repositories on reads.
Done: Poll `/api/state` and confirm `If-None-Match` returns 304 when unchanged and 200 after a task advances, with zero files modified on read.

## interactive-controls

All UI mutation endpoints (`POST /api/...`) require a matching session `X-Runweld-CSRF` token, return structured JSON errors (`{"ok": false, "code": ..., "message": ..., "fix": ...}`) on `RunweldError`, and never expose unauthenticated write paths. The UI supports initializing/cloning factories, onboarding/linking repositories, starting/stopping autonomous runs, creating/closing tasks, editing factory/project settings and executor profiles, chatting with `planner` and `manager`, and approving checkpoints.
Why: Operators need a complete local control plane in the browser while preventing cross-site requests from local pages and surfacing actionable errors cleanly.
Done: Confirm mutation endpoints reject missing/wrong CSRF tokens with HTTP 403 and return HTTP 400 JSON with `code`, `message`, and `fix` when a `RunweldError` occurs.
Done: Approve a plan with `Approve plan & run` from the UI and verify the autonomous run starts immediately and creates the first implementer attempt.

## revision-bound-approvals

UI approval controls bind every human decision to the exact version displayed on screen: `plan_approve` requires the displayed `plan.review_revision`, `human_gate_accept` requires the displayed `human_gate.page.revision` (in addition to Git HEAD verification), and `spec_approve` forwards `spec.current_digest`. If the underlying file or commit changed after the UI rendered, the server rejects the approval with a mismatch error and the UI refreshes state so the human re-reads the updated version.
Why: A human must never unknowingly approve a plan, spec, or acceptance page that changed on disk after they read it.
Done: Render a task in `plan` or `human-gate`, modify `plan.md` or rewrite the acceptance page behind the scenes, submit the UI approval carrying the stale revision, and verify the API refuses with `stale-revision` / `stale-page-revision` without advancing the task.

## cockpit-layout-and-navigation

The dashboard supports a global overview and per-factory/per-project views via a top breadcrumb switcher, grouping tasks into mutually exclusive Waiting on you, In progress, and Completed sections. A global Needs Human banner surfaces pending checkpoints across all projects. Opening a task jumps to its active stage and supports toggling Settings, Chat, Task History, and Run Manifest drawers.
Why: Operators managing parallel tasks across several repositories can see immediately which task needs a decision and jump straight to it.
Done: Open a dashboard with tasks in Waiting on you, In progress, and Completed across projects; verify each appears once, active counts match, and breadcrumbs switch cleanly between global, factory, project, and task views.

## stage-workspace-and-evidence

Each task displays its goal, branch, resolved executors, run manifest (`Editable` or `Frozen` with TOML highlighting), 9-stage timeline (plus `Rounds` when rounds exist), stage artifacts, and stage history. HTML prototypes preview in a sandboxed iframe (`sandbox allow-scripts`, no `allow-same-origin`); Markdown renders safely with verbatim Copy/Source; diff/patch files color additions and deletions; and polling preserves selection, focus, and open artifact groups.
Why: Operators can inspect any stage's artifacts and history without losing focus or risking untrusted HTML executing in the dashboard origin.
Done: Switch across stages, inspect `run.toml`, preview an HTML prototype confirming CSP sandbox headers, and verify polling preserves selected artifacts and keyboard focus.

## phase-board

The Build stage renders an interactive SVG phase dependency graph alongside phase briefs and stage history, supporting free panning, pointer zoom, fit-to-view, fullscreen, and keyboard selection. Nodes show phase title, executor, duration, and status while keeping graph height and camera position stable as the user switches between phase detail views.
Why: Following dependencies across parallel phases should not jump the viewport or hide which phases are running, waiting, or done.
Done: Pan, zoom, and select phases by pointer and keyboard; verify graph height and camera transform stay stable when switching between phases with different detail sizes.

## commit-inspection

Clicking any recorded commit SHA (from Build phase reports, Review fixes, or Rounds) opens a read-only commit drawer fetching the exact Git patch by object ID. The drawer provides a changed-file list with line counts, numbered Unified and Side-by-side diff views, hunk navigation, verbatim Source view, binary/mode-change indicators, and `.patch` download — with zero host-specific terminal or editor hardcoding.
Why: Any operator on macOS or Linux can inspect recorded commits thoroughly inside the browser or download the `.patch` without relying on a specific terminal emulator.
Done: Open a recorded commit, switch between Unified, Side-by-side, and Source views, jump between hunks, download the `.patch`, and confirm unavailable commits display a clear English message without crashing the drawer.

## english-interface

All dashboard-owned UI chrome, navigation, badges, controls, tooltips, accessibility labels, empty states, and error messages are written in English, while project-authored goals, notes, files, chat messages, commands, commit subjects, and patches are rendered verbatim in their recorded language.
Why: One consistent English control surface pairs cleanly with repositories and teams working in any language.
Done: Verify `dashboard.html` contains zero non-English UI strings while a task with non-English goals, notes, and commit messages renders its recorded text verbatim.
