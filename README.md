<h1 align="center">
  <img src="assets/brand/wordmark.svg" width="280" alt="Runweld">
</h1>

<p align="center"><strong>Work in your terminal. Watch your factory.</strong></p>

<p align="center">The engine drives the workflow. The human makes decisions. The dashboard shows the truth.</p>

<p align="center">
  <a href="https://github.com/bmox0/runweld/actions/workflows/ci.yml"><img src="https://github.com/bmox0/runweld/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI on main"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-5c527b" alt="MIT license"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab" alt="Python 3.11+">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#how-runweld-works">How Runweld works</a> ·
  <a href="#runweld-ui">Runweld UI</a> ·
  <a href="#workflow">Workflow</a> ·
  <a href="#documentation">Documentation</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/ui/build-dark.png">
  <img src="assets/ui/build-light.png" alt="The Report search workspace shows the phase graph, parallel build phases, checks, commits, and resolved executors in the Runweld dashboard.">
</picture>

## What is Runweld?

Runweld is a terminal-first **Agent Factory Management System (AFMS)**. It coordinates coding agents across Git repositories, from agreeing on a feature to merging reviewed commits. It supports **Claude Code**, **Codex**, **OpenCode**, and **Antigravity**.

Start with `/runweld` (or `$runweld` in clients that use `$`) in your AI terminal and speak naturally — onboard a repository, start or resume a task without memorizing IDs, ask where work is stuck, switch models or profiles, or inspect all projects. Runweld is built around **Two Iron Gates**:

- **Iron Gate #1 (`plan approve`) — intent alignment:** before execution begins, confirm that we understand each other and agree on what to build (`spec.md`, `plan.md`, `summary.md`, and `run.toml`).
- **Autonomous factory in between:** once you approve the plan, the **Engine** drives parallel implementation phases, checks, independent code review, automated Done verification, fresh Judge evaluation, and commit landing on its own.
- **Iron Gate #2 (`human-gate`) — result acceptance:** verify that the factory built what we agreed on, inspect the guide, screenshots, and diffs, and accept or request a feedback round before integration.

During Preparation (`clarify`, optional `prototype`, and `plan`), you can drive discovery in your native chat or let the Engine run a reactive hot `planner` (`runweld run --prep` / `--message`) with parallel `scout` workers and an optional `prototyper` — or bring an existing external plan (`runweld plan import`) for the `planner` to verify, adapt, and summarize before Iron Gate #1.

Use the **read-only observatory** (`runweld ui`) to inspect progress, diffs, and evidence across projects (General Settings also supports loopback-only Runweld Inbox pairing). Copy commands from the dashboard and run them in your terminal to make decisions.

## Quick start

