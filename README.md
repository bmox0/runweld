<h1 align="center">
  <img src="docs/runweld-wordmark.svg" width="280" alt="Runweld">
</h1>

<p align="center"><strong>Agent Factory Management System (AFMS) for software development</strong></p>

<p align="center">Manage multiple factories from one dashboard. Choose the agents and models for each factory, approve plans, and decide what gets merged.</p>

<p align="center">
  <a href="https://github.com/bmox0/runweld/actions/workflows/ci.yml"><img src="https://github.com/bmox0/runweld/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI on main"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-5c527b" alt="MIT license"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab" alt="Python 3.11+">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#runweld-ui">Dashboard</a> ·
  <a href="#workflow">Workflow</a> ·
  <a href="#how-factories-work">Factories</a> ·
  <a href="docs/cli.md">CLI reference</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/build-dark.png">
  <img src="docs/ui/build-light.png" alt="The report search workspace shows manager chat, two parallel build phases and the checks and commit for tag matching.">
</picture>

## Why Runweld

Each factory groups Git repositories that share agent settings and instructions. Runweld coordinates **Codex**, **OpenCode**, and **Antigravity** across those projects, from planning and implementation through testing and review.

- **Parallel work.** One agent can build a search API while another builds the filter controls. Runweld checks the plan for overlapping file assignments before work starts.
- **Independent review.** A separate agent compares the changes with the approved plan. Required checks must pass before final approval.
- **Isolated tasks.** By default, each task gets its own branch and Git worktree. That leaves the original working directory free for other work.

## Quick start

Runweld requires macOS or Linux, Bash, Git, curl, and Python 3.11 or later. Install and sign in to at least one supported agent CLI before starting.

### Install and open the dashboard

```sh
curl -fsSL https://raw.githubusercontent.com/bmox0/runweld/main/install.sh | bash
export PATH="$HOME/.local/bin:$PATH"
runweld ui
```

The dashboard opens in the browser. If a new terminal can't find `runweld`, add the `export` line to the shell startup file.

### Connect a repository

Start with one factory for your personal projects.

1. Click **Add factory**, name it `personal`, and click **Create factory**.
2. Click the gear next to `personal` and open **Agents**. Choose a provider and model for **Primary** (planning) and **Secondary** (implementation). Both can use the same model. Click **Save factory defaults**.
3. Click **Add repository** and select a local Git repository.
4. In project settings, open **Checks & finish**. Confirm the target branch and test commands. If **Required checks** is empty, enter the project's test command and click **Save changes**.

### Start a task

Click **New task** and describe the desired behavior in **Goal**.

> Let users search reports by title, owner, or tag.

Click **Create task**. In the task chat, ask the planner to explore the code and clarify the requirements. For report search, decide whether a report must match all selected tags or just one.

Review and approve the specification. Once the plan is ready, check which files the agents will change and how they'll test the result. Click **Approve plan & run** to start the build.

<details>
<summary>Terminal setup and first task</summary>

To skip the dashboard, run these commands from the root of a Git repository after installation. This example uses Codex for both roles. Replace `gpt-5.4` if needed.

```sh
runweld factory init personal \
  --primary-provider codex --primary-model gpt-5.4 \
  --secondary-provider codex --secondary-model gpt-5.4
runweld project onboard --factory personal
runweld task start report-search --goal "Let users search reports by title, owner, or tag."
runweld session report-search
```

Discuss the task in the session. Use `/approve` at each checkpoint. After approving the plan, enter `/run` to start the build.

</details>

## Runweld UI

Run `runweld ui` to see projects across factories. Select **Waiting on you** to find tasks that need a decision. The screenshots use sample data.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/ui/projects-dark.png">
  <img src="docs/ui/projects-light.png" alt="All Projects groups six repositories by factory and shows how many tasks are waiting, in progress or completed in each one.">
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

Open a task and select a phase to see its checks and commits. Click a commit to compare the changes side by side. During a run, ask the manager in chat about progress or blockers.

## Workflow

![Runweld workflow from discovery and planning through parallel implementation, review, acceptance, and merge.](docs/workflow-board.png)

| Stage | Diagram | What happens |
| --- | :---: | --- |
| **Grill & Prototype** | [<img src="docs/workflow-stages/grill-and-prototype.png" width="540" alt="From code research and questions to an optional prototype">](docs/workflow-stages/grill-and-prototype.png) | The planner clarifies the goal. Explore a feature with an optional prototype, or reproduce a bug. |
| **Spec & Plan** | [<img src="docs/workflow-stages/spec-and-plan.png" width="540" alt="Specification and plan approval before the build">](docs/workflow-stages/spec-and-plan.png) | Agree on the expected behavior, then review which files will change and how to test the result. |
| **Build** | [<img src="docs/workflow-stages/build.png" width="540" alt="Independent phases run in parallel before dependent work starts">](docs/workflow-stages/build.png) | Agents work in parallel. Dependent phases start once the earlier checks pass. |
| **Review & Judge** | [<img src="docs/workflow-stages/review-and-judge.png" width="540" alt="Code review, fixes and verification lead to a verdict">](docs/workflow-stages/review-and-judge.png) | Agents review the code, fix defects, and run tests. An independent judge checks the results. |
| **Human Gate & Finish** | [<img src="docs/workflow-stages/human-gate-and-finish.png" width="540" alt="From reviewable commits to acceptance and merge">](docs/workflow-stages/human-gate-and-finish.png) | Follow the review guide and inspect the commits. Request changes or click **Accept**. |

After acceptance, click **Merge / Apply** to merge the task branch locally without pushing. For pull requests, choose `merge-request` in **Checks & finish** before creating the task.

<details>
<summary>Agent roles and handoffs</summary>

![How the planner, implementers, reviewers and other agents share work across stages.](docs/workflow-stages/roles-and-handoffs.png)

</details>

## How factories work

One factory can serve several repositories. For example, Reports and Accounts can share agent settings while each project keeps its own test commands. Use separate factories for work and personal projects if they need different defaults.

Runweld stores its configuration and task history outside the project repositories. Adding a repository leaves its files untouched.

![Runweld manages three example factories, each with two projects and four tasks. Under Work, the Reports project is building CSV export while Report search awaits human approval.](docs/factory-overview.png)

## Documentation

- [CLI reference](docs/cli.md) · [Resume a task](docs/cli.md#start-or-resume-a-task) · [Update Runweld](docs/cli.md#update-the-cli)
- [Factory and project setup](workflow/run-file/references/project-config.md) · [Task settings](workflow/run-file/references/example.run.toml)
- [Example implementation plan](workflow/plan/references/example.md) · [Example review guide](workflow/build/references/example.guide.md)
- [Add a CLI runner](docs/adding-a-runner.md) · [Runweld product specification](docs/spec/README.md)

## License

[MIT](LICENSE)
