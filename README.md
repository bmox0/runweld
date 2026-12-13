<h1 align="center">
  <img src="docs/runweld-wordmark.svg" width="280" alt="Runweld">
</h1>

<p align="center"><strong>An autonomous multi-agent software factory, from task to merge.</strong></p>

<p align="center">You align on the spec and plan. Runweld dispatches parallel coding agents, runs checks, reviews, verifies, judges, lands clean commits, and pauses for your acceptance.</p>

<p align="center">
  <a href="https://github.com/bmox0/runweld/actions/workflows/ci.yml"><img src="https://github.com/bmox0/runweld/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI on main"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-5c527b" alt="MIT license"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab" alt="Python 3.11+">
</p>

<p align="center">
  <a href="#what-is-runweld">What is Runweld</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#working-with-runweld">Working with Runweld</a> ·
  <a href="#workflow">Workflow</a> ·
  <a href="#runweld-ui">Runweld UI</a> ·
  <a href="docs/cli.md">CLI reference</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/build-dark.png">
  <img src="docs/ui/build-light.png" alt="The report search workspace shows manager chat, two parallel build phases and the checks and commit for tag matching.">
</picture>

---

## What is Runweld

Runweld is a deterministic workflow engine and multi-project agent factory built in zero-dependency Python 3.11+. Instead of relying on prompt discipline or a single IDE harness, Runweld separates **work** from **control flow**: coding agents write code, run tests, and return structured results, while the Runweld state machine decides what runs next, enforces Git and verification invariants, and stops at explicit human checkpoints.

What you get out of the box:

- **Built-in CLI runners** for **Antigravity (`agy`)**, **Codex (`codex`)**, and **OpenCode (`opencode`)** — plus a small `BaseRunner` interface to plug in any other CLI agent.
- **Autonomous execution (`runweld run`)** that drives an approved plan through parallel implementation phases, full/required checks, independent code review, end-to-end verification, bounded fixes, fresh primary judgment, bounded feedback rounds, and clean commit landing until it pauses at the human gate.
- **Interactive task sessions (`runweld session`)** and an **interactive local dashboard (`runweld ui`)** where you create tasks, manage factories and settings, chat with the `planner` and `manager`, inspect phase graphs and side-by-side commit diffs, and approve checkpoints.
- **Zero target-repository footprint** — factory defaults, `AGENTS.md`, lessons, and project configs live in your own factory folders (which you can version in Git), while SQLite state, isolated worktrees, artifacts, and `0600` test secrets stay machine-local.
- **Named executor profiles and per-role overrides** across 2 base tiers (`primary`, `secondary`) and 8 named roles (`planner`, `prototyper`, `implementer`, `reviewer`, `verifier`, `judge`, `lander`, `manager`).
- **Automatic stage handoffs, task reports, and retention pruning** — approving discovery and spec checkpoints (`grill`, `prototype`, `spec`) via `runweld approve` (or calling `runweld handoff` manually) writes `<task>/handoff.md` and resets planner context; approving `plan` clears planner session state before `build`; finished tasks write `<task>/report.md`, and ephemeral `briefs/` and `logs/` prune automatically on a configurable schedule.

---

## Quick start

Requires macOS or Linux with Bash, Git, `curl`, and Python 3.11+ (`python3`).

### Install and check available runners

```sh
curl -fsSL https://raw.githubusercontent.com/bmox0/runweld/main/install.sh | bash
export PATH="$HOME/.local/bin:$PATH"
runweld --version

# Discover installed CLI runners (agy, codex, opencode) and test one:
runweld tools check
runweld tools test codex --model gpt-5.4
```

To update later, run `runweld admin update cli`. From a local source checkout, run `./scripts/install-runweld`.

### Create (or clone) a factory and onboard a repository

```sh
# Initialize a new factory under the default root (~/.local/state/runweld/factories/personal)
# or pass an optional custom path as the second argument:
runweld factory init personal \
  --primary-provider codex --primary-model gpt-5.4 \
  --secondary-provider codex --secondary-model gpt-5.4-mini

# Or clone an existing remote factory repository on another machine:
runweld factory clone work git@github.com:org/work-factory.git
```

> `runweld factory init` writes `factory.toml`, creates the `projects/` and `shared/` directories, and registers the factory (`shared/lessons.md` is created on demand when you add a shared lesson). It does not run `git init` automatically — run `git init` inside the factory directory whenever you want to track and sync it in Git.

Now onboard any Git repository with **zero files written inside the target repo**:

