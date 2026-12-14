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

Runweld is a terminal-first **Agent Factory Management System (AFMS)**. It coordinates coding agents across Git repositories, from agreeing on a feature to merging reviewed commits. It supports **Codex**, **OpenCode**, and **Antigravity**.

Start with `/runweld` in your AI terminal. Your agent clarifies the goal and can build a throwaway prototype. The **Engine** then drafts a specification and a plan, pausing for your approval after each. Once you approve the plan, it runs independent phases in parallel, checks the results, coordinates review and prepares commits for your acceptance.

Use the **read-only dashboard** (`runweld ui`) to inspect progress, diffs and evidence across projects. Copy commands from the dashboard and run them in your terminal to make decisions.

## Quick start

Runweld requires macOS or Linux, Bash, Git, curl, and Python 3.11 or later. Install and sign in to at least one supported agent CLI before starting. Both foreground and detached autonomous execution require running local herdr-core (`hc`). [Install herdr-core](https://herdr.dev/core/), run `hc server start` and check that `runweld tools check` shows `hc` as `OK` after installing Runweld.

If you are upgrading from Runweld 10, use `runweld task list --all-projects` to find active work. Let runs finish or stop them explicitly before switching versions. [Upgrade steps](docs/cli.md#update-the-cli)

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

Your agent checks the local `hc` server, probes installed runners and real models (`runweld tools models <provider>`), asks which factory to create or reuse, verifies your build and test commands locally, links the repository’s `AGENTS.md` into the factory when available, and saves `project.toml` outside the repository.

<details>
<summary>Direct CLI factory and project setup</summary>

To configure everything directly from your shell (replace `codex` and `gpt-5.4` with any model from `runweld tools models <provider>`):

```sh
runweld tools check
runweld tools models codex
runweld factory init personal \
  --primary-provider codex --primary-model gpt-5.4 \
  --secondary-provider codex --secondary-model gpt-5.4-mini
runweld project onboard --factory personal --check --json
runweld project onboard --factory personal
runweld project validate --json
```

</details>

### 3. Start and drive a task

From your native AI terminal, describe what you want to build (or add `--bug` for a bug reproduction):

```text
/runweld Let users search reports by title, owner, or tag.
```

1. **Clarify the scope.** Your agent records questions, answers and decisions. Resume in a fresh terminal with `/runweld resume report-search`.
2. **Choose a prototype.** Approve a variant or skip it. For a bug, the agent records the reproduction command and failing test instead. The unified `approve` or `skip` command starts spec drafting by default. Add `--detach` to return after launch.
3. **Review the spec and plan separately.** After spec approval, the Engine prepares `plan.md` and a summary. Inspect the plan and run settings with `runweld plan review report-search`. Approve that exact revision with `runweld approve report-search --revision <rev> --by "<name>" --words "<approval>" --detach`.
4. **Follow the build.** The local execution daemon starts automatically and recovers authorized runs when restarted. The Engine runs checks and independent review, then pauses for decisions, blockers and final acceptance at Human Gate. Use `hc ls` and `hc attach --observe <terminal>` to watch an attempt.

`runweld stop report-search` stops just this task until explicitly resumed. `runweld daemon stop` pauses coordination across tasks and leaves live workers running. Check `runweld daemon status` for pending notifications and `runweld next report-search --details` before resuming. Inspect the reported logs and worktree before acknowledging an uncertain outcome. [Daemon controls](docs/cli.md#daemon) · [Execution and recovery](docs/cli.md#run)

### 4. Watch the read-only dashboard

```sh
runweld ui
```

The loopback-only (`127.0.0.1`) observatory opens in your browser so you can track every task, preview HTML prototypes, read review guides, and inspect side-by-side diffs while keeping all control in your terminal.

## How Runweld works

A **factory** groups **projects** that share agent settings, executor profiles and lessons. Each project links to a Git repository and can have several **tasks** in progress. In the Reports project below, agents are building report search while CSV export awaits your approval.

![Three factories branch into six projects and twelve tasks. Each task shows its current stage or outcome.](docs/factory-overview.png)

One observatory monitors all your factories. You can choose different agents and models for `work` and `personal`. Within `work`, Reports and Accounts share those defaults while each project keeps its own test commands.

Runweld stores configuration and task history outside the project repositories. By default, each task gets its own branch and isolated Git worktree, leaving your original working directory clean. Every task reports one of six canonical states across the CLI and dashboard: **Waiting on you**, **Running**, **Blocked**, **Idle**, **Completed**, or **Cancelled**.

## Runweld UI

Run `runweld ui` to open the strictly read-only observatory across all factories. Select **Waiting** to find projects or tasks that need a decision. The **Waiting on you** section shows the command to copy. These screenshots use sample data.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/projects-dark.png">
  <img src="docs/ui/projects-light.png" alt="All Projects filtered to Running shows six repositories across three factories with task counts by status.">
</picture>

<details>
<summary>Tasks awaiting approval</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/tasks-dark.png">
  <img src="docs/ui/tasks-light.png" alt="The Reports project highlights a plan awaiting approval and a CSV export ready for acceptance above Running, Blocked, Idle and Archive.">
</picture>

</details>

<details>
<summary>Inspect a commit from the report search build</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/diff-dark.png">
  <img src="docs/ui/diff-light.png" alt="Side-by-side diff of tags.py showing how report search now matches every selected tag and ignores case.">
</picture>

</details>

<details>
<summary>Review CSV export at Human Gate</summary>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/human-gate-dark.png">
  <img src="docs/ui/human-gate-light.png" alt="Human Gate shows a passing Judge verdict, the CSV export acceptance guide and a revision-specific approval command to copy into the terminal.">
</picture>

</details>

Open a task to inspect its phase graph, checks, sandboxed HTML prototypes, E2E screenshots and commit diffs. Copy the command for the reviewed revision, fill in your name and approval words, and run it in the terminal. Stopping the dashboard leaves running tasks alone.

## Workflow

![Runweld workflow from discovery and planning through parallel implementation, review, acceptance, and merge.](docs/workflow-board.png)

<details>
<summary><strong>Clarify &amp; Prototype</strong> — Your native agent records your answers and can build a prototype. For a bug, it saves a reproduction command and failing test.</summary>

The agent records the chosen variant or skip and submits spec drafting to the daemon. For a bug, confirming the recorded reproduction can start spec drafting directly. [Clarify guide](workflow/clarify/GUIDE.md) · [Prototype guide](workflow/prototype/GUIDE.md)

[![Discovery and optional prototyping hand off to the Runweld daemon, which starts a worker in local herdr-core](docs/workflow-stages/clarify-and-prototype.png)](docs/workflow-stages/clarify-and-prototype.png)

</details>

<details>
<summary><strong>Spec &amp; Plan</strong> — The Engine drafts the spec and then the plan. Review and approve each in your terminal.</summary>

[![Specification and plan approval before the build](docs/workflow-stages/spec-and-plan.png)](docs/workflow-stages/spec-and-plan.png)

</details>

<details>
<summary><strong>Build</strong> — The Engine runs independent phases in parallel. Dependent phases start once their prerequisites pass.</summary>

[![Independent phases run in parallel before dependent work starts](docs/workflow-stages/build.png)](docs/workflow-stages/build.png)

</details>

<details>
<summary><strong>Review &amp; Judge</strong> — Agents run checks, review code, fix defects, and verify E2E cases. A fresh primary Judge checks the results.</summary>

[![Code review, fixes and verification lead to a verdict](docs/workflow-stages/review-and-judge.png)](docs/workflow-stages/review-and-judge.png)

</details>

<details>
<summary><strong>Human Gate &amp; Finish</strong> — Inspect the review guide, screenshots, and diffs in <code>runweld ui</code>, then accept or request a round from your terminal.</summary>

[![From reviewable commits to acceptance and merge](docs/workflow-stages/human-gate-and-finish.png)](docs/workflow-stages/human-gate-and-finish.png)

</details>

Inspect the landed guide and its revision with `runweld human-gate page show <id> --json`. Record the authorized acceptor's decision with `runweld approve <id> --revision <rev> --by "<name>" --words "<approval>"`. After acceptance, run `runweld finish apply <id>`.

The default mode merges locally without pushing. For pull requests, set `how = "merge-request"` under `[finish]` in `project.toml` before creating the task. Follow the printed instructions, open the request externally and record its URL with `runweld finish link <url> <id>`. After merging, run `runweld finish confirm <id>`.

<details>
<summary>Agent roles and handoffs</summary>

![How the planner, implementers, reviewers and other agents share work across stages.](docs/workflow-stages/roles-and-handoffs.png)

</details>

## Documentation

- [CLI reference](docs/cli.md) · [Resume a task](docs/cli.md#start-or-resume-a-task) · [Update Runweld](docs/cli.md#update-the-cli)
- [Factory and project setup](workflow/run-file/references/project-config.md) · [Task settings](workflow/run-file/references/example.run.toml)
- [Example implementation plan](workflow/plan/references/example.md) · [Example review guide](workflow/build/references/example.guide.md)
- [Supervised execution and recovery](docs/runweld-11.md) · [Sessions and executors](references/SESSIONS.md) · [Codex runner](references/CODEX.md)
- [Add a CLI runner](docs/adding-a-runner.md) · [Runweld product specification](docs/spec/README.md)
- [Regenerate the diagrams and screenshots](scripts/docs/README.md)

## License

[MIT](LICENSE)
