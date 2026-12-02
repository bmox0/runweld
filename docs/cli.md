# Runweld v8 CLI Reference

Runweld v8 uses a strict **stage-first tree** (`runweld <base|stage> <action> [subaction]`) with **15 top-level commands** (6 base commands + 9 ordered workflow stages) and zero dual-purpose commands.

Every task runs in its own isolated git worktree (`.runweld/trees/<id>`), branch (`runweld/<id>`), port, editable `run.toml` (frozen at `plan approve`), and `state.json`, so multiple parallel agent tabs never interfere. Inside a task worktree, `TASK_ID` is auto-detected from `cwd`.

## Base commands (6)

- `runweld help [PATH...]` — uniform terminal help (`help <cmd> [sub]` == `<cmd> [sub] --help`), `help agents`, `help guide <topic>`, `help role <implementer|reviewer|judge>`
- `runweld onboard check | apply [flags]` — inspect or apply checkout onboarding (`AGENTS.md`, `.gitignore`, `runweld.lock`, `.runweld/config.toml`)
- `runweld next [TASK_ID] [--details] [--json]` — progressive-disclosure router showing current stage, effective executors, ready parallel actions, and current stage instructions
- `runweld task start|list|status|setup|path|handoff|complete|cancel` — manage isolated task worktrees, per-task `run.toml`, herdr/session build handoff (`--kind herdr --workspace ID --pane ID`), and early closure
- `runweld admin update {cli|project} | run {show|check} | executor show` — CLI updates, config validation, and executor inspection
- `runweld ui [TASK_ID] [--port N] [--no-open]` — open the local read-only desktop dashboard

## Ordered workflow stages (9)

1. **`grill`**: `start | save | done | skip | guide` and bug branch `grill bug {start|save|done|guide}` (no `skip`, requires `--command` and `--artifact`)
2. **`prototype`**: `start | save | done | skip | guide` (`done` requires an existing `--artifact`)
3. **`spec`** *(OpenSpec: what & why)*: `list | show | start | check | approve | apply | guide` — separate `<task>/spec.md` approved before planning; `apply` guarded to `review`
4. **`plan`** *(how)*: `start | compile | review | approve | base | guide` — mandatory (no `plan skip`); `plan approve` immediately opens `build`
5. **`build`**: `start | phase {start|brief|report|done} | owner | grant | decision | round {start|brief|report|done} | guide`
6. **`review`**: `start | checks record | brief | finding | complete | verify {brief|result|browser} | fix {start|brief|report|done} | guide`
7. **`judge`**: `brief | answer | verdict {pass|round|question|evidence-owed} | land {backup|verify|accept-diff|revert} | guide`
8. **`human-gate`**: `page {write|show} | note {add|edit|drop} | accept | guide`
9. **`finish`**: `apply | link | confirm | cleanup | guide`

## Start or resume a task

- Start a task: `runweld task start <id> --goal "<goal>" [--bug]`
- List active tasks: `runweld task list [--all]`
- Inspect what is due next: `runweld next [TASK_ID] [--details] [--json]`
- Record a build session handoff: `runweld task handoff [TASK_ID] --kind <herdr|native|manual|local> [...]`
- Open the local dashboard: `runweld ui [TASK_ID] [--port N] [--no-open]`

## Desktop dashboard

Run `runweld ui` from the project checkout for the task overview. Pass a task ID or launch from its worktree to go straight to the task's current stage. Use `--no-open` to print the loopback URL without opening a browser, and press Ctrl+C to stop the server.

Browse records by stage without advancing the workflow. The dashboard uses English controls and shows project-authored text as recorded. HTML artifact previews run in a sandbox both inside the dashboard and in a separate tab. Preview scripts can run inside the artifact but cannot access the dashboard or call the local editor.

Select a recorded commit SHA to read its Git patch. **Download .patch** saves the same patch. On macOS with Ghostty, **Open in Git editor** sends a temporary copy outside the project to the configured Git editor. It runs only when you click it. If the editor or launcher is unavailable, keep reading the patch in the dashboard or download it.

## Workflow actions

`runweld next [TASK_ID] --json` returns the exact routing state so a fresh agent or automation client can resume deterministically. For a task (`scope: "task"`), the JSON payload includes:

- `scope`, `id`, `status`, `stage`
- `task_dir`, `worktree`, `branch`
- `executors` (`primary`, `secondary`)
- `actions`: array of typed items, each with `kind` (`run`, `work`, `ask`, or `wait`), `summary`, and optional `command`, `role`, and `checkpoint`
- plus task metadata (`bug`, `build_handoff`, `guide_source`, and `guide` when `--details` is passed)

Outside a task, `scope` is `"project"` (with `project`, `tasks` or `stage: "onboard"`, and `actions`) or `"none"` outside a Git repository.

## Update the CLI

- Update to the latest published stable release: `runweld admin update cli`
- Update the repository lock (`runweld.lock`) to the installed or specified version: `runweld admin update project [VERSION]`
- Install from a local Runweld source checkout: `./scripts/install-runweld`