```sh
cd ~/src/reports
runweld project onboard --check             # read-only preview of detected checks & executors
runweld project onboard --factory personal  # or `runweld project link --factory work` on another machine
```

### Start and run your first task

```sh
runweld task start report-search --goal "Search reports by title"

# Work interactively in the terminal (discovery -> spec -> plan):
runweld session report-search

# Or launch the interactive dashboard to chat, review, approve, and watch live runs:
runweld ui

# Once the plan is approved, drive Build -> Review -> Judge -> Land autonomously:
runweld run report-search
```

---

## How factories work

Runweld enforces a clean three-layer boundary so multiple repositories and machines share operational knowledge without polluting product repos:

| Layer | Default location | Purpose |
| --- | --- | --- |
| **CLI bundle** | `~/.local/lib/runweld/` | Installed Runweld code, workflow guides, role cards, and prompt templates. |
| **Factory directory** | `~/.local/state/runweld/factories/<name>/` (default; customizable via `runweld factory root <path>`, `$RUNWELD_FACTORIES_DIR`, or an explicit path on `factory init`/`clone`/`add`) | Portable, Git-ready configuration: `factory.toml`, `shared/lessons.md`, and `projects/<slug>/{project.toml,AGENTS.md,lessons.md}`. Contains zero machine-local paths. |
| **Machine-local runtime** | `$RUNWELD_STATE_DIR` (`~/.local/state/runweld/`) | `runweld.db` (SQLite WAL), external task worktrees (`trees/`), dated task directories (`tasks/`), `0600` local test credentials (`local/`), and UI daemon metadata (`daemon.json`). |

Target repositories remain untouched except for product code and lasting product docs (`docs/spec/`, `CONTEXT.md`, `docs/adr/`). If a factory defines `projects/<slug>/AGENTS.md` and the target repo does not track one, Runweld symlinks it into the task worktree and hides it via `.git/info/exclude`.

![One factory serves the Reports and Accounts projects, each with its own external worktree and local task folder, managed together in Runweld UI.](docs/factory-overview.png)

By default, every task runs in an isolated external worktree (`--workspace worktree`, branch `runweld/<id>`). When a single-tree checkout is preferred, pass `--workspace branch` (or set `workspace = "branch"` in `[runtime]`) to work directly on the task branch inside the repository.

---

## Working with Runweld

Runweld supports four ways of working — all sharing the same SQLite state machine, task files, and transition guards, so you can mix and switch between them at any moment:

1. **Runweld UI (`runweld ui`)** — browser-based multi-project control plane on `127.0.0.1:7340`: create tasks, chat with the `planner` and `manager`, approve specs/plans/human gates, launch or stop autonomous runs, and inspect phase graphs and commit diffs.
2. **Interactive terminal session (`runweld session [TASK_ID]`)** — single-window REPL (or single turn via `-m "..."`) that routes discovery/planning stages to the `planner` role and execution/review/delivery questions to the `manager` role, with `/status`, `/approve`, `/skip`, `/run`, `/handoff`, and `/quit` shortcuts.
3. **Autonomous runner (`runweld run [TASK_ID]`)** — hands-off execution engine for `build → review → judge → land`, stopping at `human-gate` (or when the judge asks a product question). You can also combine plan approval and launch with `runweld approve [TASK_ID] --run`.
4. **External coding agent in the worktree** — open any coding agent in the task worktree and tell it to follow `runweld next --details`. Runweld prints the current stage, resolved executors, factory knowledge, and verbatim stage guide at every turn.

### Resuming from anywhere

Inside a task worktree, Runweld auto-detects both the project and `TASK_ID`. From outside the repository (or when managing multiple projects), qualify the task with `<project>/<task_id>` or `-p <project>` (and `-f <factory>` if two factories share a slug):

```sh
runweld task list                              # active tasks (project-scoped in repo, global outside)
runweld next reports/report-search --details   # stage, actions, factory knowledge, and guide
runweld run report-search -p personal/reports  # resume autonomous execution from any directory
runweld ui open reports/report-search          # deep-link directly to the task in Runweld UI
```

---

## Workflow

Runweld enforces **9 ordered stages** across **22 top-level commands** (13 base commands + 9 stage commands). Run `runweld help` to see the full tree or `runweld next` to see what is permitted right now.

![Runweld workflow from discovery through spec and plan approval, parallel build, verification, judgment, human acceptance, and merge.](docs/workflow-board.png)

