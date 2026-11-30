# Desktop Read-Only UI Dashboard (`runweld ui`)

## Why
When running multiple parallel AI agent tabs on separate Runweld tasks, switching between terminals to see which tab is still cruising autonomously and which tab stopped at a human checkpoint (spec approval, plan approval, judge question, human gate) breaks flow. A local read-only desktop dashboard (`runweld ui`) gives one live overview of every task in the current repository, its horizontal 9-stage pipeline, its interactive phase DAG, and its key human-review artifacts (`spec.md`, `summary.md`, `plan.md`, `guide.md`).

## Spec
+ ui#command-and-server
About: Local desktop read-only task dashboard served by `runweld ui`
`runweld ui [TASK_ID] [--port N] [--no-open]` starts a local Python stdlib HTTP server bound strictly to `127.0.0.1` for the current repository, picking a free port when `--port` is omitted, opening the browser unless `--no-open` is passed, and stopping cleanly on SIGINT/SIGTERM.
Why: Zero external runtime dependencies, safe loopback-only exposure, and frictionless desktop launch or headless verification.
Done: Running `runweld ui --no-open` prints the `http://127.0.0.1:<port>` URL, serves HTTP 200 on `/` and `/api/state`, and shuts down cleanly on SIGINT.

+ ui#read-only-live-state
The `/api/state` endpoint reads `.runweld/tasks/*/state.json`, computes each task's `next` actions and human-checkpoint flags, loads task markdown artifacts (`spec.md`, `plan.md`, `summary.md`, `guide.md`, `notes.md`, `judge.md`), returns an ETag hash for 304 caching, and never mutates task state or Git repositories.
Why: Live smart polling keeps parallel tasks up to date without resetting graph pan/zoom or risking out-of-band state corruption.
Done: Polling `/api/state` returns valid JSON for all tasks in `.runweld/tasks/` with `If-None-Match` returning 304 when unchanged and 200 after a task advances stages; zero files are modified.

+ ui#cockpit-layout
The dark-theme desktop SPA (Tailwind CDN + Vue 3 CDN, using the neutral matte OKLCH palette `--b1: oklch(15% 0 0)` / `--b2` / `--b3`, `--ac: oklch(70% 0.17 50)` for human checkpoints, `--ok: oklch(75% 0.2 150)` for completed items, `--in: oklch(80% 0.15 200)` for active items, and `14px/1.5` system typography) renders a 3-column Cockpit layout: left sidebar separating tasks into three distinct, mutually-exclusive status sections (`Нужно решение`, `В работе`, and `Завершены` for merged/completed/cancelled tasks) with 9-segment mini progress bars; top full-width selected-task header with the horizontal interactive 9-stage pipeline (including `--bug` and `round` badges); center artifact reading tabs (`Next & Actions`, `Spec`, `Plan & Summary`, `Review & Judge`, `Human Gate`, `History`) with a copyable human-checkpoint banner; and right interactive pan/zoom/click SVG Phase DAG with expand toggle, phase inspector, and checks summary.
Why: Surfaces human-blocked tabs in under 2 seconds while keeping phase dependencies and review artifacts simultaneously legible on desktop screens.
Done: Opening the dashboard in a desktop browser displays grouped tasks, clicking a task updates the horizontal 9-stage pipeline and artifact tabs, and clicking/panning/zooming nodes in the SVG Phase DAG displays phase territory, grants, and report details.
