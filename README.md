<h1 align="center">
  <img src="docs/runweld-wordmark.svg" width="280" alt="Runweld">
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
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/build-dark.png">
  <img src="docs/ui/build-light.png" alt="The report search workspace shows parallel build phases, checks, and commits in the read-only Runweld dashboard.">
</picture>

## What is Runweld?

Runweld is a terminal-first **Agent Factory Management System (AFMS)** with a strictly **read-only observatory dashboard** (`runweld ui`). A **factory** groups Git repositories that share agent settings, profiles, and institutional knowledge — with **zero files written inside your target repositories**. Runweld supports **Codex**, **OpenCode**, and **Antigravity**.

You work in your native AI terminal through the global `/runweld` skill. Your agent explores the repo and settles requirements with durable state during **Clarify** and optional **Prototype**; once confirmed, the **Runweld Engine** takes over detached in **Herdr** (`hc`) to draft the spec, compile the plan, run parallel build phases, verify checks and E2E cases, run independent code review and a fresh Judge verdict, and land clean commits. You make every approval decision in your terminal and inspect diffs, prototypes, and screenshots in `runweld ui`.

## Quick start

Runweld requires macOS or Linux, Bash, Git, curl, and Python 3.11 or later. Install and sign in to at least one supported agent CLI before starting; install [Herdr](https://herdr.dev) (`hc`) for live persistent terminal tabs (or let Runweld fall back to detached background processes automatically).

### 1. Install Runweld and the `/runweld` skill

```sh
curl -fsSL https://raw.githubusercontent.com/bmox0/runweld/main/install.sh | bash
export PATH="$HOME/.local/bin:$PATH"
runweld skills install
```

If a new terminal can't find `runweld`, add the `export` line to your shell startup file.

### 2. Onboard a factory and repository

Open your native AI terminal inside a local Git repository and run:

```text
/runweld onboard
```

Your agent probes installed runners and real models (`runweld tools models <provider>`), asks which factory to create or reuse, verifies your build and test commands locally, links `<factory>/projects/<slug>/AGENTS.md`, and saves `project.toml` outside the repository.

<details>
<summary>Direct CLI factory and project setup</summary>

To configure everything directly from your shell (replace `codex` and `gpt-5.4` with any model from `runweld tools models <provider>`):

```sh
runweld tools check
runweld tools models codex
runweld factory init personal \
  --primary-provider codex --primary-model gpt-5.4 \
  --secondary-provider codex --secondary-model gpt-5.4-mini
runweld project onboard --factory personal
```

</details>

### 3. Start and drive a task

From your native AI terminal, describe what you want to build (or add `--bug` for a bug reproduction):

```text
/runweld Let users search reports by title, owner, or tag.
```

1. **Clarify with durable state:** your agent runs Clarify (and an optional Prototype), persisting every question, answer, decision, and `handoff.md` into Runweld so you can resume seamlessly in any fresh terminal (`/runweld resume <id>`).
2. **Hand off to the Engine in Herdr:** approving or skipping Prototype with `--detach` launches the Runweld Engine in Herdr (`hc`) to draft `spec.md` and, after your approval, compile `plan.md`.
3. **Approve the plan and run:** approving the plan (`runweld approve report-search --revision <rev> --detach`) drives parallel build phases, checks, review, E2E verification, fresh Judge verdict, and commit landing autonomously until `human-gate`.
4. **Pause or resume cleanly:** stop a single task's live execution at any time with `runweld stop report-search` (leaves sibling tasks untouched and moves the task to `Idle`) and resume later with `runweld run report-search --detach`.

### 4. Watch the read-only dashboard

```sh
runweld ui
```

The loopback-only (`127.0.0.1`) observatory opens in your browser so you can track every task, preview HTML prototypes, read review guides, and inspect side-by-side diffs while keeping all control in your terminal.

## How Runweld works

Each **factory** manages a set of **projects**. Each project links to a Git repository and can have several **tasks** in progress. In the Reports project below, agents are building CSV export while report search awaits your approval.

![Three factories branch into six projects and twelve tasks. Each task shows its current stage or outcome.](docs/factory-overview.png)

One observatory monitors all your factories. You can choose different agents and models for Work and Personal. Within Work, Reports and Accounts share those defaults while each project keeps its own test commands.

Runweld stores configuration and task history outside the project repositories. By default, each task gets its own branch and isolated Git worktree, leaving your original working directory clean. Every task reports one of six canonical states across the CLI and dashboard: **Waiting on you**, **Running**, **Blocked**, **Idle**, **Completed**, or **Cancelled**.

## Runweld UI

Run `runweld ui` to open the strictly read-only observatory across all factories. Filter by **Waiting on you** to spot tasks that need a terminal decision. The screenshots use sample data.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/projects-dark.png">
  <img src="docs/ui/projects-light.png" alt="All Projects groups six repositories by factory and shows how many tasks are waiting, running or completed in each one.">
</picture>

<details>
<summary>Tasks awaiting approval</summary>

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

Open a task to inspect its live stage, phase dependency graph, checks, sandboxed HTML prototypes, E2E screenshots, and side-by-side commit diffs (with `.patch` download). Because the dashboard is read-only (`GET`/`HEAD` only), all approvals, stops, and merges happen explicitly in your terminal.

## Workflow

![Runweld workflow from discovery and planning through parallel implementation, review, acceptance, and merge.](docs/workflow-board.png)

| Stage | Diagram | What happens |
| --- | :---: | --- |
| **Clarify & Prototype** | [<img src="docs/workflow-stages/clarify-and-prototype.png" width="540" alt="From code research and questions to an optional prototype">](docs/workflow-stages/clarify-and-prototype.png) | Your native agent clarifies the goal with durable Q&A and an optional throwaway prototype, or reproduces a bug. |
| **Spec & Plan** | [<img src="docs/workflow-stages/spec-and-plan.png" width="540" alt="Specification and plan approval before the build">](docs/workflow-stages/spec-and-plan.png) | The Engine drafts expected behavior and an execution plan; you review and approve in your terminal (`runweld approve <id> --detach`). |
| **Build** | [<img src="docs/workflow-stages/build.png" width="540" alt="Independent phases run in parallel before dependent work starts">](docs/workflow-stages/build.png) | Detached Herdr workers execute independent phases in parallel; dependent phases start once earlier checks pass. |
| **Review & Judge** | [<img src="docs/workflow-stages/review-and-judge.png" width="540" alt="Code review, fixes and verification lead to a verdict">](docs/workflow-stages/review-and-judge.png) | Agents run checks, review code, fix defects, and verify E2E cases. A fresh primary Judge checks the results. |
| **Human Gate & Finish** | [<img src="docs/workflow-stages/human-gate-and-finish.png" width="540" alt="From reviewable commits to acceptance and merge">](docs/workflow-stages/human-gate-and-finish.png) | Inspect the review guide, screenshots, and diffs in `runweld ui`, then accept or request a round from your terminal. |

After terminal acceptance (`runweld approve <id> --revision <rev>`), run `runweld finish apply <id>` to merge the task branch locally without pushing. For pull requests, set `how = "merge-request"` in `[finish]` inside `project.toml` before creating the task.

<details>
<summary>Agent roles and handoffs</summary>

![How the planner, implementers, reviewers and other agents share work across stages.](docs/workflow-stages/roles-and-handoffs.png)

</details>

## Documentation

- [CLI reference](docs/cli.md) · [Resume a task](docs/cli.md#start-or-resume-a-task) · [Update Runweld](docs/cli.md#update-the-cli)
- [Factory and project setup](workflow/run-file/references/project-config.md) · [Task settings](workflow/run-file/references/example.run.toml)
- [Example implementation plan](workflow/plan/references/example.md) · [Example review guide](workflow/build/references/example.guide.md)
- [Add a CLI runner](docs/adding-a-runner.md) · [Runweld product specification](docs/spec/README.md)

## License

[MIT](LICENSE)