| # | Stage | Purpose | Human checkpoint |
| --- | --- | --- | --- |
| 1 | **`grill`** | Feature interview with code research & spec scouting, or mandatory bug reproduction (`grill bug`, cannot skip). | Confirm understanding (`done`) or explicitly skip feature grill (`skip`). |
| 2 | **`prototype`** | Optional throwaway HTML/logic variants stored in task artifacts. | Confirm chosen variant artifact (`done`) or explicitly skip (`skip`). |
| 3 | **`spec`** | OpenSpec *what & why* in `<task>/spec.md`. | Approve spec (`spec approve`) or confirm no lasting rules change (`--none`). |
| 4 | **`plan`** | Mandatory implementation plan (*how*) in `<task>/plan.md` + `<= 350`-word `summary.md`. | Approve plan + summary + `run.toml` revision (`plan approve` / `approve`). |
| 5 | **`build`** | Parallel phase implementation by TDD with Git-verified territory and check enforcement. | Runs autonomously (`runweld run`). |
| 6 | **`review`** | Full & required project checks, independent code review, bounded fixes, and deferred E2E verification. | Runs autonomously. |
| 7 | **`judge`** | Fresh read-only primary judge verdict (`pass`, `round`, `question`, `evidence-owed`) and hybrid commit landing. | Answer only if the judge asks a product `question` (`judge answer`). |
| 8 | **`human-gate`** | Validated human review guide (`guide.md`), manual checks, recorded decisions, and optional feedback notes. | Accept exact landed commit and page revision (`human-gate accept`) or request a round. |
| 9 | **`finish`** | Local `ff-only`/`no-ff` merge or explicit `merge-request` link & confirmation, plus safe cleanup. | Triggered on your instruction (`finish apply` / `finish confirm`). |

### Grill and Prototype

![The planner coordinates code research and spec scouting, settles product decisions with you, and can build a throwaway prototype before drafting the spec.](docs/workflow-stages/grill-and-prototype.png)

During `grill`, the planner traces current code paths, checks existing rules in `docs/spec/` and ADRs, settles terminology in `CONTEXT.md`, and clears open questions with you. Bug tasks (`task start --bug`) run `grill bug` and require a recorded reproduction command and red-test artifact before advancing. Optional throwaway prototypes preview safely inside a sandboxed iframe in Runweld UI. [Grill guide](workflow/grill/GUIDE.md) · [Glossary and ADRs](workflow/domain-modeling/GUIDE.md)

### Spec and Plan

![Factory defaults and project settings initialize run.toml. You approve the product spec first; approving the compiled plan, summary, and run.toml freezes settings and opens Build.](docs/workflow-stages/spec-and-plan.png)

1. **Author and approve `<task>/spec.md` (`spec`).** A spec draft defines `## Why` and `## Spec` entries using `+ area#rule` (add), `~ area#rule` (change), or `- area#rule` (remove), with `About:` (for new areas), rule statement, `Why:`, and `Done:` lines. `runweld spec check` validates it against the base commit's `docs/spec/`, and `runweld spec approve` locks its digest (or `--none --reason ...` confirms no product rules change). [Spec draft format](workflow/spec/references/FORMAT.md)
2. **Compile and approve `<task>/plan.md` (`plan`).** The plan assigns `Gate: normal|small`, phases with non-overlapping `Territory:` paths and `Waits:` dependencies, checks, and numbered `## Done` verification cases (marking human-only checks with `— you check`). `runweld plan review` computes a single revision hash binding the approved spec digest, `plan.md`, `summary.md`, and `<task>/run.toml`. Approving that revision freezes `run.toml` and opens `build`. [Worked implementation plan](workflow/plan/references/example.md)

Approving discovery or spec stages (`grill`, `prototype`, `spec`) via `runweld approve` — or calling `runweld handoff` manually — generates `<task>/handoff.md` and resets the planner's session ID so the next stage starts with clean context. Approving `plan` clears the planner session before `build` opens.

### Parallel Build

![Implementers run ready phases in parallel with TDD; Runweld validates phase commits, file ownership, and checks against Git before unlocking dependent phases.](docs/workflow-stages/build.png)

`plan compile` rejects overlapping territories between independent phases so ready phases can run concurrently (up to `--max-parallel`, default 3). Each implementer follows [TDD](workflow/tdd/GUIDE.md), runs phase checks, and commits within its territory. `runweld build phase done` verifies every commit against Git before closing the phase and unlocking dependents.

---

## Agents and executors

Runweld decouples workflow roles from model providers. Every executor entry takes opaque `provider`, `model`, and optional `effort` values:

| Tier / Role | Default tier | Typical work |
| --- | --- | --- |
| **`planner`** | `primary` | Discovery (`grill`), `spec`, `plan`, and interactive session planning turns. |
| **`prototyper`** | `secondary` | Throwaway HTML/logic prototypes (`prototype`). |
| **`implementer`** | `secondary` | Parallel build phases, review fixes, and feedback rounds. |
| **`reviewer`** | `primary` (first pass) / `secondary` (recheck) | Read-only independent code review against plan, conventions, and spec rules. |
| **`verifier`** | `secondary` | End-to-end verification of nonmanual Done cases (CLI, HTTP, browser via `review verify browser`). |
| **`judge`** | `primary` | Fresh read-only verdict (`pass`, `round`, `question`, `evidence-owed`). |
| **`lander`** | `secondary` | Rewriting judged commits into clean, reviewable commits and drafting the review guide. |
| **`manager`** | `secondary` | Answering status/delivery questions in `session` or Runweld UI during Stages 5–9. |

![The Runweld engine and coordinator dispatch clean-context workers across primary and secondary tiers or per-role overrides, tracking all state in SQLite.](docs/workflow-stages/roles-and-handoffs.png)

Define reusable named profiles in `factory.toml` and switch stacks at factory, project, or task scope:

```sh
runweld admin profile add fast-codex \
  --primary-provider codex --primary-model gpt-5.4 --primary-effort high \
  --secondary-provider codex --secondary-model gpt-5.4-mini --secondary-effort medium \
  --default

runweld admin profile list
runweld admin profile use fast-codex --project
runweld task start export-csv --goal "Export filtered reports" --profile fast-codex
runweld admin executor show export-csv
```

Need another CLI agent beyond `agy`, `codex`, and `opencode`? See [Adding a runner](docs/adding-a-runner.md).

---

## Runweld UI

Run `runweld ui` to open the local dashboard at `127.0.0.1:7340`. It listens only on the loopback interface. The screenshots use sample projects and tasks.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/projects-dark.png">
  <img src="docs/ui/projects-light.png" alt="All Projects groups six repositories by factory and shows how many tasks are waiting, in progress or completed in each one.">
</picture>

<details>
<summary>See which tasks need your approval</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/tasks-dark.png">
  <img src="docs/ui/tasks-light.png" alt="The Reports project highlights a plan awaiting approval and a CSV export ready for acceptance above the running and completed tasks.">
</picture>

</details>

<details>
<summary>Inspect a commit from the report search build</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/diff-dark.png">
  <img src="docs/ui/diff-light.png" alt="Side-by-side diff of tags.py showing how report search now matches every selected tag and ignores case.">
</picture>

</details>

- **Global overview & Needs Human banner** — see Waiting on you, In progress, and Completed tasks across all factories and projects, switch scopes via the top breadcrumb bar, and jump straight to any checkpoint.
- **Interactive control plane** — initialize/clone factories, onboard/link repositories, create or close tasks, edit factory/project settings and executor profiles, start/stop autonomous runs, and approve checkpoints. Every write request is protected by a CSRF token, and UI approvals bind to the exact displayed spec digest, plan revision, or acceptance page revision so stale approvals are refused.
- **Planner & Manager chat** — converse directly with the `planner` during discovery/planning or the `manager` during execution and delivery from the task workspace.
- **Visual inspection** — 9-stage timeline, persistent compact 2D branching SVG phase graph with hover popovers and click-to-inspect details, syntax-highlighted `Editable`/`Frozen` `run.toml`, sandboxed HTML prototype previews, unified and side-by-side commit diff viewer with hunk jumping, and `.patch` downloads.

---

## Verification and delivery

![Review runs full and required checks plus independent code review first, fixes defects, then runs deferred E2E verification before handing evidence to a fresh primary judge.](docs/workflow-stages/review-and-judge.png)

### Checks, review, deferred E2E, and judge

- **Spec application & gate promotion:** `runweld review start` applies the approved spec to `docs/spec/` on the task branch and computes the gate level. If a `Gate: small` branch modifies any path outside its planned phase territories or grants (excluding generated `docs/spec/` files), Runweld automatically promotes the cycle to `normal` so nonmanual Done cases run through E2E verification.
- **Fast checks & review before E2E:** In autonomous `runweld run`, the engine runs the union of `[checks].full` and `[checks].required` at HEAD alongside independent code review (`primary` on first review), and resolves defects through bounded fix cycles before dispatching the E2E verifier on the clean revision. Required checks cannot be waived.
- **Fresh primary judge & bounded rounds:** A fresh read-only `judge` inspects the evidence and returns `pass`, `round` (capped automatically by `[pipeline].max_auto_rounds` in `factory.toml` plus code-enforced convergence checks), `question` (pausing for `runweld judge answer`), or `evidence-owed`. After a human answer or newly gathered evidence arrives, the engine always runs a fresh judge verdict.