On macOS or Linux, install Bash, Git, curl and Python 3.11+ (available as `python3`). Install and sign in to at least one supported agent CLI. For autonomous work, [install herdr-core](https://herdr.dev/core/) locally. Runweld starts its `hc` server on demand for both foreground and detached runs.

### 1. Install Runweld and the `/runweld` skill

```sh
curl -fsSL https://raw.githubusercontent.com/bmox0/runweld/main/install.sh | bash
export PATH="$HOME/.local/bin:$PATH"
runweld skills install
runweld tools check
```

The installer selects the latest stable release. If a new terminal can't find `runweld`, add the `export` line to your shell startup file. A `STOPPED` status for `hc` is normal before the first run. If the task already has an unresolved worker, Runweld leaves the server stopped so you can [inspect the interrupted run](docs/cli.md#recover-an-interrupted-run).

For [updates](docs/cli.md#update-the-cli), `runweld update` refreshes installed Runweld-managed skills and restarts the dashboard and execution daemon if running. Live `hc` workers keep running.

### 2. Onboard a factory and repository

Open your AI terminal in a local Git repository with at least one commit. Start onboarding with the following command.

```text
/runweld onboard
```

Your agent checks the available tools and helps you choose a factory. If the factory already defines this project, the agent links your checkout. For a new project, it audits the sources and scope of candidate checks, links the repository’s `AGENTS.md` when present and saves `project.toml` in the factory.

<details>
<summary>Direct CLI factory and project setup</summary>

For a new factory, choose installed providers with `runweld tools check` and model IDs with `runweld tools models <provider>`. Create a preset with Primary and Secondary assignments, each with its own provider, model and optional effort. This example uses Codex for both.

```sh
runweld tools models codex
runweld factory init personal
runweld profile add gpt --factory personal \
  --primary gpt-6.3-astra --primary-provider codex --primary-effort high \
  --secondary gpt-6.2-sol --secondary-provider codex --secondary-effort high
runweld project onboard --factory personal --profile gpt --check --json
```

Review `check_audit` for commands, sources and scope. Confirm mandatory checks and save optional recipes with `--capability NAME=INSTRUCTIONS`. By default, onboarding selects detected local `.env*` files for copying into new task worktrees. Add `--no-env-files` to the onboarding command to disable copying, or repeat `--env-file PATH` to select specific files.

```sh
runweld project onboard --factory personal --profile gpt
runweld project validate --json
```

For a project already defined in the factory, use `runweld project link --factory personal`, then inspect `runweld project show --json` for its catalog and check audit.

</details>

### 3. Start and drive a task

Describe the goal in your AI terminal. The examples below use `report-search` as the task ID.

```text
/runweld Let users search reports by title, owner, or tag.
```

Your agent shows the resolved assignments before starting workers. A task can choose a preset explicitly or inherit the project's choice. When neither selects one, the agent uses the sole reliable match for its provider or asks you once to choose.

1. **Clarify the scope.** Your agent records questions, answers and decisions. Resume in a fresh terminal with `/runweld resume report-search`.
2. **Decide whether to prototype.** Approving a variant or skipping Prototype starts plan drafting by default. For a bug (`--bug`), confirm the reproduction command and failing test patch. That approval goes straight to Plan.
3. **Review the plan and spec at Iron Gate #1.** The Engine prepares `spec.md` (when product rules change), `plan.md`, and `summary.md`, and runs a baseline check on clean `base`. Run `runweld plan review report-search --json` for the saved summary, `execution_summary`, and revision. Resolve any `contract_problems` in the draft first. After reviewing them, approve that revision with `runweld approve report-search --revision "<rev>" --by "<name>" --words "<approval>" --detach` — this atomically approves any rule changes, freezes `run.toml`, and opens Build.
4. **Follow the build.** The Engine runs checks and independent review, then prepares the commits for acceptance at Human Gate. Use `hc ls` and `hc attach --observe <terminal>` to watch a live attempt.

Foreground and detached runs use the same local execution daemon. It starts automatically. With `--detach`, the CLI returns after launch confirmation or an immediate outcome. If startup is unconfirmed, check `runweld next report-search --details` and `runweld task status report-search --details` before retrying.

- Stop one task with `runweld stop report-search`. After a confirmed stop, resume it with `runweld run report-search --detach`.
- `runweld daemon stop` pauses coordination across tasks and leaves live workers running. `runweld daemon start` recovers eligible runs. Check `runweld daemon status` for pending notifications.
- All factories in the same state directory share host-wide concurrency limits (`2` agents and `1` engine check by default) with independent FIFO queues. Inspect limits with `runweld resources show [--json]` and adjust them live with `runweld resources set [--agents N] [--checks N] [--json]` without restarting the daemon. See [Host slots and resource queues](#host-slots-and-resource-queues) and [Resource configuration](docs/cli.md#resources).
- If the outcome is uncertain, inspect the logs, worktree and any landing backup before [acknowledging the interruption](docs/cli.md#recover-an-interrupted-run).

### 4. Watch the read-only dashboard

```sh
runweld ui
```

The dashboard opens in your browser on `127.0.0.1`. Use `runweld ui open report-search` to go directly to the task.

## How Runweld works

A **factory** groups **projects** that share agent settings, executor profiles and lessons. Each project links to a Git repository and can have several **tasks** in progress. In the Reports project below, agents are building report search while CSV export awaits your approval.

![Three factories branch into six projects and twelve tasks across Waiting on you, Running, Queued, and Completed states.](assets/diagrams/factory-overview.png)

One dashboard monitors all factories in the same state directory. You can choose different agents and models for `work` and `personal`. Within `work`, Reports and Accounts share those defaults while each project keeps its own test commands.

Runweld stores configuration and task history outside the project repositories. By default, each task gets its own branch and isolated Git worktree. The CLI and dashboard use the same seven task states — **Waiting on you**, **Running**, **Queued**, **Blocked**, **Idle**, **Completed**, and **Cancelled**.

### Host slots and resource queues

All factories sharing a `$RUNWELD_STATE_DIR` and execution daemon share host-wide concurrency limits stored in `$RUNWELD_STATE_DIR/local/resources.toml` (defaults: `2` `agents` and `1` `checks`).

- **Independent durable FIFO queues:** Ready agents and engine checks queue independently in arrival order whenever all host slots of that kind are occupied, placing waiting tasks in `Queued` (or showing queued assignments while another assignment is `Running`). Queue order and slot ownership persist across daemon restarts, and a slot is released only after confirmed worker exit. Entering a human wait or running `runweld stop <id>` withdraws queued work; resuming requeues at the tail.
- **Timeout exclusion & `--max-parallel`:** Time spent waiting in a queue never counts against execution timeouts. Per-task `--max-parallel` (default `3`) still bounds how many independent build phases a single task can dispatch concurrently, while host-wide `agents` and `checks` slots cap total concurrent work across all tasks and factories.
- **Live controls:** Run `runweld resources show [--json]` to inspect effective limits or `runweld resources set [--agents N] [--checks N] [--json]` (or edit `[slots]` in `$RUNWELD_STATE_DIR/local/resources.toml`) to change them live. Raising a limit admits queued work immediately without a daemon restart; lowering a limit lets running work drain naturally; invalid configuration leaves existing limits intact until repaired or removed (removing the file restores defaults). [Resource configuration](docs/cli.md#resources)

## Runweld UI

Run `runweld ui` to open the loopback observatory across all factories. All workflow, task, factory, project, and evidence routes are strictly read-only (`GET`/`HEAD` only); General Settings additionally exposes a loopback-only Runweld Inbox pairing and sync panel backed by four origin-checked `POST` routes. Select **Waiting** to find projects or tasks that need a decision, and copy the command from **Waiting on you**. These screenshots use sample data.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/ui/projects-dark.png">
  <img src="assets/ui/projects-light.png" alt="All Projects filtered to Running shows five repositories across three factories with task counts by status, including Queued.">
</picture>

<details>
<summary>Tasks awaiting approval</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/ui/tasks-dark.png">
  <img src="assets/ui/tasks-light.png" alt="The Reports project highlights Weekly digest awaiting plan approval and CSV export ready for acceptance above Running, Queued, Blocked, Idle, and Archive.">
</picture>

</details>

<details>
<summary>Inspect a commit from the report search build</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/ui/diff-dark.png">
  <img src="assets/ui/diff-light.png" alt="Unified diff of src/search/tags.py in commit c8a174b0 showing how report search now matches every selected tag and ignores case.">
</picture>

</details>

<details>
<summary>Review CSV export at Human Gate</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/ui/human-gate-dark.png">
  <img src="assets/ui/human-gate-light.png" alt="Human Gate for CSV export shows the Acceptance Guide, What Changed, Landed Commits, and a right sidebar with a passing Judge verdict, scope guard, merge settings, and run statistics.">
</picture>

</details>

<details>
<summary>Inspect a completed task at Finish</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/ui/finish-dark.png">
  <img src="assets/ui/finish-light.png" alt="Finish view for Column preferences shows the Build Report, Commits, Checks and Done Cases, Final Shots and Proto Shots tabs, and a right sidebar with Integration Outcome, Run Statistics, and applied skills.">
</picture>

</details>

Open a task to inspect its phase graph, checks, sandboxed HTML prototypes, E2E screenshots, commit diffs, and final report. Copy the command for the reviewed revision, fill in your name and approval words, and run it in the terminal. Stopping the dashboard leaves running tasks alone.

### Runweld Inbox

Runweld also supports opt-in, strictly one-way HTTPS publication of sanitized task Session status and ready Final Reports to an external **Runweld Inbox** server. Pair a machine host-wide with `runweld inbox connect` (or from General Settings in `runweld ui`), storing `0600` machine-local credentials in `$RUNWELD_STATE_DIR/local/inbox.toml` with zero secrets in factory repositories. Inspect or control delivery with `runweld inbox status|test|sync|disconnect`, or opt out per factory or project. [Inbox CLI reference](docs/cli.md#inbox)

## Workflow

![Runweld workflow from discovery and planning through parallel implementation, review, acceptance, and merge.](assets/diagrams/workflow-board.png)

<details>
<summary><strong>Clarify &amp; Prototype</strong> — Drive discovery natively or delegate to the reactive hot <code>planner</code> with parallel <code>scout</code> workers and optional <code>prototyper</code>.</summary>

Use `runweld run <id> --prep` / `--message "..."` for Engine-driven preparation, or record Q&A and prototypes directly via CLI. External plans can also be staged with `runweld plan import <id> --plan <path>` so the `planner` verifies the agreed feature intent, adapts the plan if needed, and summarizes it for Iron Gate #1. Bug tasks require a confirmed reproduction command and failing test patch and skip Prototype. [Clarify guide](resources/workflow/clarify/GUIDE.md) · [Prototype guide](resources/workflow/prototype/GUIDE.md)

[![Reactive preparation with hot Planner, parallel Scouts, optional Prototyper, and durable open questions](assets/diagrams/stages/clarify-and-prototype.png)](assets/diagrams/stages/clarify-and-prototype.png)

</details>

<details>
<summary><strong>Plan (Iron Gate #1)</strong> — Confirm shared intent once: optional <code>spec.md</code>, <code>plan.md</code>, concise <code>summary.md</code>, and <code>run.toml</code>.</summary>

When product rules change, `spec.md` is validated automatically during plan compilation and review. Select the task’s requirements, optional curated Build and Review `[[skills]]`, optional `[checks.phases]` hints (alongside `[checks].phase` candidates), and automated Done cases in `run.toml`. See the [run contract](resources/workflow/run-file/references/run-contract.md). Before Iron Gate #1, Runweld runs a task-scoped **baseline check** on clean `base` (`runweld plan baseline run`, or explicitly accept known failures with `plan baseline accept`; baseline results never satisfy post-build Review checks). While Planner has open questions or an unprocessed external import, Runweld holds back approval across CLI, Engine, and Dashboard. Once ready, the plan revision binds the validated spec digest, `plan.md`, `summary.md`, and `run.toml`. One approval (`--revision`) atomically approves the spec, saves an immutable revision snapshot under `<task>/revisions/<rev>/`, freezes `run.toml`, and opens Build.

[![Unified specification and plan approval at Iron Gate #1 before the build](assets/diagrams/stages/spec-and-plan.png)](assets/diagrams/stages/spec-and-plan.png)

</details>

<details>
<summary><strong>Build</strong> — Independent phases run in parallel in isolated phase worktrees. Dependent phases become eligible once their prerequisites close.</summary>

Ready phases run in parallel in isolated phase worktrees up to per-task `--max-parallel` (default `3`), bounded by the shared host-wide `agents` (default `2`) and `checks` (default `1`) FIFO queues; excess ready work enters `Queued` in arrival order, and queue wait time is excluded from execution timeouts. Each phase has its own session and assigned territory. Implementers run free territory-scoped local checks (using `[checks].phase` candidates or optional `[checks.phases]` hints) and report their actual outcomes. Before closing a phase, the Engine verifies commits, checks territory boundaries and clean state, and integrates the phase changes. Integrated Review runs the full and mandatory checks.

[![Independent phases run in parallel before dependent work starts](assets/diagrams/stages/build.png)](assets/diagrams/stages/build.png)

</details>

<details>
<summary><strong>Review &amp; Judge</strong> — Checks and independent review come first. A fresh Judge evaluates evidence and verifies every diff change against the plan.</summary>

Review runs full and mandatory checks first; `runweld review checks reuse` avoids redundant check reruns on matching clean `HEAD` and inputs. Independent code review classifies findings by severity (`critical`, `major`, `minor`, `improvement` via `review finding --severity`), and any unplanned check or baseline weakenings are tracked as deviations (`review deviation list|approve` for the exact `HEAD`). After eligible fixes, `verifier` exercises every approved automated Done case on the checked revision and writes **verifier-authored step evidence** backed by fresh captures or logs, with explicit mock disclosure whenever any substitution is used (an unavailable or failed required step blocks pass). Both `reviewer` and `judge` run in fresh sessions with full diagnostic command access while the Engine enforces tracked-file and `HEAD` immutability. Judge maps every observable diff change in `changes[]` to a real plan/spec reference before issuing `pass`, `round`, `question`, or `evidence-owed` (and can force a Full review from task base via `evidence-owed --reviewer-scope full`).

[![Code review, fixes, automated verification, and Judge plan-mapped evaluation](assets/diagrams/stages/review-and-judge.png)](assets/diagrams/stages/review-and-judge.png)

</details>

<details>
<summary><strong>Human Gate (Iron Gate #2) &amp; Finish</strong> — Verify we built what we agreed on, inspect the guide, screenshots, and diffs in <code>runweld ui</code>, then accept or request a round.</summary>

[![From reviewable commits to acceptance, integration, and portable final report](assets/diagrams/stages/human-gate-and-finish.png)](assets/diagrams/stages/human-gate-and-finish.png)

</details>

Before Human Gate, the Engine backs up the judged branch, records the lander's commit and compares its tree with the backup. Inspect the landed commit, guide and page revision with `runweld human-gate page show <id> --json`.

- **Request changes.** [Record feedback notes](docs/cli.md#7-human-gate-acceptance-page-notes-acceptance) and start a new round with `runweld build round start <id> --run --detach`.
- **Accept.** Use the Human Gate page revision and the authorized acceptor's own words in `runweld approve <id> --revision "<rev>" --by "<name>" --words "<approval>"`. After acceptance, run `runweld finish apply <id>`.

The default mode (`ff-only`) merges locally without pushing. For pull requests, set `how = "merge-request"` under `[finish]` in `project.toml` before creating the task. Follow the printed instructions, open the request externally and record its URL with `runweld finish link <url> <id>`. After merging, run `runweld finish confirm <id>`. Confirmed integration queues Reporter to build the final report; when a task merits follow-up lessons, run `runweld finish retro <id>` to preview sanitized candidate project or shared lessons before applying them with `--apply`. To end an active task early, use `runweld task cancel <id> --by "<name>" --reason "<reason>"` to retain the stage, evidence and a deterministic report.

<details>
<summary>Agent roles and handoffs</summary>

Primary covers Planner, Judge and Reviewer Full. Secondary covers Scout, Prototyper, Implementer, Verifier, Lander, Reporter and Reviewer Delta. Project and task role exceptions can override either tier, and a Reviewer exception covers both modes. Inspect all assignments with `runweld task executors <id>` or in the dashboard. [Task model choices and overrides](docs/cli.md#choose-two-models-for-a-task)

![How the planner, implementers, reviewers and other agents share work across stages.](assets/diagrams/stages/roles-and-handoffs.png)

</details>

## Documentation

- [CLI reference](docs/cli.md) · [Resume a task](docs/cli.md#start-or-resume-a-task) · [Update Runweld](docs/cli.md#update-the-cli) · [Uninstall](docs/cli.md#uninstall)
- [Factory and project setup](resources/workflow/run-file/references/project-config.md) · [Task settings](resources/workflow/run-file/references/example.run.toml)
- [Example implementation plan](resources/workflow/plan/references/example.md) · [Example review guide](resources/workflow/build/references/example.guide.md)
- [Supervised execution and recovery](docs/cli.md#recover-an-interrupted-run) · [Sessions and executors](resources/references/SESSIONS.md) · [Codex runner](resources/references/CODEX.md)
- [Add a CLI runner](docs/adding-a-runner.md) · [Runweld product specification](docs/spec/README.md)
- [Regenerate the diagrams and screenshots](scripts/docs/README.md)

## Uninstall

Run the CLI cleanup commands before removing the `runweld` binary:

```sh
# 1. Check where factories live and whether any tasks are active
runweld factory list
runweld task list --all-projects

# 2. Stop background processes (stop active tasks first with `runweld stop <TASK_ID>`)
runweld ui stop
runweld daemon stop

# 3. Remove managed `/runweld` skills and optionally disconnect Runweld Inbox
runweld skills uninstall
runweld inbox disconnect   # optional, if paired with a Runweld Inbox server

# 4. Remove the installed CLI launcher and release bundle (default prefix: ~/.local)
rm -f ~/.local/bin/runweld
rm -rf ~/.local/lib/runweld
```

- **Live `hc` workers:** `runweld ui stop` and `runweld daemon stop` leave live `herdr-core` (`hc`) workers running. Stop active tasks with `runweld stop <TASK_ID>` beforehand, or inspect running terminals with `hc ls`. If you use multiple `RUNWELD_STATE_DIR` directories, stop the UI and daemon in each one.
- **Custom install prefix or `PATH`:** if you installed with `--prefix <DIR>`, remove `<DIR>/bin/runweld` and `<DIR>/lib/runweld` instead. You can also remove the `export PATH="$HOME/.local/bin:$PATH"` line from your shell startup file if you added it only for Runweld.
- **Optional — remove machine-local state:** SQLite state (`runweld.db`), task history (`tasks/`), external worktrees (`trees/`), local secrets (`local/`), and daemon metadata live in `$RUNWELD_STATE_DIR` (default `~/.local/state/runweld`, or `$XDG_STATE_HOME/runweld` when `XDG_STATE_HOME` is set).
  - **Do not delete your factory repositories or code by accident:** by default, Git-backed factory folders are stored inside `~/.local/state/runweld/factories/` (unless relocated via `runweld factory root <path>` or `$RUNWELD_FACTORIES_DIR`). Push, back up, or move any factory folders you want to keep before running `rm -rf "${RUNWELD_STATE_DIR:-$HOME/.local/state/runweld}"`. Your target project Git repositories live outside Runweld and are never deleted; if you remove `trees/` while task worktrees existed, run `git worktree prune` in those repositories to clean up stale worktree links.
- **Third-party tools:** uninstalling Runweld does not remove `herdr-core` (`hc`) or your AI coding CLIs.

## License

[MIT](LICENSE)