### Live-process protection across restarts

Runweld protects active worktrees with a cross-process SQLite `task_leases` lock and records `owner_pid`, `worker_pid`, and `worker_pgid` on each running attempt. If the UI daemon restarts while a CLI run or worker subprocess is still alive, recovery preserves the live attempt instead of clobbering it and refuses to start a second executor in the same worktree. Stopping a task terminates the worker's entire process group cleanly.

### Hybrid landing, Human Gate, and Finish

![After judge approval, Runweld backs up the judged tree, lands clean commits, verifies tree equality, publishes the human guide, binds acceptance to commit and page revision, and executes the approved finish strategy.](docs/workflow-stages/human-gate-and-finish.png)

1. **Backup-first hybrid land:** `runweld judge land backup` requires a clean tree and creates `backup/<branch>-N` recording `HEAD^{tree}`. The `lander` shapes clean, reviewable commits; `runweld judge land verify` confirms `HEAD^{tree} == backup^{tree}` (any hook-induced tree diff requires either reverting — which also refuses a dirty tree unless `--force` is passed — or an explicit `judge land accept-diff --note ...` shown to the reviewer).
2. **Human Gate:** The published `<task>/guide.md` gives the exact worktree/URL, manual Done cases, mid-build coordinator decisions, and open items. [Example review guide](workflow/build/references/example.guide.md). Acceptance (`runweld human-gate accept` or the UI button) binds to both the landed commit SHA and the acceptance page revision hash.
3. **Finish & cleanup:** Local `ff-only` or `no-ff` tasks integrate cleanly via `runweld finish apply` with nothing pushed. `merge-request` tasks print push/PR instructions, track the URL with `finish link`, and finalize with `finish confirm`. Cleanup removes the worktree, managed symlinks, caches, and (per `[finish]` settings) backup branches and the merged task branch while preserving unknown ignored files (`finish cleanup` retries safely) and writing `<task>/report.md`.

---

## Configuration

Configuration merges from factory defaults down to per-task settings:

1. **`<factory>/factory.toml`** — default `[executors]`, named `[profiles.<name>]` + `default_profile`, `[pipeline].max_auto_rounds` (default `1`), and `[cleanup].retention_days` (default `30`; `0` disables automatic pruning of ephemeral `briefs/` and `logs/`, or run `runweld admin prune --days N [--dry-run]`).
2. **`<factory>/projects/<slug>/project.toml`** — project remote, `[checks]` (`phase`, `full`, `required`, optional `build`), `[runtime]` (`setup`, `dev`, `url`, `workspace`, `env_files`, `port`, `data_dir`), `[finish]` (`how`, `target`, `delete_backups`, `delete_branch`), and optional profile or per-role executor overrides.
3. **`<task>/run.toml`** — per-task copy initialized at `task start`, editable until `plan approve` freezes it. [Example run.toml](workflow/run-file/references/example.run.toml)
4. **Machine-local test secrets (`$RUNWELD_STATE_DIR/local/<factory>/<slug>.toml`)** — created with `runweld project secrets --init` (`0600` permissions), never committed to factory or product repositories. Keychain pointers in config stay literal and are never expanded into briefs or task state.

---

## Documentation

- [CLI reference](docs/cli.md) — all 22 commands (13 base + 9 stages), flags, JSON routing, UI daemon, and updates.
- [Factory setup & project config](workflow/run-file/references/project-config.md) — storage layers, cloning factories, onboarding, and linking repos.
- [Product specification](docs/spec/README.md) — Runweld's own OpenSpec rules across all 9 areas.
- [Adding a CLI runner](docs/adding-a-runner.md) — implement `BaseRunner` to connect another agent CLI.
- [Spec draft format](workflow/spec/references/FORMAT.md) · [Worked implementation plan](workflow/plan/references/example.md) · [Example review guide](workflow/build/references/example.guide.md) · [Example run.toml](workflow/run-file/references/example.run.toml)
- [Session & handoff rules](references/SESSIONS.md) · [Worktree paths](references/WORKFLOW-PATHS.md) · [Vocabulary](references/VOCABULARY.md)
